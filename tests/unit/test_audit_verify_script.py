"""scripts/audit_verify.py: offline verifier for one session's hash-chained action log."""

from __future__ import annotations

import importlib.util
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.adapters.clock import FrozenClock
from agentic_cab.agent.session_seal import emit_session_seal

ROOT = Path(__file__).resolve().parents[2]
_ULID = "01KS5HMK9QJZ8PCJ92B9VM7BRA"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "audit_verify", ROOT / "scripts" / "audit_verify.py"
    )
    assert spec is not None  # noqa: S101 pytest assertion
    assert spec.loader is not None  # noqa: S101 pytest assertion
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(monkeypatch: pytest.MonkeyPatch, cwd: Path, sid: str) -> int:
    monkeypatch.chdir(cwd)
    monkeypatch.setattr("sys.argv", ["audit_verify.py", sid])
    return _load_script().main()


def _write_log(log_dir: Path, *, rows: int = 4) -> Path:
    log = JSONLActionLog(log_dir=log_dir)
    for i in range(rows):
        log.emit({"session_id": _ULID, "kind": "requested", "action_id": f"A{i}", "n": i})
    emit_session_seal(
        log=log,
        clock=FrozenClock(start=datetime(2026, 5, 19, 12, 0, tzinfo=UTC)),
        session_id=_ULID,
        reason="repl_exit",
    )
    return log_dir / f"{_ULID}.jsonl"


def _rewrite(path: Path, lines: list[str]) -> None:
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")


def _lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


def test_intact_log_reports_ok(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_log(tmp_path / "logs")
    final = json.loads(_lines(path)[-1])["row_hash"]
    assert _run(monkeypatch, tmp_path, _ULID) == 0  # noqa: S101 pytest assertion
    assert capsys.readouterr().out.strip() == f"OK 5 rows, sealed, final_hash={final}"  # noqa: S101 pytest assertion


def test_edited_row_reports_broken_at_that_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_log(tmp_path / "logs")
    lines = _lines(path)
    row = json.loads(lines[2])
    row["n"] = 42
    lines[2] = json.dumps(row, separators=(",", ":"))
    _rewrite(path, lines)
    assert _run(monkeypatch, tmp_path, _ULID) == 1  # noqa: S101 pytest assertion
    assert capsys.readouterr().out.startswith("BROKEN at row 3: row_hash")  # noqa: S101 pytest assertion


def test_deleted_row_reports_broken_at_its_position(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_log(tmp_path / "logs")
    lines = _lines(path)
    del lines[1]
    _rewrite(path, lines)
    assert _run(monkeypatch, tmp_path, _ULID) == 1  # noqa: S101 pytest assertion
    assert capsys.readouterr().out.startswith("BROKEN at row 2: prev_hash")  # noqa: S101 pytest assertion


def test_inserted_row_reports_broken_at_insertion_point(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_log(tmp_path / "logs")
    lines = _lines(path)
    lines.insert(2, lines[0])
    _rewrite(path, lines)
    assert _run(monkeypatch, tmp_path, _ULID) == 1  # noqa: S101 pytest assertion
    assert capsys.readouterr().out.startswith("BROKEN at row 3: prev_hash")  # noqa: S101 pytest assertion


def test_reordered_rows_report_broken_at_first_moved_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_log(tmp_path / "logs")
    lines = _lines(path)
    lines[1], lines[3] = lines[3], lines[1]
    _rewrite(path, lines)
    assert _run(monkeypatch, tmp_path, _ULID) == 1  # noqa: S101 pytest assertion
    assert capsys.readouterr().out.startswith("BROKEN at row 2: prev_hash")  # noqa: S101 pytest assertion


def test_stripped_seal_reports_unsealed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_log(tmp_path / "logs")
    _rewrite(path, _lines(path)[:-1])
    assert _run(monkeypatch, tmp_path, _ULID) == 3  # noqa: S101 pytest assertion
    assert capsys.readouterr().out.strip() == (  # noqa: S101 pytest assertion
        "UNSEALED: chain intact through row 4; trailing deletion cannot be ruled out"
    )


@pytest.mark.parametrize("bad", ["../x", "/etc/passwd", _ULID.lower()])
def test_invalid_session_id_exits_2(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    bad: str,
) -> None:
    assert _run(monkeypatch, tmp_path, bad) == 2  # noqa: S101 pytest assertion
    captured = capsys.readouterr()
    assert "invalid session_id" in captured.err  # noqa: S101 pytest assertion
    assert captured.out == ""  # noqa: S101 pytest assertion


def test_missing_log_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(monkeypatch, tmp_path, _ULID) == 1  # noqa: S101 pytest assertion
    assert "no log" in capsys.readouterr().err  # noqa: S101 pytest assertion


def test_usage_without_argument_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["audit_verify.py"])
    assert _load_script().main() == 2  # noqa: S101 pytest assertion
    assert "usage" in capsys.readouterr().err  # noqa: S101 pytest assertion


def test_reads_log_from_env_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    logs = tmp_path / "env-logs"
    _write_log(logs)
    monkeypatch.setenv("AGENTIC_CAB_LOG_DIR", str(logs))
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    assert _run(monkeypatch, cwd, _ULID) == 0  # noqa: S101 pytest assertion
    assert capsys.readouterr().out.startswith("OK 5 rows")  # noqa: S101 pytest assertion


def test_makefile_audit_verify_quotes_session() -> None:
    text = (ROOT / "Makefile").read_text(encoding="utf-8")
    recipe = re.search(r"^audit-verify:.*## .*\n((?:\t.*\n)+)", text, re.MULTILINE)
    assert recipe is not None  # noqa: S101 pytest assertion
    body = recipe.group(1)
    assert 'test -n "$(SESSION)"' in body  # noqa: S101 pytest assertion
    assert 'scripts/audit_verify.py "$(SESSION)"' in body  # noqa: S101 pytest assertion
    phony = re.search(r"^\.PHONY:((?:.*\\\n)*.*)$", text, re.MULTILINE)
    assert phony is not None  # noqa: S101 pytest assertion
    assert "audit-verify" in phony.group(1).split()  # noqa: S101 pytest assertion

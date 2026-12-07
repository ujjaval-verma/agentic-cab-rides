"""Two instances with different AGENTIC_CAB_* values never share files or a port.

No model, no network, no API key. Real instances are separate uvicorn processes
(see README "Running two instances"); two apps built in one process also share
no session registry or SSE bus, since both live on each app's `state`.
"""

from __future__ import annotations

from itertools import combinations
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from agentic_cab import __main__ as cli
from agentic_cab.composition import build_web_geocoder
from agentic_cab.core.settings import RuntimeSettings
from agentic_cab.web.app import create_app
from tests.unit._fake_clock import FakeClock

_LOOPBACK_BASE_URL = "http://127.0.0.1:8000"
_PAYLOAD = [{"display_name": "1 Test St", "lat": "1.0", "lon": "2.0", "importance": 0.9}]


def _env(root: Path, port: int) -> dict[str, str]:
    return {
        "AGENTIC_CAB_DATA_DIR": str(root / "data"),
        "AGENTIC_CAB_LOG_DIR": str(root / "logs"),
        "AGENTIC_CAB_CHAT_DIR": str(root / "chat"),
        "AGENTIC_CAB_WEB_PORT": str(port),
    }


def _dirs(s: RuntimeSettings) -> list[Path]:
    return [s.data_dir, s.log_dir, s.chat_dir, s.geocode_cache_dir]


def _overlaps(a: Path, b: Path) -> bool:
    ra, rb = a.resolve(), b.resolve()
    return ra == rb or ra in rb.parents or rb in ra.parents


def _snapshot(d: Path) -> dict[str, int]:
    return {p.name: p.stat().st_mtime_ns for p in sorted(d.iterdir())}


def _files_under(root: Path) -> set[Path]:
    return {p for p in root.rglob("*") if p.is_file()}


@pytest.fixture
def instances(tmp_path: Path) -> tuple[RuntimeSettings, RuntimeSettings, Path]:
    fixtures = tmp_path / "shared-fixtures" / "geocode"
    fixtures.mkdir(parents=True)
    (fixtures / "seed.json").write_text("{}")
    a = RuntimeSettings.from_env(_env(tmp_path / "a", 8101))
    b = RuntimeSettings.from_env(_env(tmp_path / "b", 8102))
    return (
        a.with_overrides(geocode_fixtures_dir=fixtures),
        b.with_overrides(geocode_fixtures_dir=fixtures),
        fixtures,
    )


def test_resolved_dirs_and_ports_are_disjoint(
    instances: tuple[RuntimeSettings, RuntimeSettings, Path],
) -> None:
    a, b, _ = instances
    assert a.web_port != b.web_port  # noqa: S101 pytest assertion
    for da in _dirs(a):
        for db in _dirs(b):
            assert not _overlaps(da, db), (da, db)  # noqa: S101 pytest assertion
    for s in (a, b):
        for d1, d2 in combinations({s.data_dir, s.log_dir, s.chat_dir}, 2):
            assert not _overlaps(d1, d2)  # noqa: S101 pytest assertion


def test_each_app_writes_state_db_only_in_its_own_data_dir(
    tmp_path: Path, instances: tuple[RuntimeSettings, RuntimeSettings, Path]
) -> None:
    a, b, _ = instances
    with (
        TestClient(create_app(settings=a), base_url=_LOOPBACK_BASE_URL) as ca,
        TestClient(create_app(settings=b), base_url=_LOOPBACK_BASE_URL) as cb,
    ):
        assert ca.post("/sessions").status_code == 200  # noqa: S101 pytest assertion
        assert cb.post("/sessions").status_code == 200  # noqa: S101 pytest assertion
    dbs = {p for p in _files_under(tmp_path) if p.name == "state.db"}
    assert dbs == {a.data_dir / "state.db", b.data_dir / "state.db"}  # noqa: S101 pytest assertion


@pytest.mark.asyncio
async def test_each_geocoder_caches_only_under_its_own_data_dir(
    tmp_path: Path, instances: tuple[RuntimeSettings, RuntimeSettings, Path]
) -> None:
    a, b, fixtures = instances
    before = _snapshot(fixtures)

    def _http() -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=_PAYLOAD))
        )

    clock = FakeClock()
    for settings, query in ((a, "query for a"), (b, "query for b")):
        geocoder = build_web_geocoder(
            settings, http=_http(), monotonic=clock.monotonic, sleep=clock.sleep
        )
        await geocoder.geocode(query)

    a_files = _files_under(tmp_path / "a")
    b_files = _files_under(tmp_path / "b")
    # One geocode writes two cache files: the query key + its formatted-string alias.
    assert len(a_files) == 2  # noqa: S101 pytest assertion
    assert len(b_files) == 2  # noqa: S101 pytest assertion
    assert all(p.parent == a.geocode_cache_dir for p in a_files)  # noqa: S101 pytest assertion
    assert all(p.parent == b.geocode_cache_dir for p in b_files)  # noqa: S101 pytest assertion
    assert _snapshot(fixtures) == before  # noqa: S101 pytest assertion


def test_two_apps_in_one_process_share_no_session_state(tmp_path: Path) -> None:
    """Each app owns its session registry and SSE bus; neither sees the other's sessions.

    Both apps serve the same port, so A's cookie carries the exact name B would
    look up: only B's own registry can refuse it.
    """
    a = RuntimeSettings.from_env(_env(tmp_path / "a", 8101))
    b = RuntimeSettings.from_env(_env(tmp_path / "b", 8101))
    app_a, app_b = create_app(settings=a), create_app(settings=b)
    with (
        TestClient(app_a, base_url=_LOOPBACK_BASE_URL) as ca,
        TestClient(app_b, base_url=_LOOPBACK_BASE_URL) as cb,
    ):
        assert app_a.state.sessions is not app_b.state.sessions  # noqa: S101 pytest assertion
        assert app_a.state.bus is not app_b.state.bus  # noqa: S101 pytest assertion

        sid_a = ca.post("/sessions").json()["session_id"]
        assert sid_a in app_a.state.sessions  # noqa: S101 pytest assertion
        assert sid_a not in app_b.state.sessions  # noqa: S101 pytest assertion

        for name, value in ca.cookies.items():
            cb.cookies.set(name, value)  # one browser jar
        assert cb.get(f"/sessions/{sid_a}/log").status_code == 403  # noqa: S101 pytest assertion
        assert ca.get(f"/sessions/{sid_a}/log").status_code == 200  # noqa: S101 pytest assertion


def test_one_apps_cookie_sweep_leaves_the_other_apps_session_cookies_alone(
    instances: tuple[RuntimeSettings, RuntimeSettings, Path],
) -> None:
    """Browsers share cookies across ports, so tab B sends tab A's session cookie.

    B's sweep must not expire A's cookie, and A's tab still authorizes afterwards.
    """
    a, b, _ = instances
    with (
        TestClient(create_app(settings=a), base_url=_LOOPBACK_BASE_URL) as ca,
        TestClient(create_app(settings=b), base_url=_LOOPBACK_BASE_URL) as cb,
    ):
        sid_a = ca.post("/sessions").json()["session_id"]
        a_cookies = dict(ca.cookies.items())
        assert a_cookies  # noqa: S101 pytest assertion
        for name, value in a_cookies.items():
            cb.cookies.set(name, value)  # one browser jar, two ports

        response = cb.post("/sessions")
        assert response.status_code == 200  # noqa: S101 pytest assertion
        swept = response.headers.get_list("set-cookie")
        assert not any(h.split("=", 1)[0] in a_cookies for h in swept), swept  # noqa: S101 pytest assertion
        assert {n: cb.cookies.get(n) for n in a_cookies} == a_cookies  # noqa: S101 pytest assertion

        ca.cookies.clear()
        for name, value in cb.cookies.items():
            ca.cookies.set(name, value)
        assert ca.get(f"/sessions/{sid_a}/log").status_code == 200  # noqa: S101 pytest assertion


def test_cli_web_port_per_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ports: list[int] = []

    def _fake_run(_app: Any, **kwargs: Any) -> None:
        ports.append(kwargs["port"])

    monkeypatch.setattr(cli, "create_app", lambda **_kw: "app")
    monkeypatch.setattr(cli.uvicorn, "run", _fake_run)
    runner = CliRunner()
    for root, port in ((tmp_path / "a", 8101), (tmp_path / "b", 8102)):
        result = runner.invoke(cli.app, ["web"], env=_env(root, port))
        assert result.exit_code == 0, result.output  # noqa: S101 pytest assertion
    assert ports == [8101, 8102]  # noqa: S101 pytest assertion

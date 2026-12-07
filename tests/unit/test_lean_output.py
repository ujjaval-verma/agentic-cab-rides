"""The ``--lean`` reporter: one line per failure, one summary line otherwise."""

from __future__ import annotations

import re

import pytest

pytest_plugins = ["pytester"]

_CONFTEST = "from tests.conftest import pytest_addoption, pytest_configure  # noqa: F401\n"
_FAILED_LINE = re.compile(r"^FAILED \S+\.py::test_\w+ - .+$")
_SUMMARY_LINE = re.compile(r"^\d+ (failed|passed).* in \d+\.\d+s$")


def _run(pytester: pytest.Pytester, source: str, *args: str) -> list[str]:
    pytester.makeconftest(_CONFTEST)
    pytester.makepyfile(test_sample=source)
    result = pytester.runpytest_inprocess(*args)
    return [line for line in result.outlines if line.strip()]


def test_lean_all_pass_prints_exactly_one_summary_line(pytester: pytest.Pytester) -> None:
    lines = _run(
        pytester,
        "def test_a():\n    pass\n\n\ndef test_b():\n    pass\n",
        "--lean",
    )
    assert len(lines) == 1  # noqa: S101 pytest assertion
    assert _SUMMARY_LINE.match(lines[0])  # noqa: S101 pytest assertion
    assert lines[0].startswith("2 passed")  # noqa: S101 pytest assertion


def test_lean_failures_print_one_line_each_and_no_traceback(pytester: pytest.Pytester) -> None:
    source = (
        "def test_ok():\n    pass\n\n\n"
        "def test_bad_one():\n    assert 1 == 2\n\n\n"
        "def test_bad_two():\n    raise ValueError('boom')\n"
    )
    lines = _run(pytester, source, "--lean")
    failed = [line for line in lines if line.startswith("FAILED")]
    assert len(failed) == 2  # noqa: S101 pytest assertion
    assert all(_FAILED_LINE.match(line) for line in failed)  # noqa: S101 pytest assertion
    assert any("1 == 2" in line for line in failed)  # noqa: S101 pytest assertion
    assert any("boom" in line for line in failed)  # noqa: S101 pytest assertion
    assert len(lines) == 3  # noqa: S101 pytest assertion
    assert _SUMMARY_LINE.match(lines[-1])  # noqa: S101 pytest assertion
    assert lines[-1].startswith("2 failed, 1 passed")  # noqa: S101 pytest assertion
    assert not any("Traceback" in line or line.startswith("E ") for line in lines)  # noqa: S101 pytest assertion


def test_without_lean_output_is_unchanged(pytester: pytest.Pytester) -> None:
    lines = _run(pytester, "def test_a():\n    pass\n", "-p", "no:cacheprovider")
    assert not any(line.startswith("FAILED") for line in lines)  # noqa: S101 pytest assertion
    assert any("passed" in line for line in lines)  # noqa: S101 pytest assertion
    assert len(lines) > 1  # noqa: S101 pytest assertion
    assert any(line.startswith("test_sample.py") for line in lines)  # noqa: S101 progress line
    assert any("1 passed in" in line for line in lines)  # noqa: S101 pytest assertion


def test_lean_collection_error_shows_the_real_cause(pytester: pytest.Pytester) -> None:
    lines = _run(pytester, "import module_that_does_not_exist_xyz\n", "--lean")
    errors = [line for line in lines if line.startswith("ERROR")]
    assert len(errors) == 1  # noqa: S101 pytest assertion
    assert "module_that_does_not_exist_xyz" in errors[0]  # noqa: S101 pytest assertion
    assert "ImportError while importing" not in errors[0]  # noqa: S101 pytest assertion

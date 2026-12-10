"""Invariant 1, enforced on the source: layer imports point down only.

Every module under `agent/` and `tools/` is parsed with `ast`, so function-local
and `TYPE_CHECKING` imports count the same as top-level ones. The agent sees
tools, ports and core, never an adapter; tools never see the agent or anything
above it. The composition root (`agentic_cab.composition`) is the only place the
shell layers meet the adapters.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[2] / "src" / "agentic_cab"

_SHELL = ("agentic_cab.composition", "agentic_cab.web", "agentic_cab.scenarios")
# The model SDKs are adapter concerns: the agent drives the model only through
# the `ModelRuntime` port.
_MODEL_SDKS = ("anthropic", "claude_agent_sdk")
_FORBIDDEN: dict[str, tuple[str, ...]] = {
    "agent": ("agentic_cab.adapters", *_SHELL, *_MODEL_SDKS),
    "tools": ("agentic_cab.adapters", "agentic_cab.agent", *_SHELL),
    # Adapters sit at the bottom: the system prompt and model id are passed in.
    "adapters": ("agentic_cab.agent", "agentic_cab.tools", *_SHELL),
}


def _modules(subdir: str) -> list[Path]:
    return sorted((_SRC / subdir).rglob("*.py"))


def _imported_modules(path: Path) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(node, ast.Import):
            found.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.append((node.lineno, node.module))
    return found


def _is_under(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(prefix + ".")


@pytest.mark.parametrize("layer", sorted(_FORBIDDEN))
def test_layer_imports_point_down(layer: str) -> None:
    violations = [
        f"{path.relative_to(_SRC)}:{lineno} imports {module}"
        for path in _modules(layer)
        for lineno, module in _imported_modules(path)
        if any(_is_under(module, prefix) for prefix in _FORBIDDEN[layer])
    ]
    assert violations == []  # noqa: S101 pytest assertion


def _identifiers(path: Path) -> list[tuple[int, str]]:
    """Every name a module uses or imports; a dotted import counts as its last part."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(node, ast.Name):
            found.append((node.lineno, node.id))
        elif isinstance(node, ast.Attribute):
            found.append((node.lineno, node.attr))
        elif isinstance(node, ast.alias):
            found.append((node.lineno, node.name.rpartition(".")[2]))
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.append((node.lineno, node.module.rpartition(".")[2]))
    return found


def test_adapters_never_see_a_state_store() -> None:
    """Tools own persistence: no adapter imports, names or is typed to receive a store."""
    forbidden = {"state_store", "StateStore", "SqliteStateStore"}
    violations = [
        f"{path.relative_to(_SRC)}:{lineno} uses {name}"
        for path in _modules("adapters")
        if path != _SRC / "adapters" / "state_store.py"
        for lineno, name in _identifiers(path)
        if name in forbidden
    ]
    assert violations == []  # noqa: S101 pytest assertion


_TOOL_FUNCTIONS = (
    "geocode_address",
    "discover_options",
    "prepare_booking",
    "confirm_booking",
    "cancel_booking",
    "track_booking",
    "list_active_bookings",
)


def _calls(path: Path) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                found.append((node.lineno, func.id))
            elif isinstance(func, ast.Attribute):
                found.append((node.lineno, func.attr))
    return found


def test_tools_are_declared_only_in_the_catalog() -> None:
    """Criterion: each tool is declared once, in tools/catalog.py.

    Only the catalog turns an args model into a tool definition, and no module
    outside `tools/` calls a tool function directly — every surface goes
    through the catalog's handlers.
    """
    catalog = _SRC / "tools" / "catalog.py"
    violations = [
        f"{path.relative_to(_SRC)}:{lineno} calls {name}"
        for path in sorted(_SRC.rglob("*.py"))
        for lineno, name in _calls(path)
        if (name == "pydantic_to_anthropic_tool" and path != catalog)
        or (name in _TOOL_FUNCTIONS and (_SRC / "tools") not in path.parents)
    ]
    assert violations == []  # noqa: S101 pytest assertion


# Session adapters only the composition root constructs. (web/app.py still builds
# its per-request store, its action logs and its clock; see the plan's out-of-scope list.)
_COMPOSED_ADAPTERS = (
    "UberSimAdapter",
    "InMemoryCostMeter",
    "GeocodeCache",
    "NominatimGeocoder",
    "CLIConfirmationChannel",
    "ScriptedConfirmationChannel",
    "FrozenClock",
    "YamlPolicy",
    "load_policy",
    "AnthropicApiRuntime",
    "ClaudeAgentSdkRuntime",
    "ReplayRuntime",
    "RecordingRuntime",
    "AsyncAnthropic",
)


_REPLAY_MODULES = ("replay.py", "recording.py", "replay_format.py")


@pytest.mark.parametrize("module", _REPLAY_MODULES)
def test_replay_adapters_import_only_core_and_their_siblings(module: str) -> None:
    """The replay adapters see `core/` and each other, nothing else of ours (invariant 1)."""
    path = _SRC / "adapters" / "model_runtime" / module
    allowed = ("agentic_cab.core", "agentic_cab.adapters.model_runtime.replay_format")
    ours = [m for _, m in _imported_modules(path) if _is_under(m, "agentic_cab")]
    assert ours  # noqa: S101 pytest assertion
    assert [m for m in ours if not any(_is_under(m, a) for a in allowed)] == []  # noqa: S101 pytest assertion
    model_sdks = [m for _, m in _imported_modules(path) if m.split(".")[0] in _MODEL_SDKS]
    assert model_sdks == []  # noqa: S101 pytest assertion


def _composition_violations(root: Path) -> list[str]:
    composition = root / "composition.py"
    return [
        f"{path.relative_to(root)}:{lineno} constructs {name}"
        for path in sorted(root.rglob("*.py"))
        if path != composition and (root / "adapters") not in path.parents
        for lineno, name in _calls(path)
        if name in _COMPOSED_ADAPTERS
    ]


def test_session_adapters_are_built_only_in_the_composition_root() -> None:
    assert _composition_violations(_SRC) == []  # noqa: S101 pytest assertion


@pytest.mark.parametrize(
    "construction",
    [
        "ClaudeAgentSdkRuntime(model='m', system_prompt='s')",
        "AnthropicApiRuntime(client, model='m', system_prompt='s', max_tokens=1)",
        "AsyncAnthropic()",
        "ReplayRuntime(path, model='m', system_prompt='s', tools=[])",
        "RecordingRuntime(inner, scenario='x', model='m', system_prompt='s', scan=scan)",
    ],
)
def test_a_model_runtime_built_outside_the_composition_root_is_caught(
    tmp_path: Path, construction: str
) -> None:
    (tmp_path / "composition.py").write_text(construction + "\n")
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "app.py").write_text(construction + "\n")
    assert _composition_violations(tmp_path) == [  # noqa: S101 pytest assertion
        f"web/app.py:1 constructs {construction.partition('(')[0]}"
    ]


def test_nothing_imports_the_sync_anthropic_client() -> None:
    """Model calls are awaited (`AsyncAnthropic`), so none blocks the web event loop."""
    violations = [
        f"{path.relative_to(_SRC)}:{node.lineno} imports anthropic.Anthropic"
        for path in sorted(_SRC.rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(), filename=str(path)))
        if isinstance(node, ast.ImportFrom)
        and node.module == "anthropic"
        and any(alias.name == "Anthropic" for alias in node.names)
    ]
    assert violations == []  # noqa: S101 pytest assertion


def test_no_private_names_imported_from_agent() -> None:
    """Outside `agent/`, nothing reaches into the agent's `_`-prefixed internals."""
    violations = [
        f"{path.relative_to(_SRC)}:{node.lineno} imports {node.module}.{alias.name}"
        for path in sorted(_SRC.rglob("*.py"))
        if (_SRC / "agent") not in path.parents
        for node in ast.walk(ast.parse(path.read_text(), filename=str(path)))
        if isinstance(node, ast.ImportFrom)
        and node.module
        and _is_under(node.module, "agentic_cab.agent")
        for alias in node.names
        if alias.name.startswith("_")
    ]
    assert violations == []  # noqa: S101 pytest assertion

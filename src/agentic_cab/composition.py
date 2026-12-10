"""Composition root: builds every surface's dependencies from the one tool catalog.

The REPL, the web app and the scenario runner all get their adapters and their
tool handlers here, so each surface wires the same seven tools the same way.
The REPL entry point `run_repl` lives here too; it drives `agent/chat.py`'s
loop and owns the `repl_exit` session-cost emission.

Web lifetimes: `build_web_dependencies` builds what one web app shares across
all its sessions (store, HTTP client, the geocoder over that client, the model
runtime source, action log). The app's lifespan holds it and closes it with
`WebDependencies.aclose`. `new_web_session_adapters` builds the per-session
pieces, including the session's own `ModelRuntime`.

Model runtimes (`build_model_runtimes`): `AGENTIC_CAB_MODEL_RUNTIME=sdk` (the
default) drives the user's own Claude Code login through the Claude Agent SDK;
`api` uses the Anthropic API with `ANTHROPIC_API_KEY`. Runtimes are built only
here; the agent sees them only through the `ModelRuntime` port. Scenarios
can instead replay committed recordings (`build_replay_runtime`), and
`make record` wraps the default runtime to make them
(`build_recording_runtime`); see docs/MODEL_REPLAY.md.

This module sits at the shell level beside `__main__.py`, `web/` and
`scenarios/`: it imports adapters, tools and agent, and nothing below it imports
it (invariant 1).

Invariant 2: each runtime's `ConfirmationChannel` is passed to
`catalog.build_handlers`, which hands it to `confirm_booking` and
`cancel_booking` only. The REPL defaults to `CLIConfirmationChannel` (reads
`/dev/tty`); scenarios use `ScriptedConfirmationChannel`; the web keeps its
per-session `WebConfirmationChannel` in `web/app.py`.

Invariant 9: interactive runs use `SystemClock` and an `os.urandom` sim seed;
scenario runs use `FrozenClock` at `clock.start` and the scenario's `rng_seed`.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import structlog
from anthropic import AsyncAnthropic
from rich.console import Console

from agentic_cab.adapters.action_log import JSONLActionLog
from agentic_cab.adapters.chat_history import write_chat_history
from agentic_cab.adapters.clock import FrozenClock, SystemClock
from agentic_cab.adapters.confirmation.cli import CLIConfirmationChannel
from agentic_cab.adapters.confirmation.scripted import ScriptedConfirmationChannel
from agentic_cab.adapters.cost_meter import InMemoryCostMeter
from agentic_cab.adapters.geocoding.cache import GeocodeCache
from agentic_cab.adapters.geocoding.nominatim import NominatimGeocoder
from agentic_cab.adapters.model_runtime.anthropic_api import AnthropicApiRuntime
from agentic_cab.adapters.model_runtime.claude_agent_sdk import ClaudeAgentSdkRuntime
from agentic_cab.adapters.model_runtime.recording import RecordingRuntime, SecretScan
from agentic_cab.adapters.model_runtime.replay import ReplayRuntime
from agentic_cab.adapters.model_runtime.replay_format import Source
from agentic_cab.adapters.policy.yaml_policy import DEFAULT_POLICY_PATH, YamlPolicy, load_policy
from agentic_cab.adapters.state_store import SqliteStateStore
from agentic_cab.adapters.uber_sim.provider import UberSimAdapter
from agentic_cab.adapters.uber_sim.state_machine import DriverAvailability
from agentic_cab.adapters.uber_sim.surge import SurgeCurve
from agentic_cab.agent.chat import InputSource, repl_loop
from agentic_cab.agent.session_cost import emit_session_cost
from agentic_cab.agent.session_seal import emit_session_seal
from agentic_cab.agent.system_prompt import SYSTEM_PROMPT
from agentic_cab.core.constants import AGENT_MAX_TOKENS, MODEL_ID
from agentic_cab.core.ids import new_principal_id, new_session_id, new_turn_id
from agentic_cab.core.paths import session_chat_path
from agentic_cab.core.ports import (
    ActionLog,
    BookingProvider,
    Clock,
    ConfirmationChannel,
    CostMeter,
    GeocoderPort,
    ModelRuntime,
    PolicyPort,
    StateStore,
)
from agentic_cab.core.settings import RuntimeSettings
from agentic_cab.core.types import CostBasis
from agentic_cab.tools.catalog import ToolHandler, build_handlers, tool_defs
from agentic_cab.tools.geocode_ledger import GeocodeLedger

_log = structlog.get_logger(__name__)

# Per-scenario writable geocode layers live under `<data_dir>/scenario-geocode/<name>`.
SCENARIO_GEOCODE_SUBDIR = "scenario-geocode"


@dataclass(frozen=True)
class Runtime:
    """One session's wired dependencies.

    `meter` is the session's only CostMeter: `run_turn` fills it, the gated
    handlers drain it onto their outcome rows, and the session-close
    `session_cost` row drains the rest. `turn_id_ref[0]` is the current turn's
    id; the caller sets it before each user turn.
    """

    session_id: str
    clock: Clock
    store: StateStore
    log: ActionLog
    sim: BookingProvider
    channel: ConfirmationChannel
    geocoder: GeocoderPort
    meter: CostMeter
    geocodes: GeocodeLedger
    turn_id_ref: list[str]
    handlers: dict[str, ToolHandler]
    tools: list[dict[str, Any]]


@dataclass(frozen=True)
class WebSessionAdapters:
    """The adapters one web session keeps across turns (see `web/app.py::_SessionState`)."""

    sim: UberSimAdapter
    meter: InMemoryCostMeter
    geocodes: GeocodeLedger
    model_runtime: ModelRuntime


def _urandom_seed() -> int:
    return int.from_bytes(os.urandom(4), "big")


# ---------- Model runtimes ----------

API_KEY_ENV = "ANTHROPIC_API_KEY"


async def _no_close() -> None:
    return None


@dataclass(frozen=True)
class ModelRuntimes:
    """Where one surface gets its `ModelRuntime`s.

    `new()` builds one runtime per session (the REPL session, each web session,
    each scenario run); `aclose()` releases what they share (the `api` client).
    """

    new: Callable[[], ModelRuntime]
    aclose: Callable[[], Awaitable[None]]


def build_model_runtimes(
    settings: RuntimeSettings,
    *,
    environ: Mapping[str, str],
    api_client_factory: Callable[[], AsyncAnthropic] | None = None,
) -> ModelRuntimes:
    """The model runtimes `settings.model_runtime` selects. Builds no connection.

    - `sdk` (default): a `ClaudeAgentSdkRuntime` per session on the user's own
      Claude Code login. No API key is needed. If `ANTHROPIC_API_KEY` is in
      `environ`, Claude Code bills it instead of the subscription, so its
      *presence* (never its value) is logged, and its calls are `billed`
      (otherwise `api_equivalent`).
    - `api`: one shared `AsyncAnthropic` (`api_client_factory`, else the SDK
      default, which reads `ANTHROPIC_API_KEY` itself); an
      `AnthropicApiRuntime` per session over it; `aclose` closes the client.
    """
    if settings.model_runtime == "sdk":
        cost_basis: CostBasis = "api_equivalent"
        if environ.get(API_KEY_ENV, "").strip():
            _log.warning("model_runtime.sdk.api_key_present", variable=API_KEY_ENV)
            cost_basis = "billed"

        def _new_sdk() -> ModelRuntime:
            return ClaudeAgentSdkRuntime(
                model=MODEL_ID, system_prompt=SYSTEM_PROMPT, cost_basis=cost_basis
            )

        return ModelRuntimes(new=_new_sdk, aclose=_no_close)

    client = (api_client_factory or AsyncAnthropic)()

    def _new_api() -> ModelRuntime:
        return AnthropicApiRuntime(
            client, model=MODEL_ID, system_prompt=SYSTEM_PROMPT, max_tokens=AGENT_MAX_TOKENS
        )

    return ModelRuntimes(new=_new_api, aclose=client.close)


# ---------- Model replay (scenarios) ----------

_REPO_ROOT = Path(__file__).resolve().parents[2]
# Committed recordings, one directory per scenario (docs/MODEL_REPLAY.md).
MODEL_FIXTURES_DIR = _REPO_ROOT / "fixtures" / "model"
_CHECK_SECRETS = _REPO_ROOT / "scripts" / "check_secrets.py"


def build_replay_runtime(
    scenario_name: str, fixtures_root: Path, *, user_turns: Sequence[str] | None = None
) -> ReplayRuntime:
    """A `ReplayRuntime` over `fixtures_root/<scenario_name>`, checked against the
    pinned model, the system prompt, the catalog's tool definitions and, when
    given, the scenario's `user_turns`. Raises if the recording is missing or stale;
    there is no live fallback."""
    return ReplayRuntime(
        fixtures_root / scenario_name,
        model=MODEL_ID,
        system_prompt=SYSTEM_PROMPT,
        tools=tool_defs(),
        user_turns=user_turns,
    )


def load_secret_scan(script: Path = _CHECK_SECRETS) -> SecretScan:
    """`scripts/check_secrets.py::scan_text` (PII patterns on) as a `SecretScan`: the
    pre-commit hook's own scan, so the recorder and the hook cannot disagree."""
    spec = importlib.util.spec_from_file_location("check_secrets", script)
    if spec is None or spec.loader is None:
        raise FileNotFoundError(f"secret scanner not found: {script.name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def _scan(text: str) -> list[str]:
        return [name for _line, name, _preview in module.scan_text(text, pii=True)]

    return _scan


def build_recording_runtime(
    inner: ModelRuntime,
    *,
    scenario: str,
    source: Source = "recorded",
    scan: SecretScan | None = None,
) -> RecordingRuntime:
    """Wrap `inner` so its turns are recorded for replay (`make record`)."""
    return RecordingRuntime(
        inner,
        scenario=scenario,
        model=MODEL_ID,
        system_prompt=SYSTEM_PROMPT,
        scan=scan or load_secret_scan(),
        source=source,
    )


def build_geocoder(
    *,
    cache_dir: Path,
    read_only_dirs: Sequence[Path],
    http: httpx.AsyncClient,
    monotonic: Callable[[], float] | None = None,
    sleep: Callable[[float], Awaitable[None]] | None = None,
) -> NominatimGeocoder:
    """Geocoder over a writable cache layer; `read_only_dirs` are seed layers never written.

    `monotonic`/`sleep` drive the 1 req/s throttle; `None` keeps the adapter's defaults.
    """
    cache = GeocodeCache(cache_dir=cache_dir, read_only_dirs=tuple(read_only_dirs))
    return NominatimGeocoder(cache=cache, http=http, monotonic=monotonic, sleep=sleep)


def _runtime(
    *,
    session_id: str,
    clock: Clock,
    store: StateStore,
    log: ActionLog,
    sim: BookingProvider,
    policy: PolicyPort,
    channel: ConfirmationChannel,
    geocoder: GeocoderPort,
) -> Runtime:
    meter = InMemoryCostMeter()
    geocodes = GeocodeLedger()
    turn_id_ref = [new_turn_id()]
    handlers = build_handlers(
        sim=sim,
        store=store,
        log=log,
        clock=clock,
        policy=policy,
        channel=channel,
        geocoder=geocoder,
        geocodes=geocodes,
        meter=meter,
        session_id=session_id,
        turn_id_ref=turn_id_ref,
    )
    return Runtime(
        session_id=session_id,
        clock=clock,
        store=store,
        log=log,
        sim=sim,
        channel=channel,
        geocoder=geocoder,
        meter=meter,
        geocodes=geocodes,
        turn_id_ref=turn_id_ref,
        handlers=handlers,
        tools=tool_defs(),
    )


def build_repl_runtime(
    settings: RuntimeSettings, *, channel: ConfirmationChannel | None
) -> Runtime:
    """Wire one interactive REPL session under `settings`' directories.

    `channel=None` means the production gate: a `CLIConfirmationChannel` with a
    fresh server-minted principal (never OS identity, invariant 8).
    """
    policy = load_policy(DEFAULT_POLICY_PATH)
    for d in (settings.data_dir, settings.log_dir, settings.chat_dir):
        d.mkdir(parents=True, exist_ok=True)

    clock = SystemClock()
    store = SqliteStateStore(db_path=settings.data_dir / "state.db")
    store.apply_schema()
    # Live results go to the writable cache under the data dir; the committed
    # fixtures are a read-only seed layer.
    geocoder = build_geocoder(
        cache_dir=settings.geocode_cache_dir,
        read_only_dirs=(settings.geocode_fixtures_dir,),
        http=httpx.AsyncClient(timeout=10),
    )
    return _runtime(
        session_id=new_session_id(),
        clock=clock,
        store=store,
        log=JSONLActionLog(log_dir=settings.log_dir),
        sim=UberSimAdapter(clock=clock, rng_seed=_urandom_seed()),
        policy=policy,
        channel=channel or CLIConfirmationChannel(clock=clock, principal_id=new_principal_id()),
        geocoder=geocoder,
    )


async def run_repl(
    *,
    data_dir: Path | None = None,
    log_dir: Path | None = None,
    geocode_fixtures_dir: Path | None = None,
    console: Console | None = None,
    input_source: InputSource | None = None,
    channel: ConfirmationChannel | None = None,
    settings: RuntimeSettings | None = None,
    model_runtimes: ModelRuntimes | None = None,
) -> None:
    """Entry point for the interactive REPL.

    All parameters are dependency-injectable for testing. When omitted, production
    defaults are used (SystemClock, /dev/tty, `RuntimeSettings.from_env(os.environ)`
    read at call time, and the model runtime that settings select). Explicit path
    kwargs win over `settings`.
    """
    _settings = (settings or RuntimeSettings.from_env(os.environ)).with_overrides(
        data_dir=data_dir, log_dir=log_dir, geocode_fixtures_dir=geocode_fixtures_dir
    )
    rt = build_repl_runtime(_settings, channel=channel)
    runtimes = model_runtimes or build_model_runtimes(_settings, environ=os.environ)
    chat_log_path = session_chat_path(_settings.chat_dir, rt.session_id)

    _log.info("repl.start", session_id=rt.session_id)

    model_runtime = runtimes.new()
    try:
        await repl_loop(
            runtime=model_runtime,
            handlers=rt.handlers,
            tools=rt.tools,
            console=console or Console(),
            input_source=input_source,
            session_id=rt.session_id,
            turn_id_ref=rt.turn_id_ref,
            chat_log_path=chat_log_path,
            persist_history=write_chat_history,
            meter=rt.meter,
            clock=rt.clock,
        )
    finally:
        # /exit, /quit, EOF, or a crash out of the loop: record the calls made
        # after the last gated drain, so the session tail is never lost. It never
        # raises, so a crash out of the loop still reaches the caller unmasked.
        emit_session_cost(
            meter=rt.meter, log=rt.log, clock=rt.clock, session_id=rt.session_id, reason="repl_exit"
        )
        # Then seal the hash chain; the seal is the file's last row. Never raises.
        emit_session_seal(log=rt.log, clock=rt.clock, session_id=rt.session_id, reason="repl_exit")
        # End the runtime's session (the SDK runtime deletes its Claude Code
        # transcripts). Never raises.
        model_runtime.close()
        # Last: release the model client. A failure is logged, never raised, so it
        # cannot mask a crash out of the loop.
        try:
            await runtimes.aclose()
        except Exception:
            _log.exception("repl.close_failed", resource="model_runtimes")

    _log.info("repl.end", session_id=rt.session_id)


def build_scenario_runtime(
    scn: dict[str, Any],
    *,
    data_dir: Path,
    log_dir: Path,
    geocode_fixtures_dir: Path,
    http: httpx.AsyncClient,
) -> Runtime:
    """Wire one deterministic scenario run from its parsed YAML.

    An optional `policy` mapping replaces the default policy for this run.

    Each render must be reproducible from a clean slate, so the scenario's DB
    and its writable geocode layer are deleted first. The committed fixtures
    are the only seed and stay read-only, so neither the live web/REPL cache
    (`<data_dir>/geocode`) nor a previous run's miss can feed a transcript.
    """
    clock = FrozenClock(start=datetime.fromisoformat(scn["clock"]["start"]))
    db_path = data_dir / f"{scn['name']}.db"
    if db_path.exists():
        db_path.unlink()
    store = SqliteStateStore(db_path=db_path)
    store.apply_schema()

    sim_cfg = scn.get("sim", {})
    surge_curve: SurgeCurve | None = None
    if "surge_curve" in sim_cfg:
        surge_curve = SurgeCurve.model_validate(sim_cfg["surge_curve"])
    availability: DriverAvailability | None = None
    if "availability" in sim_cfg:
        availability = DriverAvailability.model_validate(sim_cfg["availability"])
    sim = UberSimAdapter(
        clock=clock,
        rng_seed=sim_cfg.get("rng_seed", 0),
        surge_curve=surge_curve,
        availability=availability,
    )

    run_cache_dir = data_dir / SCENARIO_GEOCODE_SUBDIR / scn["name"]
    if run_cache_dir.exists():
        shutil.rmtree(run_cache_dir)

    return _runtime(
        session_id=new_session_id(),
        clock=clock,
        store=store,
        log=JSONLActionLog(log_dir=log_dir),
        sim=sim,
        policy=YamlPolicy(scn["policy"]) if "policy" in scn else load_policy(DEFAULT_POLICY_PATH),
        channel=ScriptedConfirmationChannel(script=scn["confirmation"]["script"], clock=clock),
        geocoder=build_geocoder(
            cache_dir=run_cache_dir, read_only_dirs=(geocode_fixtures_dir,), http=http
        ),
    )


@dataclass(frozen=True)
class WebDependencies:
    """What one web app builds once in its lifespan and shares across every session.

    `model_runtimes` is the one runtime source; each web session gets its own
    runtime from it (`new_web_session_adapters`). `aclose` releases the
    resources that hold handles: the model runtimes' shared client, the HTTP
    client (which the geocoder uses, so its throttle dies with it) and the
    SQLite connection. The action log holds no handle (it opens its file per
    `emit`), so there is nothing to close for it.
    """

    policy: PolicyPort
    store: SqliteStateStore
    http: httpx.AsyncClient
    geocoder: NominatimGeocoder
    model_runtimes: ModelRuntimes
    action_log: JSONLActionLog

    async def aclose(self) -> None:
        """Close each resource; a failure is logged and the rest are still closed."""
        try:
            await self.model_runtimes.aclose()
        except Exception:
            _log.exception("web.deps.close_failed", resource="model_runtimes")
        try:
            await self.http.aclose()
        except Exception:
            _log.exception("web.deps.close_failed", resource="http")
        try:
            self.store.close()
        except Exception:
            _log.exception("web.deps.close_failed", resource="store")


def _web_geocode_cache(settings: RuntimeSettings) -> GeocodeCache:
    """Live cache writable under the data dir; fixtures are read-only. Creates the cache dir."""
    return GeocodeCache(
        cache_dir=settings.geocode_cache_dir, read_only_dirs=(settings.geocode_fixtures_dir,)
    )


def build_web_geocoder(
    settings: RuntimeSettings,
    *,
    http: httpx.AsyncClient,
    monotonic: Callable[[], float] | None = None,
    sleep: Callable[[float], Awaitable[None]] | None = None,
) -> NominatimGeocoder:
    """The web geocoder: live cache writable under the data dir; fixtures are read-only.

    `monotonic`/`sleep` drive the 1 req/s throttle; `None` keeps the adapter's defaults.
    """
    return NominatimGeocoder(
        cache=_web_geocode_cache(settings), http=http, monotonic=monotonic, sleep=sleep
    )


def _default_http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=10)


def build_web_dependencies(
    settings: RuntimeSettings,
    *,
    http_factory: Callable[[], httpx.AsyncClient] | None = None,
    model_runtimes_factory: Callable[[], ModelRuntimes] | None = None,
    monotonic: Callable[[], float] | None = None,
    sleep: Callable[[float], Awaitable[None]] | None = None,
) -> WebDependencies:
    """Build one web app's shared store, HTTP client, geocoder, model runtimes and log.

    `monotonic`/`sleep` drive the geocoder's 1 req/s throttle; `None` keeps the
    adapter's defaults (`time.monotonic`, `asyncio.sleep`).

    `None` factories mean production: `httpx.AsyncClient(timeout=10)` and
    `build_model_runtimes(settings, environ=os.environ)` (which makes no request
    until a turn runs). The geocoder uses the same HTTP client, so the app has
    one Nominatim throttle for all its sessions. The store allows cross-thread
    use and its schema is applied once. The policy loads first, so an invalid
    one stops startup with nothing opened. Every other step that can fail
    (schema, the geocode cache and action log dirs, the model runtimes) runs
    before the HTTP client is built; if one fails, the store is closed before
    the error propagates. The HTTP client comes last, so it is never left open
    and nothing here needs an await. (If building it fails, an `api` runtime's
    client is left to the garbage collector: closing it would need an await.)
    """
    policy = load_policy(DEFAULT_POLICY_PATH)
    store = SqliteStateStore(db_path=settings.data_dir / "state.db", check_same_thread=False)
    try:
        store.apply_schema()
        geocode_cache = _web_geocode_cache(settings)
        action_log = JSONLActionLog(log_dir=settings.log_dir)
        model_runtimes = (
            model_runtimes_factory()
            if model_runtimes_factory is not None
            else build_model_runtimes(settings, environ=os.environ)
        )
    except BaseException:
        store.close()
        raise
    try:
        http = (http_factory or _default_http_client)()
    except BaseException:
        store.close()
        raise
    return WebDependencies(
        policy=policy,
        store=store,
        http=http,
        geocoder=NominatimGeocoder(
            cache=geocode_cache, http=http, monotonic=monotonic, sleep=sleep
        ),
        model_runtimes=model_runtimes,
        action_log=action_log,
    )


def new_web_session_adapters(*, clock: Clock, model_runtimes: ModelRuntimes) -> WebSessionAdapters:
    """Fresh per-session sim, meter, geocode ledger and model runtime for one web session."""
    return WebSessionAdapters(
        sim=UberSimAdapter(clock=clock, rng_seed=_urandom_seed()),
        meter=InMemoryCostMeter(),
        geocodes=GeocodeLedger(),
        model_runtime=model_runtimes.new(),
    )

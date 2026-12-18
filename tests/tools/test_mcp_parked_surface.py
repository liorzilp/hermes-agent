"""The parked-but-enabled MCP surface (t_623aba9b).

The verified gap (run 435, t_3bb7220f): the client parks an enabled server at startup (a
fail-closed class-gated stdio server can NEVER connect without a session marker — parking at
boot is the steady state) and ``_park`` deregisters its tools, so no session's toolset carries
anything for the entry: ``tool_search`` finds no match and ``tool_call`` rejects locally as
not-known. Hop 2 of the marker transport (the session-scoped reconnect wake) can therefore
never fire.

These tests prove the surface: the ``mcp__<server>__reconnect`` affordance is published at
park and withdrawn on revival/shutdown/disable, the optimistic cache listing rides the same
toolset, a parked wake stamps THIS session's marker (through the committed
``_signal_reconnect`` hop), concurrent callers join instead of re-stamping, verdicts are
honest (refused names the park reason and charges the breaker; warming never strikes; auth/
permanent/disabled parks never wake), the lazy first-use path never double-tasks a parked
server, and the unknown-tool rejection carries parked-server directions instead of
dead-ending the model.
"""

import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

SERVER = "adp-whatsapp"
AFFORDANCE = "mcp__adp_whatsapp__reconnect"
STATUS_TOOL = "mcp__adp_whatsapp__whatsapp_server_status"
# The full production entry (a 280 s connect_timeout => the 310 s wake budget).
ENTRY = {"command": "/bin/launcher", "args": ["/store.db"],
         "env": {"ADPWA_SESSION_KIND": "${HERMES_SESSION_SOURCE}"},
         "connect_timeout": 280, "enabled": True}
# A fast warm-up for the time-sensitive tests (the budget law itself is asserted separately).
FAST_ENTRY = {**ENTRY, "connect_timeout": 0.05}


def _bound(source):
    from gateway.session_context import reset_session_vars, set_session_vars

    reset_session_vars()
    return set_session_vars(source=source) if source is not None else set_session_vars()


def _clear(tokens):
    from gateway.session_context import clear_session_vars

    clear_session_vars(tokens)


def _fake_server(config=FAST_ENTRY, **over):
    """A parked, enabled, adopted server-task double: everything the surface module reads."""
    fields = dict(
        name=SERVER, _config=dict(config), session=None,
        _park_reason="after initial connection failures", _park_cycles=1,
        _wake_deadline=None, _parked_surface_names=[],
        _registered_tool_names=[], _auth_park=None,
        _ready=SimpleNamespace(is_set=lambda: False),
        _shutdown_event=SimpleNamespace(is_set=lambda: False),
        _reconnect_event=asyncio.Event(),
        _still_configured_enabled=lambda: True,
        _is_recycled_stdio=lambda: False,
        _task=object(),  # a live run task owns the park (the surface's lifetime gate)
    )
    fields.update(over)
    server = SimpleNamespace(**fields)
    return server


def _adopt(monkeypatch, server, key=SERVER):
    from tools import mcp_tool

    monkeypatch.setitem(mcp_tool._servers, key, server)
    return server


def _patch_surface(monkeypatch, **consts):
    import tools.mcp_tool_parked_surface as surface

    for key, value in consts.items():
        monkeypatch.setattr(surface, key, value)
    return surface


def _wrap_signal(monkeypatch, calls):
    """Count real ``_signal_reconnect`` calls while keeping the committed stamping behavior."""
    import tools.mcp_tool_loop as loop_mod

    real = loop_mod._signal_reconnect

    def _wrapped(server):
        calls.append(server)
        return real(server)

    monkeypatch.setattr(loop_mod, "_signal_reconnect", _wrapped)


@pytest.fixture
def registry_guard():
    """Restore the registry and the breaker maps around each test (no cross-test leaks)."""
    from tools.registry import registry
    from tools import mcp_tool as mcp_core

    before = {name: registry.get_toolset_for_tool(name) for name in registry.get_all_tool_names()}
    breaker = {key: dict(counts) for key, counts in
               (("errors", mcp_core._server_error_counts),
                ("opened", mcp_core._server_breaker_opened_at))}
    yield registry
    for name, toolset in before.items():
        if registry.get_toolset_for_tool(name) != toolset:
            registry.deregister(name, scope=None)
    for name in registry.get_all_tool_names():
        if name not in before:
            registry.deregister(name, scope=None)
    mcp_core._server_error_counts.clear()
    mcp_core._server_error_counts.update(breaker["errors"])
    mcp_core._server_breaker_opened_at.clear()
    mcp_core._server_breaker_opened_at.update(breaker["opened"])


# ------------------------------------------------------------------ registration


def test_park_publishes_the_reconnect_affordance(monkeypatch, registry_guard):
    """An enabled entry that parks surfaces exactly one affordance — the server's own
    tool-name transform applied to ``reconnect`` — in its ``mcp-<server>`` toolset. The
    affordance rides the ENTRY's budget: a 280 s warm entry gets a 310 s floor."""
    from tools.mcp_tool_parked_surface import affordance_name, register_parked_surface

    assert affordance_name(SERVER) == AFFORDANCE
    server = _adopt(monkeypatch, _fake_server(config=dict(ENTRY)))
    register_parked_surface(server)

    assert AFFORDANCE in registry_guard.get_tool_names_for_toolset(f"mcp-{SERVER}")
    assert AFFORDANCE in server._parked_surface_names
    entry = registry_guard.get_entry(AFFORDANCE)
    assert entry is not None and entry.execution_timeout == pytest.approx(310.0)
    assert entry.deadline_floor is not None and entry.deadline_floor({}) == pytest.approx(310.0)


def test_cached_optimistic_listing_and_live_survival(monkeypatch, registry_guard):
    """A parked entry with a matching schema-cache fingerprint re-registers its cached tool
    schemas (evidence, never invention) alongside the affordance. On revival the surfaced
    name re-registered as a LIVE tool survives the surface teardown; the affordance drops;
    a stale fingerprint lists nothing but the affordance."""
    from tools.mcp_tool_parked_surface import deregister_parked_surface, register_parked_surface
    from tools.registry import registry

    cache_entry = {"fingerprint": "fp", "tools": [
        {"name": "whatsapp_server_status", "description": "status", "inputSchema": {"type": "object"}},
    ], "utility_tools": []}
    monkeypatch.setattr("tools.mcp_schema_cache.get_cached_entry",
                        lambda name, fp: cache_entry if name == SERVER else None)
    monkeypatch.setattr("tools.mcp_schema_cache.config_fingerprint", lambda config: "fp")

    server = _adopt(monkeypatch, _fake_server())
    register_parked_surface(server)
    assert set(registry_guard.get_tool_names_for_toolset(f"mcp-{SERVER}")) == \
        {AFFORDANCE, STATUS_TOOL}
    assert STATUS_TOOL in server._parked_surface_names

    # The revival re-registers the surfaced name as a LIVE tool (same toolset: the entry is
    # replaced, live check_fn and all) — teardown must leave it registered.
    from tools.mcp_tool_registration import _Candidate

    live = _Candidate(STATUS_TOOL, "tool 'whatsapp_server_status'",
                      {"name": STATUS_TOOL, "description": "status",
                       "parameters": {"type": "object", "properties": {}}},
                      lambda args: "ok")
    registry.register(name=live.registry_name, toolset=f"mcp-{SERVER}", schema=live.schema,
                      handler=live.handler, check_fn=lambda: True, is_async=False)
    server._registered_tool_names = [STATUS_TOOL]
    server.session = object()
    deregister_parked_surface(server)

    assert AFFORDANCE not in registry_guard.get_all_tool_names()
    assert registry_guard.get_entry(STATUS_TOOL) is not None  # live-owned: survives
    assert server._parked_surface_names == []

    stale = _adopt(monkeypatch, _fake_server(name="stale-srv"), key="stale-srv")
    register_parked_surface(stale)
    assert set(stale._parked_surface_names) == {"mcp__stale_srv__reconnect"}


def test_disabled_or_live_entries_never_surface(monkeypatch, registry_guard):
    """Visibility follows the CONFIG, not the wire: a disabled entry parks with no surface,
    and a live session serves real tools with no affordance riding."""
    from tools.mcp_tool_parked_surface import register_parked_surface

    disabled = _adopt(monkeypatch, _fake_server(config={**FAST_ENTRY, "enabled": False}))
    register_parked_surface(disabled)
    assert not disabled._parked_surface_names
    assert AFFORDANCE not in registry_guard.get_all_tool_names()

    live = _adopt(monkeypatch, _fake_server(session=object(),
                                            _ready=SimpleNamespace(is_set=lambda: True)))
    register_parked_surface(live)
    assert not live._parked_surface_names


def test_native_reconnect_tool_shadows_the_affordance(monkeypatch):
    """A server really serving a ``reconnect`` tool keeps it: the affordance is a generated
    utility, so the native-wins collision law of ``_resolve_name_collisions`` drops it."""
    from tools.mcp_tool_registration import _Candidate, _resolve_name_collisions
    from tools.mcp_tool_parked_surface import affordance_name, parked_surface_candidates
    from tools.mcp_tool_schema import _convert_mcp_schema

    candidates = parked_surface_candidates("srv", {"command": "/bin/x"})
    schema = _convert_mcp_schema("srv", SimpleNamespace(
        name="reconnect", description="the real one", inputSchema={"type": "object"},
        annotations=None))
    native = _Candidate(schema["name"], "tool 'reconnect'", schema, lambda args: "ok")
    resolved = _resolve_name_collisions("srv", candidates + [native])

    survivors = [c for c in resolved if c.registry_name == affordance_name("srv")]
    assert len(survivors) == 1
    assert survivors[0].origin.startswith("tool 'reconnect'")  # the native kept its name


# --------------------------------------------------------------------- the wake


def test_wake_stamps_this_session_and_succeeds(monkeypatch):
    """The wake fires the committed hop-2 signal — the real ``_signal_reconnect`` stamps the
    calling session's marker onto the server object — and hands the server back for normal
    dispatch once the session is ready; the claim marker is always released."""
    surface = _patch_surface(monkeypatch, WAKE_POLL_SECONDS=0.01, WAKE_GRACE_SECONDS=0.2)
    server = _fake_server()
    signals = []
    _wrap_signal(monkeypatch, signals)

    def _revive():
        server.session = object()
        server._ready = SimpleNamespace(is_set=lambda: True)

    timer = threading.Timer(0.05, _revive)
    timer.start()
    tokens = _bound("cli")
    try:
        live, error = surface.wake_parked_server(server, SERVER, op_description="test")
    finally:
        timer.join()
        _clear(tokens)

    assert live is server and error is None
    assert server._session_spawn_env == {"HERMES_SESSION_SOURCE": "cli"}  # the stamp hop
    assert len(signals) == 1
    assert server._wake_deadline is None


def test_wake_refused_verdict_charges_the_breaker_and_releases_the_marker(monkeypatch):
    """A park cycle completing after the signal (the reconnect attempt failed — a class-gate
    denial is fast) yields the refused verdict with the park reason, a breaker strike, the
    marker released, and an honest retry-after."""
    surface = _patch_surface(monkeypatch, WAKE_POLL_SECONDS=0.01, WAKE_GRACE_SECONDS=5.0)
    from tools import mcp_tool as mcp_core

    server = _fake_server()
    mcp_core._server_error_counts.pop(SERVER, None)

    timer = threading.Timer(0.05, lambda: setattr(server, "_park_cycles", server._park_cycles + 1))
    timer.start()
    try:
        live, error = surface.wake_parked_server(server, SERVER, op_description="test")
    finally:
        timer.join()

    assert live is None and error is not None
    assert "refused the session-scoped reconnect" in error
    assert mcp_core._server_error_counts.get(SERVER, 0) >= 1
    assert server._wake_deadline is None


def test_warming_verdict_never_strikes(monkeypatch):
    """The budget expiring while the revival is still in flight is PROGRESS, not failure: no
    breaker strike, an honest retry-after, the reconnect continues in the background."""
    surface = _patch_surface(monkeypatch, WAKE_POLL_SECONDS=0.01, WAKE_GRACE_SECONDS=0.05)
    from tools import mcp_tool as mcp_core

    server = _fake_server()
    mcp_core._server_error_counts.pop(SERVER, None)
    live, error = surface.wake_parked_server(server, SERVER, op_description="test")

    assert live is None and error is not None and "has not become ready" in error
    assert "continues in the background" in error
    assert not mcp_core._server_error_counts.get(SERVER)


def test_auth_permanent_and_disabled_parks_never_wake(monkeypatch):
    """Fast verdicts that never trigger a spawn: an auth park points at ``hermes mcp login``
    (a chat must never open an OAuth flow), a permanent park names its reason, a disabled
    entry does not advertise, and a missing task says so."""
    surface = _patch_surface(monkeypatch, WAKE_POLL_SECONDS=0.01)
    signals = []
    _wrap_signal(monkeypatch, signals)

    auth = _fake_server(_auth_park=(SimpleNamespace(), "stamp"))
    _, error = surface.wake_parked_server(auth, SERVER, op_description="test")
    assert error is not None and "hermes mcp login" in error

    permanent = _fake_server(_park_reason="after permanent initial failure")
    _, error = surface.wake_parked_server(permanent, SERVER, op_description="test")
    assert error is not None and "permanent error" in error

    disabled = _fake_server(_still_configured_enabled=lambda: False)
    _, error = surface.wake_parked_server(disabled, SERVER, op_description="test")
    assert error is not None and "no longer enabled" in error

    assert not signals  # none of the three may spawn anything


def test_second_session_joins_the_inflight_wake(monkeypatch):
    """A wake already in flight (join marker set) is never re-signaled: the second session
    waits on the same revival — each spawn rides exactly one session's marker — and a joiner
    never owns (never clears) the marker."""
    surface = _patch_surface(monkeypatch, WAKE_POLL_SECONDS=0.01, WAKE_GRACE_SECONDS=0.2)
    server = _fake_server()
    server._wake_deadline = time.monotonic() + 0.2  # another session's wake owns the server
    signals = []
    _wrap_signal(monkeypatch, signals)

    def _revive():
        server.session = object()
        server._ready = SimpleNamespace(is_set=lambda: True)

    timer = threading.Timer(0.05, _revive)
    timer.start()
    try:
        live, error = surface.wake_parked_server(server, SERVER, op_description="joiner")
    finally:
        timer.join()

    assert live is server and error is None
    assert not signals  # joined, never re-stamped
    assert server._wake_deadline is not None  # a joiner leaves the marker to its owner


def test_unbound_waker_stamps_none_fail_closed(monkeypatch):
    """A waker with no bound session (a detached probe) still wakes through the real hop —
    and the stamp is ``None``: the revival stays fail-closed, never a borrowed marker (the
    t_d34b69b2 law, unchanged by the surface)."""
    from gateway.session_context import reset_session_vars

    surface = _patch_surface(monkeypatch, WAKE_POLL_SECONDS=0.01, WAKE_GRACE_SECONDS=0.05)
    server = _fake_server()
    reset_session_vars()
    live, error = surface.wake_parked_server(server, SERVER, op_description="probe")
    assert live is None and error is not None and "has not become ready" in error
    assert server._session_spawn_env is None  # fail-closed: no invented marker


def test_interrupt_during_the_wait_raises(monkeypatch):
    """The long wake wait honors the user-interrupt flag instead of riding out its budget."""
    surface = _patch_surface(monkeypatch, WAKE_POLL_SECONDS=0.01, WAKE_GRACE_SECONDS=5.0)
    monkeypatch.setattr("tools.interrupt.is_interrupted", lambda: True)
    with pytest.raises(InterruptedError):
        surface.wake_parked_server(_fake_server(), SERVER, op_description="test")


# --------------------------------------------------------- call-path integration


def test_affordance_handler_reports_live_tools(monkeypatch, registry_guard):
    """The affordance's result on success names the callable tools (the model learns the real
    names without a second search); a missing task says so honestly."""
    from tools.mcp_tool_parked_surface import _make_affordance_handler

    server = _adopt(monkeypatch, _fake_server())
    handler = _make_affordance_handler(SERVER)

    with patch("tools.mcp_tool_parked_surface.wake_parked_server", return_value=(server, None)):
        server._registered_tool_names = [STATUS_TOOL]
        result = handler({})
    assert STATUS_TOOL in result and "connected and ready" in result

    from tools import mcp_tool
    monkeypatch.delitem(mcp_tool._servers, SERVER, raising=False)
    assert "no connection task" in handler({})


def test_acquire_call_server_routes_a_parked_server_through_the_wake(monkeypatch):
    """A tool call on a parked-but-enabled server enters the session-scoped wake BEFORE the
    generic breaker-bump-and-signal: success dispatches on the revived session, and the
    refused verdict replaces the generic 'give it a few seconds' copy."""
    from tools import mcp_tool_handlers

    server = _fake_server()
    monkeypatch.setattr("tools.mcp_tool_discovery._get_connected_server_for_call",
                        lambda name: server)
    monkeypatch.setattr("tools.mcp_liveness.unavailable_details", lambda name: None)

    with patch("tools.mcp_tool_parked_surface.wake_parked_server",
               return_value=(server, None)) as fake_wake:
        acquired, error = mcp_tool_handlers._acquire_call_server(SERVER, 5.0)
    assert acquired is server and error is None
    assert fake_wake.call_count == 1

    verdict = "MCP server 'adp-whatsapp' refused the session-scoped reconnect"
    with patch("tools.mcp_tool_parked_surface.wake_parked_server", return_value=(None, verdict)):
        acquired, error = mcp_tool_handlers._acquire_call_server(SERVER, 5.0)
    assert acquired is None and error == verdict


def test_lazy_first_use_never_double_tasks_a_parked_server(monkeypatch):
    """A lazy key whose first-use connect left a parked task returns THAT task (the wake owns
    the revival) instead of entering ``_ensure_lazy_server_connected`` again — a second
    ``_discover_and_register_server`` would race the parked task with duplicate children."""
    from tools import mcp_tool
    from tools.mcp_tool_discovery import _get_connected_server_for_call
    from tools.mcp_tool_scope import _resolve_server_key

    server = _fake_server()
    key = _resolve_server_key(SERVER)
    monkeypatch.setitem(mcp_tool._lazy_server_configs, key, dict(FAST_ENTRY))
    monkeypatch.setitem(mcp_tool._servers, key, server)

    def _boom(name):
        raise AssertionError("the lazy connect must not re-enter for a parked task")

    monkeypatch.setattr("tools.mcp_tool_discovery._ensure_lazy_server_connected", _boom)
    assert _get_connected_server_for_call(SERVER) is server


def test_park_publishes_and_shutdown_tears_down(monkeypatch, registry_guard):
    """The real ``_park`` publishes the surface (and bumps the cycle counter the wake
    verdicts read), and ``shutdown`` withdraws it."""
    from tools.mcp_tool import MCPServerTask
    from tools import mcp_tool as mcp_core

    class _Task(MCPServerTask):
        async def _run_stdio(self, config):  # never reached: no transport in this test
            raise AssertionError("no transport in this test")

    async def _wait(self, timeout=None):
        return "shutdown"

    monkeypatch.setattr(_Task, "_wait_for_reconnect_or_shutdown", _wait)
    task = _Task(SERVER)
    task._config = dict(ENTRY)
    monkeypatch.setitem(mcp_core._servers, SERVER, task)

    async def _parked():
        task._task = asyncio.current_task()  # a run task owns this park (the surface gate)
        assert await task._park("after initial connection failures") is True

    asyncio.run(_parked())
    assert task._park_cycles == 1
    assert AFFORDANCE in registry_guard.get_tool_names_for_toolset(f"mcp-{SERVER}")
    assert task._parked_surface_names

    asyncio.run(task.shutdown())
    assert task._parked_surface_names == []
    assert AFFORDANCE not in registry_guard.get_all_tool_names()


def test_status_carries_the_parked_surface(monkeypatch):
    """``get_mcp_status`` rows say WHY an entry is parked and which names remain callable —
    the dashboard/TUI view of the surface."""
    from tools.mcp_tool_discovery import get_mcp_status

    server = _fake_server(_parked_surface_names=[AFFORDANCE])
    _adopt(monkeypatch, server)
    configured = {SERVER: dict(ENTRY)}
    rows = {row["name"]: row for row in get_mcp_status(configured=configured)}
    assert rows[SERVER]["status"] == "failed"
    assert rows[SERVER]["park_reason"] == "after initial connection failures"
    assert rows[SERVER]["parked_tools"] == [AFFORDANCE]


def test_unknown_tool_names_carry_parked_directions(monkeypatch, registry_guard):
    """The fast not-known rejection becomes a directions sign for a parked enabled entry: the
    model is told which server is parked and the affordance to call — by catalog shape
    (``mcp__adp-whatsapp__whatsapp_server_status``) and by the entry's identifying token
    (``whatsapp_server_status``)."""
    from tools.tool_search_validation import not_deferrable_error

    server = _fake_server(_parked_surface_names=[AFFORDANCE])
    _adopt(monkeypatch, server)
    configured = {SERVER: dict(ENTRY)}
    monkeypatch.setattr("tools.mcp_tool_config._load_mcp_config", lambda: configured)

    for name in ("mcp__adp-whatsapp__whatsapp_server_status", "whatsapp_server_status"):
        message = not_deferrable_error(name, session_tool_names=["tool_search", "tool_call"])
        assert f"MCP server '{SERVER}' is enabled but its connection is parked" in message
        assert AFFORDANCE in message

    assert "parked" not in not_deferrable_error("unrelated_compute_thing", session_tool_names=[])

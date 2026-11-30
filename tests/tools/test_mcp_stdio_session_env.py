"""Session-scoped marker transport in the MCP stdio spawn (t_d34b69b2).

Under the one-gateway-per-host law the GATEWAY is the MCP client: it serves many sessions and
carries no session source of its own, and the serving session's value lives in per-turn
ContextVars that never cross to the MCP loop thread owning the spawn.  These tests prove the
transport: the serving session's ``HERMES_SESSION_SOURCE`` rides the spawn env per session
(two sessions, two markers), a context that binds no session keeps the fail-closed behavior
(marker unset → the member is dropped), and the existing env-member resolution is untouched.
"""

import sys
from types import SimpleNamespace
from unittest.mock import patch

MARKER_MEMBER = {"ADPWA_SESSION_KIND": "${HERMES_SESSION_SOURCE}"}
PARENT = {"PATH": "/usr/bin:/bin", "TERM": "parent-term"}


def _rendered_env():
    """The entry's env members as config load + connect render them (the whole ref missed)."""
    from tools.mcp_tool_config import _interpolate_env_vars

    rendered = _interpolate_env_vars({"command": sys.executable, "env": dict(MARKER_MEMBER)})
    # connect re-renders under the owner's fresh scope; the gateway resolves neither way.
    return _interpolate_env_vars(rendered)["env"]


def _bound(source):
    from gateway.session_context import reset_session_vars, set_session_vars

    reset_session_vars()
    tokens = set_session_vars(source=source) if source is not None else set_session_vars()
    return tokens


def _clear(tokens):
    from gateway.session_context import clear_session_vars

    clear_session_vars(tokens)


def test_two_sessions_two_markers_at_the_spawn_env_seam():
    """The same entry env member resolves to each serving session's own marker: session ``cli``
    spawns its child with ``cli``, session ``tui`` with ``tui`` — no cross-talk, entry bytes
    unchanged (the member's template survives on the config dict untouched)."""
    from tools.mcp_tool_config import _build_safe_env

    env = _rendered_env()
    template_before = env["ADPWA_SESSION_KIND"].template

    with patch.dict("os.environ", PARENT, clear=True):
        cli = _build_safe_env(dict(env), session_env={"HERMES_SESSION_SOURCE": "cli"})
        tui = _build_safe_env(dict(env), session_env={"HERMES_SESSION_SOURCE": "tui"})

    assert cli["ADPWA_SESSION_KIND"] == "cli"
    assert tui["ADPWA_SESSION_KIND"] == "tui"
    assert env["ADPWA_SESSION_KIND"].template == template_before  # the entry bytes stay unchanged


def test_no_marker_context_stays_fail_closed():
    """Without a session marker the member keeps its historical fate: a whole unset ref counts
    as absent (the child sees no ADPWA_SESSION_KIND — CLASS-DENY at the shim), and a member the
    session env does not carry keeps its placeholder."""
    from tools.mcp_tool_config import _build_safe_env, _interpolate_env_vars

    # A partial ref is rendered like production renders it (missed, not a whole unset ref).
    partial_env = _interpolate_env_vars(
        {"MIXED": "${HERMES_SESSION_SOURCE}/bin", "OTHER": "x-${UNRELATED}"})
    with patch.dict("os.environ", PARENT, clear=True):
        none = _build_safe_env(_rendered_env())
        empty = _build_safe_env(_rendered_env(), session_env={})
        partial = _build_safe_env(partial_env, session_env={"HERMES_SESSION_SOURCE": "cli"})

    for result in (none, empty):
        assert "ADPWA_SESSION_KIND" not in result  # marker unset — fail-closed, exactly as before
    assert partial["MIXED"] == "cli/bin"          # the session ref resolved, per spawn
    assert partial["OTHER"] == "x-${UNRELATED}"   # a ref the session env lacks keeps its placeholder


def test_mixed_context_var_member_keeps_its_resolution_under_the_marker(monkeypatch):
    """A member MIXING a Cursor context var with the session ref — ``${workspaceFolder}/mcp-
    ${HERMES_SESSION_SOURCE}`` — re-renders with BOTH resolved when a session marker rides:
    after a session-env miss the re-render falls back to the context-var resolvers (mirroring
    ``_interpolate_env_vars._replace``), so a session-marked spawn can never un-resolve a
    context var the base render had resolved (t_c026d4f8, the t_d34b69b2 round-1 caveat).  The
    markerless path is unchanged: the context var stays resolved by the base render and only
    the env ref keeps its literal placeholder."""
    from tools import mcp_tool_config
    from tools.mcp_tool_config import _build_safe_env, _interpolate_env_vars

    monkeypatch.setattr(mcp_tool_config, "_workspace_folder", lambda: "/ws/adp")

    rendered = _interpolate_env_vars(
        {"MIXED": "${workspaceFolder}/mcp-${HERMES_SESSION_SOURCE}"})
    # The base render resolved the context var; only the session ref missed.
    assert rendered["MIXED"] == "/ws/adp/mcp-${HERMES_SESSION_SOURCE}"
    assert rendered["MIXED"].missed and not rendered["MIXED"].unset_ref

    with patch.dict("os.environ", PARENT, clear=True):
        marker = _build_safe_env(dict(rendered), session_env={"HERMES_SESSION_SOURCE": "cli"})
        markerless = _build_safe_env(dict(rendered))

    assert marker["MIXED"] == "/ws/adp/mcp-cli"  # context var resolved AND marker substituted
    assert markerless["MIXED"] == "/ws/adp/mcp-${HERMES_SESSION_SOURCE}"  # the historical fate


def test_bound_but_empty_source_rides_as_the_empty_marker():
    """A session that bound an explicitly EMPTY source is a real snapshot: the marker rides as
    ``""`` (the child's closed kind→class table denies it — the fail-closed outcome for every
    non-eligible source), never an invented fallback."""
    from tools.mcp_tool_config import _build_safe_env

    with patch.dict("os.environ", PARENT, clear=True):
        result = _build_safe_env(_rendered_env(), session_env={"HERMES_SESSION_SOURCE": ""})

    assert result["ADPWA_SESSION_KIND"] == ""


def test_stdio_launch_carries_the_marker_into_the_spawned_env():
    """The full stdio launch path (command resolution + filtered env) carries the serving
    session's marker into the env the SDK spawns the child with."""
    from mcp.client.stdio import get_default_environment
    from tools.mcp_tool_config import _interpolate_env_vars
    from tools.mcp_tool_transport import _stdio_launch

    # The entry rendered the way config load + connect render it (the whole ref missed).
    rendered = _interpolate_env_vars({"command": sys.executable, "env": dict(MARKER_MEMBER)})
    with patch.dict("os.environ", PARENT, clear=True):
        _, env, _ = _stdio_launch(rendered, session_env={"HERMES_SESSION_SOURCE": "cli"})
        child_env = get_default_environment() | env  # what stdio_client spawns with
        markerless, _, _ = _stdio_launch(_interpolate_env_vars(
            {"command": sys.executable, "env": dict(MARKER_MEMBER)}))

    assert child_env["ADPWA_SESSION_KIND"] == "cli"
    assert "ADPWA_SESSION_KIND" not in markerless


def test_session_source_snapshot_reads_the_bound_context_only():
    """The snapshot is the calling context's BOUND session source — never ``os.environ`` (a
    process env value would be an invented fallback: boot discovery, cron and the reconcile
    chore must transport nothing)."""
    from gateway.session_context import reset_session_vars
    from tools.mcp_tool_session_env import session_source_snapshot

    tokens = _bound("cli")
    try:
        with patch.dict("os.environ", {"HERMES_SESSION_SOURCE": "telegram"}, clear=False):
            assert session_source_snapshot() == {"HERMES_SESSION_SOURCE": "cli"}
    finally:
        _clear(tokens)
    reset_session_vars()  # a context that bound NO session (boot, reconcile, the MCP loop thread)
    with patch.dict("os.environ", {"HERMES_SESSION_SOURCE": "telegram"}, clear=False):
        assert session_source_snapshot() is None  # unbound: no borrowed env value


def test_loop_task_stamp_rides_per_session():
    """The coroutine scheduled onto the MCP loop stamps the CALLING context's session source
    into the loop task (two sessions, two stamps); a no-session caller is wrapped untouched."""
    import asyncio

    from tools.mcp_tool_session_env import current_spawn_env, wrap_coro_with_spawn_env

    async def _reads():
        return current_spawn_env()

    for source, expected in (("cli", {"HERMES_SESSION_SOURCE": "cli"}),
                             ("tui", {"HERMES_SESSION_SOURCE": "tui"})):
        tokens = _bound(source)
        try:
            assert asyncio.run(wrap_coro_with_spawn_env(_reads())) == expected
        finally:
            _clear(tokens)

    plain = _reads()
    tokens = _bound("cli")
    try:
        wrapped = wrap_coro_with_spawn_env(plain)
        assert asyncio.run(wrapped) == {"HERMES_SESSION_SOURCE": "cli"}
    finally:
        _clear(tokens)
    # A no-session context: the coroutine passes through unwrapped, the task carries no stamp.
    from gateway.session_context import reset_session_vars

    reset_session_vars()
    fresh = _reads()
    assert wrap_coro_with_spawn_env(fresh) is fresh  # untouched: nothing to transport
    assert asyncio.run(fresh) is None


def test_reconnect_wake_hands_the_session_marker_to_the_server():
    """A reconnect wake from a serving session hands the server that session's marker (the
    chat tool call reviving a parked transport); a waker that binds no session stamps ``None``
    — the revival stays fail-closed instead of reusing a stale session's marker."""
    from gateway.session_context import reset_session_vars
    from tools.mcp_tool_loop import _signal_reconnect
    from tools.mcp_tool_session_env import session_source_snapshot

    server = SimpleNamespace(_reconnect_event=None, _session_spawn_env=None)
    tokens = _bound("cli")
    try:
        _signal_reconnect(server)
        assert server._session_spawn_env == session_source_snapshot() == {
            "HERMES_SESSION_SOURCE": "cli"}
    finally:
        _clear(tokens)

    reset_session_vars()  # a waker that bound no session (an OAuth re-auth, a health probe)
    _signal_reconnect(server)
    assert server._session_spawn_env is None


def test_bound_session_source_reader_never_falls_back_to_environ():
    """``bound_session_source``: the bound value, ``""`` for a bound-but-empty source, ``None``
    when no session is bound here — and never an ``os.environ`` borrow."""
    from gateway.session_context import bound_session_source

    tokens = _bound("cli")
    try:
        with patch.dict("os.environ", {"HERMES_SESSION_SOURCE": "telegram"}, clear=False):
            assert bound_session_source() == "cli"
    finally:
        _clear(tokens)  # clear_session_vars sets "" (bound-empty), not _UNSET
    assert bound_session_source() == ""

    from gateway.session_context import reset_session_vars

    reset_session_vars()
    with patch.dict("os.environ", {"HERMES_SESSION_SOURCE": "telegram"}, clear=False):
        assert bound_session_source() is None

"""The parked-but-enabled MCP surface: a server that is ENABLED in ``mcp_servers`` but whose
client connection is parked still presents itself to every session (t_623aba9b).

The gap this closes (run 435, t_3bb7220f): the MCP client parks a server at startup when its
initial connects fail (for a fail-closed class-gated stdio server like adp-whatsapp that is the
STEADY STATE — a no-session connect can never succeed under the marker-transport law,
55da28475a), and :meth:`MCPServerRunMixin._park` deregisters its tools, so no session's toolset
carries anything for the entry: ``tool_search`` finds no match and ``tool_call`` rejects the name
locally as not-known in 0.00–0.02 s. Hop 2 of the marker transport — the session-scoped
reconnect wake (``_signal_reconnect`` stamps the calling session's env refs onto the server,
``stamp_wake_session_env``) — can therefore never fire: a chat cannot request the very
reconnect that would wake the server.

The surface has two layers, both gated on the ENTRY being enabled (visibility follows
config, never connectivity):

1. **The reconnect affordance** — one generated tool per parked-but-enabled server,
   ``mcp__<server>__reconnect``, registered whenever the server parks and deregistered when it
   serves again. It needs no manifest (a server that has never connected has no schema-cache
   entry — the verified adp-whatsapp case), and calling it performs the session-stamped wake
   (hop 2) and waits, bounded, for readiness: the first calling session pays the server's warm-up
   (``connect_timeout + 30`` — the lazy-connect precedent), concurrent callers join the in-flight
   wake instead of re-stamping it.
2. **The optimistic listing** — when a valid schema-cache entry exists for the entry, the park
   re-registers the cached tool schemas so the server's real tool names stay callable; a call on
   one rides the same wake (:func:`tools.mcp_tool_handlers._acquire_call_server` parks into
   :func:`wake_parked_server` before dispatching).

Verdicts are honest and structured: a refused mint (the class gate denied the session's marker)
reports the park reason and the child's stderr tail and charges the breaker; a still-warming
server reports progress without a strike; auth and permanent parks report their verdicts
WITHOUT waking (an unattended OAuth flow from a chat turn, or a re-spawn of a deterministically
dead endpoint, would be wrong). Unattended behavior is untouched: the parked self-probe still
transports no marker and the discovery cooldown still governs unsupervised re-attempts — a
session's explicit wake is not an unattended retry and is never blocked by that cooldown.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, Optional

from tools.mcp_tool_common import _core, mcp_server_enabled
from tools.mcp_tool_schema import MCP_TOOL_NAME_PREFIX, mcp_prefixed_tool_name

logger = logging.getLogger("tools.mcp_tool")

# The grace added to the entry's connect_timeout for a wake wait — the same budget
# ``_ensure_lazy_server_connected`` gives a first-use lazy connect (connect_timeout + 30).
WAKE_GRACE_SECONDS = 30.0
# Poll granularity of the wake wait (matches ``_wait_for_server_session_ready``).
WAKE_POLL_SECONDS = 0.25


def wake_budget_for(config: Optional[dict]) -> float:
    """Seconds one session-scoped wake may block waiting for readiness: the entry's
    ``connect_timeout`` plus the lazy-connect grace (a slow-warm server's first call after a
    park pays its real bring-up time, never a hardcoded guess)."""
    try:
        connect_timeout = float((config or {}).get("connect_timeout", _core._DEFAULT_CONNECT_TIMEOUT))
    except (TypeError, ValueError):
        connect_timeout = float(_core._DEFAULT_CONNECT_TIMEOUT)
    return connect_timeout + WAKE_GRACE_SECONDS


def affordance_name(server_name: str) -> str:
    """Registry name of the reconnect affordance: the server's own tool-name transform applied
    to the fixed tool ``reconnect`` (``mcp__<server>__reconnect``)."""
    return mcp_prefixed_tool_name(server_name, "reconnect")


def _parked_server(server_name: str) -> tuple[Optional[Any], Any]:
    """The registered server task for *server_name* (scope-resolved) and its resolved key."""
    from tools.mcp_tool_scope import _resolve_server_key

    with _core._lock:
        key = _resolve_server_key(server_name)
        server = _core._servers.get(key)
    return server, key


def _still_enabled(server: Any) -> bool:
    """The park gate for every surface layer: an entry the user disabled (or removed) must not
    be advertised. Read through the task's own gate so behavior matches the self-probe pause."""
    try:
        return bool(server._still_configured_enabled())
    except Exception:  # health: allow BLE001 -- best-effort probe: a failing read must not break the parked-surface/status path
        return True


# --------------------------------------------------------------------- the wake


def _verdict_error(message: str, **extra) -> str:
    from tools.registry import tool_error

    return tool_error(message, **extra)


def _park_error_text(server: Any, server_name: str) -> str:
    """The last recorded connect error / park reason for *server*, single-line."""
    from tools.mcp_tool_scope import _resolve_server_key

    with _core._lock:
        text = _core._server_connect_errors.get(_resolve_server_key(server_name))
    reason = getattr(server, "_park_reason", None) or ""
    return str(text or reason or "connection unavailable").strip()


def _refusal_details(server_name: str) -> str:
    """Operator-facing child stderr tail for a connect failure (#125300 discipline)."""
    from tools.mcp_tool_config import _tail_server_stderr

    try:
        tail = _tail_server_stderr(server_name)
    except Exception:  # health: allow BLE001 -- best-effort probe: a failing read must not break the parked-surface/status path
        return ""
    return "\n" + "\n".join(f"    {line}" for line in tail.splitlines()) if tail else ""


def _wait_for_wake(server: Any, *, deadline: float, park_cycles_at_signal: int,
                   timeout_seconds: float) -> Optional[str]:
    """Interrupt-aware readiness wait for one session-scoped wake. Returns ``"ready"``, ``None``
    (deadline), ``"reparked"`` (a park cycle completed after the signal — the attempt the wake
    triggered, or one racing it, concluded with a re-park) or ``"shutdown"``. Iteration-bounded
    like ``_wait_for_server_session_ready``: tests freeze ``time.monotonic``."""
    from tools.interrupt import is_interrupted

    iterations = max(1, int(timeout_seconds / WAKE_POLL_SECONDS))
    for i in range(iterations):
        if is_interrupted():
            raise InterruptedError("User sent a new message")
        if server._shutdown_event.is_set():
            return "shutdown"
        if server.session is not None and _flagged(server._ready):
            return "ready"
        if server._park_cycles > park_cycles_at_signal and server.session is None:
            return "reparked"
        if time.monotonic() >= deadline:
            return None
        if i < iterations - 1:
            time.sleep(WAKE_POLL_SECONDS)
    return None


def _flagged(event: Any) -> bool:
    try:
        return bool(event.is_set())
    except Exception:  # health: allow BLE001 -- best-effort probe: a failing read must not break the parked-surface/status path
        return True


def wake_parked_server(server: Any, server_name: str, *, op_description: str) -> tuple[Optional[Any], Optional[str]]:
    """Session-scoped wake of a parked-but-enabled server, with the honest verdict.

    Returns ``(server, None)`` when a usable session exists (the caller dispatches normally),
    else ``(None, error)`` with a structured verdict. The wake itself is hop 2 of the marker
    transport exactly as committed (t_d34b69b2): ``_signal_reconnect`` stamps THIS calling
    session's env refs onto the server object, the run task's rebuild reads the stamp at
    ``_connect_inputs`` and the child spawns carrying the session's marker.

    Verdict law:

    * **live** — a session exists now (race or the wake succeeded); tools registered.
    * **refused** — a park cycle completed after the signal: the reconnect attempt failed (a
      class-gate denial is fast). Reports the connect error and the child's stderr tail,
      charges the breaker, and names a retry-after. A session wake is NEVER gated on the
      discovery cooldown (that governs unattended re-attempts); the retry-after here is
      guidance, not a lock.
    * **warming** — the budget expired with the attempt still in flight (a slow-warm server's
      258 s-class readiness): no breaker strike, the reconnect continues in the background.
    * **needs-auth / permanent / disabled / missing** — fast verdicts that never wake.
    """
    # Fast verdicts first — the affordance must never trigger an unattended OAuth flow or
    # re-spawn a deterministically dead endpoint from inside a chat turn.
    if getattr(server, "_auth_park", None) is not None:
        return None, _verdict_error(
            f"MCP server '{server_name}' is parked on an authentication failure and was NOT re-woken "
            f"from this call. Re-authenticate with `hermes mcp login {server_name}`, then call "
            f"{affordance_name(server_name)} again.", server=server_name, needs_reauth=True)
    park_reason = getattr(server, "_park_reason", None) or ""
    if "permanent" in park_reason:
        return None, _verdict_error(
            f"MCP server '{server_name}' is parked with a permanent error and was NOT re-spawned "
            f"from this call (park reason: {park_reason}; last error: {_park_error_text(server, server_name)}"
            f"{_refusal_details(server_name)}). Fix the server's configuration/endpoint, then refresh "
            f"with `hermes mcp refresh {server_name}`.", server=server_name)
    if not _still_enabled(server):
        return None, _verdict_error(
            f"MCP server '{server_name}' is no longer enabled in mcp_servers; its parked surface is gone. "
            f"Re-enable the entry and refresh with `hermes mcp refresh {server_name}`.", server=server_name)
    if server.session is not None and _flagged(server._ready):
        return server, None  # revived between the caller's read and here

    budget = wake_budget_for(getattr(server, "_config", None))
    deadline = time.monotonic() + budget
    from tools import mcp_tool_loop as _loop

    # Join an in-flight wake: a second session must not re-stamp the server while another
    # session's marker is mid-revival (each spawn rides exactly one session's marker), and an
    # unconsumed reconnect event already carries someone's stamp — signaling again would queue a
    # redundant second rebuild of a session the event's owner may just have revived.
    joined = (
        (getattr(server, "_wake_deadline", None) is not None
         and server._wake_deadline > time.monotonic() and server.session is None)
        or _flagged(getattr(server, "_reconnect_event", None)))
    if joined:
        logger.info("MCP server '%s': %s joining an in-flight session-scoped reconnect",
                    server_name, op_description)
    else:
        logger.info("MCP server '%s': %s requesting session-scoped reconnect (wake budget %.0fs)",
                    server_name, op_description, budget)
        if not _loop._signal_reconnect(server):
            return None, _verdict_error(
                f"MCP server '{server_name}' has no reconnect machinery; cannot wake it.",
                server=server_name)
        server._wake_deadline = deadline
    try:
        outcome = _wait_for_wake(server, deadline=deadline,
                                 park_cycles_at_signal=int(getattr(server, "_park_cycles", 0)),
                                 timeout_seconds=budget)
    finally:
        if not joined:  # a joiner never owns the marker
            server._wake_deadline = None
    if outcome == "ready":
        return server, None
    if outcome == "shutdown":
        return None, _verdict_error(f"MCP server '{server_name}' is shutting down.", server=server_name)
    if outcome == "reparked":
        _core._bump_server_error(server_name)
        retry_after = round(budget)
        return None, _verdict_error(
            f"MCP server '{server_name}' refused the session-scoped reconnect (state: parked → "
            f"revived → parked; last error: {_park_error_text(server, server_name)}"
            f"{_refusal_details(server_name)}). The reconnect attempt failed — often the child's "
            f"class gate denied THIS session's marker (see the stderr tail above). You may retry "
            f"after ~{retry_after}s or ask the user to check the server.", server=server_name,
            retry=retry_after)
    # Deadline: the revival is still in flight (a slow-warm server's readiness legitimately
    # outlives the budget). NOT a breaker strike — the server is progressing, not failing.
    retry_after = round(budget)
    return None, _verdict_error(
        f"MCP server '{server_name}' is reconnecting with this session's context and has not become "
        f"ready within the ~{retry_after}s wake budget (slow warm-up: the reconnect continues in the "
        f"background). Do NOT hammer this tool — call it again (or the server's tools) after "
        f"~{retry_after}s.", server=server_name, retry=retry_after)


# ------------------------------------------------------------ the affordance tool


def _make_affordance_handler(server_name: str) -> Callable[[dict], str]:
    """Handler for ``mcp__<server>__reconnect``: the session-stamped wake plus the honest
    verdict. Sync like every MCP tool handler (the wait polls server state off the MCP loop)."""

    def _reconnect(args: dict) -> str:
        server, _key = _parked_server(server_name)
        if server is None:
            return _verdict_error(
                f"MCP server '{server_name}' has no connection task in this process; nothing to "
                f"reconnect. Refresh it with `hermes mcp refresh {server_name}`.", server=server_name)
        live, error = wake_parked_server(server, server_name, op_description="reconnect affordance")
        if live is not None:
            tools = sorted(getattr(server, "_registered_tool_names", None) or [])
            surface = ", ".join(tools) if tools else "(none registered yet)"
            return (f"MCP server '{server_name}' is connected and ready. Callable tools: {surface}. "
                    f"Call them directly (this reconnect tool goes away while the server is live).")
        return error or _verdict_error(f"MCP server '{server_name}' did not reconnect.", server=server_name)

    return _reconnect


def _affordance_description(server_name: str, budget: float) -> str:
    return (
        f"Reconnect MCP server '{server_name}' and wait for it to become ready. The server is "
        f"enabled but its connection is parked (down), so its tools are not registered right now. "
        f"Calling this triggers a session-scoped reconnect: Hermes respawns the server carrying "
        f"this session's context and waits up to {round(budget)} seconds for it to warm up "
        f"(the first call after an outage may pay the full warm-up). On success the server's real "
        f"tools are registered — call them directly afterwards. A refused or still-warming "
        f"reconnect is reported with when to retry. Takes no arguments.")


def affordance_candidate(server_name: str, config: dict) -> Any:
    """The ``_Candidate`` for the reconnect affordance (registered like a generated utility so
    the native-wins collision law of ``_resolve_name_collisions`` covers a real ``reconnect``
    tool)."""
    from tools.mcp_tool_registration import _Candidate

    budget = wake_budget_for(config)
    schema = {
        "name": affordance_name(server_name),
        "description": _affordance_description(server_name, budget),
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    }
    return _Candidate(
        registry_name=schema["name"], origin="generated utility 'reconnect (parked surface)'",
        schema=schema, handler=_make_affordance_handler(server_name))


def _affordance_deadline_floor(budget: float) -> Callable[[dict], float]:
    def _floor(args: dict) -> float:
        return budget

    return _floor


# ------------------------------------------------------------- surface assembly


def parked_surface_candidates(server_name: str, config: dict, key: Any = None) -> list[Any]:
    """Registration candidates for a parked-but-enabled entry: the optimistic listing from a
    valid schema-cache entry (fingerprint must match; a stale manifest is skipped — evidence,
    never invention) plus the reconnect affordance."""
    candidates: list[Any] = []
    entry = None
    try:
        from tools.mcp_schema_cache import config_fingerprint, get_cached_entry

        entry = get_cached_entry(server_name, config_fingerprint(config))
    except Exception:  # health: allow BLE001 -- best-effort probe: a failing read must not break the parked-surface/status path
        entry = None
    if entry is not None:
        from tools.mcp_schema_cache import tools_from_cache_entry, utility_tools_from_cache_entry
        from tools.mcp_tool_registration import _cached_tools, _make_tool_filter, _utility_candidates, _tool_candidates
        from tools.mcp_tool_common import _resolve_tool_timeout

        cached_tools = _cached_tools(tools_from_cache_entry(entry))
        # Trust metadata FIRST so the call-time gate is identical for live and cached
        # registrations (the lazy path's law, #56832) — under the CONNECTION's key.
        from tools.mcp_tool_registration import _record_tool_trust_metadata
        _record_tool_trust_metadata(server_name, config, cached_tools, key=key)
        tool_timeout = _resolve_tool_timeout(config)
        candidates.extend(_tool_candidates(server_name, cached_tools,
                                            _make_tool_filter(server_name, config), tool_timeout))
        candidates.extend(_utility_candidates(server_name, utility_tools_from_cache_entry(entry), tool_timeout))
    candidates.append(affordance_candidate(server_name, config))
    return candidates


def _make_parked_surface_check_fn(server_name: str) -> Callable[[], bool]:
    """Availability check for parked-surface tools: the server counts as OFFERABLE while it is
    parked-with-surface (that is the point of the surface) or live — unlike the plain
    connection check, which would hide the tools the moment the client parks. Declared apps
    keep their own offerability gate."""

    def _check() -> bool:
        from tools.mcp_tool_scope import _resolve_server_key

        with _core._lock:
            key = _resolve_server_key(server_name)
            server = _core._servers.get(key)
            if server is None:
                return key in _core._lazy_server_configs
            live = server.session is not None or server._is_recycled_stdio()
            parked_surface = bool(getattr(server, "_parked_surface_names", None)) and server._park_reason is not None
        if not (live or parked_surface):
            return False
        try:
            from tools.mcp_tool_handlers import _declared_app_offerable
            return bool(_declared_app_offerable(server_name))
        except Exception:  # health: allow BLE001 -- best-effort probe: a failing read must not break the parked-surface/status path
            return True

    return _check


def register_parked_surface(server: Any) -> None:
    """Publish the parked surface for *server* (called from ``_park``): cached tools plus the
    reconnect affordance. Never raises — a surface failure must not break the park loop."""
    try:
        _register_parked_surface(server)
    except Exception:
        logger.debug("MCP server '%s': parked-surface registration failed", getattr(server, "name", "?"),
                     exc_info=True)


def _register_parked_surface(server: Any) -> None:
    name = server.name
    config = getattr(server, "_config", None) or {}
    if not mcp_server_enabled(config):
        _teardown(server)
        return
    # A live session serves the real tools; the surface (affordance included) must not ride.
    if server.session is not None:
        _teardown(server)
        return
    # The surface's lifetime is the RUN TASK's (t_623aba9b): a park outside ``run()`` — a bare
    # ``_park()`` call on a task nobody runs — has no run-loop exit to withdraw the surface, so
    # it registers only when a run task owns the park (production always parks from ``run()``).
    if getattr(server, "_task", None) is None:
        return
    from tools import mcp_tool_registration as _registration
    from tools.mcp_tool_registration import _register_candidates, _resolve_name_collisions

    key = _registration._server_key_for_task(server)
    budget = wake_budget_for(config)
    candidates = parked_surface_candidates(name, config, key=key)
    registered = _register_candidates(
        name, _resolve_name_collisions(name, candidates),
        check_fn=_make_parked_surface_check_fn(name),
        scope=lambda: _core._server_registry_scope(key), key=key, lazy=True,
        execution_timeout=budget, deadline_floor=_affordance_deadline_floor(budget))
    server._parked_surface_names = list(registered)
    if registered:
        logger.info("MCP server '%s': parked (enabled) — surfaced %d callable entr%s for sessions "
                    "(optimistic cache listing + the reconnect affordance)", name, len(registered),
                    "y" if len(registered) == 1 else "ies")


def deregister_parked_surface(server: Any) -> None:
    """Drop the parked surface (revival, shutdown, disable). Never raises."""
    try:
        _teardown(server)
    except Exception:
        logger.debug("MCP server '%s': parked-surface teardown failed", getattr(server, "name", "?"),
                     exc_info=True)


def _teardown(server: Any) -> None:
    from tools import mcp_tool_registration as _registration

    surface_names = list(getattr(server, "_parked_surface_names", None) or [])
    # A revival may have re-registered a surface name as a LIVE tool (same name, live check_fn —
    # same-toolset re-registration replaces the entry). Such a name is live-owned now: dropping
    # it here would unregister the server's real tool. Drop only what is still surface-owned.
    live_names = set(getattr(server, "_registered_tool_names", None) or [])
    for tool_name in surface_names:
        if tool_name in live_names:
            continue
        _registration._deregister_mcp_tool_all_scopes(server, tool_name)
    server._parked_surface_names = []
    server._wake_deadline = None

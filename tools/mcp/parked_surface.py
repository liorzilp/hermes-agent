"""The parked-but-enabled reconnect affordance: an ENABLED server whose client connection is
parked still presents one callable entry to every session (t_623aba9b).

The gap this closes (run 435, t_3bb7220f): the MCP client parks a server when its connects fail
— for a fail-closed class-gated stdio server like adp-whatsapp that is the STEADY STATE at boot,
because a no-session connect can never succeed under the marker-transport law
(``tools.mcp.session_env``). ``MCPServerTask._park`` deregisters its tools, and a server that
never connected has no tool names for the on-demand parked revival
(``manager.try_revive_parked_tool``) to match, so no session's toolset carries anything for the
entry and a chat cannot request the very session-stamped reconnect that would wake it.

The affordance — ``mcp__<server>__reconnect``, registered whenever an enabled server parks and
withdrawn when it serves again — needs no manifest. Calling it performs the session-stamped wake
(``runtime._wake_if_disconnected_and_wait`` stamps the CALLING session's env refs onto the server)
and waits, bounded, for readiness: the first calling session pays the server's warm-up
(``connect_timeout + 30``, the lazy-connect precedent). Verdicts are honest: auth and permanent
parks report WITHOUT waking (an unattended OAuth flow from a chat turn, or a re-spawn of a
deterministically dead endpoint, would be wrong); a refused or still-warming reconnect names the
park reason, the child's stderr tail and when to retry. Unattended behavior is untouched: the
parked self-probe still transports no marker.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from tools.mcp import handlers as _registration
from tools.mcp import models as _models
from tools.mcp import runtime as _runtime
from tools.mcp import transport as _transport
from tools.mcp.models import get_runtime_store, mcp_server_enabled
from tools.mcp.schema import mcp_prefixed_tool_name
from tools.registry import tool_error

logger = logging.getLogger(__name__)
_store = get_runtime_store()

# The grace added to the entry's connect_timeout for a wake wait — the same budget a first-use
# lazy connect gets (connect_timeout + 30).
WAKE_GRACE_SECONDS = 30.0


def wake_budget_for(config: Optional[dict]) -> float:
    """Seconds one session-scoped wake may block waiting for readiness: the entry's
    ``connect_timeout`` plus the lazy-connect grace (a slow-warm server's first call after a
    park pays its real bring-up time, never a hardcoded guess)."""
    try:
        connect_timeout = float((config or {}).get("connect_timeout", _models._DEFAULT_CONNECT_TIMEOUT))
    except (TypeError, ValueError):
        connect_timeout = float(_models._DEFAULT_CONNECT_TIMEOUT)
    return connect_timeout + WAKE_GRACE_SECONDS


def affordance_name(server_name: str) -> str:
    """Registry name of the reconnect affordance: the server's own tool-name transform applied
    to the fixed tool ``reconnect`` (``mcp__<server>__reconnect``)."""
    return mcp_prefixed_tool_name(server_name, "reconnect")


def _server_for(server_name: str) -> Optional[Any]:
    with _store.lock:
        return _store.servers.get(_models._resolve_server_key(server_name))


def _verdict_error(message: str, **extra) -> str:
    return tool_error(message, **extra)


def _park_error_text(server: Any, server_name: str) -> str:
    """The last recorded connect error / park reason for *server*, single-line."""
    with _store.lock:
        text = _store.connect_errors.get(_models._resolve_server_key(server_name))
    reason = getattr(server, "_park_reason", None) or ""
    return str(text or reason or "connection unavailable").strip()


def _refusal_details(server_name: str) -> str:
    """Operator-facing child stderr tail for a connect failure (#125300 discipline)."""
    tail = _transport._tail_server_stderr(server_name)
    return "\n" + "\n".join(f"    {line}" for line in tail.splitlines()) if tail else ""


def _disabled(server: Any) -> bool:
    """The entry this task runs was disabled: its own config says so, or ``mcp_servers`` on disk
    carries it disabled. An entry ABSENT from disk is not a refusal — session-local editor servers
    and plugin-portable servers never live there, and a removed profile entry is shut down by the
    reconcile (no task, or a done task, is answered elsewhere)."""
    if not mcp_server_enabled(getattr(server, "_config", None) or {}):
        return True
    entry = (_transport._load_mcp_config() or {}).get(server.name)
    return entry is not None and not mcp_server_enabled(entry)


def _fast_verdict(server: Any, server_name: str) -> Optional[str]:
    """The verdicts that never wake: an auth park, a permanent park, a disabled entry."""
    if isinstance(getattr(server, "_auth_park", None), tuple) or isinstance(
            getattr(server, "_header_auth_park", None), str):
        return _verdict_error(
            f"MCP server '{server_name}' is parked on an authentication failure and was NOT re-woken "
            f"from this call. Re-authenticate with `hermes mcp login {server_name}`, then call "
            f"{affordance_name(server_name)} again.", server=server_name, needs_reauth=True)
    park_reason = getattr(server, "_park_reason", None) or ""
    if "permanent" in park_reason:
        return _verdict_error(
            f"MCP server '{server_name}' is parked with a permanent error and was NOT re-spawned "
            f"from this call (park reason: {park_reason}; last error: {_park_error_text(server, server_name)}"
            f"{_refusal_details(server_name)}). Fix the server's configuration/endpoint, then refresh "
            f"with `hermes mcp refresh {server_name}`.", server=server_name)
    if _disabled(server):
        return _verdict_error(
            f"MCP server '{server_name}' is no longer enabled in mcp_servers; its parked surface is gone. "
            f"Re-enable the entry and refresh with `hermes mcp refresh {server_name}`.", server=server_name)
    return None


def _make_affordance_handler(server_name: str) -> Callable[..., str]:
    """Handler for ``mcp__<server>__reconnect``: the session-stamped wake plus the honest verdict."""

    def _reconnect(args: dict, **_kwargs) -> str:
        server = _server_for(server_name)
        if server is None:
            return _verdict_error(
                f"MCP server '{server_name}' has no connection task in this process; nothing to "
                f"reconnect. Refresh it with `hermes mcp refresh {server_name}`.", server=server_name)
        if (refusal := _fast_verdict(server, server_name)) is not None:
            return refusal
        budget = wake_budget_for(getattr(server, "_config", None))
        if _runtime._wake_if_disconnected_and_wait(
                server_name, server, op_description="reconnect affordance", timeout=budget, stop_on_failure=True):
            tools = sorted(getattr(server, "_registered_tool_names", None) or [])
            surface = ", ".join(tools) if tools else "(none registered yet)"
            return (f"MCP server '{server_name}' is connected and ready. Callable tools: {surface}. "
                    f"Call them directly (this reconnect tool goes away while the server is live).")
        if (refusal := _fast_verdict(server, server_name)) is not None:
            return refusal
        retry_after = round(budget)
        if getattr(server, "_in_connect_attempt", False) is True:
            # The revival is still in flight (a slow-warm server's readiness legitimately outlives
            # the budget). NOT a breaker strike — the server is progressing, not failing.
            return _verdict_error(
                f"MCP server '{server_name}' is reconnecting with this session's context and has not become "
                f"ready within the ~{retry_after}s wake budget (slow warm-up: the reconnect continues in the "
                f"background). Do NOT hammer this tool — call it again (or the server's tools) after "
                f"~{retry_after}s.", server=server_name, retry=retry_after)
        _models._bump_server_error(server_name)
        return _verdict_error(
            f"MCP server '{server_name}' refused the session-scoped reconnect (last error: "
            f"{_park_error_text(server, server_name)}{_refusal_details(server_name)}). The reconnect "
            f"attempt failed — often the child's class gate denied THIS session's marker (see the stderr "
            f"tail above). You may retry after ~{retry_after}s or ask the user to check the server.",
            server=server_name, retry=retry_after)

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


def affordance_candidate(server_name: str, config: dict) -> _registration._Candidate:
    """The candidate for the reconnect affordance, registered as a generated utility so the
    native-wins collision law of ``_resolve_name_collisions`` covers a real ``reconnect`` tool."""
    schema = {
        "name": affordance_name(server_name),
        "description": _affordance_description(server_name, wake_budget_for(config)),
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    }
    return _registration._Candidate(
        schema["name"], f"{_registration._UTILITY_ORIGIN_PREFIX}'reconnect (parked surface)'", schema,
        _make_affordance_handler(server_name))


def _make_parked_surface_check_fn(server_name: str) -> Callable[[], bool]:
    """Offerable while the server is parked-with-surface or live (the plain connection check would
    hide the affordance the moment the client parks)."""

    def _check() -> bool:
        server = _server_for(server_name)
        return server is not None and (
            server.session is not None or bool(getattr(server, "_parked_surface_names", None)))

    return _check


def register_parked_surface(server: Any) -> None:
    """Publish the reconnect affordance for a parked, enabled *server* (called from ``_park``)."""
    config = getattr(server, "_config", None) or {}
    if not mcp_server_enabled(config) or server.session is not None:
        deregister_parked_surface(server)
        return
    # The surface's lifetime is the RUN TASK's: a park outside ``run()`` has no run-loop exit to
    # withdraw it, so it registers only when a run task owns the park.
    if getattr(server, "_task", None) is None:
        return
    name = server.name
    key = _registration._server_key_for_task(server)
    registered = _registration._register_candidates(
        name, _registration._resolve_name_collisions(name, [affordance_candidate(name, config)]),
        check_fn=_make_parked_surface_check_fn(name), scope=lambda: _models._server_registry_scope(key),
        lazy=True, key=key, execution_timeout=wake_budget_for(config))
    server._parked_surface_names = list(registered)
    if registered:
        logger.info("MCP server '%s': parked (enabled) — surfaced the reconnect affordance for sessions", name)


def deregister_parked_surface(server: Any) -> None:
    """Withdraw the affordance (revival, shutdown, disable). A revival that re-registered the same
    name as a LIVE tool owns it now: only surface-owned names are dropped."""
    live_names = set(getattr(server, "_registered_tool_names", None) or [])
    for tool_name in list(getattr(server, "_parked_surface_names", None) or []):
        if tool_name not in live_names:
            _registration._deregister_mcp_tool_all_scopes(server, tool_name)
    server._parked_surface_names = []


def parked_server_directions(unknown_name: str) -> str:
    """Directional hint for a ``tool_call`` naming an unknown tool that plausibly belongs to an
    enabled-but-parked server: the fast local rejection must not dead-end the model on a server
    the user enabled — it names the parked entry's reconnect affordance instead. Matched when the
    name parses as an MCP-catalog shape whose server component names the entry, or when the name
    shares the entry's identifying token (``whatsapp`` for ``adp-whatsapp``). ``""`` for none."""
    with _store.lock:
        parked = sorted({server.name for server in _store.servers.values()
                         if getattr(server, "_parked_surface_names", None) and server.session is None})
    lowered = unknown_name.strip().lower()
    name_tokens = lowered.replace("-", "_").split("_")
    directions = []
    for server_name in parked:
        token = server_name.lower().replace("-", "_")
        shaped_match = lowered.startswith(f"mcp__{token}__") or f"__{token}__" in f"{lowered}__"
        last_token = token.strip("_").split("_")[-1] if token.strip("_") else ""
        if shaped_match or (last_token and last_token in name_tokens):
            directions.append(
                f"MCP server '{server_name}' is enabled but its connection is parked; its reconnect "
                f"affordance is callable — call {affordance_name(server_name)} to reconnect it first.")
    return " · ".join(directions)

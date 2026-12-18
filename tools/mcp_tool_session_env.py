"""Session-scoped env transport for MCP stdio spawns: the serving session's session source.

Under the one-gateway-per-host law the GATEWAY is the MCP client — it serves many sessions and
carries no session source of its own.  The serving session's value lives in per-turn ContextVars
(``gateway.session_context``) that do not cross to the MCP loop thread owning the spawn
(``tools/mcp_tool_loop`` schedules connects with ``run_coroutine_threadsafe``, whose task copies
the LOOP thread's context), so an entry env member like ``ADPWA_SESSION_KIND:
${HERMES_SESSION_SOURCE}`` rendered unset, was dropped as an ``unset_ref`` and every
gateway-spawned child failed its class gate (``marker=None`` → CLASS-DENY, t_d34b69b2).

The transport carries the marker in two hops, both read from the context that requests the spawn:

1.  A connect scheduled through :func:`tools.mcp_tool_loop._run_on_mcp_loop` is wrapped so the
    loop task stamps :func:`session_source_snapshot` of the CALLING context; the connect task and
    every task it ``ensure_future``'s (the run task included) inherit the stamp, so a connect a
    serving session triggered spawns its children with THAT session's source.
2.  A reconnect wake of an already-running server task (a chat tool call asking a parked
    transport to rebuild) cannot reach the run task's frozen context, so
    :func:`stamp_wake_session_env` hands the snapshot to the server object and the next
    transport build reads it from there.

A context that binds no session (gateway boot discovery, the reconcile chore, a detached probe)
transports nothing: the member keeps its literal placeholder, stays ``unset_ref`` and is dropped
— the child sees no marker and fails closed, exactly as before.  No fallback value is ever
invented here.
"""
from __future__ import annotations

import logging
from contextvars import ContextVar
from typing import Any, Optional

logger = logging.getLogger(__name__)

# The serving-session env refs a session-triggered connect must stamp into its children.  Set
# INSIDE the coroutine scheduled onto the MCP loop (task-local: the connect task and every task
# it ensure_futures inherit it), read once by ``_connect_server`` into the server's handoff
# field.  ``None`` = no serving session bound when the connect was requested (fail-closed).
_SPAWN_SESSION_ENV: ContextVar[Optional[dict]] = ContextVar("_MCP_SPAWN_SESSION_ENV", default=None)

# The one session var the marker transport carries: the entry's env member references it by name.
SESSION_SOURCE_VAR = "HERMES_SESSION_SOURCE"


def session_source_snapshot() -> Optional[dict]:
    """``{'HERMES_SESSION_SOURCE': <bound source>}`` when the CALLING context serves a session
    that bound a source, ``None`` when no session is bound here.  Reads the bound ContextVar
    only — never ``os.environ`` (a process env value would be an invented fallback: boot
    discovery, cron and reconcile must keep the marker unset).  A bound-but-empty source is a
    real snapshot (``""``): the child's class gate denies it, which is the fail-closed outcome
    the closed kind→class table already gives every non-eligible source."""
    from gateway.session_context import bound_session_source

    source = bound_session_source()
    return None if source is None else {SESSION_SOURCE_VAR: source}


def wrap_coro_with_spawn_env(coro):
    """A coroutine that first stamps the CALLING context's serving-session env refs into the
    task that will run it, then awaits *coro*.  A no-session context wraps untouched (the
    scheduled task carries ``None`` — the spawn seam stays fail-closed)."""
    snapshot = session_source_snapshot()
    if snapshot is None:
        return coro

    async def _stamped():
        _SPAWN_SESSION_ENV.set(snapshot)
        return await coro

    return _stamped()


def current_spawn_env() -> Optional[dict]:
    """The session env refs stamped into THIS loop task, ``None`` when none were."""
    return _SPAWN_SESSION_ENV.get()


def stamp_wake_session_env(server: Any) -> None:
    """A reconnect wake from the CALLING context: hand *server* the caller's serving-session env
    refs so its next transport build spawns with THIS session's source.  A waker that binds no
    session (an OAuth re-auth revival, a health probe) stamps ``None`` — the revival stays
    fail-closed rather than reusing a stale session's marker."""
    snapshot = session_source_snapshot()
    try:
        server._session_spawn_env = snapshot
    except Exception:  # pragma: no cover — a bare object without the slot: nothing to stamp
        # Logged, not silent, so a stamp that unexpectedly fails on a real server surfaces.
        logger.debug("wake stamp skipped for %r", server, exc_info=True)

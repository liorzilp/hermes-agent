"""The serving turn's session-env binding: what a gateway turn binds, clears, and scopes.

Split out of ``GatewayRunner`` so the facade only delegates (``gateway/AGENTS.md`` § Shape:
``run.py`` is the facade; session topics live in ``session*.py``). :func:`set_session_env`
computes the identity and capability labels the turn binds — the platform, the serving
LOCAL chat's creation surface (:func:`gateway.session_local.local_session_surface`), the
route ids, and the async-delivery and history-delivery declarations — and binds them
through ``gateway.session_context.set_session_vars``; :func:`clear_session_env` restores
the pre-handler state; :func:`session_env_scope` binds for one block (plugin command
dispatch, session re-mints). Everything here is contextvars, not os.environ, so
concurrent messages cannot overwrite each other's routing identity.
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any

from gateway.session import SessionContext


def set_session_env(runner: Any, context: SessionContext) -> list:
    """Set session context variables for *runner*'s serving turn; returns reset tokens for
    ``clear_session_env`` in a ``finally``."""
    from gateway.session_api_turn import api_session_vars
    from gateway.session_context import set_session_vars
    from gateway.session_detached import session_env_source
    from gateway.session_local import local_session_surface

    source = session_env_source(runner, context.source)
    # Can async tools wake a later turn here? Default True (CLI/unknown); api_server declares False.
    adapter = (getattr(runner, "adapters", None) or {}).get(source.platform)
    async_delivery = getattr(adapter, "supports_async_delivery", True)
    # #98619: an admitted API turn carries its session-id provenance; other platforms leave it unset.
    history_delivery = api_session_vars().get("session_history_delivery")
    return set_session_vars(
        platform=source.platform.value,
        # The serving LOCAL chat's creation surface ('cli', 'desktop', ...): the receipt's
        # label, so the session-env bridge carries the kind the class rosters admit rather
        # than the never-set, platform-fallback 'local' (t_7473c26b).
        source=local_session_surface(runner, source),
        chat_id=source.chat_id,
        chat_type=str(source.chat_type) if source.chat_type else "",
        chat_name=source.chat_name or "",
        thread_id=str(source.thread_id) if source.thread_id else "",
        user_id=str(source.user_id) if source.user_id else "",
        user_id_alt=str(source.user_id_alt) if source.user_id_alt else "",
        user_name=str(source.user_name) if source.user_name else "",
        actor_id=context.actor_user_id, actor_name=context.actor_user_name, turn_event=context.turn_event,  # None: route user
        scope_id=str(getattr(source, "scope_id", "") or ""),
        parent_chat_id=str(getattr(source, "parent_chat_id", "") or ""),
        session_key=context.session_key,
        # A cached agent binds HERMES_SESSION_ID only on the turn that built it; every later turn
        # (and a command it yields to the background) must still see its own session.
        session_id=context.session_id or "",
        message_id=str(source.message_id) if source.message_id else "",
        profile=getattr(source, "profile", "") or "",
        async_delivery=async_delivery, cron_session="", session_history_delivery=history_delivery)


def clear_session_env(tokens: list) -> None:
    """Restore session context variables to their pre-handler values."""
    from gateway.session_context import clear_session_vars

    clear_session_vars(tokens)


@contextmanager
def session_env_scope(runner: Any, context: SessionContext):
    """Bind session context variables for the duration of the block, e.g. a plugin command
    handler invoked outside the normal agent-turn path (:func:`set_session_env` is otherwise
    only reached there). Always cleared on exit, including on exception."""
    tokens = set_session_env(runner, context)
    try:
        yield
    finally:
        clear_session_env(tokens)

"""The serving scope presents the served session's kind at the spawn boundary (t_ff52faa8).

Measured red (2026-12-04, mcp-stderr.log line 1156): a served CLI-attach chat's MCP spawn
crossed the c7 launch shim with ``marker=None`` — CLASS-DENY — although the session's
creation receipt carried ``source: 'cli'`` (``gateway.local_policy.v1:<sid>``,
``state_meta``), the engine-parented pair derived fine, and the Dec-2 build's serving turn
had presented ``marker='cli'`` on the same route. Root cause: the session-scoped marker
transport (t_d34b69b2) stamps the child env from the CONNECT-SCHEDULING context; the
drain-scope cells a served session's spawn rides OUTSIDE the Local rail's turn bind (the
agent-build discovery before prepare binds, the parked revivals the executing task
fathers) scheduled with NO bound session, fail-closed, every time.

``gateway.session_ingress.bind_served_source_marker`` binds the created surface the drain
is serving — the same receipt value ``GatewayRunner._set_session_env`` binds on the Local
rail (t_7473c26b) — as a restoring token the drain's ``finally`` resets. Contract under
test: the receipt's surface is what the transport snapshots from the bound token; the
fail-closed faces (a non-LOCAL platform, an adopted/unreceipted chat, a non-surface label)
bind nothing, exactly as before; and the token restores without engaging the
``set_session_vars`` session-context latch (the rail's own bind semantics are untouched).

The pair face (the dashboard-hosted variant's ``pair=NO DATA``) is pinned by
``tui_gateway.host_supervisor.pin_compute_host_pair``: an inherit-missing chain gains the
home the supervisor already demands of the child's hello; a carried home is untouched.
"""
from types import SimpleNamespace

import pytest

_CONFIG = 'platform_toolsets: {cli: []}\nmodel: {provider: custom, default: m, base_url: http://x.invalid/v1}\n'


def _home(tmp_path, config=_CONFIG):
    home = tmp_path / 'home'
    home.mkdir()
    (home / 'config.yaml').write_text(config)
    return home


async def _owner(home, monkeypatch):
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_controls import AuthorityConnection
    monkeypatch.setattr(run, '_hermes_home', home)
    monkeypatch.setenv('HERMES_HOME', str(home))
    store = SessionStore(home / 'sessions', GatewayConfig())
    runner = SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={}, _draining=False,
                             _cached_agent_for=lambda route: None, _adapter_for_source=lambda source: None,
                             _evict_cached_agent=lambda route: None)
    owner = await initialize_session_authority(runner, profile_id=str(home), instance_id='fixture')
    return owner, AuthorityConnection(owner, object(), {'user_id': 'owner'})


def _cleanup(owner, connection=None):
    from persistence_assembly import close_stores_under
    close_stores_under(owner.persistence.scope.profile_dir)


def _create(owner, connection, home, request_id, source):
    from gateway.session_local import create_local_session
    return create_local_session(owner, connection.actor,
                                {'request_id': request_id, 'source': source, 'cwd': str(home), 'toolsets': []},
                                client_local=True)


def _drain_runner(owner):
    return SimpleNamespace(adapters={}, session_authority=owner)


@pytest.mark.asyncio
async def test_the_drain_scope_snapshots_the_receipt_surface(tmp_path, monkeypatch):
    """A served local session's drain scope carries its receipt kind into the transport."""
    from gateway.config import Platform
    from gateway.session import SessionSource
    home = _home(tmp_path)
    owner, connection = await _owner(home, monkeypatch)
    try:
        ref = _create(owner, connection, home, request_id='serving-scope-1', source='cli')
        live_source = SessionSource(platform=Platform.LOCAL, chat_id=ref.session_id,
                                    user_id='uid:501', chat_type='dm')
        from gateway.session_ingress import bind_served_source_marker
        assert owner.runner is not None  # production authorities carry their runner
        var, token = bind_served_source_marker(owner, live_source)
        try:
            from tools.mcp_tool_session_env import session_source_snapshot
            assert var is not None and token is not None
            assert session_source_snapshot() == {'HERMES_SESSION_SOURCE': 'cli'}
        finally:
            if var is not None and token is not None:
                var.reset(token)
        # Restored: an unbound scope after the token reset fails closed again.
        from tools.mcp_tool_session_env import session_source_snapshot
        assert session_source_snapshot() is None
    finally:
        _cleanup(owner, connection)


@pytest.mark.asyncio
async def test_a_non_local_or_unreceipted_scope_binds_nothing(tmp_path, monkeypatch):
    """Boot/cron/probe semantics survive: only a receipted LOCAL serving scope binds."""
    from gateway.config import Platform
    from gateway.session import SessionSource
    home = _home(tmp_path)
    owner, connection = await _owner(home, monkeypatch)
    try:
        ref = _create(owner, connection, home, request_id='serving-scope-2', source='cli')
        from gateway.session_ingress import bind_served_source_marker

        # A Telegram-source turn: never the drain's marker business (its own rail binds).
        tg = SessionSource(platform=Platform.TELEGRAM, chat_id='148', user_id='u', chat_type='dm')
        assert bind_served_source_marker(owner, tg) == (None, None)

        # A local SOURCE whose chat id is not a local session id (adopted/pre-authority):
        # the bridge keeps its bound-empty fail-closed — no token at all.
        adopted = SessionSource(platform=Platform.LOCAL, chat_id='foreign-chat',
                                user_id='uid:501', chat_type='dm')
        assert bind_served_source_marker(owner, adopted) == (None, None)
    finally:
        _cleanup(owner, connection)


def test_the_compute_host_pair_pin():
    """The dashboard-hosted variant's pair: the exec env carries the expected home."""
    from tui_gateway.host_supervisor import pin_compute_host_pair
    assert pin_compute_host_pair({}, '/some/home')['HERMES_HOME'] == '/some/home'
    assert pin_compute_host_pair({'HERMES_HOME': '/kept'}, '/other')['HERMES_HOME'] == '/kept'
    assert pin_compute_host_pair({}, None) == {}

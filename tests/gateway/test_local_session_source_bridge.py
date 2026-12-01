"""The local session's creation surface rides the session-env bridge (t_7473c26b).

Run 435 §4 (adp-whatsapp t_3bb7220f, attachment 108): two wrapper chats ran the IDENTICAL
``chat --source cli -Q --oneshot`` command yet read as different session kinds — one turn
bridged ``HERMES_SESSION_SOURCE``, the other's did not. Root cause: the gateway's turn
binding (``GatewayRunner._set_session_env``) never bound a source at all, so every
platform's serving turn read ``HERMES_SESSION_SOURCE`` as bound-empty and
``session_source_for()`` collapsed to the platform name — a chat hosted by the local
transport presented 'local' (or '') where its creation surface was 'cli'.

The session ROW's ``source`` column is a storage label (``STORED_AS_LOCAL`` folds every
interactive creation label to 'local' on peer refresh) and can never serve as the kind:
the truthful per-session value is the creation receipt's label, normalized by
``created_surface`` (``gui`` -> ``desktop``; ``tool``/``oneshot`` keep their own denied
labels). These tests pin the bridge contract: a local chat's serving turn binds its
creation surface, the marker transport (``tools/mcp_tool_session_env``) snapshots it, and
every unreadable, adopted or non-local case stays bound-empty (fail-closed, as before).
"""
from types import SimpleNamespace
from typing import Any, cast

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


def _cleanup(owner, connection):
    from persistence_assembly import close_stores_under
    close_stores_under(owner.persistence.scope.profile_dir)


def _create(owner, connection, home, request_id, source):
    from gateway.session_local import create_local_session
    return create_local_session(owner, connection.actor,
                                {'request_id': request_id, 'source': source, 'cwd': str(home), 'toolsets': []},
                                client_local=True)


def _turn_runner(owner):
    """A runner stub whose active authority is *owner* (what ``_set_session_env`` reads)."""
    return SimpleNamespace(adapters={}, session_authority=owner)


def _bind_local_turn(owner, ref, platform='local'):
    """Run the production turn binding for *ref*'s session; returns the reset tokens."""
    from gateway.config import GatewayConfig, Platform
    from gateway.run import GatewayRunner
    from gateway.session import SessionSource, build_session_context
    source = SessionSource(platform=Platform(platform), chat_id=ref.session_id,
                           user_id='uid:501', chat_type='dm')
    context = build_session_context(source, GatewayConfig())
    return GatewayRunner._set_session_env(cast(Any, _turn_runner(owner)), context)


def _clear(tokens):
    from gateway.session_context import clear_session_vars
    clear_session_vars(tokens)


@pytest.mark.asyncio
async def test_cli_chat_binds_its_creation_surface(tmp_path, monkeypatch):
    home = _home(tmp_path)
    owner, connection = await _owner(home, monkeypatch)
    try:
        ref = _create(owner, connection, home, request_id='bridge-cli-1', source='cli')
        tokens = _bind_local_turn(owner, ref)
        try:
            from gateway.session_context import get_session_env
            assert get_session_env('HERMES_SESSION_SOURCE') == 'cli'
        finally:
            _clear(tokens)
    finally:
        _cleanup(owner, connection)


@pytest.mark.asyncio
async def test_the_marker_snapshot_carries_the_surface(tmp_path, monkeypatch):
    home = _home(tmp_path)
    owner, connection = await _owner(home, monkeypatch)
    try:
        ref = _create(owner, connection, home, request_id='bridge-cli-2', source='cli')
        tokens = _bind_local_turn(owner, ref)
        try:
            from tools.mcp_tool_session_env import session_source_snapshot
            assert session_source_snapshot() == {'HERMES_SESSION_SOURCE': 'cli'}
        finally:
            _clear(tokens)
    finally:
        _cleanup(owner, connection)


@pytest.mark.asyncio
async def test_session_source_resolves_cli_for_a_local_chat_turn(tmp_path, monkeypatch):
    home = _home(tmp_path)
    owner, connection = await _owner(home, monkeypatch)
    try:
        ref = _create(owner, connection, home, request_id='bridge-cli-3', source='cli')
        tokens = _bind_local_turn(owner, ref)
        try:
            from agent.session_source import session_source_for
            assert session_source_for('local') == 'cli'
        finally:
            _clear(tokens)
    finally:
        _cleanup(owner, connection)


@pytest.mark.asyncio
async def test_gui_labels_spell_desktop(tmp_path, monkeypatch):
    home = _home(tmp_path)
    owner, connection = await _owner(home, monkeypatch)
    try:
        ref = _create(owner, connection, home, request_id='bridge-gui-1', source='gui')
        tokens = _bind_local_turn(owner, ref)
        try:
            from gateway.session_context import get_session_env
            assert get_session_env('HERMES_SESSION_SOURCE') == 'desktop'
        finally:
            _clear(tokens)
    finally:
        _cleanup(owner, connection)


@pytest.mark.asyncio
async def test_oneshot_keeps_its_denied_label(tmp_path, monkeypatch):
    home = _home(tmp_path)
    owner, connection = await _owner(home, monkeypatch)
    try:
        ref = _create(owner, connection, home, request_id='bridge-oneshot-1', source='oneshot')
        tokens = _bind_local_turn(owner, ref)
        try:
            from gateway.session_context import get_session_env
            # Not folded to a surface: the class roster nulls 'oneshot' on purpose (a finite
            # run is not an interactive-owner conversation); the bridge stays truthful.
            assert get_session_env('HERMES_SESSION_SOURCE') == 'oneshot'
        finally:
            _clear(tokens)
    finally:
        _cleanup(owner, connection)


@pytest.mark.asyncio
async def test_unreadable_session_binds_empty_fail_closed(tmp_path, monkeypatch):
    home = _home(tmp_path)
    owner, connection = await _owner(home, monkeypatch)
    try:
        ghost = SimpleNamespace(session_id='local-' + 'ab' * 32)
        tokens = _bind_local_turn(owner, ghost)
        try:
            from gateway.session_context import get_session_env
            from tools.mcp_tool_session_env import session_source_snapshot
            assert get_session_env('HERMES_SESSION_SOURCE') == ''
            assert session_source_snapshot() == {'HERMES_SESSION_SOURCE': ''}
        finally:
            _clear(tokens)
    finally:
        _cleanup(owner, connection)


@pytest.mark.asyncio
async def test_non_local_platforms_stay_unsourced(tmp_path, monkeypatch):
    home = _home(tmp_path)
    owner, connection = await _owner(home, monkeypatch)
    try:
        telegram = SimpleNamespace(session_id='telegram-chat-row')
        tokens = _bind_local_turn(owner, telegram, platform='telegram')
        try:
            from agent.session_source import session_source_for
            from gateway.session_context import get_session_env
            assert get_session_env('HERMES_SESSION_SOURCE') == ''
            assert session_source_for('telegram') == 'telegram'
        finally:
            _clear(tokens)
    finally:
        _cleanup(owner, connection)

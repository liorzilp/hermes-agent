"""Hot API turn routes must not touch state.db on the event-loop thread (#145999).

The 2026-11-19 stall class: at fleet peak the API loop froze 4-30 s because sync
SQLite reads ran inline on the loop — the admission drive's between-step reads, the
turn observer's status snapshot, the authority pump's pending-list read, and the
pending-publish continuation's snapshot gather. This is the mechanical guard the
audit (``docs/audit/onloop-state-db-access-2026-11-19.md``) obligates: the store
holder's two storage choke points (``StoreHolder._read_ctx`` / ``_execute_write``,
every read and write through ``SessionDB`` or a backend repository) raise/record
when used from the thread running the loop, and the hot routes run under that
patch. The guard module (``hermes_state_loop_guard``) is the single oracle for the
M1 law: every state.db storage door executes off the event-loop thread.

RED (pre-conversion): each flow's census records the doors the unconverted engine
still opens on the loop — the recorded t1-live refusal (the M2 card's conversion
census; the suite is the gate M2 must turn green, exactly as the 2026-11-19
interruption note recorded "2 of 3 failing (guard fires on the not-yet-converted
_publish_pending gather)"). GREEN (post-conversion): every storage call those
routes make is a worker step or a ``to_thread`` hop, the flow completes and each
census stays empty.

The suite drives whichever shape each continuation has, so it is the standing
oracle across the conversion: the fourth flow (OQ-2) calls
``_publish_pending`` directly — the sync continuation today, the async
``asyncio.to_thread`` split after M2 — and awaits it when it is a coroutine.
"""
import asyncio
import os

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

# Collection-time import: a drain task that first imports gateway.run mid-test reads the
# real payload manifest from ~/.hermes (the repo sits inside the payload home) and the
# home-I/O test guard kills the drain. Importing here makes that import a cache hit.
# (The import itself is the fixture: deliberately unreferenced below.)
from gateway import run

KEY = 'onloop-sqlite-guard-key-long-enough'
AUTH = {'Authorization': 'Bearer ' + KEY}


@pytest.fixture
def loop_guard():
    """Arm the M1 oracle: the committed store loop guard (``hermes_state_loop_guard``)
    recording every state.db storage door opened on the event-loop thread.

    ``raise`` mode is the production teeth (``gateway.sessiondb_loop_guard: raise`` in
    config.yaml); the suite asserts the same census deterministically — including doors
    a drain task would otherwise swallow — by clearing the census before each measured
    leg and asserting it stayed empty after. Each flow drives its route and fails with
    the door's caller site the moment the engine opens one on the loop.
    """
    import hermes_state_loop_guard as guard
    guard.install('record')
    guard.clear()
    try:
        yield guard
    finally:
        guard.uninstall()


def _loop_sites(guard):
    """The census as ``kind@module:function`` caller sites (deduplicated)."""
    root = os.path.dirname(os.path.abspath(guard.__file__)) + os.sep
    sites = set()
    for record in guard.recorded():
        path = record['site'].rsplit(':', 1)[0].removeprefix(root)
        sites.add(f"{record['kind']}@{path}:{record['function']}")
    return sorted(sites)


@pytest.mark.asyncio
async def test_chat_admission_and_turn_settlement_never_touch_sqlite_on_the_loop(
        api, owner, monkeypatch, loop_guard):
    """One chat turn through the real HTTP door, admitted, executed and settled with
    the guard armed: the request must complete 200 and the census must stay empty."""
    from gateway.platforms import api_server_runs

    async def handle(event):
        from gateway.session_results import execution_result
        execution_result.get()['result'] = {'final_response': 'ok', 'messages': []}
        return 'ok'

    async def no_execution(*args, **kwargs):
        pass
    owner.runner._handle_message = handle
    monkeypatch.setattr(api_server_runs, '_execute_run', no_execution)
    api._api_key = KEY
    app = web.Application()
    app.router.add_post('/v1/chat/completions', api._handle_chat_completions)
    async with TestClient(TestServer(app)) as client:
        loop_guard.clear()
        response = await client.post(
            '/v1/chat/completions',
            json={'messages': [{'role': 'user', 'content': 'hi'}]}, headers=AUTH)
        body = await response.text()
        assert response.status == 200, body
    sites = _loop_sites(loop_guard)
    assert not sites, f"state.db was touched on the event loop thread: {sites}"


@pytest.mark.asyncio
async def test_a_replayed_terminal_turn_reads_its_result_off_the_loop(api, owner, loop_guard):
    """The settle/replay arm of the observer (``observe_api_turn`` -> terminal row)
    reads the stored result off the loop; the pre-fix inline read tripped here."""
    from gateway.session_api import run_steps_off_loop
    from gateway.session_api_turn import admit_api_steps, observe_api_turn
    from gateway.session_authority import admission_row
    from gateway.session_results import finish_result
    from tests.fixtures.storage_seed import seed_session

    seed_session(owner.persistence, 'live', 'api_server')
    admitted = await run_steps_off_loop(
        owner, admit_api_steps(api, session_id='live', user_message='q',
                               conversation_history=[], request_id='r1'))
    authority, _ref, _row = admitted[:3]
    claim = admission_row(authority.persistence.admissions.claim(epoch=authority.epoch, session_id='live'))
    finish_result(authority.persistence, epoch=authority.epoch, row=claim,
                  response='the reply', outcome='completed')

    loop_guard.clear()
    result, _usage = await observe_api_turn(admitted, stream_delta_callback=lambda _t: None)
    assert result['final_response'] == 'the reply'
    sites = _loop_sites(loop_guard)
    assert not sites, f"state.db was touched on the event loop thread: {sites}"


@pytest.mark.asyncio
async def test_the_authority_claim_pump_reads_off_the_loop(api, owner, loop_guard):
    """``_claim_next``'s pending-list read (and the refusal arm's re-read) run in the
    pump task on the owner loop; under the guard they must stay silent."""
    from gateway.session_api_turn import admit_api_steps
    from gateway.session_api import run_steps_off_loop
    from gateway.session_contract import SessionRef
    from tests.fixtures.storage_seed import seed_session

    seed_session(owner.persistence, 'live', 'api_server')
    # A second admission leaves the FIFO queued behind nothing: the pump's claim path
    # reads the pending list. Drive it on the loop with the guard armed.
    await run_steps_off_loop(
        owner, admit_api_steps(api, session_id='live', user_message='q',
                               conversation_history=[], request_id='r1'))
    await run_steps_off_loop(
        owner, admit_api_steps(api, session_id='live', user_message='q2',
                               conversation_history=[], request_id='r2'))
    loop_guard.clear()
    owner._schedule(SessionRef(owner.profile_id, 'live'))
    await asyncio.sleep(0.05)  # health: allow HX013 -- test subject: the pump's direct on-loop call is what is asserted
    sites = _loop_sites(loop_guard)
    assert not sites, f"state.db was touched on the event loop thread: {sites}"


@pytest.mark.asyncio
async def test_the_pending_publish_route_reads_its_snapshot_off_the_loop(api, owner, loop_guard):
    """The OQ-2 fourth flow: the pending-publish continuation (``_publish_pending``)
    drives a pending publication — the queued input's pending list must reach the
    event stream with the route's storage reads (``_handle``, ``pending_rows``) off the
    loop thread. The flow drives whichever shape the continuation has — the sync
    continuation today; after M2 the async split whose IO half runs via
    ``asyncio.to_thread`` — so it is the standing oracle for M2's named conversion."""
    from gateway.session_api import run_steps_off_loop
    from gateway.session_api_turn import admit_api_steps
    from gateway.session_contract import SessionRef
    from tests.fixtures.storage_seed import seed_session

    seed_session(owner.persistence, 'live', 'api_server')
    ref = SessionRef(owner.profile_id, 'live')
    await run_steps_off_loop(
        owner, admit_api_steps(api, session_id='live', user_message='q',
                               conversation_history=[], request_id='r1'))
    live = owner.sessions['live']
    frames = []
    live.event_stream.observers.add(frames.append)

    loop_guard.clear()
    publish = owner._publish_pending(ref)
    if asyncio.iscoroutine(publish):  # the M2 shape: the continuation's IO half is off-loop
        publish = await publish
    assert any(
        frame['params']['type'] == 'session.info' and any(
            pending.get('input_id') == 'r1' for pending in frame['params']['payload'].get('pending', ()))
        for frame in frames), 'the pending publication never reached the event stream'
    sites = _loop_sites(loop_guard)
    assert not sites, f"state.db was touched on the event loop thread: {sites}"

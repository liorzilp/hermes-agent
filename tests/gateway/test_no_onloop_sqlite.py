"""Hot API turn routes never WRITE state.db on the event-loop thread (#145999).

The 2026-11-19 stall class: at fleet peak the API loop froze 4-30 s behind SQLite calls on the
loop thread. Upstream's fix is the contract this suite guards: every write an API admission,
settlement or claim makes runs in a worker thread (``run_steps_off_loop`` ->
``tracked_write``, ``store.aio``), and no storage I/O runs under an in-memory lock
(``persistence.core.io_guard``, armed in ``raise`` mode suite-wide by ``tests/conftest.py``).
A lock-free read between steps stays on the loop by that design — admission's lookups stay one
step relative to every other API door — so the census judges writes only: a held writer is what
freezes every session, and a write on the loop is a regression of the conversion.

The guard module (``hermes_state_loop_guard``) records every storage door the store holder's
two choke points (``StoreHolder._read_ctx`` / ``_execute_write``) open from the loop thread.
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
    """Arm the store loop guard (``hermes_state_loop_guard``) recording every state.db
    storage door opened on the event-loop thread.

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


def _loop_writes(guard):
    """The census's writes as ``write@module:function`` caller sites (deduplicated)."""
    root = os.path.dirname(os.path.abspath(guard.__file__)) + os.sep
    sites = set()
    for record in guard.recorded():
        if record['kind'] != 'write':
            continue
        path = record['site'].rsplit(':', 1)[0].removeprefix(root)
        sites.add(f"{record['kind']}@{path}:{record['function']}")
    return sorted(sites)


@pytest.mark.asyncio
async def test_chat_admission_and_turn_settlement_never_write_sqlite_on_the_loop(
        api, owner, monkeypatch, loop_guard):
    """One chat turn through the real HTTP door, admitted, executed and settled with
    the guard armed: the request must complete 200 with no write on the loop."""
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
    writes = _loop_writes(loop_guard)
    assert not writes, f"state.db was written on the event loop thread: {writes}"


@pytest.mark.asyncio
async def test_the_authority_claim_pump_writes_off_the_loop(api, owner, loop_guard):
    """``_claim_next`` runs in the pump task on the owner loop: its claim stamp (the
    pump's write) must run in a worker, never on the loop thread."""
    from gateway.session_api_turn import admit_api_steps
    from gateway.session_api import run_steps_off_loop
    from gateway.session_contract import SessionRef
    from tests.fixtures.storage_seed import seed_session

    seed_session(owner.persistence, 'live', 'api_server')
    # A second admission leaves the FIFO queued: the pump's claim path reads the pending
    # list and stamps the claim. Drive it on the loop with the guard armed.
    await run_steps_off_loop(
        owner, admit_api_steps(api, session_id='live', user_message='q',
                               conversation_history=[], request_id='r1'))
    await run_steps_off_loop(
        owner, admit_api_steps(api, session_id='live', user_message='q2',
                               conversation_history=[], request_id='r2'))
    loop_guard.clear()
    owner._schedule(SessionRef(owner.profile_id, 'live'))
    await asyncio.sleep(0.05)  # health: allow HX013 -- test subject: the pump's direct on-loop call is what is asserted
    writes = _loop_writes(loop_guard)
    assert not writes, f"state.db was written on the event loop thread: {writes}"

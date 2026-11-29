"""Hot API turn routes must not touch state.db on the event loop's thread (#145999).

The 2026-11-19 stall class: at fleet peak the API loop froze 4-30 s because sync
SQLite reads ran inline on the loop — the admission drive's between-step reads, the
turn observer's status snapshot, and the authority pump's pending-list read. This is
the mechanical guard the audit (`docs/audit/onloop-state-db-access-2026-11-19.md`)
obligates: ``SessionDB``'s storage doors raise when used from the thread running the
loop, and the hot routes run under that patch.

RED (pre-fix): the admission drive executed ``declared_api_session`` /
``logical_owner`` / ``get_session`` / ``retry_terminal_admission`` on the loop, and
``observe_api_turn`` read the admission status and settled result inline — the guard
trips and the request 500s. GREEN: every storage call those routes make is a worker
step or a ``to_thread`` hop, the request completes.
"""
import asyncio
import contextlib
import threading

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

KEY = 'onloop-sqlite-guard-key-long-enough'
AUTH = {'Authorization': 'Bearer ' + KEY}


@pytest.fixture
def loop_guard(owner, monkeypatch):
    """Raise when SessionDB storage doors are used from the event loop's thread.

    The loop's thread ident is recorded from inside a coroutine (the same thread
    that drives every handler), then ``_read_ctx`` (every read) and ``_execute_write``
    (every write) are wrapped with the ident check.
    """
    from hermes_state import SessionDB

    state = {"loop_ident": None, "violations": []}
    real_read_ctx = SessionDB._read_ctx
    real_execute_write = SessionDB._execute_write

    @contextlib.contextmanager
    def guarded_read_ctx(self, *args, **kwargs):
        if state["loop_ident"] is not None and threading.get_ident() == state["loop_ident"]:
            state["violations"].append(f"read_ctx @ {threading.current_thread().name}")
            raise AssertionError("on-loop sqlite read (_read_ctx) on the event loop thread")
        with real_read_ctx(self, *args, **kwargs) as conn:
            yield conn

    def guarded_execute_write(self, *args, **kwargs):
        if state["loop_ident"] is not None and threading.get_ident() == state["loop_ident"]:
            state["violations"].append(f"execute_write @ {threading.current_thread().name}")
            raise AssertionError("on-loop sqlite write (_execute_write) on the event loop thread")
        return real_execute_write(self, *args, **kwargs)

    monkeypatch.setattr(SessionDB, "_read_ctx", guarded_read_ctx)
    monkeypatch.setattr(SessionDB, "_execute_write", guarded_execute_write)
    return state


async def _mark_loop_thread(state):
    state["loop_ident"] = threading.get_ident()


@pytest.mark.asyncio
async def test_chat_admission_and_turn_settlement_never_touch_sqlite_on_the_loop(
        api, owner, monkeypatch, loop_guard):
    """One chat turn through the real HTTP door, admitted, executed and settled with
    the guard armed: the request must complete 200 and the guard must stay silent."""
    async def handle(event):
        from gateway.session_results import execution_result
        execution_result.get()['result'] = {'final_response': 'ok', 'messages': []}
        return 'ok'

    owner.runner._handle_message = handle
    api._api_key = KEY
    app = web.Application()
    app.router.add_post('/v1/chat/completions', api._handle_chat_completions)
    async with TestClient(TestServer(app)) as client:
        await _mark_loop_thread(loop_guard)
        response = await client.post(
            '/v1/chat/completions',
            json={'messages': [{'role': 'user', 'content': 'hi'}]}, headers=AUTH)
        body = await response.text()
        assert response.status == 200, body
    assert not loop_guard["violations"], (
        f"state.db was touched on the event loop thread: {loop_guard['violations']}")


@pytest.mark.asyncio
async def test_a_replayed_terminal_turn_reads_its_result_off_the_loop(api, owner, loop_guard):
    """The settle/replay arm of the observer (``observe_api_turn`` -> terminal row)
    reads the stored result off the loop; the pre-fix inline read tripped here."""
    from gateway.session_api import run_steps_off_loop
    from gateway.session_api_turn import admit_api_steps, observe_api_turn
    from gateway.session_results import finish_result
    from hermes_state_runtime import claim_session_input

    owner.db.create_session('live', source='api_server')
    admitted = await run_steps_off_loop(
        owner, admit_api_steps(api, session_id='live', user_message='q',
                              conversation_history=[], request_id='r1'))
    authority, ref, row = admitted[:3]
    claim = claim_session_input(owner.db, epoch=owner.epoch, session_id='live')
    finish_result(owner.db, epoch=owner.epoch, row=claim,
                  response='the reply', outcome='completed')

    async def settle():
        await _mark_loop_thread(loop_guard)
        return await observe_api_turn(admitted, stream_delta_callback=lambda _t: None)

    result, _usage = await settle()
    assert result['final_response'] == 'the reply'
    assert not loop_guard["violations"], (
        f"state.db was touched on the event loop thread: {loop_guard['violations']}")


@pytest.mark.asyncio
async def test_the_authority_claim_pump_reads_off_the_loop(api, owner, loop_guard):
    """``_claim_next``'s pending-list read (and the refusal arm's re-read) run in the
    pump task on the owner loop; under the guard they must stay silent."""
    from gateway.session_api_turn import admit_api_steps
    from gateway.session_api import run_steps_off_loop
    from gateway.session_contract import SessionRef

    owner.db.create_session('live', source='api_server')
    await run_steps_off_loop(
        owner, admit_api_steps(api, session_id='live', user_message='q',
                               conversation_history=[], request_id='r1'))
    # A second admission leaves the FIFO queued behind nothing: the pump's claim path
    # reads the pending list. Drive it on the loop with the guard armed.
    await run_steps_off_loop(
        owner, admit_api_steps(api, session_id='live', user_message='q2',
                               conversation_history=[], request_id='r2'))
    await _mark_loop_thread(loop_guard)
    owner._schedule(SessionRef(owner.profile_id, 'live'))
    await asyncio.sleep(0.05)
    assert not loop_guard["violations"], (
        f"state.db was touched on the event loop thread: {loop_guard['violations']}")

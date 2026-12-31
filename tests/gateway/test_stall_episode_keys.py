"""I9 delayed-outcome episode keys (plan Rev 38 5 I9): worker receipts, session leases, cron claims.

Each class is driven through its real seam with an INJECTED failure, and the same episode key must
appear on the initiating line and on the late outcome line (the join the 24 h window relies on).
"""
import asyncio
import json
import logging
import threading
import time
from types import SimpleNamespace

import pytest


def _episode_lines(caplog, kind):
    return [r.getMessage() for r in caplog.records
            if "stall-dx episode" in r.getMessage() and f"kind={kind}" in r.getMessage()]


def _key_of(line):
    for token in line.split():
        if token.startswith("key="):
            return token[4:]
    return None


# ----------------------------------------------------------------------------------- worker receipt

def test_worker_receipt_gateway_arrived_and_receipt_share_key_on_injected_delay(monkeypatch, caplog):
    """The owner's worker.persist receipt: an injected 250 ms persist delay still joins both lines."""
    import gateway.session_worker as sw
    from gateway.stall_instruments import worker_receipt_key

    def slow_persist(**kwargs):
        time.sleep(0.25)
        return {"value": True}

    class _Aio:  # official's store.aio.call runs multi-verb steps off-loop; inline for the stub
        async def call(self, fn, /, *args, **kwargs):
            return fn(*args, **kwargs)

    store = SimpleNamespace(aio=_Aio(), worker_executions=SimpleNamespace(persist_operation=slow_persist))
    monkeypatch.setattr(sw, "authority_persistence", lambda authority: store)
    monkeypatch.setattr(sw, "_claim", lambda connection, ref, params: "claim")
    monkeypatch.setattr(sw, "_verify", lambda connection, ref, params, claim: None)
    monkeypatch.setattr("gateway.session_authorities.require_serving", lambda authority: None)
    connection = SimpleNamespace(
        authority=SimpleNamespace(profile_id="p", epoch=4, wake_after_worker=lambda sid: None),
        actor=SimpleNamespace(profile_id="p", capabilities={"worker:adopt"}, subject="u"),
    )
    params = {"profile_id": "p", "session_id": "s1", "execution_id": "e1", "generation": 1,
              "pid": 123, "birth": 1.0, "secret": "*" * 32, "epoch": 4, "sequence": 7,
              "operation": "transcript.append", "payload": {}}
    caplog.set_level(logging.INFO, logger="gateway.session_worker")

    assert asyncio.run(sw.worker_request(connection, None, params, operation="persist")) == {"value": True}

    arrived = [line for line in _episode_lines(caplog, "worker_receipt") if "phase=arrived" in line]
    receipt = [line for line in _episode_lines(caplog, "worker_receipt") if "phase=receipt" in line]
    assert len(arrived) == 1 and len(receipt) == 1
    key = worker_receipt_key(params, "persist")
    assert key == "s1|e1|7"
    assert _key_of(arrived[0]) == _key_of(receipt[0]) == key
    assert "outcome=ok" in receipt[0]
    assert float(receipt[0].split("ms=")[1].split()[0]) >= 200.0


@pytest.fixture
def stalled_owner(monkeypatch, tmp_path):
    """A real websockets owner that holds its reply: the stalled-loop receipt the worker waits for."""
    from hermes_cli import gateway_client, gateway_runtime
    import hermes_cli.gateway_runtime_discovery as discovery
    from websockets.sync.server import serve

    state = SimpleNamespace(delay=0.0, received=[])

    def handler(ws):
        for raw in ws:
            request = json.loads(raw)
            state.received.append(request)
            time.sleep(state.delay)
            try:
                ws.send(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": {"ok": True}}))
            except Exception:
                return

    with serve(handler, "127.0.0.1", 0, subprotocols=["hermes-gateway-v1"]) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        endpoint = SimpleNamespace(api_origin=f"http://127.0.0.1:{server.socket.getsockname()[1]}",
                                   control_home=None)
        monkeypatch.setattr(gateway_runtime, "discover_gateway_endpoint",
                            lambda home, timeout: SimpleNamespace(state="ready", endpoint=endpoint))
        monkeypatch.setattr(discovery, "query_identify", lambda home, timeout: {"pid": -1})
        monkeypatch.setattr(gateway_client, "_session_ticket", lambda home, endpoint, purpose: "ticket")
        try:
            yield state
        finally:
            server.shutdown()


def test_worker_receipt_worker_timeout_joins_its_await_line(stalled_owner, tmp_path, monkeypatch, caplog):
    """The worker's own receipt timeout (worker_receipt_timeout) carries the await line's key."""
    from agent import runtime_session_store as rss

    stalled_owner.delay = 0.8
    monkeypatch.setattr(rss, "RECEIPT_TIMEOUT_S", 0.15)
    rpc = rss.WorkerRPC(tmp_path)
    # No caplog.set_level here: a fresh worker calls worker.adopt before any logging configuration
    # exists, so both halves of that episode are emitted at the default root level (WARNING).
    with pytest.raises(TimeoutError, match="worker_receipt_timeout"):
        rpc("worker.adopt", session_id="s1", execution_id="e1", sequence=7)

    lines = _episode_lines(caplog, "worker_receipt")
    waits = [line for line in lines if "phase=await" in line]
    timeouts = [line for line in lines if "phase=timeout" in line]
    assert len(waits) == 1 and len(timeouts) == 1
    assert _key_of(waits[0]) == _key_of(timeouts[0]) == "s1|e1|7"
    assert "method=worker.adopt" in timeouts[0]
    assert "rpc_id=1" in timeouts[0]


def test_worker_receipt_persist_await_is_info_below_warning(stalled_owner, tmp_path, monkeypatch, caplog):
    """A routine persist await is INFO (never fills errors.log); its timeout outcome is WARNING."""
    from agent import runtime_session_store as rss

    stalled_owner.delay = 0.8
    monkeypatch.setattr(rss, "RECEIPT_TIMEOUT_S", 0.15)
    caplog.set_level(logging.INFO)
    rpc = rss.WorkerRPC(tmp_path)
    with pytest.raises(TimeoutError, match="worker_receipt_timeout"):
        rpc("worker.persist", session_id="s1", execution_id="e1", sequence=7)

    records = [r for r in caplog.records if "phase=await" in r.getMessage()]
    assert len(records) == 1 and records[0].levelno == logging.INFO
    timeouts = [r for r in caplog.records if "phase=timeout" in r.getMessage()]
    assert len(timeouts) == 1 and timeouts[0].levelno == logging.WARNING
    assert _key_of(records[0].getMessage()) == _key_of(timeouts[0].getMessage()) == "s1|e1|7"


def test_worker_receipt_dial_timeout_is_not_labelled_a_receipt_timeout(tmp_path, monkeypatch, caplog):
    """A connect-phase TimeoutError (no request sent, no receipt budget) emits no phase=timeout."""
    from agent import runtime_session_store as rss

    caplog.set_level(logging.INFO)
    rpc = rss.WorkerRPC(tmp_path)

    def dial_timeout():
        raise TimeoutError("timed out")

    monkeypatch.setattr(rpc, "_connection", dial_timeout)
    with pytest.raises(TimeoutError, match="timed out"):
        rpc("worker.persist", session_id="s1", execution_id="e1", sequence=7)

    lines = _episode_lines(caplog, "worker_receipt")
    assert any("phase=await" in line for line in lines)
    assert not any("phase=timeout" in line for line in lines)


# ------------------------------------------------------------------------------------ session lease

class _LeaseDb:
    def __init__(self):
        self.lose = False
        self.acquired = True

    def get_session(self, session_id):
        return {"id": session_id}

    def acquire_session_turn_lease(self, session_id, holder, **kwargs):
        return self.acquired

    def refresh_session_turn_lease(self, session_id, holder, **kwargs):
        return not self.lose

    def release_session_turn_lease(self, session_id, holder):
        return None


def _lease_agent(db):
    agent = SimpleNamespace(
        _session_db=db, session_id="s1", _persist_disabled=False, _interrupt_requested=False,
        _interrupt_message=None, _execution_thread_id=None, _adopted_turn=None,
        _pending_cli_user_message=None,
        _session_turn_lease_refresh_interval=60.0, statuses=[],
    )
    agent._emit_status = agent.statuses.append
    agent._emit_warning = agent.statuses.append
    agent._touch_activity = lambda *a, **k: None
    agent._liveness_activity_lock = lambda: threading.Lock()
    return agent


def test_session_lease_admitted_and_lost_lines_share_key_on_injected_refresh_loss(monkeypatch, caplog):
    """An injected refresh loss (the row is gone at the next renewal) joins the admission line."""
    from agent.turn_facade_lease import admit_durable_turn_lease

    monkeypatch.setattr("agent.turn_liveness.resolve_turn_liveness_settings", lambda cfg: (None, 1.0))
    db = _LeaseDb()
    caplog.set_level(logging.INFO, logger="run_agent")
    admission = admit_durable_turn_lease(
        _lease_agent(db), session_id="s1", relay_turn_id="s1:t:abcd",
        task_context={"session_id": "s1", "task_id": "t", "platform": "cli"},
        conversation_history=None,
    )
    lease = admission.lease
    assert lease is not None and lease.episode_key == f"s1|{lease.holder}"

    db.lose = True  # injected failure: the next renewal finds no lease for this holder
    assert lease.refresh_tick() is False

    lines = _episode_lines(caplog, "session_lease")
    admitted = [line for line in lines if "phase=admitted" in line]
    lost = [line for line in lines if "phase=lost" in line]
    assert len(admitted) == 1 and len(lost) == 1
    assert _key_of(admitted[0]) == _key_of(lost[0]) == lease.episode_key


def test_session_lease_wait_timeout_joins_its_waiting_line_and_waiters_differ(monkeypatch, caplog):
    """A refused acquisition (injected: the row stays held) prints waiting + wait_timeout with the
    attempt's own holder key; two waiters on one session never share a key."""
    from agent.turn_facade_lease import admit_durable_turn_lease

    monkeypatch.setattr("agent.turn_liveness.resolve_turn_liveness_settings", lambda cfg: (None, 1.0))
    db = _LeaseDb()
    db.acquired = False
    caplog.set_level(logging.INFO, logger="run_agent")

    for turn in ("s1:t:aaaa", "s1:t:bbbb"):
        admission = admit_durable_turn_lease(
            _lease_agent(db), session_id="s1", relay_turn_id=turn,
            task_context={"session_id": "s1", "task_id": "t", "platform": "cli"},
            conversation_history=None,
        )
        assert admission.lease is None and admission.early_result

    lines = _episode_lines(caplog, "session_lease")
    waiting = [line for line in lines if "phase=waiting" in line]
    timeouts = [line for line in lines if "phase=wait_timeout" in line]
    assert len(waiting) == 2 and len(timeouts) == 2
    assert _key_of(waiting[0]) == _key_of(timeouts[0])
    assert _key_of(waiting[1]) == _key_of(timeouts[1])
    assert _key_of(waiting[0]) != _key_of(waiting[1])
    assert _key_of(waiting[0]).startswith("s1|")


# -------------------------------------------------------------------------------------- cron claim

def _claim_job(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from cron.jobs import claim_job_for_fire, create_job

    job = create_job(prompt="x", schedule="every 5m", name="t")
    claimed = claim_job_for_fire(job["id"], return_job=True)
    assert isinstance(claimed, dict) and claimed["fire_claim"]["by"]
    return claimed


def _steal_fire_claim(job_id):
    from cron import jobs as cj

    stored = cj.load_jobs()
    for job in stored:
        if job["id"] == job_id:
            job["fire_claim"] = {"at": "2026-12-30T00:00:00+00:00", "by": "otherhost:1:stolen"}
    cj.save_jobs(stored)


def test_cron_claim_claimed_line_joins_loss_before_execution_line(tmp_path, monkeypatch, caplog):
    from cron import scheduler
    from gateway.stall_instruments import episode_key

    caplog.set_level(logging.INFO)
    claimed = _claim_job(tmp_path, monkeypatch)
    job_id, owner = claimed["id"], claimed["fire_claim"]["by"]
    key = episode_key(job_id, owner)
    _steal_fire_claim(job_id)  # injected failure: the claim was lost before execution

    ran = []
    assert scheduler._run_with_fire_claim_heartbeat(claimed, lambda lost: ran.append(True) or True)
    assert ran == []

    lines = _episode_lines(caplog, "cron_claim")
    claimed_lines = [line for line in lines if "phase=claimed" in line]
    lost = [line for line in lines if "phase=lost_before_execution" in line]
    assert len(claimed_lines) == 1 and len(lost) == 1
    assert _key_of(claimed_lines[0]) == _key_of(lost[0]) == key


def test_cron_claim_heartbeat_loss_mid_run_joins_the_claim_key(tmp_path, monkeypatch, caplog):
    from cron import scheduler
    from gateway.stall_instruments import episode_key

    caplog.set_level(logging.INFO)
    claimed = _claim_job(tmp_path, monkeypatch)
    job_id, owner = claimed["id"], claimed["fire_claim"]["by"]
    key = episode_key(job_id, owner)
    monkeypatch.setattr(scheduler, "_RUN_CLAIM_HEARTBEAT_SECONDS", 0.02)
    monkeypatch.setattr(scheduler, "_FIRE_CLAIM_MISS_CONFIRM_SECONDS", 0.0)

    def run(lost_ownership):
        _steal_fire_claim(job_id)  # injected failure: ownership moves while the run is live
        return lost_ownership.wait(5)

    assert scheduler._run_with_fire_claim_heartbeat(claimed, run) is True
    lost_lines = [line for line in _episode_lines(caplog, "cron_claim")
                  if "phase=ownership_lost" in line]
    claimed_lines = [line for line in _episode_lines(caplog, "cron_claim")
                     if "phase=claimed" in line]
    assert len(lost_lines) == 1 and len(claimed_lines) == 1
    assert _key_of(lost_lines[0]) == _key_of(claimed_lines[0]) == key


def test_cron_fire_claim_heartbeat_failure_line_is_emitted_at_default_level(tmp_path, monkeypatch, caplog):
    """A fire-claim heartbeat exception prints its episode outcome at WARNING (default level)."""
    from cron import scheduler
    from gateway.stall_instruments import episode_key

    claimed = _claim_job(tmp_path, monkeypatch)
    job_id, owner = claimed["id"], claimed["fire_claim"]["by"]
    key = episode_key(job_id, owner)
    monkeypatch.setattr(scheduler, "_RUN_CLAIM_HEARTBEAT_SECONDS", 0.02)
    calls = {"n": 0}

    def flaky(job_id, expected_owner):
        calls["n"] += 1
        if calls["n"] == 1:
            return True  # initial validation
        raise RuntimeError("store gone")

    monkeypatch.setattr(scheduler, "heartbeat_fire_claim", flaky)

    def run(lost_ownership):
        time.sleep(0.2)
        return True

    assert scheduler._run_with_fire_claim_heartbeat(claimed, run) is True
    lines = [line for line in _episode_lines(caplog, "cron_claim")
             if "phase=heartbeat_failed" in line]
    assert lines and _key_of(lines[0]) == key


def test_cron_run_claim_reacquisition_gets_a_distinct_key(tmp_path, monkeypatch, caplog):
    """A one-shot run_claim names only host:pid, so its episode key carries the claim's `at`:
    two acquisitions in one process print two different keys, each matching its own claim."""
    from datetime import timedelta
    from cron import jobs as cj
    from gateway.stall_instruments import cron_run_claim_key

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    cj.create_job(prompt=None, schedule="in 5m", name="once", script="x.sh", no_agent=True,
                  deliver="local")
    caplog.set_level(logging.INFO, logger="cron.jobs")
    keys = []
    for _ in range(2):
        stored = cj.load_jobs()
        for job in stored:
            job["next_run_at"] = (cj._hermes_now() - timedelta(seconds=30)).isoformat()
            job["run_claim"] = None
        cj.save_jobs(stored)
        stored = cj.load_jobs()
        scan = cj._DueScan(raw_jobs=stored, now=cj._hermes_now())
        assert cj._evaluate_due_job(stored[0], scan, 300) is True
        keys.append(cron_run_claim_key(stored[0]["id"], stored[0]["run_claim"]))

    lines = [line for line in _episode_lines(caplog, "cron_claim") if "phase=run_claimed" in line]
    assert len(lines) == 2
    assert _key_of(lines[0]) == keys[0] and _key_of(lines[1]) == keys[1]
    assert keys[0] != keys[1]


def test_cron_script_run_claim_heartbeat_line_joins_the_claim_key(tmp_path, monkeypatch, caplog):
    """The script runner's run_claim heartbeat failure prints the same key as the run_claimed line."""
    from cron import scheduler
    from cron import scheduler_script

    claim = {"at": "2026-12-30T00:00:00+00:00", "by": "host:123"}
    job = {"id": "job-1", "schedule": {"kind": "once"}, "run_claim": claim}
    key = scheduler.cron_run_claim_key("job-1", claim)
    monkeypatch.setattr(scheduler, "_RUN_CLAIM_HEARTBEAT_SECONDS", 0.02)

    def run_script(script_path, workdir=None, cancel_event=None, interpreter=None):
        time.sleep(0.2)
        return True, "fired"

    def boom(job_id, expected_owner):
        raise RuntimeError("store gone")

    monkeypatch.setattr(scheduler_script, "_run_job_script", run_script)
    monkeypatch.setattr(scheduler_script._sched, "heartbeat_run_claim", boom)
    # No caplog.set_level: the outcome line is emitted at WARNING (default root level), so the join
    # holds in agent.log without lowering any logger threshold.

    ok, _output = scheduler_script._run_job_script_with_claim_heartbeat(job, "fire.sh")
    assert ok is True
    lines = [line for line in _episode_lines(caplog, "cron_claim")
             if "run_claim_heartbeat_failed" in line]
    assert lines and _key_of(lines[0]) == key

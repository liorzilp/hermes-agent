#!/usr/bin/env python3
"""E3-turn-burst-bound repro harness — the /api/status p99 red/green ledger (hermes-gil).

Built by BUILD E3-turn-burst-bound per the committed spec (frozen SHA
04fbd853b73facbedff480c29e29ccabf0de7fe1d1b8ebbec0967158e6588100, artifact
art_247c0399c5f37f66ef59, workstream p5_ws_e2708824978ec1a1a61e). The law values live
only in the spec's ``law_parameters``; the rows below are embedded verbatim from that
array (pointer + source_phrase carried so the seed is reviewable against the artifact).

What it does
------------
One conductor process drives, per requested run, one gateway worker subprocess and a
32-client /api/status fleet over loopback HTTP (fixed 1 s issuance grid, 10 s request
timeout, fail-closed slot accounting: every scheduled slot's sample is a request's wall
latency — a slot whose client was still waiting carries its in-flight request's latency,
and a request that hits the 10 s deadline or is incomplete at window close counts at the
bound for every slot it carries — so a stalled API cannot vanish from the population).
The worker subprocess is the gateway's own runtime on one loop: the real
status router served by uvicorn, and ``concurrent_turn_admissions`` authority turn
admissions flowing through ``run_api_turn`` — the real admission pipeline, semaphore
included, only the turn bodies are CPU-bound stubs (no paid model). The RED run disables
the turn-admission semaphore (HERMES_TURN_PIPELINE_BOUND=0); the GREEN run enables it at
the law's ``semaphore_default_bound`` (4). Everything the runs prove lands in a SQLite
ledger (harness_runs, turn_admissions, turn_terminals, queue_depth_samples, seeded
law_parameters + required_law_parameters) whose CHECKs refuse a red run below the p99
threshold, a green run at/above it, or slot totals that do not reconcile; the acceptance
queries V4–V8 + V13 must then return zero rows. Exit 0 only when every one of those holds.

Usage
-----
    python planning/journey/hermes-gil/evidence/e3-turn-burst-bound/repro_harness.py \
        --runs red,green \
        --ledger planning/journey/hermes-gil/evidence/e3-turn-burst-bound/ledger.sqlite

Calibration env overrides (recorded honestly — a window other than the law's 600 s or a
fleet other than 32 surfaces as V8 finding rows and fails the run): E3_HARNESS_WINDOW_S,
E3_HARNESS_FLEET, and the stub-turn shape E3_STUB_CHUNK_KB / E3_STUB_DUTY_SLEEP_MS /
E3_STUB_SEGMENTS.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import zlib
from contextvars import ContextVar
from pathlib import Path


def _repo_root() -> Path:
    """The gateway checkout this evidence tree lives in (hermes-agent at the spec's
    pinned worktree head)."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / 'gateway' / 'session_api_turn.py').is_file():
            return parent
    raise SystemExit(f'cannot locate the gateway repo root from {here}')


REPO_ROOT = _repo_root()

# ---------------------------------------------------------------- the law (embedded verbatim)
# .law_parameters[] of the frozen spec artifact — values, units, pointers and source
# phrases verbatim. This seed is the implementation ledger's closed vocabulary (V13);
# a name is never omitted from both tables at once without the V13 arms catching it.
SPEC_SHA256 = '04fbd853b73facbedff480c29e29ccabf0de7fe1d1b8ebbec0967158e6588100'

LAW_PARAMETERS = [
    # name, value, unit, source, pointer, source_phrase
    ('semaphore_default_bound', 4, 'admissions', 'architecture',
     '/continuation_architecture/e3_harness_spec/workload/request_pattern', 'default bound of 4'),
    ('heartbeat_period_ms', 250, 'ms', 'architecture',
     '/continuation_architecture/element_ownership/2/content', '250 ms heartbeat'),
    ('lag_dump_threshold_ms', 1000, 'ms', 'architecture',
     '/continuation_architecture/element_ownership/2/content', '>1 s dump'),
    ('starvation_bound_s', 60, 's', 'architecture',
     '/continuation_architecture/e3_harness_spec/starvation_criterion', 'within 60 s'),
    ('p99_threshold_ms', 2000, 'ms', 'architecture',
     '/continuation_architecture/e3_harness_spec/p99_measurement_procedure', 'p99 >= 2 s'),
    ('request_timeout_s', 10, 's', 'architecture',
     '/continuation_architecture/e3_harness_spec/workload/request_timeout_s', '10'),
    ('fleet_size', 32, 'clients', 'architecture',
     '/continuation_architecture/e3_harness_spec/workload/fleet_size', '32 concurrent HTTP clients'),
    ('measurement_window_s', 600, 's', 'architecture',
     '/continuation_architecture/e3_harness_spec/workload/measurement_interval', '10 minutes'),
    ('concurrent_turn_admissions', 8, 'admissions', 'architecture',
     '/continuation_architecture/e3_harness_spec/workload/request_pattern', '8 concurrent authority turn admissions'),
    ('verification_window_min_s', 3600, 's', 'intent',
     '/rollback_and_dual_run/rollback_trigger', '>= 1 h window'),
    ('post_rollback_window_min_s', 900, 's', 'intent',
     '/rollback_and_dual_run/rollback_verification', '>= 15 min'),
    ('stall_trigger_ms', 4000, 'ms', 'intent',
     '/rollback_and_dual_run/rollback_trigger', 'stall >= 4 s'),
]
LAW = {row[0]: row[1] for row in LAW_PARAMETERS}

# .module_ddl[] of the frozen spec, verbatim for the tables this ledger owns.
DDL = {
    'harness_runs': """CREATE TABLE harness_runs (
  run_id TEXT PRIMARY KEY,
  bound_enabled INTEGER NOT NULL CHECK (bound_enabled IN (0, 1)),
  fleet_size INTEGER NOT NULL CHECK (fleet_size > 0),
  window_seconds INTEGER NOT NULL CHECK (window_seconds > 0),
  request_timeout_s INTEGER NOT NULL CHECK (request_timeout_s > 0),
  semaphore_bound INTEGER NOT NULL CHECK (semaphore_bound > 0),
  concurrent_turn_admissions INTEGER NOT NULL CHECK (concurrent_turn_admissions > 0),
  expected_slots INTEGER NOT NULL CHECK (expected_slots = fleet_size * window_seconds),
  completed_slots INTEGER NOT NULL CHECK (completed_slots >= 0),
  timeout_slots INTEGER NOT NULL CHECK (timeout_slots >= 0),
  p99_ms INTEGER NOT NULL CHECK (p99_ms >= 0),
  p99_threshold_ms INTEGER NOT NULL CHECK (p99_threshold_ms > 0),
  CHECK (completed_slots + timeout_slots = expected_slots),
  CHECK ((bound_enabled = 0 AND p99_ms >= p99_threshold_ms)
      OR (bound_enabled = 1 AND p99_ms < p99_threshold_ms))
);""",
    'turn_admissions': """CREATE TABLE turn_admissions (
  turn_id TEXT PRIMARY KEY CHECK (length(turn_id) > 0),
  run_id TEXT NOT NULL REFERENCES harness_runs(run_id),
  admitted_at TEXT NOT NULL CHECK (julianday(admitted_at) IS NOT NULL)
);""",
    'turn_terminals': """CREATE TABLE turn_terminals (
  turn_id TEXT PRIMARY KEY REFERENCES turn_admissions(turn_id),
  outcome TEXT NOT NULL CHECK (outcome IN ('completed', 'failed', 'dropped')),
  terminal_at TEXT NOT NULL CHECK (julianday(terminal_at) IS NOT NULL),
  starvation_bound_s INTEGER NOT NULL CHECK (starvation_bound_s > 0)
);""",
    'queue_depth_samples': """CREATE TABLE queue_depth_samples (
  run_id TEXT NOT NULL REFERENCES harness_runs(run_id),
  sample_seq INTEGER NOT NULL CHECK (sample_seq >= 1),
  sampled_at TEXT NOT NULL CHECK (julianday(sampled_at) IS NOT NULL),
  queue_depth INTEGER NOT NULL CHECK (queue_depth >= 0),
  phase TEXT NOT NULL CHECK (phase IN ('fill', 'drain')),
  PRIMARY KEY (run_id, sample_seq)
);""",
    'law_parameters': """CREATE TABLE law_parameters (
  name TEXT PRIMARY KEY CHECK (length(name) > 0),
  value INTEGER NOT NULL CHECK (value > 0),
  unit TEXT NOT NULL CHECK (unit IN ('ms', 's', 'clients', 'admissions')),
  source TEXT NOT NULL CHECK (source IN ('architecture', 'intent')),
  pointer TEXT NOT NULL CHECK (substr(pointer, 1, 1) = '/'),
  source_phrase TEXT NOT NULL CHECK (length(source_phrase) > 0)
);""",
    'required_law_parameters': """CREATE TABLE required_law_parameters (
  name TEXT PRIMARY KEY CHECK (length(name) > 0)
);""",
}

# .validation_queries[] of the frozen spec, verbatim — the acceptance queries this epic's
# pass condition names (V4–V8 + V13).
ACCEPTANCE_QUERIES = {
    'V4-admission-terminal-totality':
        "SELECT a.turn_id FROM turn_admissions a LEFT JOIN turn_terminals t ON t.turn_id = a.turn_id "
        "WHERE t.turn_id IS NULL;",
    'V5-starvation-freedom':
        "SELECT a.turn_id FROM turn_admissions a JOIN turn_terminals t ON t.turn_id = a.turn_id "
        "JOIN harness_runs r ON r.run_id = a.run_id WHERE r.bound_enabled = 1 AND "
        "(t.outcome != 'completed' OR (julianday(t.terminal_at) - julianday(a.admitted_at)) * 86400 "
        "> t.starvation_bound_s OR julianday(t.terminal_at) < julianday(a.admitted_at) "
        "OR t.starvation_bound_s != (SELECT value FROM law_parameters WHERE name = 'starvation_bound_s') "
        "OR NOT EXISTS (SELECT 1 FROM law_parameters WHERE name = 'starvation_bound_s'));",
    'V6-monotonic-drain':
        "SELECT s.run_id, s.sample_seq FROM queue_depth_samples s JOIN harness_runs r ON r.run_id = s.run_id "
        "JOIN queue_depth_samples p ON p.run_id = s.run_id AND p.sample_seq = s.sample_seq - 1 "
        "WHERE r.bound_enabled = 1 AND s.phase = 'drain' AND (s.queue_depth > p.queue_depth) "
        "UNION ALL SELECT s.run_id, s.sample_seq FROM queue_depth_samples s JOIN harness_runs r "
        "ON r.run_id = s.run_id WHERE r.bound_enabled = 1 AND s.sample_seq = "
        "(SELECT MAX(sample_seq) FROM queue_depth_samples q WHERE q.run_id = s.run_id) "
        "AND (s.queue_depth != 0 OR s.phase != 'drain') "
        "UNION ALL SELECT s.run_id, s.sample_seq FROM queue_depth_samples s JOIN queue_depth_samples p "
        "ON p.run_id = s.run_id AND p.sample_seq = s.sample_seq - 1 "
        "WHERE p.phase = 'drain' AND s.phase = 'fill' "
        "UNION ALL SELECT r.run_id, NULL FROM harness_runs r WHERE r.bound_enabled = 1 "
        "AND NOT EXISTS (SELECT 1 FROM queue_depth_samples s WHERE s.run_id = r.run_id);",
    'V7-sample-sequence-gapless':
        "SELECT run_id FROM queue_depth_samples GROUP BY run_id HAVING MAX(sample_seq) != COUNT(*);",
    'V8-harness-law-binding':
        "SELECT run_id FROM harness_runs WHERE fleet_size != "
        "(SELECT value FROM law_parameters WHERE name = 'fleet_size') OR window_seconds != "
        "(SELECT value FROM law_parameters WHERE name = 'measurement_window_s') OR p99_threshold_ms != "
        "(SELECT value FROM law_parameters WHERE name = 'p99_threshold_ms') OR request_timeout_s != "
        "(SELECT value FROM law_parameters WHERE name = 'request_timeout_s') OR semaphore_bound != "
        "(SELECT value FROM law_parameters WHERE name = 'semaphore_default_bound') OR "
        "concurrent_turn_admissions != (SELECT value FROM law_parameters WHERE name = 'concurrent_turn_admissions') "
        "OR NOT EXISTS (SELECT 1 FROM law_parameters WHERE name = 'fleet_size') "
        "OR NOT EXISTS (SELECT 1 FROM law_parameters WHERE name = 'measurement_window_s') "
        "OR NOT EXISTS (SELECT 1 FROM law_parameters WHERE name = 'p99_threshold_ms') "
        "OR NOT EXISTS (SELECT 1 FROM law_parameters WHERE name = 'request_timeout_s') "
        "OR NOT EXISTS (SELECT 1 FROM law_parameters WHERE name = 'semaphore_default_bound') "
        "OR NOT EXISTS (SELECT 1 FROM law_parameters WHERE name = 'concurrent_turn_admissions');",
    'V13-law-parameter-totality':
        "SELECT r.name FROM required_law_parameters r WHERE NOT EXISTS "
        "(SELECT 1 FROM law_parameters l WHERE l.name = r.name) UNION ALL "
        "SELECT l.name FROM law_parameters l WHERE NOT EXISTS "
        "(SELECT 1 FROM required_law_parameters r WHERE r.name = l.name);",
}

RUN_KINDS = ('red', 'green')

_HOLD_CHUNK = os.urandom(64 * 1024)  # ~1ms of zlib per call: the busy-hold granularity


class LedgerRefusal(Exception):
    """A fail-closed refusal from a record_* op (the preconditions / CHECKs)."""


# ---------------------------------------------------------------- the ledger ops (M6)
def open_ledger(path: Path) -> sqlite3.Connection:
    """A fresh ledger: the spec's DDL plus the seeded closed-vocabulary law parameters."""
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(str(path))
    conn.execute('PRAGMA foreign_keys = ON')
    for name in ('harness_runs', 'turn_admissions', 'turn_terminals', 'queue_depth_samples',
                 'law_parameters', 'required_law_parameters'):
        conn.execute(DDL[name])
    conn.executemany('INSERT INTO law_parameters (name, value, unit, source, pointer, source_phrase) '
                     'VALUES (?, ?, ?, ?, ?, ?)', LAW_PARAMETERS)
    conn.executemany('INSERT INTO required_law_parameters (name) VALUES (?)',
                     [(row[0],) for row in LAW_PARAMETERS])
    conn.commit()
    return conn


def _one(conn: sqlite3.Connection, sql: str, args=()) -> sqlite3.Row:
    row = conn.execute(sql, args).fetchone()
    if row is None:
        raise LedgerRefusal(f'no row for {sql!r} {args!r}')
    return row


def record_turn_admission(conn: sqlite3.Connection, turn_id: str, run_id: str, admitted_at: str):
    """Op ``record_turn_admission``: one turn_admissions row. Fail-closed: the run must exist
    (an admission outside a harness run is refused) and the turn identity must be new."""
    if not turn_id:
        raise LedgerRefusal('record_turn_admission: empty turn_id')
    _one(conn, 'SELECT run_id FROM harness_runs WHERE run_id = ?', (run_id,))
    try:
        conn.execute('INSERT INTO turn_admissions (turn_id, run_id, admitted_at) VALUES (?, ?, ?)',
                     (turn_id, run_id, admitted_at))
    except sqlite3.IntegrityError as exc:
        raise LedgerRefusal(f'record_turn_admission refused for {turn_id!r}: {exc}') from exc
    conn.commit()


def record_turn_terminal(conn: sqlite3.Connection, turn_id: str, outcome: str, terminal_at: str,
                         starvation_bound_s: int):
    """Op ``record_turn_terminal``: exactly one terminal per admission. Fail-closed: a terminal
    for an unadmitted turn (FK) or a second terminal (PK) is refused; the starvation bound is
    the law's, and the bound's law row must exist (fail-closed on the missing law row)."""
    if outcome not in ('completed', 'failed', 'dropped'):
        raise LedgerRefusal(f'record_turn_terminal: unknown outcome {outcome!r}')
    law_row = conn.execute("SELECT value FROM law_parameters WHERE name = 'starvation_bound_s'").fetchone()
    if law_row is None or law_row[0] != starvation_bound_s:
        raise LedgerRefusal('record_turn_terminal: the starvation_bound_s law parameter row is absent '
                            'or disagrees with the terminal row (fail-closed)')
    try:
        conn.execute('INSERT INTO turn_terminals (turn_id, outcome, terminal_at, starvation_bound_s) '
                     'VALUES (?, ?, ?, ?)', (turn_id, outcome, terminal_at, starvation_bound_s))
    except sqlite3.IntegrityError as exc:
        raise LedgerRefusal(f'record_turn_terminal refused for {turn_id!r}: {exc}') from exc
    conn.commit()


def record_queue_depth_sample(conn: sqlite3.Connection, run_id: str, sample_seq: int,
                              sampled_at: str, queue_depth: int, phase: str):
    """Op ``record_queue_depth_sample``: one row. Fail-closed: refuses negative depth, a
    duplicate (run_id, sample_seq), an unknown run (FK), or a phase outside {fill, drain}."""
    if queue_depth < 0:
        raise LedgerRefusal(f'record_queue_depth_sample: negative depth {queue_depth}')
    if phase not in ('fill', 'drain'):
        raise LedgerRefusal(f'record_queue_depth_sample: unknown phase {phase!r}')
    try:
        conn.execute('INSERT INTO queue_depth_samples (run_id, sample_seq, sampled_at, queue_depth, phase) '
                     'VALUES (?, ?, ?, ?, ?)', (run_id, sample_seq, sampled_at, queue_depth, phase))
    except sqlite3.IntegrityError as exc:
        raise LedgerRefusal(f'record_queue_depth_sample refused ({run_id} #{sample_seq}): {exc}') from exc
    conn.commit()


def record_harness_run(conn: sqlite3.Connection, run_id: str, bound_enabled: int, fleet_size: int,
                       window_seconds: int, request_timeout_s: int, semaphore_bound: int,
                       concurrent_turn_admissions: int, completed_slots: int, timeout_slots: int,
                       p99_ms: int):
    """Op ``record_harness_run``: one row carrying the run's law workload. Fail-closed: the
    workload law rows must exist, slot totals must reconcile with fleet x window, and the
    red/green p99 must sit on its side of the threshold (the harness_runs CHECKs R5–R7)."""
    for name in ('fleet_size', 'measurement_window_s', 'p99_threshold_ms', 'request_timeout_s',
                 'semaphore_default_bound', 'concurrent_turn_admissions'):
        if conn.execute('SELECT 1 FROM law_parameters WHERE name = ?', (name,)).fetchone() is None:
            raise LedgerRefusal(f'record_harness_run: the {name} law parameter row is absent (fail-closed)')
    if bound_enabled not in (0, 1):
        raise LedgerRefusal(f'record_harness_run: bound_enabled must be 0 or 1, got {bound_enabled}')
    expected = fleet_size * window_seconds
    if completed_slots + timeout_slots != expected:
        raise LedgerRefusal(f'record_harness_run: slot totals do not reconcile — completed '
                            f'{completed_slots} + timeout {timeout_slots} != fleet {fleet_size} x '
                            f'window {window_seconds} = {expected}')
    threshold = _one(conn, "SELECT value FROM law_parameters WHERE name = 'p99_threshold_ms'")[0]
    if bound_enabled == 0 and p99_ms < threshold:
        raise LedgerRefusal(f'record_harness_run: a red run below the threshold (p99 {p99_ms} ms < '
                            f'{threshold} ms) is refused — the red run must show the stall')
    if bound_enabled == 1 and p99_ms >= threshold:
        raise LedgerRefusal(f'record_harness_run: a green run at/above the threshold (p99 {p99_ms} ms >= '
                            f'{threshold} ms) is refused — the bound did not hold')
    try:
        conn.execute(
            'INSERT INTO harness_runs (run_id, bound_enabled, fleet_size, window_seconds, '
            'request_timeout_s, semaphore_bound, concurrent_turn_admissions, expected_slots, '
            'completed_slots, timeout_slots, p99_ms, p99_threshold_ms) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (run_id, bound_enabled, fleet_size, window_seconds, request_timeout_s, semaphore_bound,
             concurrent_turn_admissions, expected, completed_slots, timeout_slots, p99_ms, threshold))
    except sqlite3.IntegrityError as exc:
        raise LedgerRefusal(f'record_harness_run refused for {run_id!r}: {exc}') from exc
    conn.commit()


# ---------------------------------------------------------------- slot accounting helpers
def p99_of(samples_ms: list[float]) -> int:
    """Nearest-rank p99 over the full accounted population."""
    ordered = sorted(samples_ms)
    rank = max(1, -(-len(ordered) * 99 // 100))  # ceil(N * 0.99), rank >= 1
    return round(ordered[rank - 1])


def prove_refusals() -> list[str]:
    """Proof refusals R5–R7 (the spec's red_case): on a scratch in-memory ledger the
    harness_runs CHECKs must refuse a red run below the threshold, a green run at/above it,
    and slot totals that do not reconcile."""
    proofs = []
    conn = sqlite3.connect(':memory:')
    for name in ('harness_runs', 'law_parameters', 'required_law_parameters'):
        conn.execute(DDL[name])
    conn.executemany('INSERT INTO law_parameters (name, value, unit, source, pointer, source_phrase) '
                     'VALUES (?, ?, ?, ?, ?, ?)', LAW_PARAMETERS)
    conn.commit()
    base = dict(run_id='scratch', fleet_size=32, window_seconds=600, request_timeout_s=10,
                semaphore_bound=4, concurrent_turn_admissions=8, expected_slots=19200)
    attempts = [
        ('R5 red below threshold',
         dict(base, bound_enabled=0, completed_slots=19200, timeout_slots=0, p99_ms=1999, p99_threshold_ms=2000)),
        ('R6 green at/above threshold',
         dict(base, bound_enabled=1, completed_slots=19200, timeout_slots=0, p99_ms=2000, p99_threshold_ms=2000)),
        ('R7 slot totals do not reconcile',
         dict(base, bound_enabled=0, completed_slots=19199, timeout_slots=0, p99_ms=10000, p99_threshold_ms=2000)),
    ]
    for label, row in attempts:
        try:
            conn.execute('INSERT INTO harness_runs (run_id, bound_enabled, fleet_size, window_seconds, '
                         'request_timeout_s, semaphore_bound, concurrent_turn_admissions, expected_slots, '
                         'completed_slots, timeout_slots, p99_ms, p99_threshold_ms) VALUES (:run_id, '
                         ':bound_enabled, :fleet_size, :window_seconds, :request_timeout_s, :semaphore_bound, '
                         ':concurrent_turn_admissions, :expected_slots, :completed_slots, :timeout_slots, '
                         ':p99_ms, :p99_threshold_ms)', row)
        except sqlite3.IntegrityError as exc:
            proofs.append(f'{label}: REFUSED ({exc})')
        else:
            raise AssertionError(f'refusal proof {label} was NOT refused — the CHECKs do not bite')
    conn.close()
    return proofs


# ---------------------------------------------------------------- the gateway worker
WORKER_DOC = 'repro_harness worker: the gateway runtime (one loop, loopback /api/status, ' \
             'stub CPU-bound authority turn admissions through the real pipeline).'


def _iso(now: float) -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(now)) + f'.{int(now % 1 * 1000):03d}Z'


def stub_agent_segments() -> int:
    return int(os.environ.get('E3_STUB_SEGMENTS', '160'))


def stub_chunk_bytes() -> int:
    return int(os.environ.get('E3_STUB_CHUNK_KB', '512')) * 1024


def stub_duty_sleep_s() -> float:
    return int(os.environ.get('E3_STUB_DUTY_SLEEP_MS', '10')) / 1000.0


def stub_loop_hold_s() -> float:
    """The total on-loop hold per turn: the loop-owned fraction of a real turn pipeline's
    work (publication, claim-pump steps) in ~12 ms holds with yields between — the part the
    semaphore bounds most directly, since at most ``bound`` pipelines hold the loop at once.
    Calibrated (2026-11-24, this build machine) at 60 ms hold + 10 ms duty sleep: the longer
    duty sleep keeps the agent threads off the GIL between compute bursts (the storm's stall
    comes from the loop hold the bound caps, not from thread churn), which is what separates
    a bound-enabled run at the /api/status floor (green p99 ~1.3 s) from the bound-disabled
    storm (red p99 at the 10 s timeout bound — the observed 11.4-19.7 s stall class)."""
    return int(os.environ.get('E3_STUB_LOOP_HOLD_MS', '60')) / 1000.0


_LOOP_HOLD_UNIT_S = 0.012


def _busy_hold(seconds: float):
    """Busy-hold the CPU (and the GIL) for ~seconds: the observed storm's on-loop shape."""
    deadline = time.perf_counter() + seconds
    while time.perf_counter() < deadline:
        zlib.compress(_HOLD_CHUNK, 6)


def run_worker(events_path: str, window_s: int, admissions: int) -> int:
    """The gateway worker subprocess main. One process, one loop: uvicorn serves the real
    status router on loopback while ``admissions`` lanes drive run_api_turn with stub
    CPU-bound turns; the events file receives admissions, terminals and queue-depth samples."""
    logging.basicConfig(level=logging.WARNING)
    home = tempfile.mkdtemp(prefix='e3-gateway-')
    os.environ['HERMES_HOME'] = home
    os.environ.pop('GATEWAY_HEALTH_URL', None)  # liveness stays local; no network probe
    sys.path.insert(0, str(REPO_ROOT))
    events = open(events_path, 'w', encoding='utf-8', buffering=1)

    def emit(kind: str, **fields):
        events.write(json.dumps({'kind': kind, **fields}) + '\n')

    async def main() -> int:
        from types import SimpleNamespace

        from fastapi import FastAPI
        from gateway.config import GatewayConfig, PlatformConfig
        from gateway.platforms.api_server import APIServerAdapter
        from gateway.session import SessionStore
        from gateway.session_authority import initialize_session_authority
        from gateway.session_api_turn import run_api_turn, turn_pipeline_semaphore
        import uvicorn

        # --- the gateway's own runtime: authority over a fresh profile state.db
        store = SessionStore(Path(home) / 'sessions', GatewayConfig())
        runner = SimpleNamespace(session_store=store, _session_db=store._db, adapters={},
                                  _draining=False, config=GatewayConfig())
        authority = await initialize_session_authority(runner, profile_id='default', instance_id='first')
        adapter = APIServerAdapter(PlatformConfig(enabled=True))
        adapter.gateway_runner = runner
        adapter._session_db = authority.db
        runner._adapter_for_source = lambda source: adapter

        # --- the stub turn: a CPU-bound agent (no paid model). Each segment is the observed
        # turn-pipeline shape: a worker-thread compute burst (the model/storage work — GIL
        # contention) plus a loop-owned hold (publication / claim-pump work — the fraction
        # the semaphore bounds most directly: at most ``bound`` pipelines hold the loop).
        chunk = zlib.compress(os.urandom(stub_chunk_bytes()), 6)
        segments = stub_agent_segments()
        duty_sleep = stub_duty_sleep_s()
        loop_hold = stub_loop_hold_s()

        async def stub_handle_message(event):
            from gateway.session_results import execution_result
            def agent():
                for _ in range(segments):
                    zlib.compress(chunk, 6)
                    time.sleep(duty_sleep)
            await asyncio.get_running_loop().run_in_executor(None, agent)
            for _ in range(max(1, round(loop_hold / _LOOP_HOLD_UNIT_S))):
                _busy_hold(_LOOP_HOLD_UNIT_S)
                await asyncio.sleep(0)
            current_result = execution_result.get()
            assert current_result is not None  # probe: the runtime installs the result dict before the turn
            current_result['result'] = {'final_response': 'stub turn complete', 'messages': []}
            return 'stub turn complete'
        runner._handle_message = stub_handle_message

        # --- the real /api/status door, served on loopback by the same loop
        from hermes_cli.web_routers import status as status_routes
        app = FastAPI()
        app.include_router(status_routes.router)
        server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=0, log_level='error',
                                               lifespan='off'))
        serve_task = asyncio.create_task(server.serve())
        while not server.started:
            await asyncio.sleep(0.05)
        port = server.servers[0].sockets[0].getsockname()[1]
        emit('ready', port=port, bound=os.environ.get('HERMES_TURN_PIPELINE_BOUND', 'unset'))  # health: allow HX002 -- evidence probe knob read at import; not a shipped setting

        # --- the admission lanes: sustained `admissions` in flight through run_api_turn
        import gateway.session_api_turn as sat
        real_admit = sat.admit_api_turn_async
        current_lane: ContextVar[int | None] = ContextVar('e3_current_lane', default=None)
        lane_turn: dict[int, str] = {}

        async def recording_admit(adapter_arg, steps=None, **kwargs):
            admitted = await real_admit(adapter_arg, steps=steps, **kwargs)
            lane = current_lane.get()
            turn_id = admitted[2]['admission_id']
            if lane is not None:
                lane_turn[lane] = turn_id
            emit('admission', turn_id=turn_id, admitted_at=time.time())
            return admitted
        sat.admit_api_turn_async = recording_admit  # ty: ignore[invalid-assignment]  # probe: counting wrapper, same call shape

        window_end = time.monotonic() + window_s
        semaphore = turn_pipeline_semaphore(adapter)
        depth_seq = 0

        async def sampler(stop: asyncio.Event):
            nonlocal depth_seq
            while not stop.is_set():
                depth_seq += 1
                depth = semaphore.waiting if semaphore is not None else 0
                phase = 'fill' if time.monotonic() < window_end else 'drain'
                emit('depth', seq=depth_seq, sampled_at=time.time(), depth=depth, phase=phase)
                try:
                    await asyncio.wait_for(stop.wait(), 0.1)
                except TimeoutError:
                    pass

        async def lane(lane_id: int):
            current_lane.set(lane_id)
            n = 0
            while time.monotonic() < window_end:
                n += 1
                outcome = 'completed'
                try:
                    await run_api_turn(adapter, session_id=f'e3-lane-{lane_id}',
                                       user_message=f'stub turn {n}', conversation_history=[])
                except Exception as exc:  # a failed turn is a failed turn; the ledger records it  # health: allow BLE001 -- probe: a failing step must not abort the recorded scenario
                    outcome = 'failed'
                    logging.getLogger('e3-worker').warning('lane %d turn failed: %r', lane_id, exc)
                turn_id = lane_turn.pop(lane_id, None)
                if turn_id is not None:  # a refused admission never admitted: no terminal
                    emit('terminal', turn_id=turn_id, outcome=outcome, terminal_at=time.time())

        stop = asyncio.Event()
        sampler_task = asyncio.create_task(sampler(stop))
        started = time.monotonic()
        try:
            await asyncio.gather(*(lane(i) for i in range(admissions)))
        finally:
            # The drain phase: admissions stopped issuing; the queue must reach zero.
            while semaphore is not None and semaphore.waiting > 0:
                await asyncio.sleep(0.05)
            stop.set()
            await sampler_task
            depth_seq += 1
            emit('depth', seq=depth_seq, sampled_at=time.time(), depth=0, phase='drain')
            emit('done', window_s=window_s, ran_s=time.monotonic() - started,
                 bound_enabled=1 if semaphore is not None else 0)
        serve_task.cancel()
        try:
            await serve_task
        except (asyncio.CancelledError, Exception):  # health: allow BLE001 S110 -- probe: a failing step must not abort the recorded scenario
            pass
        try:
            authority.db.close()
        except Exception:  # health: allow BLE001 S110 -- probe: a failing step must not abort the recorded scenario
            pass
        return 0

    return asyncio.run(main())


# ---------------------------------------------------------------- the fleet (conductor side)
class FleetClient:
    """One /api/status client on the absolute 1 s grid. ``No pipelining``: at a tick where the
    previous request has not returned, the scheduled slot is counted, carried by that in-flight
    request — every scheduled slot's sample is a request's wall latency (completed), or the
    timeout bound for a request that hit the 10 s deadline or was incomplete at window close.
    Nothing the fleet demanded can vanish from the population."""

    def __init__(self, http, url: str, timeout_s: float, kinds: dict):
        self.http, self.url, self.timeout_s = http, url, timeout_s
        self.kinds = kinds
        self.inflight: tuple[asyncio.Task, float] | None = None
        self.pending_slots: list[list[float]] = []  # slots awaiting the in-flight request

    async def run(self, window_start: float, window_end: float, samples: list[float]):
        tick = 0
        while True:
            tick_at = window_start + tick
            tick += 1
            if tick_at >= window_end:
                return
            now = time.monotonic()
            if now < tick_at:
                await asyncio.sleep(tick_at - now)
            if time.monotonic() >= window_end:
                return
            if self.inflight is not None:
                task, _t0 = self.inflight
                if not task.done():
                    self.pending_slots.append(samples)  # skip slot: carried by the request
                    continue
                self._collect(task, samples)
                self.inflight = None
            if self.inflight is None:
                task = asyncio.create_task(self._request())
                self.inflight = (task, time.monotonic())
                self.pending_slots.append(samples)  # the issue slot, carried by the request

    def _collect(self, task: asyncio.Task, samples: list[float]):
        """Fill every slot awaiting this request with its wall latency (or the bound)."""
        try:
            latency = task.result()
        except Exception:  # health: allow BLE001 -- probe: a failing step must not abort the recorded scenario
            latency = self.timeout_s * 1000.0
        finally:
            self.inflight = None
        for slot in self.pending_slots:
            slot.append(latency)
        self.pending_slots = []

    async def _request(self) -> float:
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        try:
            async with self.http.get(self.url) as response:
                await response.read()
                ok = response.status == 200
                if not ok:
                    self.kinds[f'http_{response.status}'] = self.kinds.get(f'http_{response.status}', 0) + 1
        except Exception:  # health: allow BLE001 -- probe: a failing step must not abort the recorded scenario
            self.kinds['request_timeouts'] = self.kinds.get('request_timeouts', 0) + 1
            return self.timeout_s * 1000.0  # timeout / transport failure: the bound, never dropped
        if not ok:
            return self.timeout_s * 1000.0  # a dropped request counts at the bound, never vanishes
        return (loop.time() - t0) * 1000.0


async def run_fleet(url: str, window_s: int, fleet_size: int, timeout_s: float) -> tuple[list[float], dict]:
    import aiohttp
    timeout = aiohttp.ClientTimeout(total=timeout_s)
    samples: list[float] = []
    kinds: dict = {}
    async with aiohttp.ClientSession(timeout=timeout) as http:
        clients = [FleetClient(http, url, timeout_s, kinds) for _ in range(fleet_size)]
        window_start = time.monotonic()
        window_end = window_start + window_s
        await asyncio.gather(*(client.run(window_start, window_end, samples) for client in clients))
        for client in clients:
            # window-close: a request incomplete at the close counts at the timeout bound,
            # for the issue slot and every skip slot it carries.
            if client.inflight is not None:
                task, _t0 = client.inflight
                if not task.done():
                    for slot in client.pending_slots:
                        slot.append(timeout_s * 1000.0)
                    client.pending_slots = []
                    task.cancel()
                else:
                    client._collect(task, samples)
    return samples, kinds


# ---------------------------------------------------------------- the conductor
def spawn_worker(run_kind: str, events_path: Path, worker_log: Path, window_s: int,
                 admissions: int, workdir: Path) -> subprocess.Popen:
    from terminal_backends.local import served_profile_child_env
    env = served_profile_child_env(dict(os.environ))
    env['HERMES_TURN_PIPELINE_BOUND'] = '0' if run_kind == 'red' else str(LAW['semaphore_default_bound'])
    for knob in ('E3_STUB_CHUNK_KB', 'E3_STUB_DUTY_SLEEP_MS', 'E3_STUB_SEGMENTS'):
        if knob in os.environ:
            env[knob] = os.environ[knob]
    log = open(worker_log, 'w', encoding='utf-8')
    return subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--worker',
                              '--events', str(events_path), '--window-s', str(window_s),
                              '--admissions', str(admissions)],
                             cwd=str(workdir), env=env, stdout=log,
                             stderr=subprocess.STDOUT, text=True)


def wait_for_ready(events_path: Path, process: subprocess.Popen, worker_log: Path,
                   timeout_s: float = 120.0) -> int:
    """Poll the events file for the worker's ready line (its port)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if process.poll() is not None:
            tail = worker_log.read_text(encoding='utf-8')[-4000:] if worker_log.exists() else ''
            raise RuntimeError(f'worker exited {process.returncode} before ready:\n{tail}')
        if events_path.exists():
            for line in events_path.read_text(encoding='utf-8').splitlines():
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if event.get('kind') == 'ready':
                    return int(event['port'])
        time.sleep(0.2)
    raise RuntimeError('worker did not report ready in time')


def read_events(events_path: Path) -> list[dict]:
    events = []
    for line in events_path.read_text(encoding='utf-8').splitlines():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


def conduct_run(run_kind: str, ledger: sqlite3.Connection, ledger_path: Path, workdir: Path,
                window_s: int, fleet_size: int, admissions: int) -> dict:
    """One red or green run: spawn the worker, run the fleet window, record the ledger rows,
    and return the run's measured facts (for the report and the samples archive)."""
    with tempfile.TemporaryDirectory(prefix=f'e3-{run_kind}-') as tmp:
        events_path = Path(tmp) / 'events.jsonl'
        worker_log = Path(tmp) / 'worker.log'
        print(f'[{run_kind}] spawning the gateway worker (window {window_s}s, '
              f'{admissions} concurrent admissions, fleet {fleet_size})...')
        worker = spawn_worker(run_kind, events_path, worker_log, window_s, admissions, workdir)
        try:
            port = wait_for_ready(events_path, worker, worker_log)
            url = f'http://127.0.0.1:{port}/api/status'
            print(f'[{run_kind}] worker ready on {url}; running the fleet window...')
            samples, kinds = asyncio.run(run_fleet(url, window_s, fleet_size, LAW['request_timeout_s']))
            worker.wait(timeout=window_s + 300)
            if worker.returncode != 0:
                tail = worker_log.read_text()[-4000:] if worker_log.exists() else ''
                raise RuntimeError(f'[{run_kind}] worker exited {worker.returncode}:\n{tail}')
        finally:
            if worker.poll() is None:
                worker.kill()
                worker.wait()
        events = read_events(events_path)

    # --- the slot accounting: every scheduled slot accounted, completed or at the bound
    expected = fleet_size * window_s
    timeout_ms = LAW['request_timeout_s'] * 1000.0
    completed = [s for s in samples if s < timeout_ms]
    timeout_slots = [s for s in samples if s >= timeout_ms]
    if len(samples) != expected:
        raise RuntimeError(f'[{run_kind}] slot population {len(samples)} != expected {expected} '
                           f'(fleet {fleet_size} x window {window_s})')
    p99 = p99_of(samples)
    done = [e for e in events if e.get('kind') == 'done']
    if not done:
        raise RuntimeError(f'[{run_kind}] worker did not emit its done event')
    bound_enabled = int(done[0]['bound_enabled'])
    if (run_kind == 'red') != (bound_enabled == 0):
        raise RuntimeError(f'[{run_kind}] worker reported bound_enabled={bound_enabled} — the '
                           f'run kind and the worker bound disagree')

    # --- the ledger rows (fail-closed ops; a refusal is a harness failure, exit non-zero)
    admission_events = [e for e in events if e.get('kind') == 'admission']
    terminal_events = [e for e in events if e.get('kind') == 'terminal']
    # Archive the raw series with the evidence BEFORE the fail-closed recording: a refused
    # run keeps its series for diagnosis (the spec's p99 procedure archives both runs').
    samples_path = ledger_path.with_name(ledger_path.name + f'.{run_kind}.samples.json')
    samples_path.write_text(json.dumps({
        'run': run_kind, 'expected_slots': expected, 'p99_ms': p99,
        'completed_slots': len(completed), 'timeout_slots': len(timeout_slots),
        'failure_kinds': kinds, 'slot_samples_ms': [round(s, 1) for s in samples]}, indent=1))
    record_harness_run(ledger, run_id=run_kind, bound_enabled=bound_enabled,
                       fleet_size=fleet_size, window_seconds=window_s,
                       request_timeout_s=LAW['request_timeout_s'],
                       semaphore_bound=LAW['semaphore_default_bound'],
                       concurrent_turn_admissions=admissions,
                       completed_slots=len(completed), timeout_slots=len(timeout_slots),
                       p99_ms=p99)
    for event in admission_events:
        record_turn_admission(ledger, turn_id=event['turn_id'], run_id=run_kind,
                              admitted_at=_iso(event['admitted_at']))
    for event in terminal_events:
        record_turn_terminal(ledger, turn_id=event['turn_id'], outcome=event['outcome'],
                             terminal_at=_iso(event['terminal_at']),
                             starvation_bound_s=LAW['starvation_bound_s'])
    for event in [e for e in events if e.get('kind') == 'depth']:
        record_queue_depth_sample(ledger, run_id=run_kind, sample_seq=event['seq'],
                                  sampled_at=_iso(event['sampled_at']), queue_depth=event['depth'],
                                  phase=event['phase'])

    facts = {'run_id': run_kind, 'bound_enabled': bound_enabled, 'p99_ms': p99,
             'slots': len(samples), 'completed_slots': len(completed), 'timeout_slots': len(timeout_slots),
             'mean_completed_ms': round(statistics.mean(completed), 1) if completed else None,
             'max_completed_ms': round(max(completed), 1) if completed else None,
             'failure_kinds': kinds,
             'admissions': len(admission_events), 'terminals': len(terminal_events),
             'depth_samples': len([e for e in events if e.get('kind') == 'depth'])}
    return facts


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--runs', default='red,green', help='comma-separated run kinds: red,green')
    parser.add_argument('--ledger', required=False,
                        default='planning/journey/hermes-gil/evidence/e3-turn-burst-bound/ledger.sqlite')
    parser.add_argument('--worker', action='store_true', help=WORKER_DOC)
    parser.add_argument('--events', help='the worker events JSONL path')
    parser.add_argument('--window-s', type=int, default=None, help='the worker window override')
    parser.add_argument('--admissions', type=int, default=None, help='the worker admissions override')
    args = parser.parse_args(argv)

    if args.worker:
        window_s = (args.window_s if args.window_s is not None
                    else int(os.environ.get('E3_HARNESS_WINDOW_S', LAW['measurement_window_s'])))
        admissions = (args.admissions if args.admissions is not None
                      else int(os.environ.get('E3_ADMISSIONS', LAW['concurrent_turn_admissions'])))
        return run_worker(args.events, window_s, admissions)

    run_kinds = [kind.strip() for kind in args.runs.split(',') if kind.strip()]
    unknown = [kind for kind in run_kinds if kind not in RUN_KINDS]
    if unknown:
        print(f'unknown run kinds {unknown}; valid: {RUN_KINDS}', file=sys.stderr)
        return 2
    window_s = int(os.environ.get('E3_HARNESS_WINDOW_S', LAW['measurement_window_s']))
    fleet_size = int(os.environ.get('E3_HARNESS_FLEET', LAW['fleet_size']))
    admissions = int(os.environ.get('E3_ADMISSIONS', LAW['concurrent_turn_admissions']))

    workdir = REPO_ROOT
    ledger_path = Path(args.ledger)
    if not ledger_path.is_absolute():
        ledger_path = workdir / ledger_path
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger = open_ledger(ledger_path)

    print(f'E3 repro harness — spec {SPEC_SHA256[:12]}…, ledger {ledger_path}')
    print(f'window {window_s}s, fleet {fleet_size}, admissions {admissions}, '
          f'request timeout {LAW["request_timeout_s"]}s, p99 threshold {LAW["p99_threshold_ms"]}ms')
    print('refusal proofs (R5-R7):')
    for proof in prove_refusals():
        print(f'  REFUSED {proof}')
    print()

    failures = []
    try:
        for run_kind in run_kinds:
            facts = conduct_run(run_kind, ledger, ledger_path, workdir, window_s, fleet_size, admissions)
            side = '>=' if facts['bound_enabled'] == 0 else '<'
            print(f'[{run_kind}] p99 {facts["p99_ms"]}ms {side} {LAW["p99_threshold_ms"]}ms | '
                  f'slots {facts["slots"]} (completed {facts["completed_slots"]}, timeout '
                  f'{facts["timeout_slots"]}) | admissions {facts["admissions"]} '
                  f'(terminals {facts["terminals"]}) | depth samples {facts["depth_samples"]}')
        print()
        print('acceptance queries (zero rows required):')
        all_zero = True
        for name, sql in ACCEPTANCE_QUERIES.items():
            rows = ledger.execute(sql).fetchall()
            status = 'PASS' if not rows else 'FAIL'
            print(f'  {name}: {status} ({len(rows)} finding rows)')
            if rows:
                all_zero = False
                for row in rows[:5]:
                    print(f'    {tuple(row)}')
        if not all_zero:
            failures.append('acceptance queries returned finding rows')
    except (RuntimeError, LedgerRefusal) as exc:
        failures.append(str(exc))

    if failures:
        print()
        for failure in failures:
            print(f'FAILURE: {failure}', file=sys.stderr)
        return 1
    print()
    print(f'PASS — the ledger {ledger_path} holds the run(s) {", ".join(run_kinds)} with the '
          f'red/green p99 sides forced by the harness_runs CHECKs and every acceptance query '
          f'returning zero rows.')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

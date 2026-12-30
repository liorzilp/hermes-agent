"""T2-deliberate-block — the E2-loop-lag-watchdog acceptance test (M3 + M4).

Committed spec: workstream ``p5_ws_e2708824978ec1a1a61e``, sha256
``04fbd853b73facbedff480c29e29ccabf0de7fe1d1b8ebbec0967158e6588100`` (spec-r6, gate decision
``p5_gd_39a0f7930f6afa228673`` approved; the spec's ``rejected_in_part`` records that T2 runs
against what E2 itself produces — this file is that deliverable).

Law parameters (values below ARE the committed law, from the spec's ``law_parameters``;
``V12-dump-law-binding`` binds ``lag_dump_threshold_ms``):

* ``heartbeat_period_ms`` = 250 — the schedule-vs-run heartbeat cadence; outside a deliberate
  block the heartbeat delta stays ``<=`` this.
* ``lag_dump_threshold_ms`` = 1000 — a lag above this writes a named-thread dump under
  ``~/.hermes/logs/loop-lag/`` plus one ``lag_dump_records`` row; log + dump, no process exit.

T2 pass law (verbatim): exit status 0; the test blocks the loop for longer than
``lag_dump_threshold_ms``, then asserts ONE ``lag_dump_records`` row with ``named_thread`` =
the blocked thread and ``process_exited`` = 0; outside the block the heartbeat delta stays
``<= heartbeat_period_ms``.

The spec's red case for this table — a sub-threshold lag or an empty thread name refused by the
``lag_dump_records`` CHECKs (proof refusals R1, R2) — is re-proved here against the real schema,
along with the M4 op's remaining fail-closed refusals (R3 invalid JSON, R4 process exit) and the
V12 fail-closed arm (a dump recorded while the ``lag_dump_threshold_ms`` law parameter row is
absent surfaces as V12 finding rows).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[5]
for _p in (REPO_ROOT, Path(__file__).resolve().parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from gateway.shutdown_watchdog import (
    DEFAULT_LOOP_LAG_DUMP_THRESHOLD_MS,
    DEFAULT_LOOP_LAG_HEARTBEAT_PERIOD_MS,
    LAG_DUMP_RECORDS_DDL,
    record_loop_lag_dump,
    start_loop_lag_watchdog,
)

LAW_HEARTBEAT_PERIOD_MS = 250
LAW_LAG_DUMP_THRESHOLD_MS = 1000
LOOP_THREAD_NAME = "e2-deliberate-block-loop"

# The committed law rows (spec ``law_parameters``) — the E2 epic binds exactly these two.
LAW_PARAMETERS_SEED = [
    # name, value, unit, source, pointer, source_phrase
    ("heartbeat_period_ms", 250, "ms", "architecture",
     "/continuation_architecture/element_ownership/2/content", "250 ms heartbeat"),
    ("lag_dump_threshold_ms", 1000, "ms", "architecture",
     "/continuation_architecture/element_ownership/2/content", ">1 s dump"),
]

# Spec ``module_ddl.law_parameters`` (verbatim bytes; the evidence capture script asserts these
# against the committed artifact before trusting any DB built from them).
LAW_PARAMETERS_DDL = """CREATE TABLE law_parameters (
  name TEXT PRIMARY KEY CHECK (length(name) > 0),
  value INTEGER NOT NULL CHECK (value > 0),
  unit TEXT NOT NULL CHECK (unit IN ('ms', 's', 'clients', 'admissions')),
  source TEXT NOT NULL CHECK (source IN ('architecture', 'intent')),
  pointer TEXT NOT NULL CHECK (substr(pointer, 1, 1) = '/'),
  source_phrase TEXT NOT NULL CHECK (length(source_phrase) > 0)
);"""

# Spec ``validation_queries`` V12-dump-law-binding (verbatim SQL; pass condition: 0 finding rows).
V12_DUMP_LAW_BINDING_SQL = (
    "SELECT dump_id FROM lag_dump_records WHERE lag_threshold_ms != "
    "(SELECT value FROM law_parameters WHERE name = 'lag_dump_threshold_ms') "
    "OR NOT EXISTS (SELECT 1 FROM law_parameters WHERE name = 'lag_dump_threshold_ms');"
)

_ROW_COLUMNS = ("dump_id, lag_ms, lag_threshold_ms, named_thread, window_start, "
                "dump_payload_json, process_exited")


def seed_law_parameters(db_path: Path) -> None:
    """Create + seed the law_parameters table with the committed E2 law rows (the op creates
    lag_dump_records itself, with the spec's exact DDL bytes)."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(LAW_PARAMETERS_DDL)
        conn.executemany(
            "INSERT OR REPLACE INTO law_parameters "
            "(name, value, unit, source, pointer, source_phrase) VALUES (?, ?, ?, ?, ?, ?)",
            LAW_PARAMETERS_SEED)
        conn.commit()
    finally:
        conn.close()


def run_deliberate_block_scenario(
    *,
    record_path: Path,
    dump_home: Path,
    block_s: float = 1.6,
    heartbeat_ms: float = DEFAULT_LOOP_LAG_HEARTBEAT_PERIOD_MS,
    threshold_ms: float = DEFAULT_LOOP_LAG_DUMP_THRESHOLD_MS,
    healthy_probes: int = 6,
    settle_probes: int = 3,
    poll_timeout_s: float = 20.0,
) -> dict:
    """The T2 scenario, reusable by the evidence capture: healthy schedule-vs-run heartbeats,
    ONE deliberate synchronous block of the loop thread for longer than ``lag_dump_threshold_ms``,
    then healthy heartbeats again. Runs a real asyncio loop on a NAMED thread — that thread is
    the blocked thread the row must name."""
    assert heartbeat_ms == LAW_HEARTBEAT_PERIOD_MS and threshold_ms == LAW_LAG_DUMP_THRESHOLD_MS
    assert block_s * 1000.0 > threshold_ms, "the deliberate block must outlast the dump threshold"
    loop = asyncio.new_event_loop()
    started = threading.Event()
    handle_box: dict = {}

    def _loop_main() -> None:
        asyncio.set_event_loop(loop)
        # Arm from the loop thread: the watcher captures the blocked thread's name at arm time.
        handle_box["handle"] = start_loop_lag_watchdog(
            loop, heartbeat_period_ms=heartbeat_ms, lag_dump_threshold_ms=threshold_ms,
            home=dump_home, record_path=str(record_path))
        started.set()
        loop.run_forever()

    from agent.memory_provider import spawn_context_thread
    loop_thread = spawn_context_thread(_loop_main, name=LOOP_THREAD_NAME, daemon=True)
    loop_thread.start()
    assert started.wait(timeout=5.0), "loop thread never started"
    handle = handle_box["handle"]
    assert handle is not None, "start_loop_lag_watchdog refused to arm"

    def _wait_probes(count: int) -> None:
        deadline = time.monotonic() + poll_timeout_s
        while len(handle.probe_records()) < count:
            assert time.monotonic() < deadline, (
                f"only {len(handle.probe_records())} probes after {poll_timeout_s}s (wanted {count})")
            time.sleep(0.02)

    try:
        # Phase A — healthy: the schedule-vs-run heartbeat runs on the loop's own cadence.
        _wait_probes(healthy_probes)
        deltas_before = handle.heartbeat_deltas_ms()
        n_before = len(deltas_before)

        # Phase B — the deliberate block: a synchronous sleep ON the loop thread, longer than
        # lag_dump_threshold_ms. This named thread is THE blocked thread; the watcher (an
        # independent OS thread) must dump and record while it is blocked, and never exit.
        block_started = threading.Event()

        async def _deliberate_block() -> None:
            block_started.set()
            # Deliberate sync sleep: blocking the loop IS the condition under test — noqa'd, not
            # refactored to asyncio.sleep (t_b2d6b69f, 2026-12-22).
            time.sleep(block_s)  # noqa: ASYNC251

        fut = asyncio.run_coroutine_threadsafe(_deliberate_block(), loop)
        assert block_started.wait(timeout=5.0), "block coroutine never started"
        fut.result(timeout=30.0)

        # Phase C — settle: the probe that spanned the block resolves, then fresh healthy probes.
        _wait_probes(n_before + 1 + settle_probes)
        time.sleep(0.1)
        probes_after = handle.probe_records()[n_before:]
        return {"deltas_before": deltas_before, "probes_after": probes_after,
                "dump_records": handle.dump_records(), "handle": handle}
    finally:
        handle.stop()
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=5.0)
        loop.close()


def test_t2_deliberate_block(tmp_path):
    """The T2 pass law, on real machinery: one block > lag_dump_threshold_ms, one
    lag_dump_records row naming the blocked thread, process_exited = 0, heartbeat deltas
    outside the block <= heartbeat_period_ms, and V12 satisfied on the real rows."""
    assert DEFAULT_LOOP_LAG_HEARTBEAT_PERIOD_MS == LAW_HEARTBEAT_PERIOD_MS, \
        "module default drifted off the committed heartbeat_period_ms law"
    assert DEFAULT_LOOP_LAG_DUMP_THRESHOLD_MS == LAW_LAG_DUMP_THRESHOLD_MS, \
        "module default drifted off the committed lag_dump_threshold_ms law"

    record_db = tmp_path / "lag-dumps.sqlite"
    seed_law_parameters(record_db)
    result = run_deliberate_block_scenario(record_path=record_db, dump_home=tmp_path)

    deltas_before = result["deltas_before"]
    probes_after = result["probes_after"]
    assert deltas_before, "no healthy probes before the block"
    assert len(probes_after) >= 2, "no probes after the block"

    # Outside the block the heartbeat delta stays <= heartbeat_period_ms. The probe that SPANS the
    # deliberate block (scheduled during it, run after it) is the only delta above the period.
    assert all(d <= LAW_HEARTBEAT_PERIOD_MS for d in deltas_before), deltas_before
    blocked = probes_after[0]
    assert blocked["delta_ms"] > LAW_LAG_DUMP_THRESHOLD_MS, probes_after
    assert blocked["lag_dump_fired"] is True
    assert all(p["delta_ms"] <= LAW_HEARTBEAT_PERIOD_MS for p in probes_after[1:]), probes_after

    # The watcher fired exactly one dump (one per pending probe) and the process never exited.
    dumps = result["dump_records"]
    assert len(dumps) == 1, dumps
    assert dumps[0]["named_thread"] == LOOP_THREAD_NAME
    assert dumps[0]["process_exited"] == 0
    assert dumps[0]["lag_ms"] > LAW_LAG_DUMP_THRESHOLD_MS
    assert dumps[0]["lag_threshold_ms"] == LAW_LAG_DUMP_THRESHOLD_MS

    # ONE lag_dump_records row: named_thread = the blocked thread, process_exited = 0.
    conn = sqlite3.connect(str(record_db))
    try:
        rows = conn.execute(f"SELECT {_ROW_COLUMNS} FROM lag_dump_records").fetchall()
    finally:
        conn.close()
    assert len(rows) == 1, rows
    (dump_id, lag_ms, lag_threshold_ms, named_thread, window_start, payload_json,
     process_exited) = rows[0]
    assert named_thread == LOOP_THREAD_NAME, rows[0]
    assert process_exited == 0, rows[0]
    assert lag_threshold_ms == LAW_LAG_DUMP_THRESHOLD_MS, rows[0]
    assert lag_ms > LAW_LAG_DUMP_THRESHOLD_MS, rows[0]
    assert conn_closed_json_valid(payload_json), rows[0]
    assert window_start and sqlite3_julianday_ok(window_start), rows[0]
    assert dump_id == dumps[0]["dump_id"], (dump_id, dumps[0]["dump_id"])

    # V12-dump-law-binding on the real rows: 0 finding rows (every dump carries the law threshold
    # and the lag_dump_threshold_ms law parameter row exists with that value).
    conn = sqlite3.connect(str(record_db))
    try:
        findings = conn.execute(V12_DUMP_LAW_BINDING_SQL).fetchall()
    finally:
        conn.close()
    assert findings == [], findings

    # The law's dump sink: a named-thread dump file under <home>/logs/loop-lag/.
    dump_dir = tmp_path / "logs" / "loop-lag"
    dump_files = sorted(dump_dir.glob("loop-lag-*.log"))
    assert len(dump_files) == 1, dump_files
    dump_text = dump_files[0].read_text(encoding="utf-8")
    assert '"event": "loop_lag_dump"' in dump_text
    assert f'"named_thread": "{LOOP_THREAD_NAME}"' in dump_text
    assert '"lag_ms"' in dump_text
    assert "most recent call first" in dump_text  # faulthandler all-thread stacks are present
    assert dumps[0]["dump_file"] == str(dump_files[0])


def conn_closed_json_valid(payload_json: str) -> bool:
    try:
        json.loads(payload_json)
        return True
    except ValueError:
        return False


def sqlite3_julianday_ok(value: str) -> bool:
    conn = sqlite3.connect(":memory:")
    try:
        return conn.execute("SELECT julianday(?) IS NOT NULL", (value,)).fetchone()[0] == 1
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# M4 op fail-closed refusals (spec precondition order) + the schema's own CHECKs (R1–R4)
# ---------------------------------------------------------------------------

def _good_row(**overrides) -> dict[str, Any]:
    row: dict[str, Any] = dict(lag_ms=1500, lag_threshold_ms=1000, named_thread="t",
                               window_start="2026-11-24T10:05:00Z",
                               dump_payload={"frames": []})
    row.update(overrides)
    return row


def test_op_refuses_sub_threshold_lag(tmp_path):
    # R1's clause: lag_ms <= lag_threshold_ms is refused (here: exactly at the threshold).
    with pytest.raises(ValueError, match="sub-threshold lag refused"):
        record_loop_lag_dump(tmp_path / "r1.sqlite", **_good_row(lag_ms=1000))
    # And strictly below it, including after ms-ceil coercion.
    with pytest.raises(ValueError, match="sub-threshold lag refused"):
        record_loop_lag_dump(tmp_path / "r1.sqlite", **_good_row(lag_ms=999.7))


def test_op_refuses_unnamed_thread(tmp_path):
    # R2's clause: an empty named_thread is refused.
    with pytest.raises(ValueError, match="unnamed thread refused"):
        record_loop_lag_dump(tmp_path / "r2.sqlite", **_good_row(named_thread=""))


def test_op_refuses_invalid_json_payload(tmp_path):
    # R3's clause: an invalid-JSON payload string is refused before it can reach the schema.
    with pytest.raises(ValueError, match="not valid JSON"):
        record_loop_lag_dump(tmp_path / "r3.sqlite", **_good_row(dump_payload="{not json"))


def test_op_refuses_process_exit(tmp_path):
    # R4's clause: process_exited != 0 is refused — the lag watcher never exits.
    with pytest.raises(ValueError, match="never exits"):
        record_loop_lag_dump(tmp_path / "r4.sqlite", **_good_row(process_exited=1))


def test_op_refusal_order_r3_before_r4(tmp_path):
    # The spec's precondition order: R3 (invalid JSON) fires before R4 (process exit) —
    # a row violating BOTH surfaces the JSON error, proving the checks' sequence.
    with pytest.raises(ValueError, match="not valid JSON"):
        record_loop_lag_dump(tmp_path / "order.sqlite",
                             **_good_row(dump_payload="{not json", process_exited=1))


def test_op_writes_exactly_one_row(tmp_path):
    db = tmp_path / "one.sqlite"
    dump_id = record_loop_lag_dump(db, **_good_row())
    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute(f"SELECT {_ROW_COLUMNS} FROM lag_dump_records").fetchall()
    finally:
        conn.close()
    assert len(rows) == 1 and rows[0][0] == dump_id
    assert rows[0][1] == 1500 and rows[0][2] == 1000 and rows[0][3] == "t" and rows[0][6] == 0


def test_schema_check_refuses_r1_r2_shapes(tmp_path):
    # The spec's red case: the lag_dump_records CHECKs themselves refuse a sub-threshold lag
    # (R1) and an empty thread name (R2) at the schema layer, independent of the op.
    conn = sqlite3.connect(str(tmp_path / "schema.sqlite"))
    try:
        conn.execute(LAG_DUMP_RECORDS_DDL)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"INSERT INTO lag_dump_records ({_ROW_COLUMNS}) VALUES "
                "('r1', 1000, 1000, 't', '2026-11-24T10:05:00Z', '{}', 0)")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"INSERT INTO lag_dump_records ({_ROW_COLUMNS}) VALUES "
                "('r2', 1500, 1000, '', '2026-11-24T10:05:00Z', '{}', 0)")
        assert conn.execute("SELECT COUNT(*) FROM lag_dump_records").fetchone()[0] == 0
    finally:
        conn.close()


def test_dump_without_law_row_surfaces_as_v12_findings(tmp_path):
    # The M4 precondition's fail-closed arm: a dump recorded while the lag_dump_threshold_ms law
    # parameter row is ABSENT is not refused by the op — it surfaces as V12 finding rows.
    db = tmp_path / "v12.sqlite"
    seed_law_parameters(db)
    conn = sqlite3.connect(str(db))
    conn.execute("DELETE FROM law_parameters WHERE name = 'lag_dump_threshold_ms'")
    conn.commit()
    conn.close()
    record_loop_lag_dump(db, **_good_row())
    conn = sqlite3.connect(str(db))
    try:
        findings = conn.execute(V12_DUMP_LAW_BINDING_SQL).fetchall()
    finally:
        conn.close()
    assert len(findings) == 1, findings  # the NOT EXISTS arm fires on the missing law row


# ---------------------------------------------------------------------------
# M3 production wiring: the gateway runner arms the lag watcher on its loop (config-gated)
# ---------------------------------------------------------------------------

def test_gateway_runner_arms_and_stops_the_lag_watcher(tmp_path, monkeypatch):
    # The runner arms the watcher at the LAW defaults on its own loop and stops it with the other
    # loop guards; the config opt-out (gateway.loop_lag_watchdog: false) leaves it unarmed.
    # HERMES_HOME is pinned to the tmp home so even a pathological scheduling hiccup could never
    # write a dump outside the test sandbox (same isolation as the liveness-watchdog tests).
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from gateway.run_startup import GatewayStartupMixin

    class _Runner(GatewayStartupMixin):
        def __init__(self, config):
            self.config = config
            self._loop_liveness_watchdog = None
            self._loop_floor_timer_handle = None
            self._loop_heartbeat_task = None
            self._loop_lag_watchdog = None

    loop = asyncio.new_event_loop()
    try:
        runner = _Runner(None)
        runner._start_loop_lag_watchdog(loop, None)
        handle = runner._loop_lag_watchdog
        assert handle is not None and handle.is_alive()

        class _Cfg:  # minimal config duck-type: the runner reads one attribute
            loop_lag_watchdog = False

        off = _Runner(_Cfg())
        off._start_loop_lag_watchdog(loop, _Cfg())
        assert getattr(off, "_loop_lag_watchdog", None) is None, "config opt-out must not arm"

        # Idempotent: a second arm call on a live runner keeps the existing handle.
        runner._start_loop_lag_watchdog(loop, None)
        assert runner._loop_lag_watchdog is handle

        # The stop path used at shutdown (the _stop_loop_liveness_guards tuple) disarms it.
        runner._stop_loop_liveness_guards()
        assert runner._loop_lag_watchdog is None
        handle.join(timeout=5.0)
        assert not handle.is_alive()
    finally:
        loop.close()

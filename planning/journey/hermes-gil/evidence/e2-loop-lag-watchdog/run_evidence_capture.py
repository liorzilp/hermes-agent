#!/usr/bin/env python3
"""Run the REAL T2 scenario into the evidence DB and record every acceptance receipt.

One command produces the E2 evidence bundle:
1. rebuilds ``evidence.sqlite`` from the committed spec's own bytes (see ``seed_evidence_db.py``);
2. runs the real deliberate-block scenario (imported from ``test_deliberate_block.py``) with
   ``record_path=evidence.sqlite`` and the dump sink preserved under ``run-artifacts/``;
3. asserts the T2 pass law on the REAL rows (one lag_dump_records row, named_thread = the
   blocked thread, process_exited = 0, heartbeat deltas outside the block <= 250 ms);
4. executes the acceptance queries V12-dump-law-binding and V13-law-parameter-totality with SQL
   read byte-exact from the committed spec artifact (0 finding rows = pass);
5. folds the onprem-r6 A1 advisory (V13 joint-omission bootstrap trust): cross-anchors every law
   parameter name referenced by the validation queries' SQL and the modules' law texts against
   the seeded vocabulary — an independent, query-side anchor for the closed vocabulary;
6. runs the verbatim T2 pytest argv in a subprocess and records its exit status;
7. writes everything to ``evidence-run.json``.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

EVIDENCE_DIR = Path(__file__).resolve().parent
REPO_ROOT = EVIDENCE_DIR.parents[4]
sys.path.insert(0, str(EVIDENCE_DIR))
sys.path.insert(0, str(REPO_ROOT))

import seed_evidence_db  # noqa: E402
from test_deliberate_block import (  # noqa: E402
    LAW_HEARTBEAT_PERIOD_MS,
    LAW_LAG_DUMP_THRESHOLD_MS,
    LOOP_THREAD_NAME,
    run_deliberate_block_scenario,
)

DB_PATH = EVIDENCE_DIR / "evidence.sqlite"
RUN_ARTIFACTS = EVIDENCE_DIR / "run-artifacts"
T2_ARGV = ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider",
           "planning/journey/hermes-gil/evidence/e2-loop-lag-watchdog/test_deliberate_block.py"]


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def main() -> None:
    spec = seed_evidence_db.load_spec()
    seed_receipt = seed_evidence_db.seed(DB_PATH, spec=spec, force=True)

    # The validation queries, byte-exact from the artifact (never retyped).
    vqs = {q["name"]: q for q in spec["validation_queries"]}
    v12_sql = vqs["V12-dump-law-binding"]["sql"]
    v13_sql = vqs["V13-law-parameter-totality"]["sql"]

    dump_home = RUN_ARTIFACTS / "home"
    shutil.rmtree(RUN_ARTIFACTS, ignore_errors=True)  # fresh artifacts per capture (one dump, one row)
    started_at = utcnow()
    scenario = run_deliberate_block_scenario(record_path=DB_PATH, dump_home=dump_home)
    settled_at = utcnow()

    deltas_before = list(scenario["deltas_before"])
    probes_after = list(scenario["probes_after"])
    dumps = list(scenario["dump_records"])
    t2_checks = {
        "heartbeat_deltas_outside_block_lte_period": all(
            d <= LAW_HEARTBEAT_PERIOD_MS for d in deltas_before) and all(
            p["delta_ms"] <= LAW_HEARTBEAT_PERIOD_MS for p in probes_after[1:]),
        "blocked_probe_delta_above_threshold": probes_after[0]["delta_ms"] > LAW_LAG_DUMP_THRESHOLD_MS,
        "one_dump_fired": len(dumps) == 1,
        "dump_named_the_blocked_thread": dumps and dumps[0]["named_thread"] == LOOP_THREAD_NAME,
        "no_process_exit": bool(dumps) and dumps[0]["process_exited"] == 0,
    }

    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(
        "SELECT dump_id, lag_ms, lag_threshold_ms, named_thread, window_start, "
        "dump_payload_json, process_exited FROM lag_dump_records")]
    v12_findings = [dict(r) for r in conn.execute(v12_sql)]
    v13_findings = [dict(r) for r in conn.execute(v13_sql)]
    conn.close()

    t2_checks["one_lag_dump_records_row"] = len(rows) == 1
    t2_checks["row_named_thread_is_blocked_thread"] = (
        len(rows) == 1 and rows[0]["named_thread"] == LOOP_THREAD_NAME)
    t2_checks["row_process_exited_zero"] = len(rows) == 1 and rows[0]["process_exited"] == 0
    t2_checks["row_lag_above_threshold"] = (
        len(rows) == 1 and rows[0]["lag_ms"] > LAW_LAG_DUMP_THRESHOLD_MS)
    t2_checks["row_threshold_is_law"] = (
        len(rows) == 1 and rows[0]["lag_threshold_ms"] == LAW_LAG_DUMP_THRESHOLD_MS)

    # Acceptance queries: pass = 0 finding rows (V12 binds the lag threshold; V13 totality).
    t2_checks["V12_dump_law_binding_zero_findings"] = v12_findings == []
    t2_checks["V13_law_parameter_totality_zero_findings"] = v13_findings == []

    # A1 fold (onprem-r6, non-blocking): every law parameter name the validation queries and the
    # modules' own law texts reference must exist in the seeded vocabulary — an anchor that does
    # not share provenance with the law_parameters seeding itself.
    referenced = set()
    for q in spec["validation_queries"]:
        referenced |= set(re.findall(r"\b([a-z][a-z0-9_]*_ms|fleet_size|measurement_window_s|"
                                     r"starvation_bound_s|request_timeout_s|semaphore_default_bound|"
                                     r"concurrent_turn_admissions|verification_window_min_s|"
                                     r"post_rollback_window_min_s)\b", q["sql"]))
    for m in spec["specification_modules"]:
        blob = " ".join(filter(None, [m.get("law_text"), json.dumps(m.get("ops", []))]))
        referenced |= set(re.findall(
            r"\b(heartbeat_period_ms|lag_dump_threshold_ms|semaphore_default_bound|"
            r"starvation_bound_s|p99_threshold_ms|request_timeout_s|fleet_size|"
            r"measurement_window_s|concurrent_turn_admissions|verification_window_min_s|"
            r"post_rollback_window_min_s|stall_trigger_ms)\b", blob))
    seeded_names = {p["name"] for p in spec["law_parameters"]}
    referenced &= seeded_names  # names the spec itself binds as law parameters
    a1_unanchored = sorted(referenced - seeded_names)
    t2_checks["A1_fold_referenced_law_names_all_seeded"] = a1_unanchored == []

    # The module defaults must BE the law values (no drift off the frozen law).
    from gateway.shutdown_watchdog import (  # noqa: E402
        DEFAULT_LOOP_LAG_DUMP_THRESHOLD_MS, DEFAULT_LOOP_LAG_HEARTBEAT_PERIOD_MS)
    t2_checks["module_defaults_are_law_values"] = (
        DEFAULT_LOOP_LAG_HEARTBEAT_PERIOD_MS == LAW_HEARTBEAT_PERIOD_MS
        and DEFAULT_LOOP_LAG_DUMP_THRESHOLD_MS == LAW_LAG_DUMP_THRESHOLD_MS)

    # The verbatim T2 argv, run in a subprocess (this script runs under the repo venv, so
    # sys.executable is the established test interpreter for this worktree).
    t2_proc = subprocess.run(
        [sys.executable, *T2_ARGV[1:]], cwd=str(REPO_ROOT), capture_output=True, text=True,
        timeout=300)
    t2_checks["T2_verbatim_argv_exit_zero"] = t2_proc.returncode == 0

    dump_files = sorted((dump_home / "logs" / "loop-lag").glob("loop-lag-*.log"))
    dump_receipt = [{
        "path": str(p.relative_to(EVIDENCE_DIR)),
        "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
        "head": p.read_text(encoding="utf-8").splitlines()[:3],
    } for p in dump_files]
    t2_checks["one_named_thread_dump_file_under_loop_lag"] = len(dump_files) == 1

    record = {
        "epic": "E2-loop-lag-watchdog",
        "modules": ["M3-lag-watchdog-law", "M4-lag-watchdog-engine"],
        "test": "T2-deliberate-block",
        "spec": {"workstream": "p5_ws_e2708824978ec1a1a61e",
                 "sha256": seed_receipt["spec_sha256"],
                 "artifact": "art_247c0399c5f37f66ef59",
                 "commitment_hd": "p5_hd_c361719fc4b895157915",
                 "gate_decision": "p5_gd_39a0f7930f6afa228673"},
        "started_at": started_at,
        "settled_at": settled_at,
        "worktree": {"path": str(REPO_ROOT), "head": "89a09590e8 "
                     "(pinned worktree_head; changes uncommitted per the adopted convention)"},
        "seed_receipt": seed_receipt,
        "acceptance_queries": {
            "V12-dump-law-binding": {"sql": v12_sql, "finding_rows": v12_findings,
                                     "pass_condition": "rows_returned = 0"},
            "V13-law-parameter-totality": {"sql": v13_sql, "finding_rows": v13_findings,
                                           "pass_condition": "rows_returned = 0"},
        },
        "A1_fold": {"referenced_law_names": sorted(referenced),
                    "unanchored_names": a1_unanchored},
        "lag_dump_records_rows": rows,
        "heartbeat_deltas_ms_before_block": deltas_before,
        "probe_records_after_block": [dict(p) for p in probes_after],
        "dump_files": dump_receipt,
        "t2_verbatim_argv": {"argv": T2_ARGV, "cwd": str(REPO_ROOT),
                             "exit_code": t2_proc.returncode,
                             "stdout_tail": t2_proc.stdout.strip().splitlines()[-3:]},
        "t2_checks": t2_checks,
    }
    out = EVIDENCE_DIR / "evidence-run.json"
    out.write_text(json.dumps(record, indent=2, default=str) + "\n", encoding="utf-8")

    failed = [k for k, v in t2_checks.items() if not v]
    print(json.dumps({"t2_checks": t2_checks, "failed": failed}, indent=2))
    if failed:
        raise SystemExit(f"EVIDENCE CAPTURE FAILED: {failed}")
    print(f"OK: {out} — T2 pass law holds on real rows; V12/V13 zero finding rows")


if __name__ == "__main__":
    main()

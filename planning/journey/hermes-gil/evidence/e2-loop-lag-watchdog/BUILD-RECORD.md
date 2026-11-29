# E2-loop-lag-watchdog — BUILD RECORD (M3 + M4, T2-deliberate-block)

**Workstream:** `p5_ws_e2708824978ec1a1a61e` — committed spec sha256 `04fbd853…8810` (frozen;
artifact `art_247c0399c5f37f66ef59`; commitment HD `p5_hd_c361719fc4b895157915`; gate decision
`p5_gd_39a0f7930f6afa228673` approved). **Worktree:** `/Users/user/gw-api-stall` @ `89a09590e8`
(pinned `worktree_head`), changes uncommitted per the adopted convention; this epic owns
`gateway/shutdown_watchdog.py` (M3 law names it).

## What was built

**M3 — the law machinery** (`gateway/shutdown_watchdog.py`, new machinery appended; no existing
function edited):

- `start_loop_lag_watchdog(loop, *, heartbeat_period_ms=250, lag_dump_threshold_ms=1000, …)`
  — the schedule-vs-run heartbeat: every `heartbeat_period_ms` a probe callback is scheduled on
  the loop (`call_soon_threadsafe`) and an independent OS thread measures scheduled→run.
  Outside a stall the delta stays well under the period (observed: 0.1–0.2 ms). A delta above
  `lag_dump_threshold_ms` fires ONE dump per pending probe — **while the block is live**, so the
  blocked thread's stacks are the payload — then keeps running. **Log + dump, no process exit.**
- `_write_loop_lag_dump(dump_dir, header)` — the named-thread dump under
  `<HERMES_HOME>/logs/loop-lag/`: a JSON header naming the blocked thread + the law values, then
  an all-thread faulthandler stack dump. Format mirrors `_write_watchdog_dump` so existing
  stack-dump readers parse both.
- `get_loop_lag_dump_dir(home)` — `<HERMES_HOME>/logs/loop-lag/` (the law's sink).
- Defaults `DEFAULT_LOOP_LAG_HEARTBEAT_PERIOD_MS = 250.0`,
  `DEFAULT_LOOP_LAG_DUMP_THRESHOLD_MS = 1000.0` — these ARE the committed law values
  (`law_parameters`); the period/threshold are deliberately NOT runtime-tunable config, so the
  machinery cannot drift off the frozen law silently (drift would surface as V12 finding rows).

**M4 — the engine** (same module): `record_loop_lag_dump(record_path, *, lag_ms,
lag_threshold_ms, named_thread, window_start, dump_payload, …)` — writes exactly one
`lag_dump_records` row with the spec's exact DDL bytes (`LAG_DUMP_RECORDS_DDL`; executed
verbatim so `sqlite_master.sql` stays byte-equal). Fail-closed refusals in the spec's own
order: sub-threshold lag (R1's clause), empty `named_thread` (R2), invalid-JSON payload (R3),
`process_exited != 0` (R4). A dump recorded while the `lag_dump_threshold_ms` law parameter row
is absent is NOT refused at the op — the spec's fail-closed arm for that shape is the V12
finding-row query (proved by test + capture).

**Production wiring:** `gateway/run_startup.py` — `GatewayStartupMixin._start_loop_lag_watchdog`
(armed in `_start_loop_liveness_guards` BEFORE the `loop_watchdog` master switch — a diagnostic
must survive an operator disabling the hard-exit backstop; stopped in
`_stop_loop_liveness_guards`). Config opt-out `gateway.loop_lag_watchdog: false` (default true)
added to `gateway/config.py`, `gateway/config_loader.py`, `hermes_cli/config_defaults.py`.

## The law values (from the spec's `law_parameters` — the only home of law values)

| parameter | value | unit |
|---|---|---|
| `heartbeat_period_ms` | 250 | ms |
| `lag_dump_threshold_ms` | 1000 | ms |

## Deliverables in this directory

- `test_deliberate_block.py` — **the T2 deliverable** (9 tests; see inventory below).
- `seed_evidence_db.py` — builds `evidence.sqlite` from the committed spec artifact's OWN bytes
  (sha256-gated; all 13 `module_ddl` statements executed and byte-verified against
  `sqlite_master.sql`; seeds `law_parameters` 12 + `required_law_parameters` 12 + `epics` 5 +
  `arch_elements` 9 + `ownership_manifest_rows` 9; leaves `lag_dump_records` EMPTY for the real
  run — evidence is observed, never invented).
- `run_evidence_capture.py` — one command: rebuilds the DB, runs the REAL deliberate-block
  scenario into it (dump sink preserved under `run-artifacts/`), asserts the T2 pass law on the
  real rows, executes V12/V13 with SQL read byte-exact from the artifact, runs the verbatim T2
  pytest argv, writes `evidence-run.json`.
- `evidence.sqlite` + `evidence-run.json` + `run-artifacts/…` — the captured evidence.

## Test inventory (`test_deliberate_block.py`)

1. `test_t2_deliberate_block` — THE T2 law: blocks a named loop thread 1.6 s (> 1000 ms), asserts
   ONE `lag_dump_records` row with `named_thread = "e2-deliberate-block-loop"` (the blocked
   thread) and `process_exited = 0`; heartbeat deltas outside the block ≤ 250 ms (the probe
   that spans the block is the only delta above the period); V12 = 0 finding rows on the real
   rows; one named-thread dump file under `logs/loop-lag/` with the faulthandler stacks.
2–5. `test_op_refuses_*` — the M4 fail-closed refusals: sub-threshold lag (incl. after ms-ceil),
   unnamed thread, invalid JSON, process exit.
6. `test_op_writes_exactly_one_row` — the happy path writes exactly one row.
7. `test_schema_check_refuses_r1_r2_shapes` — the spec's red case re-proved at the schema layer:
   the `lag_dump_records` CHECKs refuse R1/R2 shapes independent of the op.
8. `test_dump_without_law_row_surfaces_as_v12_findings` — the missing-law-row arm: V12 finding
   rows appear exactly when the law row is absent.
9. `test_gateway_runner_arms_and_stops_the_lag_watcher` — M3 production wiring: arming at the
   law defaults, config opt-out, idempotency, shutdown stop path.

## How to verify (gate-time)

```sh
# The verbatim T2 argv (spec `executable`), from the worktree root. The established test
# interpreter for this worktree is the repo venv (adopted-evidence env_notes):
cd /Users/user/gw-api-stall
PATH="$HOME/.hermes/hermes-agent/.venv/bin:$PATH" \
  python -m pytest -q -p no:cacheprovider \
  planning/journey/hermes-gil/evidence/e2-loop-lag-watchdog/test_deliberate_block.py
# → 9 passed, exit 0

# The full evidence capture (real rows + acceptance queries + verbatim argv receipt):
~/.hermes/hermes-agent/.venv/bin/python \
  planning/journey/hermes-gil/evidence/e2-loop-lag-watchdog/run_evidence_capture.py
# → all t2_checks true; V12 and V13 return zero finding rows; evidence-run.json written

# Acceptance queries by hand (pass = 0 finding rows):
sqlite3 planning/journey/hermes-gil/evidence/e2-loop-lag-watchdog/evidence.sqlite \
  "SELECT dump_id FROM lag_dump_records WHERE lag_threshold_ms != (SELECT value FROM law_parameters WHERE name = 'lag_dump_threshold_ms') OR NOT EXISTS (SELECT 1 FROM law_parameters WHERE name = 'lag_dump_threshold_ms');"
sqlite3 planning/journey/hermes-gil/evidence/e2-loop-lag-watchdog/evidence.sqlite \
  "SELECT r.name FROM required_law_parameters r WHERE NOT EXISTS (SELECT 1 FROM law_parameters l WHERE l.name = r.name) UNION ALL SELECT l.name FROM law_parameters l WHERE NOT EXISTS (SELECT 1 FROM required_law_parameters r WHERE r.name = l.name);"
```

## Observed (real run, 2026-11-24 ~09:57Z — `evidence-run.json`)

- Deltas before the block: `[0.1, 0.1, 0.1, 0.1, 0.2, 0.1]` ms; the blocked probe:
  `1547.4 ms` (dump fired); probes after: `[0.1, 0.1, 0.1]` ms — one episode above the period.
- One row: `lag_ms=1036 > 1000`, `lag_threshold_ms=1000` (the law), `named_thread
  = e2-deliberate-block-loop`, `process_exited=0`.
- The dump file's all-thread stacks captured the blocked thread **inside** `time.sleep` in
  `_deliberate_block` — the diagnostic caught the block in the act.
- `V12-dump-law-binding`: 0 finding rows. `V13-law-parameter-totality`: 0 finding rows.

## Advisory folds (non-blocking, folded opportunistically — never parked)

- **onprem-r6 A1 (V13 joint-omission bootstrap trust):** the closed vocabulary is seeded from
  the sha-verified artifact (unavoidably the same source for both tables), so the capture adds an
  independent anchor: every law parameter name referenced by the validation queries' SQL or the
  modules' law texts is cross-checked against the seeded vocabulary (12/12 anchored, 0
  unanchored — see `A1_fold` in `evidence-run.json`).
- **onprem-r6 A2:** historical wording only; the disposition holds in the present bytes — no
  action needed.

## Adoption boundary compliance

- Production stores read-only from tests: T2 uses `tmp_path` homes/DBs; the wiring test pins
  `HERMES_HOME` to the tmp home (verified: `~/.hermes/logs/loop-lag/` is never created by the
  suite). The capture run writes only inside this evidence directory.
- Credentials never in published bytes; personal archives out of scope; the decisions ledger was
  never touched (this record documents, it does not rewrite).


## Amendment (2026-11-28) — the R3/R4 refusal-order alignment

The epic-landscape gate review (openai seat, r5) caught the engine checking
`process_exited != 0` (R4) BEFORE the JSON-validity probe (R3) — the inverse of
the spec's declared precondition order. Fixed in `gateway/shutdown_watchdog.py`
`record_loop_lag_dump`: the JSON probe now precedes the R4 check, so a row
violating both surfaces the R3 error (the spec's order). The evidence suite
gains `test_op_refusal_order_r3_before_r4` (a both-violations row asserting the
JSON error) — 10 passed. The BUILD-RECORD's earlier "in the spec's own order"
prose now holds against the implementation, verified by the suite.

# On-loop synchronous state.db access — audit (2026-11-19)

Scope: `gateway/`, `tui_gateway/`, `hermes_cli/` — synchronous SQLite calls that can
execute on the asyncio event loop's thread (the #145999 class), plus the read-side
amplifiers of the same file (fresh read-only attaches per request, LIKE scans over
`state_meta`). Evidence base: native stall samples captured 2026-11-19
(`~/.hermes/logs/api-stall-catcher/`, storm window 17:55-18:11 and 21:09+), live-tree
code at HEAD `89a09590e8`.

The event loop is the main thread of the gateway process (`asyncio.run(start_gateway(...))`,
`gateway/run.py:5176`). During the sampled stalls the loop thread spent ~56% of samples
on GIL re-acquire paths (`PyEval_RestoreThread` / `take_gil`) after `kevent` wakeups —
the loop is starving, not busy. Two mechanisms feed it:

1. **On-loop blocking reads** (below): every synchronous SQLite call on the loop
   holds the GIL through `sqlite3_step` and the per-row `fetchall` handoffs, and waits
   on the SessionDB writer lock when the read pool's permits are exhausted.
2. **Per-row GIL churn off-loop** (not on-loop, but the same disease): `pysqlite_cursor_fetchall`
   → per-row `take_gil` under 130+ threads; bounded by Change 4's concurrency cap and
   shrunk by Change 1's pooled reuse (warm statement caches).

## A. Verified hot on-loop sites (fixed in this change set)

| # | Site | Caller chain | Why it runs on the loop | Fix |
|---|------|--------------|--------------------------|-----|
| A1 | `gateway/session_api_turn.py:346` `get_session_admission(authority.db, …)` | `_handle_session_chat` → `_run_agent` → `run_api_turn` → `observe_api_turn` (async, loop) | `observe_api_turn` is an async coroutine awaited by the aiohttp handler on the loop; the status snapshot read runs inline | `asyncio.to_thread` |
| A2 | `gateway/session_api_turn.py:373` `get_session_admission(…)` | same, drain-error arm | same | `asyncio.to_thread` |
| A3 | `gateway/session_api_turn.py:387` `_settled_api_result` → `admission_result(authority.db, …)` | `observe_api_turn:350,383` | called directly in the async frame at turn settle | `asyncio.to_thread` |
| A4 | `gateway/session_api_turn.py:152` `declared_api_session(authority.db, …)` | `admit_api_steps` between yielded steps | `run_steps_off_loop` drives the generator ON the loop; only `yield`ed writes reach workers | becomes a yielded step |
| A5 | `gateway/session_api_turn.py:177` `authority.db.get_session(sid)` | `admit_api_steps` (every admission) | same | becomes a yielded step |
| A6 | `gateway/session_api_turn.py:219` `retry_terminal_admission(authority.db, …)` | `_admit_api_payload` before first yield | same | becomes a yielded step |
| A7 | `gateway/session_authority.py:1045` `list_session_admissions(self.db, …)` | `_drain` → `_claim_with_retry` → `_claim_next` (async task on loop) | the authority pump is an asyncio task; reads run inside `claim_gate` on the loop | `asyncio.to_thread` |
| A8 | `gateway/session_authority.py:1069` `get_session_admission(self.db, …)` | `_claim_next` hosted-room arm | same | `asyncio.to_thread` |
| A9 | `gateway/session_authority.py:1096` `get_session_admission(self.db, …)` | `_claim_next` native-route arm | same | `asyncio.to_thread` |
| A10 | `gateway/session_authority.py:1156` `get_session_admission(self.db, …)` | `_refuse_head` (async) | same | `asyncio.to_thread` |
| A11 | `hermes_state.py:1715` `list_meta_prefix` LIKE scan | `hermes_cli/heartbeat.py:128`, `hermes_cli/loops.py:316,328` ← gateway idle gates (`run_idle_gates.py`, off-loop) and loop watchers | Off-loop here, but the LIKE plans as a full COVERING-INDEX SCAN of `state_meta` (~22 ms/pass on the 90k-row store; upstream twin #156962). Every 5 s sweep, per profile. | half-open range scan `key >= ? AND key < ?` |

## B. Verified hot read-side amplifiers (fixed by Change 1 / this change set)

| # | Site | Why it matters | Fix |
|---|------|-----------------|-----|
| B1 | `tui_gateway/methods_profiles.py:240` — `SessionDB(db_path, read_only=True)` per roster row per `profiles.list` poll (5 s per connection) | Fresh connect + FTS probe SELECTs + cold statement cache per poll; under store movement the roster cache is invalidated every sweep. This is the tui-rpc pool's fresh-connection prepare storm (native samples: 155-363 sqlite frames per tui-rpc thread, deepest in `resolveExprStep`/`sqlite3ExprDeleteNN`). | bounded, identity-checked pool of read-only handles (`hermes_state_readcache.py`) |
| B2 | `hermes_state.py` SessionDB read pool: 8 permits/file, 24/process, non-blocking | Beyond 8 concurrent readers, reads degrade to the WRITER lock (`_read_ctx`), serialising every poll behind flushes under load. The RPC read-cache (B1 fix) plus Change 4's bound shrink the concurrent-reader population. | structural note; the semaphore + read cache reduce pressure; no permit retune in this change set |

## C. Sites audited and classified (no change in this change set)

| Site | Classification |
|------|----------------|
| `gateway/platforms/api_server.py` messages/fork/chat handler bodies (~2730-2800) | already `asyncio.to_thread` — per work order, untouched |
| `hermes_cli/web_routers/status.py` `/api/status` | already `run_in_threadpool` for the ladder/config/identity reads; `read_runtime_status()` at :296 is a sub-ms small-file read kept as-is (probe endpoint must not add hop latency); `_auth_gate_status` in-memory |
| `gateway/run_idle_gates.py` idle gates | off-loop (`off_loop_gate` → executor hop) and `_get_session_db` is a cached-per-home handle; only the LIKE scan (A11) was the cost |
| `gateway/run_goals.py:561` loop watcher | already `await self._run_in_executor_with_context(list_active_loops)` |
| `gateway/session_authority.py` writes (`claim_session_input`, `cancel_session_input`, `reopen_*`) | already `tracked_write` off-loop discipline |
| `gateway/session_api.py` `run_steps_off_loop` drive loop | the drive itself only steps the generator on the loop; SQLite writes are the yielded values (correct design); the between-step reads were the gap (A4-A6) |
| `start_gateway` / login / adapter reconnect / `run_bootstrap` paths (27+ static edges) | once-per-process or rare-event paths; first-call cost, not convoy surface; recorded for a future sweep |
| `tui_gateway` stdio `entry.py` reader | blocking `sys.stdin.readline()` loop on the main thread — no asyncio loop in that reader; long RPCs already go to the tui-rpc pool |
| `tui_gateway/ws.py:387` | `server.dispatch` runs via `asyncio.to_thread` — off-loop |
| `gateway/session_ingress.py:301` `authority.runner._handle_message(event)` | turn execution entry — the convoy bound belongs at the pipeline level (Change 4), not per-DB-call |

## D. grep-level proof obligation

After the fixes, `gateway/` and `tui_gateway/` contain zero **new** synchronous SQLite
calls in async frames; the A-list sites are converted and the C-list is classified.
The raising-patch test (`tests/gateway/test_no_onloop_sqlite.py`) enforces the hot
routes mechanically: any sqlite call issued from the loop thread during those routes
raises, failing the suite.

## E. M2 addendum (2026-12-10 — the persistence-interface tree)

The tree this audit sampled (`89a09590e8`) was later rebuilt around the persistence
interface; the A-list conversions were lost in that rebuild and re-measured by the M1
law card's census (`t_cb84a5a0`, 2026-12-10: 11 distinct on-loop doors over the four
guard flows, this file's class verbatim). The M2 engine card (`t_5f846db4`) converted
every censused door with the same three shapes this audit's Fix column names —
`asyncio.to_thread` for async frames, yielded steps for the admission drives, and the
snapshot/publish split for loop-owned publication — plus the A11 half-open range scan
(`StoreHolder.list_meta_prefix`, `prefix_upper_bound`). The T1-guard-suite now passes
with every census empty (see `planning/journey/hermes-gil/evidence/e1-complete-onloop-offload/run-20261210-m2/`).
The C-list classifications carry over; the heal-replacement's single guarded point
lookup (A-list note in the restore publish half) remains the one classified storage
touch inside a loop-side publication.

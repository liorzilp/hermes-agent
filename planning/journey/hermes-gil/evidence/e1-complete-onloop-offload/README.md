# E1 lane — M1-onloop-offload-law: the no-onloop-SQLite guard suite (2026-12-10)

**Source:** hermes-gil E1 committed spec — work item `wi_fd09824db919d5417928`
(M1-onloop-offload-law), spec bundle `art_7810dafd86ef149d4c32` (digest
`e7cf9aeb8cd7052b6971c6807155c13fce4bd9ba9d7447a2cc5a90e017560c4c`), program spec
`04fbd853b73facbedff480c29e29ccabf0de7fe1d1b8ebbec0967158e6588100`, kanban card
`t_cb84a5a0`. Prior art: the inflight-snapshot-2026-11-19 guard suite (the "3 live
today") rebuilt for the persistence-interface tree, PLUS the OQ-2 fourth flow.

**M1 law (verbatim):** *Every state.db storage door executes off the event-loop
thread; the guard module is the oracle; the prefix probe keeps its EXPLAIN QUERY
PLAN SEARCH plan.*

**LAW ONLY — no engine change in this card.** M2 (the off-loop conversion,
`t_5f846db4`) is the separate gated card; this lane's recorded refusal is its
conversion census.

## Deliverables (working tree at `/Users/user/.hermes/hermes-agent`)

| file | what |
|---|---|
| `tests/gateway/test_no_onloop_sqlite.py` | **T1-guard-suite, four flows** — the M1 oracle. The committed guard module (`hermes_state_loop_guard`) records every state.db door opened on the event-loop thread; each flow clears the census, drives its measured leg, and asserts the census stayed empty. Flow 4 (OQ-2) drives the pending-publish continuation directly and is shape-tolerant (sync today, the awaited `asyncio.to_thread` split after M2), so the suite is the standing oracle across M2's conversion. |
| `tests/hermes_state/test_list_meta_prefix_range_scan.py` | **the prefix probe** — captures the exact SELECT the shipped prefix door runs and EXPLAIN QUERY PLANs THAT statement against the live store: SEARCH asserted, never assumed. |

## The recorded state — the t1-live refusal (RED pre-conversion, by doctrine)

```
tests/gateway/test_no_onloop_sqlite.py            4 failed  (run-20261210/t1-suite.output)
tests/hermes_state/test_list_meta_prefix_range_scan.py  1 failed, 2 passed  (run-20261210/prefix-probe.output)
```

Every T1 failure is a census refusal (each names its doors); the probe's failure is
the SEARCH assertion refusing the shipped LIKE door's `SCAN state_meta` plan. This is
the oracle refusing the unconverted tree — exactly the committed spec's own t1-live
row ("the oracle refusing the current tree") and the 2026-11-19 state-note's record
("2 of 3 failing (guard fires on the not-yet-converted _publish_pending gather) —
GREEN-phase failures of in-flight work"). **M2's landing is what turns both runs
green; its acceptance re-runs this suite for the 4-passed tail line.**

### The census (the M2 conversion input, run-20261210/t1-suite-sites.txt)

| flow | doors the census names |
|---|---|
| chat admission + turn settlement (the HTTP door) | `session_api.py:restore_api_session`, `session_api_turn.py:_admit_api_payload`, `session_api_turn.py:admit_api_steps`, `session_api_turn.py:observe_api_turn`, `session_authority.py:_handle`, `session_authority.py:_pending_rows`, `session_authority.py:logical_owner`, `session_authority.py:physical_target`, `session_persistence.py:_load_routing_rows_locked`, `session_results.py:admission_result` |
| replayed terminal turn (the observer's replay arm) | `session_api_turn.py:observe_api_turn`, `session_results.py:admission_result` |
| authority claim pump | `session_api.py:restore_api_session`, `session_authority.py:_handle`, `session_authority.py:_pending_rows`, `session_authority.py:physical_target`, `session_viewer_close.py:_busy` |
| **the pending-publish route (OQ-2, M2's named site)** | **`session_authority.py:_handle`, `session_authority.py:_pending_rows`** — verbatim the 2026-11-19 interruption note's pair |

11 distinct doors. Note `session_results.py:admission_result` is a hot-read
regression against the committed guard test's own MOVED_OFF_LOOP pin (the API path
re-introduced it in the persistence-interface rebuild); it is in M2's census.

### The oracle's teeth (run-20261210/raise-path-probe.output)

`hermes_state_loop_guard` in `raise` mode (the config.yaml production surface)
refuses an on-loop storage door with `LoopSessionDBCall` and leaves the identical
door on a worker thread clean: `RAISE_MODE_REFUSES_ON_LOOP` + `WORKER_THREAD_CLEAN`,
exit 0.

## T5 live at every gate (OQ-1 law)

Re-executed live from `/Users/user/projects/zbubu/adp` at each gate of this run
(build, proof, commit):

```
sqlite3 planning/journey/hermes-gil/evidence/e5-deploy-verification/ledger.sqlite \
  ".read planning/journey/hermes-gil/evidence/e5-deploy-verification/validation.sql"
sqlite3 planning/journey/hermes-gil/evidence/e5-deploy-verification-r2/ledger.sqlite \
  ".read planning/journey/hermes-gil/evidence/e5-deploy-verification-r2/validation.sql"
```

Both eras: **exit 0, empty output** (receipts `run-20261210/t5-live-era1.output`,
`t5-live-era2.output`, zero bytes). No `landed_changes` row is written for this
card: it is a no-deploy, test-only, LOCAL landing (the owner ruling 2026-12-10 —
nothing public); the ledgers are unchanged and T5 ran green over them live.

## Machine-frozen bounds (criterion 7 discipline)

`bounds.json` pins the sha256 of every delivered lane byte; `proof.py` re-derives
them on every run. Re-run the whole proof from the repo root:

```
.venv/bin/python planning/journey/hermes-gil/evidence/e1-complete-onloop-offload/proof.py
```

Exits 0 printing `E1-M1 PROOF: ALL CHECKS PASS (the recorded t1-live refusal state)`.

## Disclosures

1. **Acceptance-2 conflict (surfaced for ruling):** the card's criterion 2 ("tail
   line records **4 passed**") was calibrated on the spec-time converted worktree
   (the work item's own criterion 5 anticipated drift: "drift expected — recount
   and disclose"). The current tree lost those conversions in the persistence-
   interface rebuild, so a faithful strict rebuild records the refusal above. The
   committed spec's doctrine (the M2 op precondition: "a red T1 is a failed gate
   in M8's sequence… row t1-live shows the oracle refusing the current tree") and
   the M2 card's own acceptance ("guard red on the unconverted flow, green after")
   both record this RED as the expected pre-conversion state. Ruling requested:
   amend M1's criterion 2 to the post-M2 gate, or direct a weaker green-pinned
   variant.
2. **Tree drift:** the gw-api-stall worktree's 37 uncommitted conversion files
   were reset before the rebuild; the A1–A11 conversions (the off-loop admission
   steps, the observer's reads, the pending-publish split, the LIKE→range scan)
   are absent from the current tree — re-measured live and recorded in the census
   above. `_prefix_upper_bound` does not exist in this tree, so the prior art's
   bound-arithmetic tests are not rebuilt (they are M2's `hermes_state.py`
   conversion's own proof, re-runnable from the snapshot's worktree-diff.patch).
3. **The empty-prefix contract:** the current persistence door raises `ValueError`
   before any store access (a bounded read, never an enumeration) where the old
   facade returned `[]`; the probe asserts the current contract and documents it.
4. **The audit-doc unit** (`docs/audit/onloop-state-db-access-2026-11-19.md`) is
   in E1's declared file map but not in this card's acceptance; it stays with the
   M2 landing series (the file map's own unit).
5. **Environment:** on this machine (the repo cloned inside the payload home), a
   drain task that first imports `gateway.run` mid-test reads the real payload
   manifest and the home-I/O test guard kills the drain — the suite imports
   `gateway.run` at collection time (documented in its header). The committed
   `test_api_admission_off_loop.py` / `test_sessiondb_loop_guard.py` hang/fail the
   same way in single-file runs here; pre-existing, untouched by this card.
6. **Machine state:** see `run-20261210/machine-state.txt` (hermes-agent HEAD
   `b2b64a9e63` on `gateway-mcp-session-context-var-fallback`, Python 3.14.7,
   pytest 9.1.1, guard module last touched by `46d290382c`).

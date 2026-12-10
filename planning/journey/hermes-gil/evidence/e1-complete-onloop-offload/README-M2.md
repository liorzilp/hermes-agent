# E1 lane — M2-onloop-offload-engine: the off-loop conversion (2026-12-10)

**Source:** hermes-gil E1 committed spec — work item `wi_623870388f076d8c9f88`
(M2-onloop-offload-engine), kanban card `t_5f846db4`, gated on the M1 law card
`t_cb84a5a0` (whose RED census — 11 doors over the four guard flows — is this card's
conversion input). **Owner ruling 2026-12-10: LOCAL ONLY — nothing public; the upstream
suggestion (C61) stays parked.**

**The engine law (verbatim):** *the continuation splits into an IO half off-loop
(`asyncio.to_thread(self._pending_publication, …)`) and a loop half under the stream lock
that only masks the snapshot (`_publish_pending_publication`); every other state.db door
the guard trips converts the same way.*

## The named conversion — the pending-publish continuation

`SessionAuthority._publish_pending` (the 2026-11-19 interruption note's exact site) is
split in three, exactly as the card names it:

| piece | runs where | what |
|---|---|---|
| `_pending_publication(ref, transfers)` | worker thread (`asyncio.to_thread`) | the IO half: the session row's handle facts, the raw pending admissions, the steer transfers' terminal rows — every state.db read the `session.info` frame needs, no live-state touch |
| `_publish_pending_publication(ref, row, rows, moved)` | owner loop, under `event_stream.lock` | the loop half: only the live masking (`settling`, the `_pending_rows`/`pending_rows` cut) and the publish |
| `async def _publish_pending(ref)` | both | the continuation: `restore_retired` (in-memory no-op for live sessions), the gather via `asyncio.to_thread(self._pending_publication, ref, self._transfer_ids(...))`, then the loop half |

Same order (gather → mask → publish), same lock semantics (one stream-lock hold around
mask + publish; the steer-transfer ids are read on the loop before the gather and a
registration racing the gather is closed by the registrar's own publication, which
follows under the same lock). All **18 call sites** convert: `await` in the async frames
(`observe_api_turn`, `_commit_cancel`, `_resolved_unknown`, `execute_managed`,
`_publish`, `steer_queued`, `settle_and_deliver`, `reset_and_rehome_*`×2,
`retire_after_review`'s schedulers), async `then`-callbacks where `tracked_write`
already awaits coroutines (`_admitted`, the automation's `admitted` closure,
`_stamp_claim`), and `publish_transfers`/`publish_terminal` become async. The three
sites that publish under an **existing** lock hold (`_stamp_claim`, `_settle_cancelled`,
`execute_managed`'s unknown arm) gather **before** the lock — the stream lock
serializes worker-side publishers, so holding it across the gather would stall them;
each keeps its single lock hold around [pending publication + stamp/completion frames].

## The census conversion — all 11 doors, no allowlist

| M1 census door | the conversion |
|---|---|
| `session_api.py:restore_api_session` | split: `_restore_api_session_snapshot` (reads, worker-safe — also loads the store's routing index so the publish half's ensure-loaded is a no-op) + `_publish_restored_api_session` (loop half) + `restore_api_session` (sync door) + `restore_api_session_steps` (yielded step); `bind_api_steps` yields the snapshot and publishes in its resume |
| `session_api_turn.py:_admit_api_payload` | `store.admissions.retired_replay` becomes a yielded step; `check_api_turn` → `yield from check_api_turn_steps` |
| `session_api_turn.py:admit_api_steps` | `declared_api_session`, `authority.logical_owner`, `store.sessions.get` become yielded steps |
| `session_api_turn.py:observe_api_turn` | both `store.admissions.get` reads via `asyncio.to_thread`; `_settled_api_result` awaited |
| `session_authority.py:_handle` | the pending publication's loop half no longer calls it (the handle facts ride the gather); the sync door remains for `attach`/`resolve` (out of the four flows — disclosed below) |
| `session_authority.py:_pending_rows` | same: the masked view is computed in the loop half over the gathered rows; the sync door remains for its other callers |
| `session_authority.py:logical_owner` | yielded step in `admit_api_steps` (its census site) |
| `session_authority.py:physical_target` | read in the restore snapshot (worker) and via `asyncio.to_thread` in `retire_at_idle` |
| `session_persistence.py:_load_routing_rows_locked` | the store's lazy routing load rides the restore snapshot's worker step, so the loop-side `_ensure_loaded_locked` is a no-op |
| `session_results.py:admission_result` | `_settled_api_result` is async with both reads off-loop (the parent's measured regression — the hot read that had MOVED_OFF_LOOP and regressed — converts back) |
| `session_viewer_close.py:_busy` | `retire_idle`'s ledger-busy verdict via `asyncio.to_thread`, with the pinned check re-run after it so the verdict and the removal stay one loop step |

Plus the two named conversions beyond the 11: the pending-publish split (above) and the
**LIKE→range** prefix door — `persistence/sqlite/_state/common.py:prefix_upper_bound` +
`StoreHolder.list_meta_prefix` as a half-open BINARY key range (`key >= ? AND key < ?`),
planning as SEARCH where the LIKE planned as a COVERING-INDEX SCAN; the repository and
interface docstrings record the retired ASCII case-fold. The same-class reads in the
drives I restructured ride along: `_claim_next`'s API-branch check (steps via the new
`run_steps_in_workers`), `prepare_api_execution` → `prepare_api_execution_steps` driven
by `execute_admission`, `_restore_admitted` → `_restore_admitted_steps` in the Responses
retry path, `publish_transfers`' transfer rows, `replace_queued`'s re-read, and the
retirement family (`retire_at_idle`/`retire_idle`/`retire_closed`/`_retire_restored`
async with off-loop reads).

## The GREEN state (run-20261210-m2/)

```
tests/gateway/test_no_onloop_sqlite.py                                4 passed  (t1-suite.output)
tests/hermes_state/test_list_meta_prefix_range_scan.py                 3 passed  (prefix-probe.output)
tests/hermes_state/test_prefix_upper_bound.py                         3 passed  (prefix-probe.output)
raise-path probe: RAISE_MODE_REFUSES_ON_LOOP + WORKER_THREAD_CLEAN    exit 0    (raise-path-probe.output)
```

**T1: `4 passed` — this card's exit gate (the coordinator's ruling moved the tail line
here).** Every census is empty (`t1-suite-census.json`): no door remains on the loop
thread in any of the four flows. The prefix probe's SEARCH assertion now passes over the
captured range SELECT; the bound-arithmetic proof (the prior art's, restored for this
tree) lands as the NEW `tests/hermes_state/test_prefix_upper_bound.py` — M1's
byte-frozen probe file is untouched.

## The M1 supersession (reviewed, never quiet)

`proof.py` (M1's) re-run at this tree behaves exactly as its own docstring recorded it
would once M2 landed ("*The M2 card's landing flips both expectations; its proof asserts
4 passed*"): its two RED expectations fail (`run-20261210-m2/m1-proof-supersession.output`)
while its raise-path, T5 and **bounds** checks still pass — all 16 M1-pinned bytes match,
because M2 did not modify any M1 deliverable. This lane's own proof is `proof-M2.py`
(asserting the GREEN state); M1's lane stands as the frozen RED record.

## T5 live at every gate (the OQ-1 law)

Re-executed live from `/Users/user/projects/zbubu/adp` at each gate of this run
(build, regression, proof, commit): both E5 eras exit 0, empty output
(`t5-live-era1.output`, `t5-live-era2.output`). No `landed_changes` row is written: this
is a no-deploy, LOCAL landing (the owner ruling).

## Machine-frozen bounds (criterion-7 discipline)

`bounds-M2.json` pins the sha256 of every M2-delivered lane byte and the two M2 test
files; `proof-M2.py` re-derives them on every run. Re-run the whole proof from the repo
root:

```
.venv/bin/python planning/journey/hermes-gil/evidence/e1-complete-onloop-offload/proof-M2.py
```

Exits 0 printing `E1-M2 PROOF: ALL CHECKS PASS (the converted, green state)`.

## Regression scope

- The directly-touched test files + the two check-stub-coupled tests + the Responses family
  + `tests/hermes_state/`: **115 passed, 6 skipped** (`regression-touched.output`).
- **The a→buzz slice A/B** (`regression-slice-ab.txt`, both raw outputs in the lane): the
  alphabetical first ~2,800 tests of `tests/gateway` (the conversion's surface), run under
  the identical argv with the M2 diff and with it stashed:
  **M2 29 failed / 1982 passed vs baseline 33 failed / 1978 passed — the M2-only failure
  set is EMPTY** (every remaining failure reproduces on the stashed baseline: the
  pre-existing home-I/O manifest artifacts, the shell-probe artifacts and the flaky
  daemon family; M2 passes 4 tests the baseline flakes on).
- `tests/persistence_sqlite/housekeeping` (the holder change): 9 auto-vacuum failures,
  **A/B-identical on the stashed baseline** (same names both sides) — pre-existing.
- **Pre-existing, disclosed, not caused by M2:** the `lark_oapi.__spec__ is not set`
  collection error when the three feishu test files collect inside a whole-`tests/gateway`
  run (they pass individually, both sides); isolated single-file runs of
  `test_authority_pause_recovery` / `test_adversarial_responses_pending` die on the
  mid-test `hermes_bootstrap` payload-manifest import (M1's disclosure 5 — both sides;
  the suite's collection-time `gateway.run` import is the cache-hit workaround).
- The whole-suite run (18,495 tests) is ~4 h on this machine; the slice A/B above is the
  bounded, decisive equivalence check over the conversion's surface.

### The two test-coupling fixes (tests stubbing the retired sync door)

`test_api_route_heal_minted` and `test_authority_pause_recovery` monkeypatched the sync
`check_api_turn` door; the pump now drives `check_api_turn_steps`, so their stubs became
no-op generators over the steps shape (verified: `5 passed` beside the T1 suite, whose
collection import makes the manifest chain a cache hit).

## Disclosures

1. **The retired-restore arm** of `restore_retired` (a conversation retired out of
   memory coming back) still runs its full restore on the loop inside
   `_publish_pending`/`_schedule` — an in-memory no-op for every live session (all four
   flows), and its honest split (`restore_local_session`'s catch-up write path) is a
   card-sized conversion of its own, out of the M1 census.
2. **`_handle`/`_pending_rows` sync doors remain** for `attach`/`resolve` (the viewer
   join path) — not driven by any of the four guard flows, not in the census.
3. **`_claim_next`'s LOCAL-platform arm** (`restore_local_session` inline) and
   `wake_after_worker`'s `logical_owner` are the same class but out of the flows'
   census; left for the local-arena card.
4. **The settle-recovery except-arm** reads `admission_result` under the stream lock
   (the failed-settlement recovery path — rare, not in the flows).
5. **The heal-replacement's one indexed point lookup** stays in the restore publish
   half, guarded by a live routing conflict (classified in
   `docs/audit/onloop-state-db-access-2026-11-19.md` — the audit doc lands with this
   series per the M1 file map, with an M2 addendum).
6. **`_interactive`'s first-touch `sessions.list_row`** inside the loop half's receipt
   build (cached per session) — identical to the pre-M2 behavior and pre-warmed before
   every measured leg in the flows; a per-session one-shot read.
7. **The fallback-routing reconcile** (`_reconcile_recovered_routing_locked`) on a
   fallback-only startup load (the degenerate no-DB path) remains a loop read.
8. **Timing windows accepted by the split** (prior-art shape): the pending publication's
   session-row read happens at gather time, not under the stream lock (a delete
   committing between the two publishes a frame where the sync continuation refused);
   the steer-transfer ids are read on the loop before the gather (racing registrations
   are closed by the registrar's own publication).
9. **The M1-pinned bytes are untouched** (bounds verified in the supersession record);
   M2's bound-arithmetic proof is a new file, not an edit of the frozen probe.

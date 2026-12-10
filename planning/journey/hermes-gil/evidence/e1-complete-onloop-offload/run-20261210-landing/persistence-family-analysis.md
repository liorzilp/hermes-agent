# The persistence-family finding (G4) — four-way A/B, card t_82f0d456 (2026-12-10)

**STATUS: RESOLVED BY THE COORDINATOR'S 2026-12-10 RULING — option (a).** The gate is
amended to "zero landing-caused failures + every recorded baseline matched exactly";
the landing committed as staged (unchanged bytes, unchanged receipts). The evidence
below stands as the disclosure record. The single flipped test
(`test_list_prefix_answers_the_store_like_rows_in_table_order`) gets the coordinator's
follow-up card (update to the BINARY range semantics, with pre/post receipts).

*The original stop-point disclosure follows unchanged:*

**this was the ONE red gate of the landing as first run. Per the card's hard rule the landing
is STOPPED before its commit — disclosed here at full strength for the coordinator's
ruling. Nothing was weakened; the E2 four-path port and every receipt stand uncommitted
in the tree, sha-pinned, ready to commit the moment the ruling lands.**

## What was run

The persistence family (`tests/persistence_sqlite/housekeeping` +
`tests/persistence_sqlite/core`, the M2 broad argv), on the LANDED tree (M2's commit
`80b3e0e619` + the E2 four-path port): **71 failed, 1128 passed, 66 skipped, 1 error**
(19:47 min; machine load avg 12.5/18 cores — unrelated jobs). Re-run of the 71 failures
verbatim: 69 failed, 1 passed — **deterministic, not load-flakiness**
(`regression-persistence.txt`, `regression-persistence-flakecheck.txt`).

## The four-way A/B (the house A/B law — both sides in clean worktrees outside ~/.hermes)

The 71 failed node IDs re-run under `/Users/user/.hermes/hermes-agent/.venv/bin/python`:

| tree | HEAD | E2 four-path | result |
|---|---|---|---|
| the landed tree (main checkout) | 80b3e0e619 + port | yes | 69 failed, 1 passed |
| clean worktree `wt-persist-base` | 80b3e0e619 | no | 69 failed, 1 passed |
| clean worktree `wt-persist-e2` | 80b3e0e619 | yes (sha c2c26922…) | 69 failed, 1 passed |
| clean worktree `wt-persist-pre` | b2b64a9e63 (pre-epic) | no | 68 failed, 2 passed |

Receipts: `ab-wt-persist-{base,e2,pre}.txt` + their `-failed` lists.

**Conclusion 1 — the landing causes ZERO persistence failures:** the landed tree, the
base worktree and the E2 worktree fail identically (set-diff empty). The E2 four-path
is exonerated by direct A/B.

**Conclusion 2 — 68 of the 69 failures predate the entire E1+E2 epic:** they fail
identically at `b2b64a9e63` (the state M1 started from). No green receipt for this
family exists anywhere (searched the adp evidence lanes and the kanban attachments —
the only recorded persistence baseline is M2's committed "housekeeping 9 auto-vacuum
failures, A/B-identical, pre-existing", which this run matches EXACTLY: 7
`test_auto_prune_and_vacuum` + 1 `test_auto_vacuum_in_process_holder_gate` + 1
`test_auto_vacuum_holder_gate`). The core-family failures (repair/FTS/holder/malformed
families) were never run green by any card on this machine.

**Conclusion 3 — exactly ONE test flipped since pre-epic, and it traces to the E1
bytes (M2's intended conversion), not to the E2 port:**

```
tests/persistence_sqlite/core/test_backend.py::test_list_prefix_answers_the_store_like_rows_in_table_order
```

Failure mode (verbatim, on the base worktree — i.e. WITHOUT the E2 port):

```
assert [entry.key for entry in repository.list_prefix("loop:")] == ["loop:b", "LOOP:x", "loop:a"]
E       AssertionError: assert ['loop:a', 'loop:b'] == ['loop:b', 'LOOP:x', 'loop:a']
```

The test pins the OLD LIKE semantics (ASCII case-insensitive: `LOOP:x` matched the
`loop:` prefix). M2's landed conversion is the half-open **BINARY** key range — the
case-fold retirement is M2's own documented, intended behavior ("the repository and
interface docstrings record the retired ASCII case-fold" — README-M2). This is a stale
test expectation of the same class as the two coupling fixes M2 made
(`test_api_route_heal_minted`, `test_authority_pause_recovery`) — one the fix sweep
missed. It is OUT OF this card's frozen scope to modify it (the landing stages only
the proven diffs; no repo bytes beyond them).

## The gate states at the stop point

- Guard suite GREEN: T1 **4 passed**; probes **6 passed**; raise-path both halves
  (proof-M2.py exit 0 pre- and post-port).
- T2 **10 passed** on the landed tree; DDL three-way **True**; law pins exact
  (defaults 59/60 = 250.0/1000.0, wiring 714/718/749, toggle 2087).
- Watchdog family **35 passed 1 skipped** — EXACT match of the M3/M4 receipt.
- Startup/config family **32 passed** — EXACT match of the M3 receipt.
- Config-defaults family **176 passed 4 skipped** — EXACT match of the M3 receipt.
- Persistence family: housekeeping **9/9 = M2's baseline EXACT**; core family —
  pre-epic breakage + the one stale case-fold test above; **zero landing-caused**.
- T5 live green at every gate (both E5 eras, exit 0, empty; validation.sql sha =
  spec pin).
- Staging diff: exactly the E2 four-path + this lane's receipts; E1 untouched
  (byte-verified); no repo bytes reverted.

## The ruling requested (mirrors M1's 2026-12-10 option-a precedent)

(a) **Amend the persistence gate to "zero landing-caused failures + every recorded
baseline matched exactly"** — the 68 pre-epic machine failures and the one stale
case-fold test are disclosed as pre-existing/intended-class; the landing commits as
staged (recommended: every checkable-against-a-recorded-green-receipt gate is EXACT,
and the E2 port is proven innocent by direct A/B); the stale test's update rides a
small follow-up card (same shape as M2's two coupling fixes). Or
(b) **hold the landing green-gated on the core family** — the E2 port stays
uncommitted in the tree per the M3 convention until a fix card lands the stale-test
update (and, if ruled, the machine-level 68 — which predate the epic and were never
in any card's scope).

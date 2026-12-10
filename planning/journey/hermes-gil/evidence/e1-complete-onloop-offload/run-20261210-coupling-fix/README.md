# E1 coupling fix — the stale LIKE case-fold test updated to M2's BINARY range semantics (2026-12-10, card t_9f101e52)

**Source:** the coordinator's mint during the t_82f0d456 landing close (ruling option-a,
2026-12-10): "update test_backend.py::test_list_prefix_answers_the_store_like_rows_in_table_order
to the BINARY range semantics (documented intended change; include the pre/post receipt)."
Sequenced AFTER the landing card's commits (its close verified HEAD `44f4016398`, tree clean)
per the mint's no-tree-contention clause; the landing's receipts defined the expected shape.

**What changed:** exactly one test function in `tests/persistence_sqlite/core/test_backend.py`
— the whole staging diff is `the-diff.txt`; the file is otherwise byte-identical
`b2b64a9e63`..HEAD (verified: empty diff pre-epic..pre-card). No engine byte touched: the
conversion is committed and sealed in the M2 series (`80b3e0e619`;
`StoreHolder.list_meta_prefix` = the half-open BINARY key range
`key >= prefix AND key < prefix_upper_bound(prefix)`, planning as
`SEARCH state_meta USING INDEX sqlite_autoindex_state_meta_1 (key>? AND key<?)`).

The stale test pinned the RETIRED LIKE semantics — the ASCII case-fold (`LOOP:x` answering
`loop:`) and the stored-order answer of the LIKE table scan. The rewrite
(`test_list_prefix_answers_the_store_range_rows_in_key_order`) pins the landed contract:

- **case-SENSITIVE prefix match** — `LOOP:x` is stored (`repository.get("LOOP:x") == "LOOP:X"`
  pins the row exists) but does NOT answer `loop:` — the very case the old test exercised;
- **exact-prefix match** — `loop:a`/`loop:b` answer; `loopy` (shares `loop`, lacks the
  colon) does not;
- **rows answer in the store's BINARY key order** — the PRIMARY KEY order the range seeks,
  not the order they were stored: `('loop:a', 'LOOP:A')` before `('loop:b', 'again')`
  although `loop:b` was stored first; the value overwrite pins the in-place row update.

## The gate record (T5 live at every gate — both E5 eras, exit 0, stdout 0B, stderr 0B)

| gate | leg | receipt | recorded state |
|---|---|---|---|
| G1 | RED — the stale expectation on the LANDED tree (the PRE receipt; the tree's own pre-rewrite bytes, run before any rewrite — no checkout dance needed) | `red-stale-expectation-landed.txt` | rc 1, `1 failed in 1.02s` — `AssertionError: assert ['loop:a', 'loop:b'] == ['loop:b', 'LOOP:x', 'loop:a']` (test_backend.py:167) |
| G1 | the T-suite FIRST run at the committed argv (whole affected file, pre-rewrite) | `tsuite-first-run.txt` | rc 1, `1 failed, 26 passed in 13.09s` |
| G2 | RED — the NEW test on the PRE-CONVERSION shape: clean worktree `wt-9f101e52-pre` @ `b2b64a9e63` (pre-epic, the LIKE case-fold engine), the worktree's copy of the file replaced by the rewritten bytes, the live venv interpreter with cwd=worktree (the landing's own A/B method); worktree removed after the leg | `red-new-test-pre-conversion.txt` | rc 1, `1 failed in 2.13s` — `At index 0 diff: ('loop:b', 'again') != ('loop:a', 'LOOP:A')`, `Left contains one more item: ('loop:a', 'LOOP:A')` (the case-fold answering; test_backend.py:172) |
| G3 | GREEN — the NEW test on the LANDED tree (the POST receipt) | `green-new-test-landed.txt` | rc 0, `1 passed in 0.94s` |
| G4 | regression — the whole affected file (the A/B against the first run: ONLY the one node flipped, the other 26 unchanged) | `regression-test-backend-file.txt` | rc 0, `27 passed in 13.52s` |
| G4 | regression — the M1 guard suite tail | `regression-guard-suite.txt` | rc 0, `4 passed in 8.27s` |
| G4 | regression — M2's own range suites (the prefix probe + the bound arithmetic) | `regression-range-neighbors.txt` | rc 0, `6 passed in 3.52s` |
| G5 | closing — the old expectation briefly checked out again at the committed tree (from `44f4016398`), RED re-demonstrated, restore sha-verified | `closing-red-recheck-old-expectation.txt` | rc 1 (the RED re-check), restore sha == the bounds pin |
| G5 | closing — the T-suite SECOND run, fresh at HEAD post-commit | `tsuite-closing-run.txt` | rc 0, `27 passed` |
| G5 | closing — the guard suite fresh at HEAD | `closing-guard-suite.txt` | rc 0, `4 passed` |
| G5 | closing — proof.py at HEAD (node + file + guard + range + T5 + bounds) | `proof-closing.txt` | exit 0, `T9F101E52-COUPLING-FIX PROOF: ALL CHECKS PASS` |

T5 receipts: `t5-live-g1-red-stale.txt`, `t5-live-g2-red-pre.txt`,
`t5-live-g3-green.txt`, `t5-live-g4-regression.txt`, `t5-live-g5-closing.txt` — every gate:
`e5-deploy-verification` (validation.sql sha256 `381f5339cff7b4de13885e2adc41f2ed9a86897480cef60ebebd285e847757a4`
= the spec reads pin) and `e5-deploy-verification-r2` (sha256
`f09af95b4ca3d440c6d904a5b0d835019ceb98fd3f3c59f373bc9b70ab7b37d0`), both exit 0 with
empty stdout/stderr — argv and cwd recorded in each receipt header.

The engine-semantics probe (`ddl-and-plan-probe.txt`): `state_meta` DDL
`CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT)` (rowid table, PK autoindex);
the range plans `SEARCH state_meta USING INDEX sqlite_autoindex_state_meta_1 (key>? AND key<?)`;
`list_prefix("loop:")` answers `[('loop:a', 'LOOP:A'), ('loop:b', 'again')]` with
`LOOP:x` retrievable by exact key but not answered.

**Pre-commit hook:** the delivered test bytes passed the repo lint clean; the hook's first
run flagged 2 `subprocess-run-without-check` findings in this lane's own `proof.py` — fixed
by adding explicit `check=False` (the proof inspects return codes itself), findings kept at
`hook-precommit-first-run-findings.txt`, clean passing re-run at `hook-precommit.txt`.
No `--no-verify` needed (unlike the landing's frozen E2 bytes).

## Acceptance tally (the brief's criteria, one-for-one)

1. **Rewrite the test to the range semantics** (`list_meta_prefix`, BINARY half-open range
   via `prefix_upper_bound`; case-SENSITIVE; exact-prefix; the old case re-exercised) —
   **DELIVERED** (the rewritten function; the four pinned clauses above).
2. **Only this test file; no engine bytes touched** — **DELIVERED** (`the-diff.txt` is the
   entire staging diff: one function in one test file; the M2 series `80b3e0e619` untouched).
3. **RED on the pre-conversion shape + GREEN on the landed tree; the affected persistence
   core subset + the M1 guard suite tail (`4 passed`) as regression neighbors; T5 live at
   every gate; receipt in the e1 lane (`run-20261210-coupling-fix/`)** — **DELIVERED**
   (G1 + G2 are the two RED arms — the stale expectation red on the landed tree, the new
   expectation red on the pre-conversion engine; G3/G4/G5 the green and regression legs;
   every gate carries a T5 receipt; this directory is the receipt).
4. **Disclosure form per the skill discipline (acceptance tally + drift disclosures);
   APPEND_ONLY lane commits; nothing public; local only** — **DELIVERED** (this README is
   the tally + drift + how-to-re-verify; the lane commits add this one new directory (pure
   append) plus the one test-file modify; nothing pushed — branch stays local).

## Drift disclosures

- **Node-ID rename:** the frozen records citing the OLD node id (the landing's four-way
  A/B receipts, `persistence-family-analysis.md`, card comments) stand as history. The
  rewrite renames the test because the old name itself encoded the retired semantics
  (`like_rows`) and the retired order claim (`in_table_order` = the stored/rowid order of
  the LIKE table scan). The old bytes remain recoverable verbatim at `44f4016398`.
- **"Table order" resolved:** the mint's "answers rows in table order" reads, on the landed
  engine, as the store's BINARY key order — `state_meta` is a rowid table and the range
  seeks the PK autoindex, so rows answer key-ordered (`loop:a` before `loop:b`), NOT in
  stored order. Pinned by the receipted G1 failure `['loop:a', 'loop:b']` and the probe.
- **Pre-existing family failures untouched:** the 68 pre-epic persistence-family failures
  and the housekeeping 9 (the landing's `persistence-family-analysis.md`, ruling option-a)
  are outside this card's scope; the one file this card touches is fully green (27 passed).
- **G2 method:** the landing's own A/B law — clean worktree outside `~/.hermes` at the
  pre-epic commit, the live venv interpreter with cwd=worktree. The worktree was removed
  after the leg; the live tree never held pre-epic bytes.
- **T5 receipt format:** M2's lane recorded T5 as empty capture files; these receipts
  follow the landing's richer header+per-era-lines format (the mint: "the landing's
  receipts define the expected shape"). The r2-era validation.sql has its own sha
  (`f09af95b…`); the landing's receipts quoted only the era-1 spec pin.

## How to re-verify (committed argv, cwd = the hermes-agent repo root)

    # G1 / G5 RED arm (the old expectation, briefly checked out):
    git checkout 44f4016398 -- tests/persistence_sqlite/core/test_backend.py
    rm -f tests/persistence_sqlite/core/__pycache__/test_backend*.pyc
    .venv/bin/python -m pytest -q -p no:cacheprovider "tests/persistence_sqlite/core/test_backend.py::test_list_prefix_answers_the_store_like_rows_in_table_order"   # 1 failed
    git checkout HEAD -- tests/persistence_sqlite/core/test_backend.py   # restore (sha == bounds pin)
    # G2 RED arm (the new test on the pre-conversion engine):
    git worktree add --detach /Users/user/projects/zbubu/wt-9f101e52-pre b2b64a9e63
    cp tests/persistence_sqlite/core/test_backend.py /Users/user/projects/zbubu/wt-9f101e52-pre/tests/persistence_sqlite/core/
    cd /Users/user/projects/zbubu/wt-9f101e52-pre && /Users/user/.hermes/hermes-agent/.venv/bin/python -m pytest -q -p no:cacheprovider "tests/persistence_sqlite/core/test_backend.py::test_list_prefix_answers_the_store_range_rows_in_key_order"   # 1 failed
    cd /Users/user/.hermes/hermes-agent && git worktree remove --force /Users/user/projects/zbubu/wt-9f101e52-pre
    # G3 (GREEN) and the G4 neighbors:
    .venv/bin/python -m pytest -q -p no:cacheprovider "tests/persistence_sqlite/core/test_backend.py::test_list_prefix_answers_the_store_range_rows_in_key_order"    # 1 passed
    .venv/bin/python -m pytest -q -p no:cacheprovider tests/persistence_sqlite/core/test_backend.py      # 27 passed
    .venv/bin/python -m pytest -q -p no:cacheprovider tests/gateway/test_no_onloop_sqlite.py             # 4 passed
    .venv/bin/python -m pytest -q -p no:cacheprovider tests/hermes_state/test_list_meta_prefix_range_scan.py tests/hermes_state/test_prefix_upper_bound.py   # 6 passed
    # G5 closing (at HEAD):
    .venv/bin/python planning/journey/hermes-gil/evidence/e1-complete-onloop-offload/run-20261210-coupling-fix/proof.py   # exit 0
    # T5 (live, both eras): see any t5-live-*.txt receipt for the exact argv and cwd.

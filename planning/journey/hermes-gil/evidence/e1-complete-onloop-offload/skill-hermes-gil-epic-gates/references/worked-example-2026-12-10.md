# The worked example — 2026-12-10, the day the ladder was proven

The case file for every law in this skill. Cards: E1 M1-law `t_cb84a5a0`
+ M2-engine `t_5f846db4` (e1 lane, hermes-agent commit `eba8ea2bf1` for
M1; M2's additions untracked pending its lane commit), E2 M3-law
`t_001d9178` + M4-engine `t_311504f5` (e2 lane, adp repo, local-only
commits). Specs: E1 `art_7810dafd86ef149d4c32`, E2
`art_8b6a86b972744a3f9f44` (committed bytes sha `04fbd853…`). Trees:
engine work in `/Users/user/gw-api-stall` (work) and
`/Users/user/.hermes/hermes-agent` (live); journey evidence under
`~/projects/zbubu/adp/planning/journey/hermes-gil/`.

## §1 the arc, as it ran

**M1 (law)** built the 4-flow no-onloop-SQLite guard suite + the
SEARCH-asserted prefix probe and recorded the t1-live refusal:

    tests/gateway/test_no_onloop_sqlite.py                 4 failed
    tests/hermes_state/test_list_meta_prefix_range_scan.py 1 failed, 2 passed

Every T1 failure a census refusal naming its doors — 11 distinct
(`session_api.py:restore_api_session`; `session_api_turn.py:
_admit_api_payload / admit_api_steps / observe_api_turn`;
`session_authority.py:_handle / _pending_rows / logical_owner /
physical_target`; `session_persistence.py:_load_routing_rows_locked`;
`session_results.py:admission_result`; `session_viewer_close.py:_busy`),
flow 4's census exactly the pending-publish pair `_handle`+`_pending_rows`.
The probe's failure was the SEARCH assertion refusing the shipped LIKE
door's `SCAN state_meta` plan (EXPLAIN QUERY PLAN run against the live
store's captured SELECT — asserted, never assumed).

**The criterion conflict, surfaced not assumed.** The brief's criterion 2
("tail line records 4 passed") was calibrated on the spec-time converted
worktree; the current tree had lost those conversions. M1 recorded the
faithful strict RED rebuild, completed every other criterion, and posted
the ruling request with both options and a recommendation.

**The ruling (coordinator 2026-12-10 15:52):** option (a) — acceptance 2
amended to the post-M2 gate; the t1-live RED census IS M1's acceptance
state and the "4 passed" tail line moves to M2's exit. Option (b) — the
weaker green-pinned variant — REJECTED: "it would tolerate the
unconverted doors and re-create the allowlist pattern this law exists
to abolish."

**M2 (engine)** converted all 11 doors + the pending-publish
`asyncio.to_thread` split + the LIKE→range conversion; its exit gate:

    tests/gateway/test_no_onloop_sqlite.py                  4 passed
    tests/hermes_state/test_list_meta_prefix_range_scan.py  3 passed

The supersession, reviewed never quiet: M1's `proof.py` re-run at the
converted tree fails exactly its two RED expectations (as its docstring
recorded it would) while its raise-path, T5, and all 16 pinned bounds
still pass — M1's lane stands as the frozen RED record; `proof-M2.py`
carries the green state; no M1-pinned byte was touched.

## §2 the ladder, as it ran (E2 M3/M4 — the fullest shape)

The committed T2 argv (run at gate 1 and again at the closing gate 3,
cwd `/Users/user/gw-api-stall`):

    cd /Users/user/gw-api-stall && \
      /Users/user/.hermes/hermes-agent/.venv/bin/python \
      -m pytest -q -p no:cacheprovider \
      planning/journey/hermes-gil/evidence/e2-loop-lag-watchdog/test_deliberate_block.py
    # → 10 passed, exit 0

T5 live at EVERY gate (cwd `~/projects/zbubu/adp`, both E5 eras):

    sqlite3 planning/journey/hermes-gil/evidence/e5-deploy-verification/ledger.sqlite \
      ".read planning/journey/hermes-gil/evidence/e5-deploy-verification/validation.sql"
    # → exit 0, empty output   (same for the -r2 era)

The M4 gate ladder (every leg's capture is a named file in the e2 lane,
`m4-gate<N>-<leg>.txt` — e.g. `m4-gate1-t2-run.txt`,
`m4-gate3-t2-final.txt`):

| gate | leg | result |
|---|---|---|
| 1 | T2 at the committed argv | 10 passed, exit 0 |
| 1 | DDL three-way (the brief's exact invocation) | literal `True` |
| 1 | V12/V13 verbatim spec SQL, LANDED Nov-28 chain | 0 finding rows each |
| 1 | T5 window-ledger live | exit 0, empty |
| 2 | engine pins, live at the op (10 probes) | all 10 PASS |
| 2 | RED/GREEN (arms A+B; C cross-referenced) | RED fires, GREEN holds |
| 2 | T5 live | exit 0, empty |
| 3 | evidence-chain re-exercise (16 checks) | all true, exit 0 |
| 3 | DDL three-way + V12/V13, RE-EXERCISED chain | True; 0 findings |
| 3 | T2 re-run at the identical argv (closing) | 10 passed, exit 0 |
| 3 | T5 live | exit 0, empty |
| 3 | watchdog-family regression sweep | 35 passed, 1 skipped |

The DDL three-way checker's whole comparison law (terminator-normalized —
SQLite stores the CREATE statement without the trailing semicolon):

    n = lambda x: x.rstrip().rstrip(";").rstrip()
    print(n(ENGINE_DDL) == n(SPEC_MODULE_DDL) == n(LIVE_SQLITE_MASTER_SQL))

The M4 engine pins (gate 2, live): one row per dump (a duplicate dump_id
refused by the PRIMARY KEY); R1 sub-threshold refused at/below/ms-ceil
coercion and never a round-down into refusal; R2 empty name refused; R3
invalid JSON refused; R4 `process_exited != 0` refused; the R3-before-R4
order; schema CHECKs refusing R1/R2 shapes independent of the op; V12/V13
fail-closed at the data layer (finding rows when the law rows are absent);
the law defaults 250.0/1000.0 non-runtime-tunable.

## §3 the mutation harness, as it ran

Arm A (the order): re-introduce the historical r5 defect (the R4 check
moved before the R3 JSON probe) — a block reorder, length-preserving. RED
= the order test alone, exit 1, "1 failed"; restore sha-verified; GREEN =
the full suite 10 passed.

Arm B (the DDL): one byte of drift inside `LAG_DUMP_RECORDS_DDL` (a
doubled space, still valid SQL). RED = the committed checker printing
`False`; restore sha-verified; GREEN = `True`.

**The stale-pyc incident (attempt 1, disclosed):** arm A's GREEN run
failed "1 failed, 9 passed in 5.10s" on a byte-identical restore —
`gateway/__pycache__` bytecode compiled from the MUTATED source was
served because the length-preserving mutation was restored within the
same integer second, defeating CPython's (mtime, size) pyc validation
(the source sha was verified identical throughout). Clearing the stale
pyc restored 10 passed; the harness now clears the engine pyc before
every run. Capture: `m4-gate2-redgreen-attempt1-stale-pyc-incident.txt`.

## §4 the tally + disclosures, as they ran

M1's completion tally (per the ruling): 1 ✓ delivered; 2 ✓ as amended —
t1-live RED census = the passing state; 3 ✓ EXPLAIN SEARCH asserted
against the live store (the refusal is the assertion working); 4 ✓ T5
live at every gate + frozen bounds + E4/E5-shape proof in the lane;
5 ✓ local only (C61 parked).

The E2 drift disclosures: the law-defaults grep lines moved 58/59 → 59/60
(four upstream-added lines above the region since spec time — the VALUES
are the committed law values, proven by the pins probe and by T2's own
drift assertions; the numeric drift is upstream's, not the port's); the
capture script's embedded `worktree` field still names the spec-pinned
head (keeper-verified bytes deliberately unedited — the receipts carry
the live argv/cwd/HEAD); landing-time criteria deferred to the landing
card per the adopted convention.

The E1 how-to-re-verify shape (one command, from the repo root):

    .venv/bin/python planning/journey/hermes-gil/evidence/\
e1-complete-onloop-offload/proof.py
    # → exit 0: E1-M1 PROOF: ALL CHECKS PASS (recorded t1-live refusal)

bounds.json pinned 16 files byte-identical; the proof re-derives them
every run; the completion gate re-ran the whole proof FRESH at HEAD
(2026-12-10T13:54Z), not the build-time receipts.

## §5 what the day proved about the whole shape

Four cards, one day, zero weakened gates: the law/engine pairing turns
"the fix works" into "the oracle says so"; the ruling law keeps the
oracle's teeth when the brief's calibration goes stale; the ladder makes
every claim a re-runnable capture; the mutation harness proves the gates
can fail; the pyc trap teaches that even a byte-identical restore needs
its cache cleared; and the tally + disclosures let the one contested
criterion be settled from the record alone.

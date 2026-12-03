# PACK CONTEXT — E3 turn-burst-bound landing (the gate's review base)

## What this pack is

The IMPLEMENTATION of committed epic-spec `E3-turn-burst-bound` (hermes-gil program,
ADP store ws `p5_ws_6f5843a6a3ddf8497c93` v49, gate `p5_gd_a3b10a095980b8cfbce7`
approved, DG `b43c44ca56ce825fe77484c7b03d71b4fc02799e21def9ee07ec0a83d75e804c`).
The change bounds concurrent authority turn pipelines per gateway with an
asyncio.Semaphore whose permit rides the admitted handle — the release-ownership
contract (OQ-1's four clauses). The epic treats the RESIDUAL /api/status stall
class after E1's off-loop conversion: one process, one GIL — enough overlapping
CPU-bound admissions starve /api/status.

## Staging disclosure (read before judging paths)

- The change is staged in the WORKTREE `/Users/user/gw-api-stall` (detached HEAD at
  `620f158d6650db9714562c859fc502449805f6ed` — the live tree's tip). The landing
  set is STAGED for the commit (22 tracked entries: `M gateway/config.py`,
  `M gateway/session_api_turn.py`, and 20 `A` adds — E3's evidence suite under
  `planning/journey/hermes-gil/evidence/e3-turn-burst-bound/`); the commit lands
  only after the gates APPROVE. The worktree is otherwise dirty only with the
  E1/E2-era untracked residue (docs/, hermes_state_readcache.py, tests/…),
  EXCLUDED by the two-arm rule.
- The LIVE tree `~/.hermes/hermes-agent` sits at the same commit WITHOUT the
  change (pre-change BY DESIGN). Nothing is deployed yet.
- The two-arm rule (criterion 4): the E1/E2-era hunks (session_authority.py,
  session_api.py, shutdown_watchdog.py, config_loader.py, hermes_state.py, and the
  untracked readcache/tests set) are EXCLUDED from this landing. The E3 landing
  touches exactly: gateway/config.py, gateway/session_api_turn.py, plus E3's own
  evidence suite under planning/journey/hermes-gil/evidence/e3-turn-burst-bound/
  (the harness, the probe, the run logs, and this run-20261203 evidence pack).

## The 9 acceptance criteria (executable gist; the store artifact is authoritative)

1. The turn-pipeline semaphore (gateway/session_api_turn.py,
   `turn_pipeline_semaphore`) is driven by a stub-authority harness through the
   REAL `admit_api_turn_async` (probe v3.3 = permit_leak_probe.py).
2/3. Criteria byte-identity to their machine gates (nonzero-on-failure
   executable gates in the kit).
4. The E1/E2 hunks are EXCLUDED from this landing (two-arm rule).
5. Extraction ranges `/^[a-z@]/`-terminated (machine gate P32 — a spec-pack
   gate, already committed with the spec).
6. The red/green ledger governs: RED before GREEN, three-tree flake
   classification (work `~/gw-api-stall`, baseline `~/gw-api-stall-baseline`,
   testcopy `~/gw-api-stall-testcopy`).
7. The landing change: the semaphore permit rides the admitted handle — the
   release-ownership contract (OQ-1's four clauses):
   (a) the catch path releases the permit on exception propagation (exact-args
       sentinel identity),
   (b) success hands the permit to the admitted handle's `release_once`
       (weakref-reclaimable),
   (c) the (BOUND+1)-th concurrent admit is refused (no wedge, no leak),
   (d) the handle finalizer never double-releases.
8. A TYPO (unparsable value) never turns the bound into an unbounded value.
9. THE DISCRIMINATOR: `permit_leak_probe.py` exits 1 with
   `admit_exception_release=ABSENT` PRE-landing (P41's red), and post-landing
   exits 0 with handle_release_once=PRESENT(idempotent),
   handle_finalizer=PRESENT(reclaims), admit_exception_release=PRESENT,
   no_wedge=True.

OQ decisions (binding): OQ-1 = the four-clause landing protocol. OQ-2 =
post-deploy, a >=1h live verification window (evening load) with
`~/.hermes/logs/api-stall-catcher/stalls.log` as the before/after instrument.
OQ-3 = a typo must fail safe (criterion 8).

Hard rails: nothing posts upstream without owner approval (fork-main merges are
standing-approved for this program's gates only); the wedge guard is NOT touched;
state.db is production (read-only from tests); evidence only under
planning/journey/hermes-gil/evidence/.

## The changed bytes

`e3-landing.diff` (in this dir) is the verbatim `git diff` of the two files at
gate time. The full post-change files are embedded in this pack (sha-stamped).

Summary of the mechanism:
- `gateway/config.py`: `TURN_PIPELINE_BOUND_DEFAULT = 4` (the law parameter
  `semaphore_default_bound`), the `turn_pipeline_bound` dataclass field, the
  fail-safe coercion `_coerce_turn_pipeline_bound` (unparsable/negative/bool ->
  default; 0 = deliberate disable), the `pick("turn_pipeline_bound")` read, the `turn_pipeline_bound=turn_pipeline_bound`
  constructor arg, and the `_SCALAR_DICT_FIELDS` registration (the config's
  serialization set).
- `gateway/session_api_turn.py`: `TurnPipelineSemaphore` (bound + waiting-depth
  observable, door log line), `_PermitReleaser` (one-shot release, loop-aware:
  owning-loop direct, foreign-thread call_soon_threadsafe, closed-loop dies with
  the gateway), `TurnPipelinePermit` (weakref.finalize reclamation; release_once
  idempotent; `ride()` binds the permit into the admitted result's row),
  `turn_pipeline_bound()` (env HERMES_TURN_PIPELINE_BOUND wins, 0 disables,
  unparsable falls to config; else runner config; else 4),
  `turn_pipeline_semaphore()` (per-runner cache with weak/identity fallbacks so
  a test double can never quietly unbound the pipeline),
  `admit_api_turn_async` (permit at the door; except-BaseException releases then
  re-raises; success rides the admitted result; a shape with no dict row
  releases at the door with a warning — fail-safe), `release_admitted_permit()`,
  and `run_api_turn` restructured so the permit spans admission-through-observation
  and releases in the finally (the aliases cleanup preserved as an inner finally;
  the starvation-freedom log line on a queued admission completing).
- After the GPT round-1 folds: `turn_pipeline_bound()` treats a NEGATIVE env
  value like an unparsable one (warn + fall to the configured bound; 0 stays
  the only deliberate disable), and the by-id fallback table stores
  `(runner, semaphore)` so a dead runner's id can never be reused (see the
  fold record below).

## The evidence (all machine-captured this run; files in this dir)

- `probe-red.output`: the probe against the ARCHIVED pre-E3 substrate
  (a git worktree of `archive/gw-api-stall-pre-e3-20261203` @ ea6ec6c951,
  created for this run at the kanban workspace path
  `/Users/user/.hermes/kanban/workspaces/t_5154e48b/e3-red-tree` — the
  spec-era RED shape: TurnPipelineSemaphore without the handle contract, admit
  without the permit logic): `PERMIT_LEAK_PROBE: FAIL (no_wedge=True,
  handle_release_once=MECHANISM_ABSENT, handle_finalizer=MECHANISM_ABSENT,
  admit_exception_release=ABSENT)` exit 1 — P41's recorded red, reproduced.
  (The probe copy used for the red run — `permit_leak_probe_redpath.py`,
  embedded in this pack — differs from the landed probe in TWO lines, both
  path adjustments for the red worktree: the docstring's run line and the
  `sys.path.insert` line; disclosed here.)
- `probe-green.output`: the probe via its docstring's exact run line
  (cd /Users/user/gw-api-stall && .venv/bin/python planning/.../permit_leak_probe.py),
  TWO post-fold runs, both: `PERMIT_LEAK_PROBE: PASS (no_wedge=True,
  handle_release_once=idempotent, handle_finalizer=reclaims,
  admit_exception_release=present)` exit 0 (earlier same-day runs — two
  pre-fold via the kit copy — are history recorded in the prior pack vintage,
  not evidence claimed here).
- `suite-three-trees.output`: the scoped suite (43 files: every tests/gateway
  test that references the turn/admission surface — selected by grep — plus
  tests/gateway/test_config.py) run on all three trees:
  testcopy 249 passed / 1 skipped / 3 errors (66.76s post-fold); baseline
  (clean 620f158d66, no change) 249 / 1 / 3 (65.39s); work 249 / 1 / 3
  (76.18s post-fold). IDENTICAL on all three trees.
- The 3 errors: `tests/gateway/test_no_onloop_sqlite.py` (E1's guard suite, T1)
  errors at SETUP on ALL THREE trees: `AttributeError: type object '_SessionDB'
  has no attribute '_read_ctx'`. Classification: PRE-EXISTING — the untracked
  E1-era test targets the E1/E2-era hermes_state.py shape (SessionDB._read_ctx),
  which the current tree (upstream's landed shape) does not carry; the error
  reproduces identically on the clean baseline WITHOUT this change; this
  change touches neither hermes_state.py nor that test. E1's full landing is
  excluded from E3 by the two-arm rule (criterion 4). No REAL regression, no
  load flakes: the failure set is identical across the changed and clean trees.
- `typo-failsafe.output`: criterion 8 / OQ-3 machine check, 21/21 PASS — every
  unparsable OR NEGATIVE bound (env or config) resolves to the configured/default
  bound (never 0/None/unbounded); '0' is the only disable (deliberate, the red-run
  mechanism); legit overrides work; a typo env over a 0-config keeps the door
  ON at the default bound.
- `sibling-sweep.output`: the full-coverage sweep (every tracked-modified /
  staged / untracked non-ignored file, command quoted in the output):
  `turn_pipeline` appears ONLY in the two declared landing files + E3's own
  evidence suite under `planning/journey/hermes-gil/evidence/e3-turn-burst-bound/`
  (the probe, the harness, and the run-20261203 pack's own files — the pack's
  context, diff, sweep, typo check and its output all legitimately name the
  symbol they document).
- Provenance: worktree HEAD 620f158d6650db9714562c859fc502449805f6ed;
  the landing set staged (2 `M` code files + the `A` evidence adds — see the
  staging disclosure); the untracked set is the E1/E2-era sibling residue
  (excluded by the two-arm rule). venv python 3.14.7 (the live tree's
  interpreter).
  sha256 (worktree bytes, post-fold, this run): config.py
  657e4cd9782e308a1f5be1e63a9f628947abf45d518af489b034db5c5516a4bf;
  session_api_turn.py
  edfa5a20330640547b9e21074beda518299ed434ce3381db53d7c066f7938172;
  permit_leak_probe.py
  17ccad9aeaf447d4a5a217b9f81b7ffe68a35fac316ddff2e6a9c54d3d6b9e9b
  (identical bytes at the kit path in the ADP repo).

## Scope decisions the reviewer should adjudicate

1. SUITE SCOPE: the full tests/gateway collection is 17226 tests across ~2049
   files with per-file subprocess isolation — measured rate projects ~5h PER
   TREE (a 3%-in-12-min probe run was killed; the log head is honest residue).
   The scoped suite (the touched surfaces + the config suite + T1) was run on
   all three trees instead. The committed spec's own position: "no dedicated
   pytest file claims the semaphore: T3 IS the spec's executable test" — the
   probe is the behavioral discriminator; the repo suite is regression-only for
   this change.
2. THE STORM HARNESS (T3, repro_harness.py --runs red,green) is NOT re-run for
   this landing: the committed ledger (the 2026-11-24 capture, all six V
   queries green) governs; the 2026-11-29 rerun showed the green-floor drift
   (p99 2538ms >= 2000ms threshold under ambient load) recorded in the
   committed landscape as OQ-2 decision space ("ambient machine-load
   microbursts ... no confirmed machinery regression"). The card's DONE names
   the probe (not the harness) as the landing discriminator.
3. THE RED BASELINE is the archived pre-E3 substrate (ea6ec6c951), which is the
   state P41 recorded and the arm-record re-verified on 2026-12-02. The pure
   live tip without any E3 work has no TurnPipelineSemaphore at all (the probe
   cannot even construct it — an AttributeError crash, exit != 0); the
   substrate is the meaningful pre-landing comparator.

## Fold record (the paid-gate iterations)

### GPT round 1 (gpt-5.6-sol): APPROVE-WITH-NITS — 2 nits, BOTH FOLDED

Verdict line: `APPROVE-WITH-NITS`, bullets:
1. "'keyed by identity, reaped by the next bound change' does not prevent
   same-bound ID reuse from returning a stale semaphore; storing the runner
   alongside the fallback entry would eliminate this test-double-only hazard."
2. "'return int(raw)' permits a negative HERMES_TURN_PIPELINE_BOUND to disable
   the semaphore, unlike config-side negatives which fall back to 4; reject
   negative environment values for consistent fail-safe behavior."

FOLDS (both applied to gateway/session_api_turn.py, RED-first):
- Fold 2 (the negative env): the discriminator was EXTENDED FIRST
  (typo_failsafe_check.py gained the env-negative expectations) and run
  against the PRE-fold bytes: `FAIL env negative '-1' falls to config 6
  (never a silent disable): got -1` and `got -4` — RED proven. The fold:
  `turn_pipeline_bound` now warns and falls through to the configured bound
  on a negative env value (0 stays the only deliberate disable). Post-fold:
  `PASS env negative '-1'/'-4' falls to config 6` — GREEN (21/21 checks,
  was 19/19).
- Fold 1 (the id-table liveness): `_turn_pipeline_semaphores_by_id` now stores
  `(runner, semaphore)` — the runner is held alongside its entry, so an id is
  never reused while its entry lives and a dead runner can never hand its
  semaphore to a successor. Test-double-only path (production runners are
  plain classes and never reach the table); the docstring states the new law.

Post-fold re-verification (machine-captured, the refreshed pack files):
- `permit_leak_probe.py` via its docstring run line: PASS exit 0 (all four
  fields good) — criterion 9 still holds.
- `py_compile` both files: OK.
- Scoped suite re-run on BOTH changed trees: testcopy 249 passed / 1 skipped /
  3 pre-existing errors (66.14s); work 249 / 1 / 3 (56.95s) — identical to the
  clean baseline (65.39s). The 3 errors remain the pre-existing T1 fixture
  incompatibility, identical on the clean tree.
- The RED probe (archived substrate) is unchanged (it exercises the
  pre-landing tree, not the fold).

### Claude FINAL (claude-opus-5-5, the last gate): APPROVE-WITH-NITS — 2 of 5 folded

The FINAL gate verified its own r10 prescription executed (it re-ran the probe
itself: PASS exit 0; the real-admit drive with the exact-args sentinel, the
full-bound regrant, the (BOUND+1)-th refusal, the window arm all confirmed in
the bytes; "The four release clauses, the cancel-at-the-door case,
run_api_turn's outer/inner finally and the typo fail-safety all hold").
Its nits and dispositions:

1. (nit 1 — the HERMES_TURN_PIPELINE_BOUND env var vs the repo's AGENTS.md
   "no new non-secret HERMES_* env vars" rule + the missing website/ docs
   entry) — RECORDED FOLLOW-UP for the upstream lane (the gate's own words:
   "fine on fork main but has to be done before any upstream post"; nothing
   posts upstream in this card — the hard rail forbids it without owner
   approval). The env var is the committed spec's own RED-run mechanism
   (M6's env-then-config resolution, observed in the committed landscape).
2. (nit 2 — only run_api_turn releases explicitly; the /v1/runs launch
   carrier and the Responses run_agent partial rely on the finalizer) —
   FOLDED as the docstring option the gate prescribed: the carrier contract
   now stated in release_admitted_permit's docstring (behavior verified
   correct by the gate itself — refcount reclamation frees the permit even
   under gc.disable).
3. (nit 3 — permits span approval waits (60-300s) and full LLM turns; 4
   blocked turns hold every admission at the door) — an OBSERVATION
   instruction for the OQ-2 window (count the
   'turn-pipeline admission queueing at the bound' lines alongside
   stalls.log) — from the spec's design, not a landing defect.
4. (nit 4 — `else 4` should use the named constant) — FOLDED:
   `from gateway.config import Platform, TURN_PIPELINE_BOUND_DEFAULT` and
   `else TURN_PIPELINE_BOUND_DEFAULT`.
5. (nit 5 — criterion 7(c) says "refused" where the code queues at the door)
   — the committed spec's own wording (not foldable here); the close-out
   records the reading: the (BOUND+1)-th admit does not complete within the
   probe's 0.3s refusal window — it QUEUES at the door and drains in
   arrival order (never wedges, never leaks).

### The repo's pre-commit lint (a mechanical fold after the Claude closing round)

The first commit attempt tripped the repo's lefthook pre-commit, whose
`ruff_runner` recipe could not run in this worktree ("no bootstrap Python
found; run setup-hermes.sh" — the same environmental issue the FINAL gate
itself hit with `scripts/run_tests.sh` and disclosed in its review). The
lint's own pinned version was run manually against the two changed files:
`uvx ruff@0.15.22 check gateway/config.py gateway/session_api_turn.py` found
exactly 2 errors, both `unsorted-dunder-slots` (tuple ordering only:
`('semaphore','released','loop')` -> `('loop','released','semaphore')` in
_PermitReleaser; `('_releaser','waited','_finalizer','__weakref__')` ->
`('__weakref__','_finalizer','_releaser','waited')` in TurnPipelinePermit) —
applied via ruff's own `--fix` (ruff-prescribed, mechanical). Post-fix: ruff
clean, py_compile OK, the probe PASS exit 0 twice, TYPO_FAILSAFE 21/21, the
scoped suite identical on all three trees (249 passed / 1 skipped / 3
pre-existing T1 errors: testcopy 66.76s, baseline 65.39s, work 76.18s). No
semantic change (slot order is behavior-neutral); the sha moved to
edfa5a20… (from f1b9bb46…).

## Verdict contract (final line of your reply)

GLM-SELF-REVIEW VERDICT: APPROVE | REVISE | BLOCKED (with numbered findings,
each with a finding key `<family>:<symbol>:<slug>`, evidence coordinates, and a
one-line fix; no prose after the final line).

---
name: hermes-gil-epic-gates
description: "Gate hermes-gil epic milestone cards: E1-E5 proof ladder."
version: 0.1.0
author: Lior Zilpa (liorzilp), Hermes Agent
license: private
tags: [hermes-gil, epics, gates, red-green, verification, gated-code-fix]
related_skills: [adp-battery-verification, adp-record-discipline, adp-landing-ladder, adp-seat-law]
metadata:
  hermes:
    tags: [hermes-gil, epics, gates, red-green, verification, gated-code-fix]
    related_skills: [adp-battery-verification, adp-record-discipline, adp-landing-ladder, adp-seat-law]
---

# hermes-gil epic gates (the milestone proof discipline)

Born 2026-12-10 from the four cards that proved the E1/E2 epics locally
under the owner's LOCAL-ONLY ruling: E1 M1-law `t_cb84a5a0` + M2-engine
`t_5f846db4`, E2 M3-law `t_001d9178` + M4-engine `t_311504f5` (the owner's
"approve all" made the discipline durable the same day). This file carries
the LAWS only; every argv, gate table, ruling quote, and incident of the
proving day — with shas — is the worked case file
`references/worked-example-2026-12-10.md`. Composes adp-record-discipline
(lane digests, append-only records), adp-battery-verification (the
two-sided count oracle), adp-landing-ladder (the landing that follows a
proven milestone). THE prime law: nothing in this discipline is ever
weakened to paint green — a gate that cannot fail is not a gate.

## When to Use

- Building or proving a hermes-gil epic milestone card — the LAW half
  (the oracle suite) or the ENGINE half (the conversion) — across E1–E5
  and any sibling program inheriting the gated-code-fix law.
- Re-verifying a milestone at completion (the fresh-live-re-run law, §2.9)
  or rebuilding one from a committed spec after tree loss.
- NOT for: publishing or any upstream interaction (owner ruling: parked
  until the owner declares the live-gateway test clean); landing bytes
  into the live install (a separate all-or-nothing landing card owns
  that — adp-landing-ladder); review-seat routing (adp-seat-law).

## 1. The oracle-first RED→GREEN arc

Every epic is built as a LAW card + ENGINE card pair, gated parent→child,
and the oracle — not the author — decides when the pair is done.

1. **The law card builds the oracle; its t1-live REFUSAL is the
   acceptance state.** The suite refuses the current tree, and every
   failure is a census refusal NAMING ITS DOORS (site:function, machine
   recorded per flow). A tail line of refusals is the law card's passing
   state — the committed spec's own t1-live row ("the oracle refusing the
   current tree") and the engine card's precondition, never a defect to
   fix. The suite is built SHAPE-TOLERANT across the coming conversion
   (it asserts the census is empty, not the call shape du jour), so it
   stays the standing oracle before and after the engine lands.
2. **The engine card converts; the oracle flipping green is its exit
   gate.** The census is the conversion input: every censused door
   converts the same way — no door left behind, no allowlist. The green
   tail line the law card could not produce is the ENGINE card's exit
   criterion (its acceptance re-runs the law suite verbatim).
3. **When a brief's expected tail line disagrees with the doctrine, amend
   the calibration, never the oracle.** A criterion calibrated on a
   since-drifted tree (its own text says "drift expected — recount and
   disclose") is amended by ruling to the doctrine: the RED census is the
   law card's passing state and the green tail line moves to the engine
   card's exit. The rejected alternative — a weaker green-pinned variant
   that tolerates unconverted doors — re-creates the allowlist pattern
   the law exists to abolish. The card never resolves this silently:
   it completes every other criterion, records the faithful strict
   rebuild, and surfaces the ruling request with both options, the
   evidence, and a recommendation.
4. **The supersession is reviewed, never quiet.** When the engine lands,
   the law card's proof, re-run at the converted tree, fails its RED
   expectations exactly as its own docstring recorded it would; the law
   lane stands as the frozen RED record, the engine card carries its own
   proof of the green state, and the law card's byte-frozen deliverables
   stay untouched (bounds re-verified — §2.8).

## 2. The gate ladder

A milestone card's gates are numbered, each leg ends in a NAMED CAPTURE
FILE committed to the epic's evidence lane, and the quoted evidence is
the literal command output — never a memory of the run. The rungs
below are in the ladder's canonical order — a gate's own recorded gate
table governs which rungs land at which gate (the worked example's M4
table is the shape); the T-suite and T5 legs land at every gate:

1. **T-suite at the committed argv, TWICE.** Run the suite at the exact
   argv the committed spec records (interpreter, flags, suite path) and
   the committed cwd — first at gate 1 and again at the closing gate —
   quoting exit code and the literal tail line. Both runs record the
   card's own recorded state: RED tails for a law card (quoting a
   failing exit code at the closing gate is the correct outcome there),
   green tails for an engine card. Never re-derive a different
   invocation at closing time.
2. **Law/engine pin probes, live at the op.** Thresholds, sinks,
   semantics, and wiring probed against the running code — with the
   drift assertions ALSO inside the suite, so the suite itself fails on
   any drift of the pinned values.
3. **Fail-closed arms.** The op's refusal preconditions (the spec's
   R-rows) proven in the spec's declared order — e.g. the JSON-validity
   refusal R3 fires before the exit-code refusal R4, and the suite's
   order test pins it — the schema-layer CHECKs refusing bad shapes
   independent of the op, and the data-layer fail-closed shapes
   surfaced as FINDING ROWS (never a silent pass): the validation
   queries return findings when the law rows are absent.
4. **DDL three-way byte-equality, terminator-normalized.** engine
   constant == the committed spec's module_ddl == the live store's
   sqlite_master.sql, compared after stripping the trailing terminator
   (SQLite stores the CREATE statement without it). The DDL executes
   verbatim — the UN-normalized engine constant IS the executed bytes;
   normalization is a comparison step only — never re-format the engine
   constant to match cosmetically.
5. **V-row verbatim-SQL checks.** The validation rows' SQL is read
   BYTE-EXACT from the committed artifact and executed against the live
   evidence chain; zero finding rows is the pass.
6. **In-tree evidence-chain re-exercise.** The suite's own one command,
   unmodified (keeper-verified bytes): rebuild the evidence DB from the
   sha-gated spec store object, run the real scenario, assert the pass
   law on the real rows, run the verbatim T-suite argv in a subprocess,
   write the run record — all checks true.
7. **T5 live at EVERY gate (the OQ-1 proof-reuse law).** T5 is the
   program's E5 deploy-verification window-ledger validation: its SQL
   (committed in the E5 lane) is re-executed live over the ledger at
   every gate of the run — both eras where two exist — exit 0, empty
   output. OQ-1's rule is displayed = executed bytes; a cited-only
   proof is the hand-carried-number class the seats reject.
8. **Machine-frozen bounds.** bounds.json pins the sha256 of every
   delivered lane byte (and the delivered test files); the lane proof
   re-derives them on every run; the freeze is re-taken at completion so
   late edits cannot ride under an earlier stamp.
9. **The E4/E5-shape proof pack + the fresh-live-re-run law.** The lane
   carries README + proof.py + bounds.json + run-<date>/ receipts;
   proof.py re-runs the canonical invocations, asserts the RECORDED
   state, and exits 0 printing the recorded-state line — for a law
   card the REFUSALS are the pass condition (exit 0 with the red tails
   recorded); for an engine card, the green tails. A completion gate
   verifies with a FRESH live re-run at HEAD — never the build-time
   receipts.
10. **APPEND_ONLY lane commits.** The record, receipts, and executable
    proofs commit to the epic's evidence lane append-only, local-only
    (nothing public — §5); digests are computed in the command that
    writes the record (adp-record-discipline).
11. **Regression sweep of the touched families** — with the A/B rule for
    anything red: a failure identical with and without the card's diff
    (stash, re-run, compare) is pre-existing — disclose it with the A/B
    evidence, never code around it, never let it silently count against
    (or for) the card.

## 3. The mutation harness (RED/GREEN arms)

Every formal gate is proven ABLE TO FAIL, then green on the restored
tree — one arm per gate, in one harness script.

1. **Minimal, surgical mutations.** Selection rule: the smallest
   mutation that trips the gate's own failure mode — length-preserving
   where the defect class allows (re-introduce the historical defect by
   reordering the two precondition blocks); for a byte-equality checker,
   one byte of drift inside the constant (a doubled space, still valid
   SQL) is the minimal form. The mutation anchor is asserted to occur
   EXACTLY ONCE before applying.
2. **A RED only counts when the gate's OWN failure mode fires**: pytest
   exit 1 with the specific failure in the tail (a usage error or an
   empty collection does NOT count); the checker printing the literal
   False. A red for the wrong reason blesses nothing.
3. **Restore in a finally block; sha-verify.** The restored file's
   sha256 must equal the pre-mutation sha, printed in the capture, and
   the baseline shas are recorded before the first mutation. The GREEN
   leg runs only AFTER the finally-restore has completed and the sha
   verified — never inside the mutation's try block (a raise mid-leg
   must never run GREEN on an unrestored tree).
4. **CLEAR the mutated module's bytecode before EVERY leg** — delete
   every .pyc compiled from the mutated module (its whole __pycache__
   entry for that module) before the RED run and before every GREEN
   run alike — the stale-bytecode trap (2026-12-10): restoring a
   LENGTH-PRESERVING mutation within the same integer second leaves
   both of CPython's pyc validation fields unchanged (the source mtime
   is stored in whole seconds; the size never moved), so the
   interpreter serves the pyc compiled from the MUTATED source and the
   GREEN leg fails spuriously — observed live: "1 failed, 9 passed" on
   a byte-identical restore with the source sha verified identical
   throughout. Deleting the module's .pyc before every leg forces
   compilation from the on-disk bytes. When the trap fires anyway,
   disclose it: it is an artifact of the proof harness, not a tree
   regression.
5. **Arms that cannot mutate** (finding-row fail-closed shapes) are
   proven live by the pins probe instead — no mutation — and
   cross-referenced from the RED/GREEN capture.

## 4. The acceptance tally + drift disclosure

The completion record is written so a ruling can be settled from the
recorded evidence ALONE — no testimony, no memory of the run.

1. **The tally answers the brief's criteria one-for-one**: a row per
   criterion with its state (delivered / delivered as amended), each
   amendment naming its ruling. The completion metadata mirrors it
   (acceptance_tally, the ruling, the evidence lane, the releases).
2. **The drift disclosures carry every divergence between spec-time
   state and the live tree**: the exact drift (grep line numbers that
   moved), whose drift it is (upstream's, the port's, or the card's
   own — name it), and the probe or suite assertion proving the
   semantics unchanged. Landing-time criteria deferred to the landing
   card are disclosed as deferred.
3. **A how-to-re-verify block**: one command per gate, the committed
   argv + cwd, with the expected literal output — so any later reader
   re-runs the proof without reconstructing anything.

## 5. Standing exclusions (owner rulings)

- **Nothing public.** No push, no deploy, no PR; the upstream
  suggestion stays parked until the owner declares the live-gateway
  test clean. Milestone cards build and prove LOCALLY.
- **Landing is a separate gated card** (all-or-nothing, machine-frozen,
  adp-landing-ladder): a milestone card never lands its own bytes into
  the live install.
- **Seat routing belongs to adp-seat-law**; changes to THIS skill or any
  installed skill pass skill-review-gate before install.

## Verification

- [ ] Every brief criterion answered in the tally; amendments name
      their ruling; the metadata mirrors the tally.
- [ ] T-suite recorded twice at the identical committed argv (first +
      closing) with exit codes and literal tail lines quoted — the
      tails matching the card's own recorded state (red for a law
      card, green for an engine card).
- [ ] Every gate has a named capture file in the epic's lane; T5 live
      receipt at EVERY gate; the DDL three-way (terminator-normalized)
      and the V-row verbatim-SQL checks each recorded with their
      literal outputs (True / zero finding rows).
- [ ] RED/GREEN arms: each RED fired in the gate's own failure mode;
      restores sha-verified byte-identical; the mutated module's
      bytecode cleared before every leg (or the incident disclosed).
- [ ] The supersession reviewed, never quiet: after the engine lands,
      the law card's proof re-run fails exactly its RED expectations,
      the law lane stays the frozen record, and no law-card byte moved
      (bounds re-verified).
- [ ] bounds.json pins every delivered byte; the proof re-derives them;
      the completion gate is a FRESH live re-run at HEAD exiting 0.
- [ ] Drift disclosures present for every spec-vs-tree divergence;
      pre-existing regression failures disclosed with A/B evidence.
- [ ] The record carries the how-to-re-verify block (one command per
      gate, the committed argv + cwd, expected literal outputs).
- [ ] Lane commits append-only and local-only; nothing public.

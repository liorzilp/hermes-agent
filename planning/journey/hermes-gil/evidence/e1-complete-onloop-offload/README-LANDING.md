# E1+E2 LANDING — the live-install port (2026-12-10, card `t_82f0d456`)

> **STATUS: LANDED under the coordinator's 2026-12-10 ruling (option a).** The G4
> persistence finding was disclosed at full strength and the gate was amended to
> "zero landing-caused failures + every recorded baseline matched exactly" — the
> four-way A/B record stands unchanged in
> `run-20261210-landing/persistence-family-analysis.md` (appended: the ruling).
> The stale case-fold test's update rides the coordinator's follow-up card.

**Source:** the four proven cards — E1 M1 `t_cb84a5a0` (the law), E1 M2 `t_5f846db4`
(the conversion), E2 M3 `t_001d9178` + M4 `t_311504f5` (the loop-lag watchdog + the
fail-closed recorder). Owner approval 2026-12-10 ("approve all"). **LOCAL ONLY — nothing
public; contributor-ledger C61 stays parked until the owner declares the live test clean.**

## What landed, from where

| bytes | proven by | landed as |
|---|---|---|
| E1: the 11-door off-loop conversion + the pending-publish `asyncio.to_thread` split + the LIKE→range `list_meta_prefix` conversion + the guard suite (4 flows) + the SEARCH-asserted prefix probe + the bound-arithmetic proof + the 2026-11-19 audit doc | M2's working tree at the M2 lane commit (this tree; bounds-M2.json byte-verified pre-landing) | the working-tree diff, staged byte-identical — the landing touches not one E1 byte |
| E2: the loop-lag watchdog (dump-don't-exit; sink `<HERMES_HOME>/logs/loop-lag/`; defaults 250/1000, non-runtime-tunable) + the fail-closed lag_dump recorder (R1–R4) + its DDL + the T2 suite | the M3/M4-proven four-path in `/Users/user/gw-api-stall`, sha-pinned by the M4 baseline (`c2c26922…` watchdog) | the E2 four-path copied VERBATIM (both trees' bases byte-identical at `aeda2664e4`, so the port is sha-equal to the pins) |

E2 four-path: `gateway/shutdown_watchdog.py` (c2c26922…), `gateway/run_startup.py`
(d27f5571…), `hermes_cli/config_defaults.py` (fd3d1ff5…),
`planning/journey/hermes-gil/evidence/e2-loop-lag-watchdog/test_deliberate_block.py`
(c02c68b6…).

## The gates (T5 live at every gate; receipts in `run-20261210-landing/`)

1. **G1 — M2 byte-verification (pre-port):** `proof-M2.py` exit 0 on the working tree
   (T1 4-passed, probes 6-passed, raise-path, T5 both eras, bounds-M2.json intact).
2. **G2 — the E2 port:** `e2_port.py` all checks pass (source==pins, clean base, E1
   bytes undisturbed); T2 **10 passed** on the landed tree at the lane path; the DDL
   three-way `True` (landed engine / committed spec / M4 evidence DB); law pins on the
   live tree (defaults 250.0/1000.0, dump sink, wiring anchors, config toggle).
3. **G3 — the full guard suite on the landed tree:** T1 **4 passed**; prefix probe +
   bound tests **6 passed**; raise-path probe both halves.
4. **G4 — the regression families re-run on the landed tree:** watchdog family
   **35 passed 1 skipped — EXACT**; startup/config family **32 passed — EXACT**;
   config-defaults family **176 passed 4 skipped — EXACT**; persistence family —
   **the one red gate, STOPPED before the commit per the hard rule**: housekeeping
   **9/9 = M2's baseline EXACT**, core family pre-epic-broken + one stale case-fold
   test, **zero landing-caused failures** (four-way A/B — see
   `run-20261210-landing/persistence-family-analysis.md` for the full finding and
   the ruling request).
5. **G5 — staging diff scope:** exactly the E1 M2 set + the E2 four-path + this lane's
   receipts; nothing else; no repo bytes reverted.
6. **G6 — the commits:** performed under the ruling — the E2 four-path + this lane's
   receipts committed in the hermes-agent repo; the e2 lane append committed in the
   adp repo; tree clean after; post-commit `proof-LANDING.py` exit 0; T5 live green.

## The live-gateway activation receipt

The gateway runs as the launchd service `ai.hermes.gateway` (the default-profile
multiplexer). The landed bytes are picked up on the next service start — the restart
step and the owner's 3-line smoke test are recorded in `run-20261210-landing/activation.md`
(the landing worker did not restart the gateway: the service hosts the standing chat
and this kanban dispatcher, and the owner's personal test follows this card by design).

## Bounds

`bounds-LANDING.json` machine-freezes every staged byte (E1 set + E2 four-path + this
lane's receipts); `proof-LANDING.py` re-derives them on every run.

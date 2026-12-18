"""E1-M1 lane proof (2026-12-10): re-run the delivered oracle and assert its recorded state.

The M1 law's deliverables are the two test files in the working tree:
  - tests/gateway/test_no_onloop_sqlite.py           (T1-guard-suite, four flows)
  - tests/hermes_state/test_list_meta_prefix_range_scan.py  (the prefix probe, SEARCH asserted)

This proof re-runs the canonical invocations and asserts the RECORDED PRESENT STATE —
the t1-live refusal: every T1 flow fails at its census assertion (the oracle refusing
the unconverted tree, each failure naming its doors), and the prefix probe fails at
its SEARCH assertion (the shipped LIKE door plans as a SCAN). The M2 card's landing
(the off-loop conversion) flips both expectations; its proof asserts 4 passed.

Run from the hermes-agent repo root:
    .venv/bin/python planning/journey/hermes-gil/evidence/e1-complete-onloop-offload/proof.py
Exits 0 printing E1-M1 PROOF: ALL CHECKS PASS when the recorded state holds.
"""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

LANE = Path(__file__).resolve().parent
REPO = LANE.parents[4]
PY = REPO / '.venv/bin/python'

T1 = ['tests/gateway/test_no_onloop_sqlite.py']
PROBE = ['tests/hermes_state/test_list_meta_prefix_range_scan.py']
RAISE_PROBE = LANE / 'run-20261210/raise-path-probe.py'
BOUNDS = json.loads((LANE / 'bounds.json').read_text())


def run(cmd, **kw):
    return subprocess.run([str(PY), '-m', 'pytest', '-q', '-p', 'no:cacheprovider', *cmd],
                          capture_output=True, text=True, cwd=str(REPO), timeout=600, check=False, **kw)


def main():
    failures = []

    # 1. T1-guard-suite: four flows, each failing ONLY at the census assertion.
    t1 = run(T1)
    tail = t1.stdout.strip().splitlines()[-1] if t1.stdout.strip() else ''
    flows = [line for line in t1.stdout.splitlines() if line.startswith('FAILED ')]
    census_refusals = t1.stdout.count('AssertionError: state.db was touched on the event loop thread')
    if t1.returncode == 0:
        failures.append('T1 unexpectedly green on the unconverted tree (M2 landed? update this proof)')
    if len(flows) != 4:
        failures.append(f'T1 flow count is not 4: {len(flows)} ({tail})')
    if census_refusals != 4:
        failures.append(f'T1 failures are not all census refusals: {census_refusals}/4 (mechanical failure?)')
    print(f"T1 tail: {tail}")

    # 2. The prefix probe: the SEARCH assertion refuses the shipped LIKE door.
    probe = run(PROBE)
    ptail = probe.stdout.strip().splitlines()[-1] if probe.stdout.strip() else ''
    if probe.returncode == 0 or '1 failed, 2 passed' not in ptail:
        failures.append(f'prefix probe tail is not "1 failed, 2 passed": {ptail}')
    if "assert 'SEARCH state_meta' in 'SCAN state_meta'" not in probe.stdout:
        failures.append('prefix probe did not refuse the SCAN plan at the SEARCH assertion')
    print(f"prefix probe tail: {ptail}")

    # 3. The raise-path demonstration: the oracle's production teeth.
    raiser = subprocess.run([str(PY), str(RAISE_PROBE)], capture_output=True, text=True,
                             timeout=300, check=False)
    if raiser.returncode != 0 or 'RAISE_MODE_REFUSES_ON_LOOP' not in raiser.stdout \
            or 'WORKER_THREAD_CLEAN' not in raiser.stdout:
        failures.append(f'raise-path probe did not prove both halves: rc={raiser.returncode} {raiser.stdout!r}')
    print('raise-path probe: RAISE_MODE_REFUSES_ON_LOOP + WORKER_THREAD_CLEAN')

    # 4. T5 live at every gate (the OQ-1 law): both E5 eras re-executed LIVE, exit 0, empty.
    import subprocess as sp
    for era in ('e5-deploy-verification', 'e5-deploy-verification-r2'):
        t5 = sp.run(['sqlite3', f'planning/journey/hermes-gil/evidence/{era}/ledger.sqlite',
                     f'.read planning/journey/hermes-gil/evidence/{era}/validation.sql'],
                    capture_output=True, text=True, cwd='/Users/user/projects/zbubu/adp',
                    timeout=120, check=False)
        if t5.returncode != 0 or t5.stdout or t5.stderr:
            failures.append(f'T5 not green live over {era}: rc={t5.returncode} out={t5.stdout!r} err={t5.stderr!r}')
    print('T5 live: both eras exit 0, empty output')

    # 5. The machine-frozen bounds: every pinned deliverable byte-identical (criterion 7).
    for relpath, expected in BOUNDS['per_file'].items():
        digest = hashlib.sha256((REPO / relpath).read_bytes()).hexdigest()
        if digest != expected:
            failures.append(f'bounds drift: {relpath} is {digest}, pinned {expected}')
    print(f"bounds: {len(BOUNDS['per_file'])} pinned files match")

    if failures:
        print('\n'.join(f'FAIL: {f}' for f in failures))
        return 1
    print('E1-M1 PROOF: ALL CHECKS PASS (the recorded t1-live refusal state)')
    return 0


if __name__ == '__main__':
    sys.exit(main())

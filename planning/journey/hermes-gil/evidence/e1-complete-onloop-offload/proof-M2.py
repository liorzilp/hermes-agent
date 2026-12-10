"""E1-M2 lane proof (2026-12-10): re-run the delivered oracle and assert the CONVERTED state.

M2 (the off-loop conversion, card ``t_5f846db4``) is the engine half of the E1 pair:
M1's law (``proof.py`` in this lane) recorded the t1-live refusal — the RED census naming
11 doors — and M2's landing turns that oracle GREEN. This proof asserts the flipped
expectations M1's own docstring named: the T1-guard-suite passes with every census empty
(no state.db door remains on the loop thread), the prefix probe passes its SEARCH
assertion over the shipped range door, the bound arithmetic holds, the raise-path teeth
still refuse on-loop doors, T5 is live-green over both E5 eras, and every M2-delivered
byte still matches its machine-frozen bound.

Run from the hermes-agent repo root:
    .venv/bin/python planning/journey/hermes-gil/evidence/e1-complete-onloop-offload/proof-M2.py
Exits 0 printing E1-M2 PROOF: ALL CHECKS PASS (the converted, green state).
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
PROBE = ['tests/hermes_state/test_list_meta_prefix_range_scan.py', 'tests/hermes_state/test_prefix_upper_bound.py']
RAISE_PROBE = LANE / 'run-20261210-m2/raise-path-probe.output'
BOUNDS = json.loads((LANE / 'bounds-M2.json').read_text())


def run(cmd, **kw):
    return subprocess.run([str(PY), '-m', 'pytest', '-q', '-p', 'no:cacheprovider', *cmd],
                          capture_output=True, text=True, cwd=str(REPO), timeout=600, check=False, **kw)


def main():
    failures = []

    # 1. T1-guard-suite: four flows, every census empty — this card's exit gate.
    t1 = run(T1)
    tail = t1.stdout.strip().splitlines()[-1] if t1.stdout.strip() else ''
    if t1.returncode != 0 or '4 passed' not in tail:
        failures.append(f'T1 is not the 4-passed green state: rc={t1.returncode} ({tail})')
    if 'FAILED' in t1.stdout or 'ERROR' in t1.stdout:
        failures.append('T1 reported failures — a door returned to the loop thread?')
    print(f"T1 tail: {tail}")

    # 2. The prefix probe + the bound arithmetic: SEARCH over the shipped range door.
    probe = run(PROBE)
    ptail = probe.stdout.strip().splitlines()[-1] if probe.stdout.strip() else ''
    if probe.returncode != 0 or '6 passed' not in ptail:
        failures.append(f'prefix probe + bound tests are not 6-passed: rc={probe.returncode} ({ptail})')
    print(f"probe tail: {ptail}")

    # 3. The raise-path demonstration (re-read from the recorded run): the oracle's teeth.
    recorded = RAISE_PROBE.read_text()
    if 'RAISE_MODE_REFUSES_ON_LOOP' not in recorded or 'WORKER_THREAD_CLEAN' not in recorded:
        failures.append('the recorded raise-path probe does not prove both halves')
    raiser = subprocess.run([str(PY), str(LANE / 'run-20261210/raise-path-probe.py')],
                            capture_output=True, text=True, timeout=300, check=False)
    if raiser.returncode != 0 or 'RAISE_MODE_REFUSES_ON_LOOP' not in raiser.stdout \
            or 'WORKER_THREAD_CLEAN' not in raiser.stdout:
        failures.append(f'raise-path probe re-run failed: rc={raiser.returncode} {raiser.stdout!r}')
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

    # 5. The machine-frozen bounds: every M2-delivered byte identical (criterion 7).
    for relpath, expected in BOUNDS['per_file'].items():
        digest = hashlib.sha256((REPO / relpath).read_bytes()).hexdigest()
        if digest != expected:
            failures.append(f'bounds drift: {relpath} is {digest}, pinned {expected}')
    print(f"bounds: {len(BOUNDS['per_file'])} pinned files match")

    if failures:
        print('\n'.join(f'FAIL: {f}' for f in failures))
        return 1
    print('E1-M2 PROOF: ALL CHECKS PASS (the converted, green state)')
    return 0


if __name__ == '__main__':
    sys.exit(main())

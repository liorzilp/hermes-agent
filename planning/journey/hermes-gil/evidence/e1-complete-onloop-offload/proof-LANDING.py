"""E1+E2 LANDING lane proof (2026-12-10, card t_82f0d456): re-run the landed oracle.

The landing card ports the M2-proven E1 bytes (already the working tree) plus the
M3/M4-proven E2 four-path (gateway/shutdown_watchdog.py, gateway/run_startup.py,
hermes_cli/config_defaults.py, the e2-lane T2 suite) into the LIVE install and
commits them. This proof asserts the LANDED state end-to-end:

1. T1-guard-suite: ``4 passed`` — every census empty (E1's exit gate, delivered).
2. The prefix probe + bound arithmetic: ``6 passed`` (the SEARCH door + the range math).
3. T2 (E2): ``10 passed`` at the landed lane path — the law + recorder machinery.
4. The raise-path probe: RAISE_MODE_REFUSES_ON_LOOP + WORKER_THREAD_CLEAN.
5. T5 live at every gate: both E5 eras exit 0, empty.
6. The machine-frozen landing bounds: every staged byte matches bounds-LANDING.json.

Run from the hermes-agent repo root:
    .venv/bin/python planning/journey/hermes-gil/evidence/e1-complete-onloop-offload/proof-LANDING.py
Exits 0 printing E1E2-LANDING PROOF: ALL CHECKS PASS.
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
PROBE = ['tests/hermes_state/test_list_meta_prefix_range_scan.py',
         'tests/hermes_state/test_prefix_upper_bound.py']
T2 = ['planning/journey/hermes-gil/evidence/e2-loop-lag-watchdog/test_deliberate_block.py']
BOUNDS = json.loads((LANE / 'bounds-LANDING.json').read_text())


def run(cmd):
    return subprocess.run([str(PY), '-m', 'pytest', '-q', '-p', 'no:cacheprovider', *cmd],
                          capture_output=True, text=True, cwd=str(REPO), timeout=900, check=False)


def tail_of(proc):
    return proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ''


def main():
    failures = []

    t1 = run(T1)
    if t1.returncode != 0 or '4 passed' not in tail_of(t1):
        failures.append(f'T1 is not 4-passed: rc={t1.returncode} ({tail_of(t1)})')
    print(f'T1 tail: {tail_of(t1)}')

    probe = run(PROBE)
    if probe.returncode != 0 or '6 passed' not in tail_of(probe):
        failures.append(f'probes not 6-passed: rc={probe.returncode} ({tail_of(probe)})')
    print(f'probe tail: {tail_of(probe)}')

    t2 = run(T2)
    if t2.returncode != 0 or '10 passed' not in tail_of(t2):
        failures.append(f'T2 not 10-passed: rc={t2.returncode} ({tail_of(t2)})')
    print(f'T2 tail: {tail_of(t2)}')

    raiser = subprocess.run([str(PY), str(LANE / 'run-20261210/raise-path-probe.py')],
                            capture_output=True, text=True, timeout=300, check=False)
    if raiser.returncode != 0 or 'RAISE_MODE_REFUSES_ON_LOOP' not in raiser.stdout \
            or 'WORKER_THREAD_CLEAN' not in raiser.stdout:
        failures.append(f'raise-path probe failed: rc={raiser.returncode} {raiser.stdout!r}')
    print('raise-path probe: RAISE_MODE_REFUSES_ON_LOOP + WORKER_THREAD_CLEAN')

    for era in ('e5-deploy-verification', 'e5-deploy-verification-r2'):
        t5 = subprocess.run(
            ['sqlite3', f'planning/journey/hermes-gil/evidence/{era}/ledger.sqlite',
             f'.read planning/journey/hermes-gil/evidence/{era}/validation.sql'],
            capture_output=True, text=True, cwd='/Users/user/projects/zbubu/adp',
            timeout=120, check=False)
        if t5.returncode != 0 or t5.stdout or t5.stderr:
            failures.append(f'T5 not green over {era}: rc={t5.returncode} out={t5.stdout!r}')
    print('T5 live: both eras exit 0, empty output')

    for relpath, expected in BOUNDS['per_file'].items():
        digest = hashlib.sha256((REPO / relpath).read_bytes()).hexdigest()
        if digest != expected:
            failures.append(f'bounds drift: {relpath} is {digest}, pinned {expected}')
    print(f"bounds: {len(BOUNDS['per_file'])} pinned files match")

    if failures:
        print('\n'.join(f'FAIL: {f}' for f in failures))
        return 1
    print('E1E2-LANDING PROOF: ALL CHECKS PASS')
    return 0


if __name__ == '__main__':
    sys.exit(main())

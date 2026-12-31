"""t_9f101e52 coupling-fix lane proof (2026-12-10): re-run the recorded green state.

Asserts, at the committed argv from the hermes-agent repo root:

1. The rewritten test: ``1 passed`` (the BINARY range semantics on the landed tree).
2. The whole affected file: ``27 passed`` (the A/B neighbor — no new failures).
3. The M1 guard suite: ``4 passed``.
4. M2's range suites (prefix probe + bound arithmetic): ``6 passed``.
5. T5 live: both E5 eras exit 0 with empty output (the OQ-1 proof-reuse law).
6. The machine-frozen bounds: every pinned byte matches bounds.json.

Run:
    .venv/bin/python planning/journey/hermes-gil/evidence/e1-complete-onloop-offload/run-20261210-coupling-fix/proof.py
Exits 0 printing T9F101E52-COUPLING-FIX PROOF: ALL CHECKS PASS.
"""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

LANE = Path(__file__).resolve().parent        # .../run-20261210-coupling-fix
REPO = LANE.parents[5]                        # the hermes-agent repo root
PY = REPO / ".venv/bin/python"
ADP = Path("/Users/user/projects/zbubu/adp")
ERAS = ("e5-deploy-verification", "e5-deploy-verification-r2")
NODE = ("tests/persistence_sqlite/core/test_backend.py"
        "::test_list_prefix_answers_the_store_range_rows_in_key_order")


def main() -> int:
    failures = []
    # 1-4: the pytest gates, each asserting its recorded literal tail.
    gates = [
        ("rewritten test", ["-m", "pytest", "-q", "-p", "no:cacheprovider", NODE], "1 passed"),
        ("affected file", ["-m", "pytest", "-q", "-p", "no:cacheprovider",
                           "tests/persistence_sqlite/core/test_backend.py"], "27 passed"),
        ("M1 guard suite", ["-m", "pytest", "-q", "-p", "no:cacheprovider",
                            "tests/gateway/test_no_onloop_sqlite.py"], "4 passed"),
        ("M2 range suites", ["-m", "pytest", "-q", "-p", "no:cacheprovider",
                             "tests/hermes_state/test_list_meta_prefix_range_scan.py",
                             "tests/hermes_state/test_prefix_upper_bound.py"], "6 passed"),
    ]
    for label, argv, want in gates:
        proc = subprocess.run([str(PY)] + argv, cwd=REPO, capture_output=True,  # health: allow HX006 -- recorded probe script: local subprocess with no network
                               text=True, check=False)
        ok = proc.returncode == 0 and want in proc.stdout
        tail = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
        print(f"[{label}] rc={proc.returncode} (expect 0) tail={tail!r} (expect {want!r}) "
              f"-> {'OK' if ok else 'FAIL'}")
        if not ok:
            failures.append(label)
    # 5: T5 live, both eras.
    for era in ERAS:
        rel = f"planning/journey/hermes-gil/evidence/{era}"
        proc = subprocess.run(["sqlite3", f"{rel}/ledger.sqlite", f".read {rel}/validation.sql"],  # health: allow HX006 -- recorded probe script: local subprocess with no network
                              cwd=ADP, capture_output=True, text=True, check=False)
        ok = proc.returncode == 0 and not proc.stdout and not proc.stderr
        print(f"[T5 {era}] rc={proc.returncode} stdout={len(proc.stdout.encode())}B "
              f"stderr={len(proc.stderr.encode())}B (expect 0/0/0) -> {'OK' if ok else 'FAIL'}")
        if not ok:
            failures.append(f"T5 {era}")
    # 6: the machine-frozen bounds, re-derived.
    bounds = json.loads((LANE / "bounds.json").read_text(encoding="utf-8"))
    for rel, want in sorted(bounds["per_file"].items()):
        path = REPO / rel
        got = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "<missing>"
        ok = got == want
        print(f"[bounds] {rel} -> {'OK' if ok else 'FAIL ' + got}")
        if not ok:
            failures.append(f"bounds {rel}")
    if failures:
        print("T9F101E52-COUPLING-FIX PROOF: FAILURES: " + ", ".join(failures))
        return 1
    print(f"T9F101E52-COUPLING-FIX PROOF: ALL CHECKS PASS ({len(bounds['per_file'])} pinned bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

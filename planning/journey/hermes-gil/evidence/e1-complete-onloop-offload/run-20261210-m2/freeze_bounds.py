"""Freeze the M2-delivered bytes into bounds-M2.json (the criterion-7 discipline).

Pins the sha256 of the M2 test file and every M2 lane byte (README-M2, proof-M2 and
the run-20261210-m2 record). Run from the repo root AFTER all run outputs are captured:

    .venv/bin/python planning/journey/hermes-gil/evidence/e1-complete-onloop-offload/run-20261210-m2/freeze_bounds.py
"""
import hashlib
import json
from pathlib import Path

LANE = Path(__file__).resolve().parents[1]
REPO = LANE.parents[4]

PINNED = [
    'tests/hermes_state/test_prefix_upper_bound.py',
    'planning/journey/hermes-gil/evidence/e1-complete-onloop-offload/README-M2.md',
    'planning/journey/hermes-gil/evidence/e1-complete-onloop-offload/proof-M2.py',
    'planning/journey/hermes-gil/evidence/e1-complete-onloop-offload/run-20261210-m2/freeze_bounds.py',
] + sorted(
    'planning/journey/hermes-gil/evidence/e1-complete-onloop-offload/run-20261210-m2/' + p.name
    for p in (LANE / 'run-20261210-m2').iterdir() if p.name != 'freeze_bounds.py'
)

per_file = {}
for relpath in PINNED:
    per_file[relpath] = hashlib.sha256((REPO / relpath).read_bytes()).hexdigest()

doc = {
    "card": "t_5f846db4",
    "frozen_at": "2026-12-10",
    "doctrine": "the E5 kit22 criterion-7 discipline: every delivered byte pinned; proof-M2.py re-derives the digests on every run; a changed byte is a reviewed supersession, never a quiet edit",
    "per_file": per_file,
}
(LANE / 'bounds-M2.json').write_text(json.dumps(doc, indent=1) + "\n")
print(f"froze {len(per_file)} files into bounds-M2.json")

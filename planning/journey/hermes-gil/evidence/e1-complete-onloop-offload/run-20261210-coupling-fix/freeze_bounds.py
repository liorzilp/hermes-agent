"""Freeze bounds.json for the t_9f101e52 coupling-fix lane: sha256 of the delivered test
file plus every byte in this run dir (bounds.json itself excluded — it is the freeze).
proof.py re-derives the digests on every run; a changed byte is a reviewed supersession,
never a quiet edit. Run from anywhere:

    .venv/bin/python planning/journey/hermes-gil/evidence/e1-complete-onloop-offload/run-20261210-coupling-fix/freeze_bounds.py
"""
import hashlib
import json
from pathlib import Path

LANE = Path(__file__).resolve().parent        # .../run-20261210-coupling-fix
REPO = LANE.parents[5]                        # the hermes-agent repo root

per_file = {}
for path in sorted(LANE.rglob("*")):
    if path.is_file() and path.name != "bounds.json":
        per_file[str(path.relative_to(REPO))] = hashlib.sha256(path.read_bytes()).hexdigest()
test_file = REPO / "tests/persistence_sqlite/core/test_backend.py"
per_file[str(test_file.relative_to(REPO))] = hashlib.sha256(test_file.read_bytes()).hexdigest()

bounds = {
    "card": "t_9f101e52 (E1 coupling fix: the stale LIKE case-fold test -> the BINARY range semantics)",
    "generated": "2026-12-10",
    "per_file": dict(sorted(per_file.items())),
}
(LANE / "bounds.json").write_text(json.dumps(bounds, indent=2) + "\n", encoding="utf-8")
print(f"froze {len(per_file)} files into bounds.json")

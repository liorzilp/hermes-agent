#!/usr/bin/env python3
"""Build the E2 evidence DB from the committed spec artifact's OWN bytes.

The evidence DB (``evidence.sqlite``) is the E2 build's durable record: its DDL is executed from
the spec's ``module_ddl`` verbatim, its reference tables are seeded from the spec's own
``law_parameters`` / ``source_binding`` / ``ownership_manifest``, and ``lag_dump_records`` is
left EMPTY — it is filled only by the real deliberate-block run (``run_evidence_capture.py``),
never by fixtures (adoption boundary: evidence is observed, not invented).

Fail-closed anchors:
* the store object's sha256 must equal the committed digest (frozen contract);
* every executed DDL's ``sqlite_master.sql`` must be byte-equal to the spec bytes (minus the
  trailing ``;``), exactly as the spec gate's execution proof checked them;
* the closed vocabulary is seeded BOTH ways (``law_parameters`` and ``required_law_parameters``
  from the same sha-verified artifact) — the A1 (onprem-r6) joint-omission advisory is folded in
  ``run_evidence_capture.py`` with an independent query/module-side name cross-anchor.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path

SPEC_STORE = Path("/Users/user/.hermes/adp/storage/objects/04/"
                   "04fbd853b73facbedff480c29e29ccabf0de7fe1d1b8ebbec0967158e6588100")
SPEC_SHA256 = "04fbd853b73facbedff480c29e29ccabf0de7fe1d1b8ebbec0967158e6588100"
EVIDENCE_DIR = Path(__file__).resolve().parent
DB_PATH = EVIDENCE_DIR / "evidence.sqlite"

E2_EPIC = "E2-loop-lag-watchdog"


def load_spec() -> dict:
    raw = SPEC_STORE.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != SPEC_SHA256:
        raise SystemExit(f"FAIL-CLOSED: spec store object sha256 {digest} != committed {SPEC_SHA256}")
    return json.loads(raw)


def seed(db_path: Path = DB_PATH, *, spec: dict | None = None, force: bool = False) -> dict:
    """(Re)build the evidence DB; returns the receipt (ddl receipts + seed counts)."""
    spec = spec if spec is not None else load_spec()
    if db_path.exists():
        if not force and db_path.stat().st_size > 0:
            try:
                conn = sqlite3.connect(str(db_path))
                n = conn.execute("SELECT COUNT(*) FROM lag_dump_records").fetchone()[0]
                conn.close()
                if n:
                    raise SystemExit(f"{db_path} already holds {n} lag_dump_records rows; "
                                     "pass force=True (the capture runner rebuilds fresh)")
            except sqlite3.OperationalError:
                pass
        db_path.unlink()

    meta = spec["_meta"]["derived_from"]
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = ON")
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    receipt: dict = {"spec_sha256": SPEC_SHA256, "ddl": {}, "seeded": {}}

    for table, ddl in sorted(spec["module_ddl"].items()):
        conn.execute(ddl)  # the spec's exact bytes, trailing ';' included
        conn.commit()
        master = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()[0]
        byte_equal = master == ddl.rstrip(";") or master == ddl
        if not byte_equal:
            raise SystemExit(f"FAIL-CLOSED: sqlite_master.sql for {table} is not byte-equal to "
                             f"the spec DDL:\nmaster={master!r}\nspec={ddl!r}")
        receipt["ddl"][table] = {
            "sha256": hashlib.sha256(ddl.encode("utf-8")).hexdigest(),
            "sqlite_master_byte_equal": True,
        }

    def ins(table: str, row: dict) -> None:
        conn.execute(f"INSERT INTO {table} ({','.join(row)}) "
                     f"VALUES ({','.join('?' * len(row))})", tuple(row.values()))
        receipt["seeded"][table] = receipt["seeded"].get(table, 0) + 1

    for p in spec["law_parameters"]:
        ins("law_parameters", {"name": p["name"], "value": p["value"], "unit": p["unit"],
                               "source": p["source"], "pointer": p["pointer"],
                               "source_phrase": p["source_phrase"]})
    for p in spec["law_parameters"]:  # closed vocabulary, both ways (V13 compares both arms)
        ins("required_law_parameters", {"name": p["name"]})
    for e in spec["source_binding"]["epics"]:
        ins("epics", {"epic_id": e["excerpt"]["epic_id"],
                      "one_line_scope": e["excerpt"]["title"],
                      "source_sha256": meta["landscape_artifact_sha256"]})
    for e in spec["source_binding"]["elements"]:
        x = e["excerpt"]
        ins("arch_elements", {"element_id": x["element"], "implementing_epic": x["implementing_epic"],
                              "kind": x["kind"], "source_sha256": meta["architecture_artifact_sha256"]})
    for m in spec["ownership_manifest"]:
        ins("ownership_manifest_rows", m)
    conn.commit()

    # The E2 law rows this build binds (values live ONLY in law_parameters).
    laws = {r[0]: r[1] for r in conn.execute("SELECT name, value FROM law_parameters")}
    assert laws["heartbeat_period_ms"] == 250 and laws["lag_dump_threshold_ms"] == 1000, laws
    receipt["law_values"] = {k: laws[k] for k in ("heartbeat_period_ms", "lag_dump_threshold_ms")}
    receipt["lag_dump_records_rows"] = conn.execute(
        "SELECT COUNT(*) FROM lag_dump_records").fetchone()[0]
    conn.close()
    return receipt


if __name__ == "__main__":
    r = seed(force="--force" in sys.argv)
    print(json.dumps(r, indent=2))
    print(f"OK: {DB_PATH} seeded from the committed spec's own bytes "
          f"(lag_dump_records left EMPTY for the real run)")

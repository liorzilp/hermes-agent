"""Item-8 build 2: profile skill migration tool (DESIGN v43 §1.3–§1.9c).

Submodules:
  paxtime     — signed-total ns mtime encoding (no floats, integer arithmetic)
  durability  — durable write protocol (O_CREAT|O_EXCL temp, fsync/F_FULLFSYNC,
                hard no-overwrite os.link (EEXIST can never clobber), parent-dir sync)
  manifest    — canonical artifact manifests (whole-tree, mtimes included)
                + non-migratable detection
  archive     — POSIX pax create/validate/extract under the §1.9 grammar
  locks       — migration lock (main first, then profile; bounded acquisition)
  ledger      — allocation log, RES/I/C/F/XR/OA/RPI/RPC authority objects,
                digest graph, deterministic recovery decision procedure
  approvals   — HMAC-minted approval records (per-artifact + expansion)
  migrate     — S1–S8b orchestration, classification, pinned-handle mutations,
                step-8 three-class final verification, fail-closed recovery
"""

from tools.skill_migration.paxtime import encode_mtime_ns, decode_mtime_ns

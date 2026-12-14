"""Tool-minted approval records (§1.7) — HMAC-authenticated, principal-bound.

Minted ONLY by the interactive ``--approve`` path: the record's CANONICAL
HMAC PAYLOAD contains profile, skill, frozen-snapshot id, both digests,
sibling evidence, the complete backup receipt identity, the owner principal
(uid + key path + key fingerprint), decision, timestamp. Key lives at
``~/.hermes/secrets/skill-migration-approvals.key`` (0600; ledger dir 0700).

The tool REJECTS: records failing the HMAC, blanket approvals, and records
whose snapshot id / digests / receipt no longer match the live trees or the
verified archive. A NEW frozen snapshot INVALIDATES all prior approvals for
that profile.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from pathlib import Path

DEFAULT_KEY_PATH = Path.home() / ".hermes/secrets/skill-migration-approvals.key"


def _canon(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def ensure_key(key_path: str | Path | None = None) -> tuple[Path, str]:
    """Create the HMAC key on first use (mode 0600); returns (path, fingerprint)."""
    kp = Path(key_path) if key_path is not None else Path(DEFAULT_KEY_PATH)
    kp.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not kp.exists():
        fd = os.open(str(kp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            os.write(fd, os.urandom(32))
        finally:
            os.close(fd)
    else:
        os.chmod(kp, 0o600)
    material = kp.read_bytes()
    fingerprint = hashlib.sha256(b"fingerprint\x00" + material).hexdigest()
    return kp, fingerprint


def principal(key_path: str | Path | None = None) -> dict:
    """The immutable local OS principal captured at mint/validation time.
    Honors the same key_path override the HMAC uses."""
    kp, fingerprint = ensure_key(key_path)
    return {
        "uid": os.getuid(),
        "key_path": str(kp),
        "key_fingerprint": fingerprint,
    }


def _hmac_payload(record: dict) -> bytes:
    """The CANONICAL payload: every bound field, order-stable."""
    keys = (
        "kind",
        "profile",
        "skill",
        "snapshot_id",
        "profile_digest",
        "main_digest",
        "sibling_evidence",
        "receipt",
        "receipt_manifest_digest",
        "epoch",
        "expansion_digest",
        "principal",
        "decision",
        "timestamp",
    )
    return _canon({k: record[k] for k in keys if k in record})


def mint_record(record: dict, key_path: str | Path | None = None) -> dict:
    """Attach principal + HMAC to a record. Only the tool mints records."""
    record = dict(record)
    record.setdefault("timestamp", time.time())
    # the key is ENSURED (created on first use) before it is read — the
    # first-ever mint must not crash with FileNotFoundError
    key_path_resolved = Path(key_path) if key_path is not None else Path(DEFAULT_KEY_PATH)
    ensure_key(key_path_resolved)
    key = key_path_resolved.read_bytes()
    record["principal"] = principal(key_path_resolved)
    mac = hmac.new(key, _hmac_payload(record), hashlib.sha256).hexdigest()
    record["hmac"] = mac
    return record


def validate_record(record: dict, *, expected: dict | None = None,
                    key_path: str | Path | None = None) -> bool:
    """Re-check HMAC + principal + (optional) expected field values.

    Rejects: bad HMAC, blanket approvals, wrong principal, mismatched
    snapshot/digests/receipt vs the expected dict.
    """
    if not isinstance(record, dict):
        return False
    if record.get("decision") in (None, "", "all", "*"):
        return False  # blanket approvals rejected
    rec = dict(record)  # never mutate the caller's dict
    mac = rec.pop("hmac", None)
    if mac is None:
        return False
    key = (Path(key_path) if key_path is not None else Path(DEFAULT_KEY_PATH)).read_bytes()
    try:
        calc = hmac.new(key, _hmac_payload(rec), hashlib.sha256).hexdigest()
    except KeyError:
        return False
    if not hmac.compare_digest(mac, calc):
        return False
    # principal binding: current process must BE the minting principal,
    # under the SAME key (path and fingerprint both)
    p = rec.get("principal") or {}
    if p.get("uid") != os.getuid():
        return False
    kp, fingerprint = ensure_key(key_path)
    if p.get("key_fingerprint") != fingerprint or p.get("key_path") != str(kp):
        return False
    if expected:
        for k, v in expected.items():
            if rec.get(k) != v:
                return False
    return True


def snapshot_invalidates(records: list[dict], profile: str, snapshot_id: str) -> list[dict]:
    """A new frozen snapshot invalidates prior approvals for that profile.

    Returns the surviving (valid, current-snapshot) records.
    """
    survivors = []
    for r in records:
        if not isinstance(r, dict):
            continue
        if r.get("profile") == profile and r.get("snapshot_id") != snapshot_id:
            continue  # invalidated by the new snapshot
        survivors.append(r)
    return survivors

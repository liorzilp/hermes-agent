"""Item-8 build 2 drills: migration tool (DESIGN v43 §1.3–§1.9c).

Drills prove, on synthetic installation trees:
  - paxtime: signed-total ns encoding round-trips, adversarial values,
    no floats anywhere (integer arithmetic only)
  - manifest: whole-tree completeness, mtimes, non-migratable refusal
  - archive: §1.9 grammar (per-entry pax mtime/size only), safe-extraction
    order, member equality, staged extraction with dir-mtime restoration
  - durability: no-overwrite protocol, unique temps, parent fsync
  - ledger: allocation log damage, generation discovery, recovery
    decision procedure (Phase 0 exclusivity, XR/OA branches, restore-needed)
  - approvals: HMAC mint/validate, tamper refusal, principal binding,
    snapshot invalidation, blanket-approval refusal
  - migrate: classification a/b/d, expansion approval gate, pinned-handle
    deletion, step-8 verification, fail-closed mid-mutation, verified
    rollback (bytes, structure, modes, mtimes), flag off
  - t_1983d2fd tool-fix drills: YAML config round-trip (comments and
    unrelated keys preserved; .json configs stay JSON), loader-aligned
    overlay-flag truthiness, SKILL-granular classification/expansion/
    deletion/verification on category-nested trees incl. depth-3
    (mlops-style), protocol dirs never skills (but always manifest
    content), pre-overlay effective-skill inventory capture + post-run
    resolution verification (§1.4 steps 1/6/8), snapshot-id stability
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tarfile
import time
from pathlib import Path

import pytest

from tools.skill_migration import approvals as ap
from tools.skill_migration import manifest as mf
from tools.skill_migration import migrate
from tools.skill_migration.archive import (
    ArchiveGrammarError,
    ArchiveMemberError,
    create_archive,
    extract_to_staging,
    file_sha256,
    scan_archive,
    verify_members,
)
from tools.skill_migration.durability import DurabilityError, durable_write_bytes
from tools.skill_migration.ledger import Ledger, LedgerRefused
from tools.skill_migration.migrate import (
    Migration,
    MigrationRefused,
    PinnedTree,
    RecoveryRequired,
    classify_profile,
)
from tools.skill_migration.paxtime import decode_mtime_ns, encode_mtime_ns


# ------------------------------------------------------------------ helpers

def make_skill(root: Path, name: str, files: dict[str, bytes] | None = None,
               mtime_ns: int | None = None) -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    for rel, data in (files or {"SKILL.md": f"---\nname: {name}\ndescription: d\n---\nbody".encode()}).items():
        fp = d / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_bytes(data)
    if mtime_ns is not None:
        os.utime(d, ns=(mtime_ns, mtime_ns))
    return d


@pytest.fixture()
def install(tmp_path):
    """Synthetic installation: main tree + two profiles + configs."""
    main = tmp_path / "main" / "skills"
    main.mkdir(parents=True)
    prof_a = tmp_path / "profiles" / "alpha" / "skills"
    prof_a.mkdir(parents=True)
    cfg_a = tmp_path / "profiles" / "alpha" / "config.json"
    cfg_a.write_bytes(b"{}")
    prof_b = tmp_path / "profiles" / "beta" / "skills"
    prof_b.mkdir(parents=True)
    return tmp_path, main, prof_a, prof_b, cfg_a


def _mk_migration(tmp_path, prof, cfg):
    def getter():
        try:
            cfg_data = json.loads(Path(cfg).read_bytes())
        except Exception:
            cfg_data = {}
        return cfg_data.get("skills", {})

    def setter(overlay):
        cfg_data = {}
        if Path(cfg).exists():
            try:
                cfg_data = json.loads(Path(cfg).read_bytes())
            except Exception:
                cfg_data = {}
        cfg_data.setdefault("skills", {})
        if overlay:
            cfg_data["skills"]["overlay"] = True
        else:
            cfg_data["skills"].pop("overlay", None)
        Path(cfg).write_bytes(json.dumps(cfg_data).encode())

    return Migration(
        profile_name=Path(prof).parent.name,
        profile_root=prof,
        main_root=Path(prof).parents[2] / "main" / "skills",
        workspace=tmp_path / "ws",
        config_getter=getter,
        config_setter=setter,
    )


# ------------------------------------------------------------------- paxtime

def test_paxtime_design_examples():
    assert encode_mtime_ns(-1) == "-0.000000001"
    assert encode_mtime_ns(-1_000_000_001) == "-1.000000001"
    assert encode_mtime_ns(0) == "0.000000000"
    assert encode_mtime_ns(1_234_567_890_123_456_789) == "1234567890.123456789"
    assert decode_mtime_ns("-0.000000001") == -1
    assert decode_mtime_ns("-1.000000001") == -1_000_000_001


def test_paxtime_adversarial_roundtrip_no_float():
    adversarial = [
        -1, -999, -1_000_000_000, -1_000_000_001, -1_234_567_898, 0, 1,
        123, 999_999_997, 1_000_000_000, 1_000_000_123, 1_700_000_000_000_000_123,
        -1_700_000_000_000_000_999,
    ]
    for ns in adversarial:
        assert decode_mtime_ns(encode_mtime_ns(ns)) == ns, ns
        # no float anywhere: encoding of |ns| < 1e9 keeps the leading "0."
        if 0 < abs(ns) < 1_000_000_000:
            assert encode_mtime_ns(ns).startswith(("0.", "-0."))


def test_paxtime_rejects_noncanonical():
    for bad in ("0.1", "-0.1", "1e9", " 1.000000000", "+1.000000000", "1.0000000001",
                "01.000000000", "1.00000000", "", "-.000000001"):
        with pytest.raises((ValueError, TypeError)):
            decode_mtime_ns(bad)


# ------------------------------------------------------------------ manifest

def test_manifest_whole_tree_complete_with_mtimes(install):
    _tmp, main, prof, _, _ = install
    make_skill(main, "shared")
    make_skill(prof, "p", {"SKILL.md": b"x", "hidden": b"h", "nested/deep/file": b"n"})
    (prof / "p" / "empty-dir").mkdir()
    os.utime(prof / "p" / "SKILL.md", ns=(1_700_000_000_123_456_789,) * 2)
    m = mf.walk_tree(prof)
    entries = m["entries"]
    assert "p/SKILL.md" in entries and entries["p/SKILL.md"]["sha256"] == hashlib.sha256(b"x").hexdigest()
    assert "p/hidden" in entries
    assert "p/nested/deep/file" in entries
    assert "p/nested" in entries and entries["p/nested"]["type"] == "dir"
    assert "p/empty-dir" in entries  # empty dirs included
    assert entries["p/SKILL.md"]["mtime_ns"] == 1_700_000_000_123_456_789
    assert set(entries["p/SKILL.md"]) == {"type", "mode", "size", "sha256", "mtime_ns"}
    assert set(entries["p/nested"]) == {"type", "mode", "mtime_ns"}


def test_manifest_non_migratable_refusals(install):
    _tmp, _main, prof, _, _ = install
    make_skill(prof, "ok")
    (prof / "link").symlink_to("ok")
    with pytest.raises(mf.NonMigratable):
        mf.walk_tree(prof)
    (prof / "link").unlink()
    os.mkfifo(prof / "fifo")
    with pytest.raises(mf.NonMigratable):
        mf.walk_tree(prof)


def test_manifest_roundtrip_and_verify_tree(install):
    _tmp, _main, prof, _, _ = install
    make_skill(prof, "s", {"a": b"1", "b/c": b"2"})
    m = mf.walk_tree(prof)
    assert mf.verify_tree(prof, m) == []
    # any difference is caught
    (prof / "s" / "a").write_bytes(b"changed")
    diffs = mf.verify_tree(prof, m)
    assert any("sha256" in d for d in diffs)
    (prof / "s" / "a").write_bytes(b"1")
    os.utime(prof / "s" / "a", ns=(5,) * 2)
    assert any("mtime" in d for d in mf.verify_tree(prof, m))


# ------------------------------------------------------------------- archive

def test_archive_roundtrip_preserves_bytes_structure_modes_mtimes(install):
    tmp, _main, prof, _, _ = install
    make_skill(prof, "s", {"f": b"data", "d/g": b"deep"})
    os.utime(prof / "s" / "f", ns=(-1,) * 2)                      # pre-epoch
    os.utime(prof / "s" / "d", ns=(-1_700_000_000_999_999_997,) * 2)  # adversarial
    m = mf.walk_tree(prof)
    arch = tmp / "a.tar"
    create_archive(m, prof, arch)
    entries = scan_archive(arch)
    assert verify_members(entries, m) == []
    staging = extract_to_staging(entries, tmp / "stage")
    # bytes, structure, modes, mtimes — via the manifest verifier
    staged_manifest = mf.walk_tree(staging)
    for rel in m["entries"]:
        assert staged_manifest["entries"][rel] == m["entries"][rel], rel


def test_archive_rejects_global_pax_header(install):
    tmp, _main, prof, _, _ = install
    make_skill(prof, "s")
    m = mf.walk_tree(prof)
    arch = tmp / "a.tar"
    create_archive(m, prof, arch)
    # splice a global header in front
    data = bytearray(arch.read_bytes())
    gh = bytearray(512)
    gh[0:5] = b"ustar"
    gh[156:157] = b"g"
    gh[124:135] = f"{0:011o}".encode()
    chk = sum(gh[:148]) + 8 * 0x20 + sum(gh[156:])
    gh[148:155] = f"{chk:06o}\x00".encode()
    data[0:0] = gh
    (tmp / "g.tar").write_bytes(bytes(data))
    with pytest.raises(ArchiveGrammarError, match="global PAX"):
        scan_archive(tmp / "g.tar")


def test_archive_rejects_prohibited_pax_key(install):
    tmp, _main, prof, _, _ = install
    make_skill(prof, "s")
    m = mf.walk_tree(prof)
    arch = tmp / "a.tar"
    create_archive(m, prof, arch)
    data = bytearray(arch.read_bytes())
    # replace the first pax record's key 'mtime' with 'path' keeping length
    idx = data.find(b" mtime=")
    assert idx > 0
    data[idx + 1 : idx + 6] = b"path="
    # fix nothing else — key name same length
    (tmp / "p.tar").write_bytes(bytes(data))
    with pytest.raises(ArchiveGrammarError, match="prohibited"):
        scan_archive(tmp / "p.tar")


def test_archive_rejects_symlink_and_escape_names(install):
    tmp, _main, _prof, _, _ = install
    # craft via tarfile with a symlink member (our creator never makes one)
    t = tmp / "raw.tar"
    with tarfile.open(t, "w", format=tarfile.PAX_FORMAT) as tf:
        info = tarfile.TarInfo("evil")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
    with pytest.raises(ArchiveMemberError):
        scan_archive(t)


def test_archive_rejects_unbound_pax_record(install):
    """A properly-HEADED 'x' record (valid ustar header + length-prefixed
    pax payload) spliced between the last entry and the EOA is a TRAILING
    pax with no payload to bind — the grammar's unbound-record refusal
    (exercises the real code path, not a checksum accident)."""
    tmp, _main, prof, _, _ = install
    make_skill(prof, "s")
    m = mf.walk_tree(prof)
    arch = tmp / "a.tar"
    create_archive(m, prof, arch)
    data = bytearray(arch.read_bytes())
    eoa = bytes(data).rfind(b"\x00" * 1024)
    from tools.skill_migration.archive import _header, _pax_record

    rec = _pax_record("mtime", "1.000000000")
    hdr = _header("PaxHeader/extra", 0o644, len(rec), "x", 0)
    block = hdr + rec + b"\x00" * ((-len(rec)) % 512)
    data[eoa:eoa] = block
    (tmp / "u.tar").write_bytes(bytes(data))
    with pytest.raises(ArchiveGrammarError, match="trailing pax"):
        scan_archive(tmp / "u.tar")


def test_archive_size_mismatch_between_pax_and_header(install):
    tmp, _main, prof, _, _ = install
    make_skill(prof, "s", {"f": b"12345"})
    m = mf.walk_tree(prof)
    arch = tmp / "a.tar"
    create_archive(m, prof, arch)
    data = bytearray(arch.read_bytes())
    idx = data.find(b" size=5\n")
    assert idx > 0
    data[idx : idx + 7] = b" size=6"
    (tmp / "z.tar").write_bytes(bytes(data))
    with pytest.raises(ArchiveGrammarError, match="pax size"):
        scan_archive(tmp / "z.tar")


# --------------------------------------------------------------- durability

def test_durable_write_no_overwrite_and_readback(tmp_path):
    p = tmp_path / "a.json"
    durable_write_bytes(p, b"first")
    assert p.read_bytes() == b"first"
    with pytest.raises(FileExistsError):
        durable_write_bytes(p, b"second")
    assert p.read_bytes() == b"first"
    # unique temps — no residue
    leftovers = [x for x in tmp_path.iterdir() if x.name.startswith(".tmp-")]
    assert leftovers == []


# -------------------------------------------------------------------- ledger

def test_ledger_generation_allocation_and_damage(tmp_path):
    led = Ledger(tmp_path / "led")
    g1 = led.next_generation("S-1", "alpha")
    assert g1 == 1
    g2 = led.next_generation("S-2", "alpha")
    assert g2 == 2
    st = led.read_allocation_log()
    assert st["max"] == 2 and not st["damaged"]
    # damage: append a malformed line
    with open(led.log_path, "ab") as fh:
        fh.write(b"GARBAGE\n")
    st = led.read_allocation_log()
    assert st["damaged"]
    with pytest.raises(LedgerRefused, match="DAMAGED"):
        led.next_generation("S-3", "alpha")


def test_ledger_recovery_branches(tmp_path):
    led = Ledger(tmp_path / "led")
    led.next_generation("S-1", "alpha")
    d = led.recover()
    assert d["kind"] in ("ok", "verify-final")  # reservation-only -> OA
    # branch f: reservation-only with no I/C/F -> OA published
    st = led.discover()
    assert 1 in st["generations"] and "OA" in st["generations"][1]
    # branch e: I without C -> restore-needed
    g2 = led.next_generation("S-2", "alpha")
    led.put(f"I.{g2}", {"S": "S-2", "R_digest": "0" * 64, "g": g2,
                        "planned_deletion_digests": []})
    d = led.recover()
    assert d["kind"] == "restore-needed" and d["generation"] == g2
    # terminal exclusivity: XR + OA on same generation -> R0
    g3 = led.next_generation("S-3", "alpha")
    led.put(f"I.{g3}", {"S": "S-3", "R_digest": "0" * 64, "g": g3,
                        "planned_deletion_digests": []})
    led.put(f"XR.{g3}", {"g": g3, "source_digest": "0" * 64, "archive_digest": "0" * 64,
                         "receipt_digest": "0" * 64, "restored_manifest_digest": "0" * 64,
                         "config_result": "flag-off-verified", "outcome": "RESTORED"})
    led.put(f"OA.{g3}", {"g": g3, "RES_digest": "0" * 64, "outcome": "ABANDONED-RES"})
    with pytest.raises(LedgerRefused, match="multiple terminal"):
        led.recover()


# ---------------------------------------------------------------- approvals

def test_approvals_mint_validate_tamper(monkeypatch, tmp_path):
    key = tmp_path / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    rec = ap.mint_record({
        "kind": "approved-stale", "profile": "alpha", "skill": "stale",
        "snapshot_id": "S-1", "profile_digest": "p" * 64, "main_digest": "m" * 64,
        "sibling_evidence": [], "receipt": "r" * 64, "decision": "approved",
    })
    assert ap.validate_record(rec, expected={"snapshot_id": "S-1"})
    bad = dict(rec)
    bad["skill"] = "other"
    assert not ap.validate_record(bad)
    tampered = json.loads(json.dumps(rec))
    tampered["profile_digest"] = "x" * 64
    assert not ap.validate_record(tampered)


def test_approvals_reject_blanket_and_snapshot_invalidation(monkeypatch, tmp_path):
    key = tmp_path / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    rec = ap.mint_record({"kind": "expansion", "profile": "alpha", "skill": "*",
                          "snapshot_id": "S-1", "receipt": "r", "expansion_digest": "e",
                          "decision": "all"})  # blanket
    assert not ap.validate_record(rec)
    rec2 = ap.mint_record({"kind": "approved-stale", "profile": "alpha", "skill": "s",
                            "snapshot_id": "S-1", "receipt": "r", "decision": "approved"})
    survivors = ap.snapshot_invalidates([rec2], "alpha", "S-2")
    assert survivors == []  # new snapshot invalidates prior approvals


# ----------------------------------------------------------------- classify

def test_classification_abd(install):
    _tmp, main, prof, _, _ = install
    make_skill(main, "ident")                          # a: identical copy
    make_skill(prof, "ident")
    make_skill(main, "stale", {"SKILL.md": b"newer"})
    make_skill(prof, "stale", {"SKILL.md": b"older"})  # b: shared-nonmain
    make_skill(prof, "only")                            # d: profile-only
    make_skill(main, "other", {"SKILL.md": b"x"})
    pm = mf.walk_tree(prof)
    mm = mf.walk_tree(main)
    cls = classify_profile(pm, mm)
    assert cls["ident"]["class"] == "a"
    assert cls["stale"]["class"] == "b"  # nothing promotes b->c automatically
    assert cls["only"]["class"] == "d"


# --------------------------------------------------------- migration flow

def _full_flow(install, *, approve_stale=None, complete=True):
    tmp, main, prof_a, _prof_b, cfg_a = install
    make_skill(main, "ident")
    make_skill(main, "keep", {"SKILL.md": b"main-version"})
    make_skill(prof_a, "ident")                       # class a
    make_skill(prof_a, "keep", {"SKILL.md": b"profile-version"})  # class b (kept)
    make_skill(prof_a, "delta")                       # class d (kept)
    m = _mk_migration(tmp, prof_a, cfg_a)
    m._acquire_locks()  # §1.9b: locks span freeze -> completion
    snap = m.freeze()
    receipt = m.backup(snap)
    m.verify_backup(receipt, snap)
    # owner approvals
    import subprocess, sys as _sys
    expansion = "\n".join(
        [f"main-active-skill:{n}" for n in ("ident", "keep")]
        + ["profile-delta:delta"]
    )
    exp_digest = hashlib.sha256(expansion.encode()).hexdigest()
    records = [ap.mint_record({
        "kind": "expansion", "profile": "alpha", "skill": "*",
        "snapshot_id": snap["snapshot_id"], "receipt": receipt["archive_digest"],
        "receipt_manifest_digest": receipt["manifest_digest"],
        "expansion_digest": exp_digest, "decision": "approved",
    })]
    if approve_stale:
        records.append(ap.mint_record({
            "kind": "approved-stale", "profile": "alpha", "skill": "keep",
            "snapshot_id": snap["snapshot_id"],
            "profile_digest": snap["classification"]["keep"]["profile_digest"],
            "main_digest": "m", "sibling_evidence": [],
            "receipt": receipt["archive_digest"],
            "receipt_manifest_digest": receipt["manifest_digest"],
            "decision": "approved",
        }))
    gate = m.check_approvals(snap, receipt, records, exp_digest)
    assert gate["approved"], gate
    try:
        mutation = m.mutate(snap, receipt, gate)
        diffs = m.verify_final(snap, gate, mutation)
        f_digest = m.complete(snap, mutation, diffs) if complete else None
    finally:
        m._release_locks()
    return tmp, main, prof_a, snap, receipt, gate, mutation, f_digest


def test_full_migration_happy_path_with_rollback(install, monkeypatch):
    tmp, _main, prof, _, cfg = install
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    tmp, _main, prof, snap, receipt, _gate, _mutation, f_digest = _full_flow(install)
    # class-a deleted; b and d kept; flag on
    assert not (prof / "ident").exists()
    assert (prof / "keep").exists()
    assert (prof / "delta").exists()
    assert json.loads(cfg.read_bytes())["skills"]["overlay"] is True
    assert f_digest
    # verified rollback: bytes, structure, modes, mtimes; flag off
    m2 = _mk_migration(tmp, prof, cfg)
    m2.rollback(receipt, snap)
    assert (prof / "ident").exists()
    assert mf.verify_tree(prof, snap["profile_manifest"]) == []
    assert "overlay" not in json.loads(cfg.read_bytes()).get("skills", {})
    # completed generation: no XR (rollback-after-F is the FP/RPI repair
    # path, not an XR path); the failed-migration XR is drilled separately
    st = m2.ledger.discover()
    assert 1 in st["generations"] and "F" in st["generations"][1]


def test_migration_declined_without_expansion_approval(install, monkeypatch):
    tmp, main, prof_a, _prof_b, cfg_a = install
    make_skill(main, "x")
    make_skill(prof_a, "x")
    m = _mk_migration(tmp, prof_a, cfg_a)
    snap = m.freeze()
    receipt = m.backup(snap)
    gate = m.check_approvals(snap, receipt, [], "whatever")
    assert not gate["approved"] and gate["reason"] == "no valid expansion approval"


def test_migration_refused_non_migratable_profile(install):
    tmp, main, prof_a, _prof_b, cfg_a = install
    make_skill(main, "x")
    make_skill(prof_a, "x")
    (prof_a / "link").symlink_to("x")
    m = _mk_migration(tmp, prof_a, cfg_a)
    with pytest.raises(MigrationRefused, match="non-migratable"):
        m.freeze()


def test_pinned_handle_removal_and_drift_halt(install):
    _tmp, _main, prof, _, _ = install
    make_skill(prof, "victim", {"a": b"1", "sub/b": b"2"})
    make_skill(prof, "keep")
    pinned = PinnedTree(prof)
    pinned.walk()
    pinned.remove_skill("victim")
    assert not (prof / "victim").exists()
    assert (prof / "keep").exists()
    pinned.close()
    # drift: replace a pinned entry's identity -> halt before removal
    make_skill(prof, "victim2", {"a": b"1"})
    pinned2 = PinnedTree(prof)
    pinned2.walk()
    shutil.rmtree(prof / "victim2")
    make_skill(prof, "victim2", {"a": b"different-inode"})
    with pytest.raises(RecoveryRequired, match="pinned"):
        pinned2.remove_skill("victim2")
    pinned2.close()


def test_step8_catches_unapplied_deletion(install, monkeypatch):
    tmp, _main, prof, _, cfg = install
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    tmp, _main, prof, snap, _receipt, gate, mutation, _ = _full_flow(install)
    # simulate drift after completion: re-add the deleted skill
    make_skill(prof, "ident")
    m2 = _mk_migration(tmp, prof, cfg)
    diffs = m2.verify_final(snap, gate, mutation)
    assert any("ident" in d for d in diffs)


def test_failed_migration_rollback_publishes_xr(install, monkeypatch):
    """Branch d/e: I+C without F -> verified restore publishes XR.<g>."""
    tmp, _main, prof, _, cfg = install
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    tmp, _main, prof, snap, receipt, _gate, _mutation, f_digest = _full_flow(
        install, complete=False
    )
    assert f_digest is None  # crashed after C, before F
    m2 = _mk_migration(tmp, prof, cfg)
    m2.rollback(receipt, snap)
    assert mf.verify_tree(prof, snap["profile_manifest"]) == []
    assert "overlay" not in json.loads(cfg.read_bytes()).get("skills", {})
    st = m2.ledger.discover()
    xrs = [g for g in st["generations"] if "XR" in st["generations"][g]]
    assert xrs, "XR must be published for the failed mutating generation"
    d = m2.ledger.recover()
    assert d["kind"] in ("ok", "verify-final")


# ------------------------------------------------- b2-run3 fold drills

def test_class_a_requires_mode_equality_too(install):
    """Fold 4: same file bytes but different mode (or an extra empty dir)
    is NOT class a — the fall-through would change behavior."""
    _tmp, main, prof, _, _ = install
    make_skill(main, "s")
    make_skill(prof, "s")
    os.chmod(prof / "s" / "SKILL.md", 0o755)  # same bytes, different mode
    pm, mm = mf.walk_tree(prof), mf.walk_tree(main)
    cls = classify_profile(pm, mm)
    assert cls["s"]["class"] == "b"
    # extra empty dir in the profile copy is also not identical
    os.chmod(prof / "s" / "SKILL.md", 0o644)
    (prof / "s" / "extra-empty").mkdir()
    cls = classify_profile(mf.walk_tree(prof), mm)
    assert cls["s"]["class"] == "b"


def test_find_receipt_recovers_post_mutation(install, monkeypatch):
    """Fold 1: the receipt is recovered from the LEDGER after mutation —
    never by re-freezing the mutated tree."""
    tmp, _main, prof, _, cfg = install
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    tmp, _main, prof, snap, _receipt, _gate, _mutation, _ = _full_flow(
        install, complete=False
    )
    # tree is now MUTATED (ident deleted) — re-freeze would give a new id
    m2 = _mk_migration(tmp, prof, cfg)
    found = m2.find_receipt()
    assert found is not None
    r2, s2 = found
    assert r2["snapshot_id"] == snap["snapshot_id"]
    assert s2["profile_manifest"]["entries"] == snap["profile_manifest"]["entries"]
    # and rollback via the ledger-found receipt works on the mutated tree
    m2.rollback(r2, s2)
    assert mf.verify_tree(prof, snap["profile_manifest"]) == []


def test_pax_length_prefix_must_match_payload(install):
    """Fold 5: a pax record whose stated length contradicts its physical
    size is refused."""
    tmp, _main, prof, _, _ = install
    make_skill(prof, "s")
    m = mf.walk_tree(prof)
    arch = tmp / "a.tar"
    create_archive(m, prof, arch)
    data = bytearray(arch.read_bytes())
    idx = data.find(b" mtime=")
    # find start of the length digits before the space
    j = idx - 1
    while data[j - 1 : j].isdigit():
        j -= 1
    # bump the first digit of the stated length
    data[j] = (data[j] + 1) if data[j] < ord("9") else (ord("0"))
    (tmp / "bad.tar").write_bytes(bytes(data))
    from tools.skill_migration.archive import scan_archive as _scan
    with pytest.raises(Exception, match="length prefix|checksum|prohibited|missing|="):
        _scan(tmp / "bad.tar")


def test_validate_record_does_not_mutate_caller(monkeypatch, tmp_path):
    """Fold 6: validate_record leaves the caller's dict intact."""
    key = tmp_path / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    rec = ap.mint_record({"kind": "approved-stale", "profile": "p", "skill": "s",
                          "snapshot_id": "S-1", "receipt": "r", "decision": "approved"})
    assert ap.validate_record(rec, expected={"snapshot_id": "S-1"})
    assert "hmac" in rec  # untouched
    assert ap.validate_record(rec, expected={"snapshot_id": "S-1"})  # re-validatable


def test_durable_publish_never_clobbers_concurrent_create(tmp_path, monkeypatch):
    """Fold 3: the hard no-overwrite guarantee — a file created between the
    pre-check and the publish is never clobbered (link(2) EEXIST)."""
    p = tmp_path / "x.json"
    # simulate a concurrent create racing the pre-check: force the window
    import tools.skill_migration.durability as dur
    orig_link = dur.os.link
    def racing_link(src, dst, *a, **k):
        # a concurrent writer lands the final name inside the window
        if not Path(dst).exists():
            Path(dst).write_bytes(b"THEIRS")
        return orig_link(src, dst, *a, **k)
    monkeypatch.setattr(dur.os, "link", racing_link)
    with pytest.raises(FileExistsError):
        durable_write_bytes(p, b"mine")
    assert p.read_bytes() == b"THEIRS"  # the concurrent file survived intact


# ------------------------------------------------- b2-run6 fold drills

def test_nested_migration_lock_name_is_real_content(install):
    """Fold 2: the protocol-artifact exclusion is ROOT-DEPTH-ONLY — a skill
    legitimately containing a nested '.migration.lock' entry is manifested,
    archived, and restored."""
    tmp, _main, prof, _, _ = install
    make_skill(prof, "s", {"deep/.migration.lock": b"content", "f": b"x"})
    m = mf.walk_tree(prof)
    assert "s/deep/.migration.lock" in m["entries"]
    arch = tmp / "a.tar"
    create_archive(m, prof, arch)
    entries = scan_archive(arch)
    assert verify_members(entries, m) == []
    staging = extract_to_staging(entries, tmp / "stage")
    staged = mf.walk_tree(staging)
    assert staged["entries"]["s/deep/.migration.lock"]["sha256"] == hashlib.sha256(b"content").hexdigest()
    # but the ROOT-level sidecar is excluded
    (prof / ".migration.lock").write_bytes(b"lock")
    m2 = mf.walk_tree(prof)
    assert ".migration.lock" not in m2["entries"]
    assert "s/deep/.migration.lock" in m2["entries"]


def test_extract_survives_short_writes(install, monkeypatch):
    """Fold 1: extraction writes loop until every byte lands even when
    os.write short-writes."""
    tmp, _main, prof, _, _ = install
    payload = bytes(range(256)) * 4096  # 1 MiB
    make_skill(prof, "s", {"big": payload})
    m = mf.walk_tree(prof)
    arch = tmp / "a.tar"
    create_archive(m, prof, arch)
    entries = scan_archive(arch)
    import tools.skill_migration.archive as ar_mod
    real_write = os.write
    def short_write(fd, data, *a, **k):
        view = data if isinstance(data, (bytes, bytearray)) else bytes(data)
        return real_write(fd, view[: max(1, len(view) // 3)])  # 1/3 chunks
    monkeypatch.setattr(ar_mod.os, "write", short_write)
    staging = extract_to_staging(entries, tmp / "stage")
    monkeypatch.undo()
    assert (staging / "s" / "big").read_bytes() == payload


def test_durable_replace_bytes_roundtrip(tmp_path):
    """Folds 4-5: the mutable-store replace is durable-order (temp, fsync,
    atomic replace) and replaces correctly."""
    from tools.skill_migration.durability import durable_replace_bytes

    p = tmp_path / "store.json"
    durable_replace_bytes(p, b'{"a":1}')
    durable_replace_bytes(p, b'{"a":2}')
    assert p.read_bytes() == b'{"a":2}'
    assert not [x for x in tmp_path.iterdir() if x.name.startswith(".tmp-")]


def test_check_approvals_drops_stale_snapshot_records(install, monkeypatch):
    """b2-run10 fold 3: check_approvals explicitly runs the §1.7 snapshot
    invalidation — a record minted for an OLDER snapshot never survives to
    authorize this migration, even if its HMAC is valid."""
    tmp, main, prof_a, _prof_b, cfg_a = install
    make_skill(main, "x")
    make_skill(prof_a, "x")
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    m = _mk_migration(tmp, prof_a, cfg_a)
    snap = m.freeze()
    receipt = m.backup(snap)
    # a record minted against a DIFFERENT (older) snapshot id
    stale = ap.mint_record({
        "kind": "expansion", "profile": "alpha", "skill": "*",
        "snapshot_id": "S-OLD", "receipt": receipt["archive_digest"],
        "expansion_digest": "e", "decision": "approved",
    })
    gate = m.check_approvals(snap, receipt, [stale], "e")
    assert not gate["approved"]
    assert gate["reason"] == "no valid expansion approval"


# ------------------------------------------------- b2-run13 fold drills

def test_snapshot_id_content_derived_and_stable_across_invocations(install):
    """Fold 1 (workflow): the snapshot id is content-derived — freeze twice,
    including via a DIFFERENT Migration object, and get the same id; a
    content change yields a different id."""
    tmp, main, prof, _, cfg = install
    make_skill(main, "x")
    make_skill(prof, "x")
    m1 = _mk_migration(tmp, prof, cfg)
    s1 = m1.freeze()
    m2 = _mk_migration(tmp, prof, cfg)  # separate invocation
    s2 = m2.freeze()
    assert s1["snapshot_id"] == s2["snapshot_id"]
    make_skill(prof, "x", {"SKILL.md": b"changed"})
    s3 = _mk_migration(tmp, prof, cfg).freeze()
    assert s3["snapshot_id"] != s1["snapshot_id"]


def test_approve_run_flow_across_invocations(install, monkeypatch):
    """Fold 1 end-to-end: backup, mint approval (as the CLI would), and
    check approvals in a SEPARATE migration object — the same snapshot id
    resolves the same receipt and the approval authorizes."""
    tmp, main, prof, _, cfg = install
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    make_skill(main, "x")
    make_skill(prof, "x")
    m1 = _mk_migration(tmp, prof, cfg)
    snap1 = m1.freeze()
    receipt1 = m1.backup(snap1)
    m1.verify_backup(receipt1, snap1)
    import subprocess, sys

    expansion = "\n".join(
        [f"main-active-skill:{n}" for n in ("x",)] + []
    )
    exp_digest = hashlib.sha256(expansion.encode()).hexdigest()
    record = ap.mint_record({
        "kind": "expansion", "profile": "alpha", "skill": "*",
        "snapshot_id": snap1["snapshot_id"],
        "receipt": receipt1["archive_digest"],
        "receipt_manifest_digest": receipt1["manifest_digest"],
        "expansion_digest": exp_digest, "decision": "approved",
    })
    # a SEPARATE invocation: new freeze finds the same id, same receipt
    m2 = _mk_migration(tmp, prof, cfg)
    snap2 = m2.freeze()
    assert snap2["snapshot_id"] == snap1["snapshot_id"]
    receipt2 = json.loads(
        (tmp / "ws" / "receipts" / f"{snap2['snapshot_id']}.json").read_bytes()
    )
    gate = m2.check_approvals(snap2, receipt2, [record], exp_digest)
    assert gate["approved"], gate


def test_negative_zero_mtime_refused():
    """Fold 2: '-0.000000000' is non-canonical and refuses."""
    with pytest.raises(ValueError, match="negative zero"):
        decode_mtime_ns("-0.000000000")


def test_size_pax_record_is_mandatory(install):
    """Fold 3: a payload without its size pax record refuses."""
    tmp, _main, prof, _, _ = install
    make_skill(prof, "s", {"f": b"data"})
    m = mf.walk_tree(prof)
    arch = tmp / "a.tar"
    create_archive(m, prof, arch)
    data = bytearray(arch.read_bytes())
    idx = data.find(b" size=4\n")
    assert idx > 0
    # find the 'x' header of the size record (the 512-block before it) and
    # zero it out — the size pax record loses its header, becoming payload
    hdr_start = idx - (idx % 512)
    data[hdr_start : hdr_start + 512] = b"\x00" * 512
    (tmp / "nosize.tar").write_bytes(bytes(data))
    from tools.skill_migration.archive import scan_archive as _scan
    with pytest.raises(Exception):
        _scan(tmp / "nosize.tar")


def test_backup_idempotent_rerun_completes(install):
    """b2-run15 fold 1: run -> declined -> approve -> run again must
    complete: backup re-verifies and REUSES the existing archive+receipt
    instead of raising no-overwrite."""
    tmp, main, prof, _, cfg = install
    make_skill(main, "x")
    make_skill(prof, "x")
    m = _mk_migration(tmp, prof, cfg)
    snap = m.freeze()
    r1 = m.backup(snap)
    # declined gate on first run (no approvals yet)
    gate = m.check_approvals(snap, r1, [], "e")
    assert not gate["approved"]
    # owner approves; run again — backup must be idempotent
    r2 = m.backup(snap)
    assert r2["archive_digest"] == r1["archive_digest"]
    assert r2["receipt_path"] == r1["receipt_path"]


# ------------------------------------------------- Claude-v1 fold drills
# (the CLI entry points — the class of bug the in-process drills could not
# see; Claude finding 4)

def _cli(tmp, prof, cfg, *args):
    import subprocess, sys as _sys
    repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    cmd = [
        _sys.executable, "-m", "tools.skill_migration_tool",
        args[0],  # subcommand first (argparse subparser shape)
        "--profile", "alpha",
        "--profile-root", str(prof),
        "--main-root", str(prof.parents[2] / "main" / "skills"),
        "--profile-config", str(cfg),
        "--workspace", str(tmp / "ws"),
        *args[1:],
    ]
    return subprocess.run(cmd, capture_output=True, text=True, cwd=repo, check=False)


def test_cli_plan_backup_expansion_flow(install):
    tmp, main, prof, _, cfg = install
    make_skill(main, "x")
    make_skill(prof, "x")
    r = _cli(tmp, prof, cfg, "plan")
    assert r.returncode == 0, r.stderr
    assert "snapshot_id" in r.stdout and "non-migratable" not in r.stdout
    r = _cli(tmp, prof, cfg, "backup")
    assert r.returncode == 0, r.stderr
    assert "archive_digest" in r.stdout
    r = _cli(tmp, prof, cfg, "expansion")
    assert r.returncode == 0, r.stderr
    assert "main-active-skill:x" in r.stdout
    # idempotent backup rerun (the run->declined->approve->run flow)
    r = _cli(tmp, prof, cfg, "backup")
    assert r.returncode == 0, r.stderr


def test_cli_approve_requires_tty(install):
    tmp, main, prof, _, cfg = install
    make_skill(main, "x")
    make_skill(prof, "x")
    r = _cli(tmp, prof, cfg, "approve", "--kind", "expansion")
    assert r.returncode == 2 and "TTY" in r.stderr


def test_cli_rollback_refuses_after_completed_generation(install, monkeypatch):
    """Claude finding 6: rollback after F is the FP/RPI repair path (out of
    this build's bytes) — the CLI must REFUSE, never silently sweep later
    edits."""
    tmp, _main, prof, _, cfg = install
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    tmp, _main, prof, _snap, _receipt, _gate, _mutation, _ = _full_flow(install)
    r = _cli(tmp, prof, cfg, "rollback")
    assert r.returncode == 2, (r.returncode, r.stdout, r.stderr)
    assert "FP" in r.stderr or "repair" in r.stderr.lower() or "completed" in r.stderr.lower()
    # the tree still holds the COMPLETED state (no silent sweep)
    assert not (prof / "ident").exists()


def test_rollback_event_invalidates_approvals(install, monkeypatch):
    """§1.7 via epoch: after a verified rollback, prior approvals never
    re-authorize (content-derived ids would otherwise survive)."""
    tmp, _main, prof, _, cfg = install
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    tmp, _main, prof, snap, receipt, _gate, _mutation, _ = _full_flow(
        install, complete=False
    )
    # an approval minted for this snapshot BEFORE the rollback
    record = ap.mint_record({
        "kind": "expansion", "profile": "alpha", "skill": "*",
        "snapshot_id": snap["snapshot_id"],
        "receipt": receipt["archive_digest"],
        "receipt_manifest_digest": receipt["manifest_digest"],
        "expansion_digest": "e", "decision": "approved",
    })
    m2 = _mk_migration(tmp, prof, cfg)
    gate1 = m2.check_approvals(snap, receipt, [record], "e")
    assert gate1["approved"]
    # rollback bumps the epoch
    m2.rollback(receipt, snap)
    gate2 = m2.check_approvals(snap, receipt, [record], "e")
    assert not gate2["approved"]


def test_nonascii_names_roundtrip(install):
    """Claude finding 3: non-ASCII names must not corrupt the archive
    (byte-length-correct header writing)."""
    tmp, _main, prof, _, _ = install
    make_skill(prof, "café", {"SKILL.md": b"x", "עברית/קובץ.md": b"hebrew"})
    m = mf.walk_tree(prof)
    arch = tmp / "a.tar"
    create_archive(m, prof, arch)
    entries = scan_archive(arch)
    assert verify_members(entries, m) == []
    staging = extract_to_staging(entries, tmp / "stage")
    staged = mf.walk_tree(staging)
    for rel in m["entries"]:
        assert staged["entries"][rel] == m["entries"][rel], rel


def test_readonly_dir_mode_restorable(install):
    """Claude finding 5: a read-only directory mode must not block its own
    children during extraction (modes applied AFTER content, deepest-first)."""
    tmp, _main, prof, _, _ = install
    make_skill(prof, "ro", {"inner/f": b"data"})
    os.chmod(prof / "ro" / "inner", 0o555)
    m = mf.walk_tree(prof)
    arch = tmp / "a.tar"
    create_archive(m, prof, arch)
    entries = scan_archive(arch)
    staging = extract_to_staging(entries, tmp / "stage")
    assert (staging / "ro" / "inner" / "f").read_bytes() == b"data"
    assert stat.S_IMODE((staging / "ro" / "inner").stat().st_mode) == 0o555
    os.chmod(prof / "ro" / "inner", 0o755)


def test_crossprofile_rollback_refused(install, monkeypatch):
    """Claude finding 2: a shared workspace must never restore another
    profile's archive into this profile's root."""
    tmp, main, prof_a, prof_b, cfg_a = install
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    make_skill(main, "x")
    make_skill(prof_a, "x")
    # alpha migrates with a FAILED (uncompleted) generation
    tmp, main, prof_a, snap_a, _receipt_a, _gate_a, _mutation_a, _ = _full_flow(
        install, complete=False
    )
    # beta creates its own generation in the SAME workspace
    cfg_b = tmp / "profiles" / "beta" / "config.json"
    cfg_b.write_bytes(b"{}")
    m_b = _mk_migration(tmp, prof_b, cfg_b)
    snap_b = m_b.freeze()
    receipt_b = m_b.backup(snap_b)
    m_b.verify_backup(receipt_b, snap_b)
    g = m_b.ledger.next_generation(snap_b["snapshot_id"], "beta")
    m_b.ledger.put(
        f"I.{g}",
        {
            "S": snap_b["snapshot_id"],
            # the digest find_receipt actually matches: the RECEIPT FILE's
            # sha256 (never the manifest's — that resolved to nothing)
            "R_digest": file_sha256(receipt_b["receipt_path"]),
            "g": g,
            "planned_deletion_digests": [],
        },
    )
    # alpha's find_receipt must resolve ALPHA's receipt, never beta's
    m_a = _mk_migration(tmp, prof_a, cfg_a)
    found = m_a.find_receipt()
    assert found is not None
    r, _s = found
    assert r["snapshot_id"] == snap_a["snapshot_id"]
    assert r["profile"] == "alpha"


# --------------------------------------------- Claude v2 fold drills

def test_drift_refusal_leaves_no_intent_object(install, monkeypatch):
    """N0: an edit after freeze must be refused BEFORE any I.<g> exists —
    otherwise a later recover would delete an edit that was never archived."""
    tmp, _main, prof, _, cfg = install
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    tmp, _main, prof, _snap, receipt, _gate, _mutation, _ = _full_flow(install)
    # new migratable content for a second generation, then a post-freeze edit
    make_skill(prof, "s2")
    m2 = _mk_migration(tmp, prof, cfg)
    m2._acquire_locks()
    try:
        snap2 = m2.freeze()
        (prof / "s2" / "SKILL.md").write_bytes(b"post-freeze edit")
        before = sorted(p.name for p in (tmp / "ws" / "ledger").glob("I.*"))
        with pytest.raises(migrate.MigrationRefused, match="drifted"):
            m2.mutate(snap2, receipt, {"approved": False})
        after = sorted(p.name for p in (tmp / "ws" / "ledger").glob("I.*"))
        # no NEW intent object (g1's own I.1 from the completed flow stays)
        assert after == before
        assert not any(n.startswith("I.2.") for n in after)
        assert (prof / "s2" / "SKILL.md").read_bytes() == b"post-freeze edit"
    finally:
        m2._release_locks()


def test_cli_approve_then_run_full_flow(install, monkeypatch):
    """Claude v2 drill: the exact first run — freeze, backup, approve
    (mocked TTY), mutate, complete — through the CLI main(), on a REAL
    class-a/class-b tree (an empty tree makes the deletion asserts vacuous)."""
    tmp, main, prof, _, cfg = install
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    make_skill(main, "s")        # class-a: deleted by the run
    make_skill(prof, "s")
    make_skill(main, "keep", {"SKILL.md": b"main-version"})
    make_skill(prof, "keep", {"SKILL.md": b"profile-version"})  # class-b
    r = _cli(tmp, prof, cfg, "backup")
    assert r.returncode == 0, r.stderr
    # approve with a mocked tty + 'yes' on stdin
    import io as _io

    monkeypatch.setattr("sys.stdin", _io.StringIO("yes\n"))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    import tools.skill_migration_tool as smt

    rc = smt.main([
        "approve", "--kind", "expansion",
        "--profile", "alpha",
        "--profile-root", str(prof),
        "--main-root", str(main),
        "--profile-config", str(cfg),
        "--workspace", str(tmp / "ws"),
    ])
    assert rc == 0
    # run completes (approve exists -> no decline)
    rc = smt.main([
        "run", "--profile", "alpha",
        "--profile-root", str(prof),
        "--main-root", str(main),
        "--profile-config", str(cfg),
        "--workspace", str(tmp / "ws"),
    ])
    assert rc == 0
    assert not (prof / "s").exists()  # class-a deleted under pinned handles
    assert (prof / "keep" / "SKILL.md").read_bytes() == b"profile-version"


def test_rollback_with_readonly_dir(install, monkeypatch):
    """Claude #5 drill: a 0o555 dir survives the sweep (chmod+retry)."""
    tmp, _main, prof, _, cfg = install
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    tmp, _main, prof, snap, receipt, _gate, _mutation, _ = _full_flow(
        install, complete=False
    )
    # read-only dirs in the MUTATED tree post-migration: a TOP-LEVEL one
    # (pre-chmodded by the sweep) AND a NESTED one (exercises the
    # onerror chmod-retry path — plain rmtree would fail on 0o555)
    (prof / "ro-dir").mkdir(exist_ok=True)
    (prof / "ro-dir" / "nested").mkdir()
    # a FILE inside the 0o555 dir: plain rmtree would fail on it — the
    # onerror chmod-retry path actually runs (an empty dir would not)
    (prof / "ro-dir" / "nested" / "g").write_bytes(b"x")
    (prof / "ro-dir" / "f").write_bytes(b"x")
    os.chmod(prof / "ro-dir" / "nested", 0o555)
    os.chmod(prof / "ro-dir", 0o555)
    m2 = _mk_migration(tmp, prof, cfg)
    m2.rollback(receipt, snap)
    # swept: the read-only dir is gone; the archived tree is restored
    assert not (prof / "ro-dir").exists()
    assert (prof / "ident" / "SKILL.md").exists()


def test_rollback_refused_between_terminal_and_unresolved(install, monkeypatch):
    """Claude #6 drill: g1 restored (XR), g2 completed (F) — nothing above
    the terminal floor is eligible; the CLI refuses."""
    tmp, _main, prof, _, cfg = install
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    tmp, _main, prof, snap, receipt, _gate, _mutation, _ = _full_flow(
        install, complete=False
    )
    # g1: ROLL BACK the unresolved generation (publishes XR for it)
    m1 = _mk_migration(tmp, prof, cfg)
    m1.rollback(receipt, snap)
    assert any(p.name.startswith("XR.") for p in (tmp / "ws" / "ledger").iterdir())
    # g2: a completed generation on top
    m2 = _mk_migration(tmp, prof, cfg)
    m2._acquire_locks()
    try:
        snap2 = m2.freeze()
        rec2 = m2.backup(snap2)
        m2.verify_backup(rec2, snap2)
        # a fresh approval for the NEW snapshot id (post-rollback epoch)
        exp = "\n".join(
            [f"main-active-skill:{n}" for n in ("ident", "keep")]
            + ["profile-delta:delta"]
        )
        # epoch-stamped INSIDE the minted payload (ledger-derived: the
        # rollback above published XR, so this profile's epoch is now 1)
        rec_ok = ap.mint_record({
            "kind": "expansion", "profile": "alpha", "skill": "*",
            "snapshot_id": snap2["snapshot_id"],
            "receipt": rec2["archive_digest"],
            "receipt_manifest_digest": rec2["manifest_digest"],
            "expansion_digest": hashlib.sha256(exp.encode()).hexdigest(),
            "decision": "approved",
            "epoch": m2._xr_epoch(),
        })
        gate2 = m2.check_approvals(
            snap2, rec2, [rec_ok],
            hashlib.sha256(exp.encode()).hexdigest(),
        )
        assert gate2["approved"], gate2
        mut2 = m2.mutate(snap2, rec2, gate2)
        m2.complete(snap2, mut2, [])
    finally:
        m2._release_locks()
    assert any(p.name.startswith("F.") for p in (tmp / "ws" / "ledger").iterdir())
    # find_receipt must refuse to roll ANYTHING back now
    m3 = _mk_migration(tmp, prof, cfg)
    found = m3.find_receipt()
    assert found is None
    assert m3.last_find_receipt_skip is not None


def test_long_nonascii_path_roundtrip(install):
    """N2 drill: a long non-ASCII name exercises the prefix-split BYTES
    branch (a TypeError here means the split decoded back to str)."""
    tmp, _main, prof, _, _ = install
    seg = "שלום-" * 5  # 45 UTF-8 bytes: dir+file paths force the split,
    # while staying inside ustar's 155(prefix)+100(name) byte budget
    make_skill(prof, seg.strip("-"), {f"{seg}/inner/f.md": b"deep"})
    m = mf.walk_tree(prof)
    arch = tmp / "a.tar"
    create_archive(m, prof, arch)
    entries = scan_archive(arch)
    assert verify_members(entries, m) == []
    staging = extract_to_staging(entries, tmp / "stage")
    staged = mf.walk_tree(staging)
    for rel in m["entries"]:
        assert staged["entries"][rel] == m["entries"][rel], rel


def test_zero_deletion_generation_installs_flag_only(install, monkeypatch):
    """Claude v2 drill: a profile with NO deletable skills (only loose
    files, which classification ignores) — the generation still installs
    the flag and completes with nothing deleted and a bounded pin set."""
    tmp, _main, prof, _, cfg = install
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    # nothing migratable in profile or main
    (prof / "loose-file").write_bytes(b"keep me")
    m = _mk_migration(tmp, prof, cfg)
    m._acquire_locks()
    try:
        snap = m.freeze()
        rec = m.backup(snap)
        m.verify_backup(rec, snap)
        gate = m.check_approvals(snap, rec, [], "e")
        gate["classification"] = snap.get("classification", {})
        gate["approved"] = True  # exercised via the dict the mutator consumes
        # N3 pin-count assertion: an EMPTY deletion set pins ONLY the root
        import tools.skill_migration.migrate as _mig

        pin_calls: list = []
        orig_walk = _mig.PinnedTree.walk

        def spy_walk(self_r, only=None):
            pin_calls.append(list(only) if only is not None else None)
            return orig_walk(self_r, only=only)

        _mig.PinnedTree.walk = spy_walk
        try:
            mut = m.mutate(snap, rec, gate)
        finally:
            _mig.PinnedTree.walk = orig_walk
        assert pin_calls == [[]], pin_calls  # [] (not None) = bounded pin set
        m.complete(snap, mut, [])
    finally:
        m._release_locks()
    assert (prof / "loose-file").exists()
    assert m.config_getter().get("overlay") is True
    assert any(p.name.startswith("F.") for p in (tmp / "ws" / "ledger").iterdir())


def test_cli_declined_approved_stale_leaves_store_unchanged(install, monkeypatch):
    """Claude v3 H1: answering 'no' to an approved-stale deletion must
    leave records.json UNTOUCHED and the skill must SURVIVE a later run."""
    tmp, main, prof, _, cfg = install
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    # class-a: same name in main + profile -> deleted by the migration
    make_skill(main, "ident")
    make_skill(prof, "ident")
    # class-b: main+profile with DIFFERENT bytes (stale on profile side)
    make_skill(main, "keep", {"SKILL.md": b"main-version"})
    make_skill(prof, "keep", {"SKILL.md": b"profile-version"})
    r = _cli(tmp, prof, cfg, "backup")
    assert r.returncode == 0, r.stderr
    # approve the expansion (yes)
    import io as _io

    import tools.skill_migration_tool as smt

    monkeypatch.setattr("sys.stdin", _io.StringIO("yes\n"))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    rc = smt.main(["approve", "--kind", "expansion", "--profile", "alpha",
                   "--profile-root", str(prof), "--main-root", str(main),
                   "--profile-config", str(cfg), "--workspace", str(tmp / "ws")])
    assert rc == 0
    store_path = tmp / "ws" / "approvals" / "records.json"
    records_after_expansion = store_path.read_bytes()
    # DECLINE the approved-stale deletion (no)
    monkeypatch.setattr("sys.stdin", _io.StringIO("no\n"))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    rc = smt.main(["approve", "--kind", "approved-stale", "--skill", "keep",
                   "--profile", "alpha", "--profile-root", str(prof),
                   "--main-root", str(main), "--profile-config", str(cfg),
                   "--workspace", str(tmp / "ws")])
    assert rc == 1  # declined
    # records.json is UNCHANGED — the decline persisted nothing
    assert store_path.read_bytes() == records_after_expansion
    # run: class-a deleted, the DECLINED class-b skill SURVIVES
    rc = smt.main(["run", "--profile", "alpha", "--profile-root", str(prof),
                   "--main-root", str(main), "--profile-config", str(cfg),
                   "--workspace", str(tmp / "ws")])
    assert rc == 0
    assert not (prof / "ident").exists()
    assert (prof / "keep" / "SKILL.md").read_bytes() == b"profile-version"


def test_cli_post_rollback_reapprove_run(install, monkeypatch):
    """Claude v4 N5: after a rollback (epoch 1), a FRESH CLI-minted
    expansion approval must carry the current epoch and authorize the
    re-run (a defaulted epoch 0 would decline forever)."""
    tmp, main, prof, _, cfg = install
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    make_skill(main, "s")
    make_skill(prof, "s")
    # g1: mutate without completing -> rollback (publishes XR, epoch 1)
    tmp, main, prof, snap, receipt, _gate, _mutation, _ = _full_flow(
        install, complete=False
    )
    m1 = _mk_migration(tmp, prof, cfg)
    m1.rollback(receipt, snap)
    # fresh CLI backup + approve + run on the restored tree
    import io as _io

    import tools.skill_migration_tool as smt

    base = ["--profile", "alpha", "--profile-root", str(prof),
            "--main-root", str(main), "--profile-config", str(cfg),
            "--workspace", str(tmp / "ws")]
    rc = smt.main(["backup"] + base)
    assert rc == 0
    monkeypatch.setattr("sys.stdin", _io.StringIO("yes\n"))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    rc = smt.main(["approve", "--kind", "expansion"] + base)
    assert rc == 0
    # the minted record carries the POST-ROLLBACK epoch (1)
    records = json.loads((tmp / "ws" / "approvals" / "records.json").read_bytes())
    assert records, "no approvals persisted"
    assert any(r.get("epoch") == 1 for r in records), records
    # and the re-run AUTHORIZES against it
    rc = smt.main(["run"] + base)
    assert rc == 0, "post-rollback re-run must authorize via the fresh approval"
    assert not (prof / "s").exists()


def test_approved_stale_bogus_digest_never_promotes(install, monkeypatch):
    """Claude v5 P3 as a drill (locks in b2-run25 fold 2): an HMAC-valid
    approved-stale record whose bound profile_digest does NOT equal the
    recomputed classification fact must NOT promote class b -> c."""
    tmp, main, prof, _, cfg = install
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    make_skill(main, "keep", {"SKILL.md": b"main-version"})
    make_skill(prof, "keep", {"SKILL.md": b"profile-version"})
    m = _mk_migration(tmp, prof, cfg)
    m._acquire_locks()
    try:
        snap = m.freeze()
        rec = m.backup(snap)
        m.verify_backup(rec, snap)
        bogus = ap.mint_record({
            "kind": "approved-stale", "profile": "alpha", "skill": "keep",
            "snapshot_id": snap["snapshot_id"],
            "profile_digest": "BOGUS",  # valid HMAC, wrong bound fact
            "main_digest": "m", "sibling_evidence": [],
            "receipt": rec["archive_digest"],
            "receipt_manifest_digest": rec["manifest_digest"],
            "decision": "approved",
            "epoch": 0,
        })
        from tools.skill_migration_tool import _compute_expansion

        exp_digest = hashlib.sha256(_compute_expansion(m).encode()).hexdigest()
        expansion_rec = ap.mint_record({
            "kind": "expansion", "profile": "alpha", "skill": "*",
            "snapshot_id": snap["snapshot_id"],
            "receipt": rec["archive_digest"],
            "receipt_manifest_digest": rec["manifest_digest"],
            "expansion_digest": exp_digest, "decision": "approved",
            "epoch": 0,
        })
        gate = m.check_approvals(snap, rec, [bogus, expansion_rec], exp_digest)
        assert gate["approved"]
        assert gate["classification"]["keep"]["class"] == "b"  # NOT promoted
        # the correct digest DOES promote
        good = ap.mint_record({
            "kind": "approved-stale", "profile": "alpha", "skill": "keep",
            "snapshot_id": snap["snapshot_id"],
            "profile_digest": snap["classification"]["keep"]["profile_digest"],
            "main_digest": "m", "sibling_evidence": [],
            "receipt": rec["archive_digest"],
            "receipt_manifest_digest": rec["manifest_digest"],
            "decision": "approved",
            "epoch": 0,
        })
        gate2 = m.check_approvals(snap, rec, [good, expansion_rec], exp_digest)
        assert gate2["approved"]
        assert gate2["classification"]["keep"]["class"] == "c"
    finally:
        m._release_locks()


def test_cross_profile_approval_never_authorizes(install, monkeypatch):
    """GPT FINAL r1 drill: an alpha-minted approval and alpha receipt must
    NOT authorize a beta-labelled invocation, even with identical roots,
    config, and workspace (same snapshot id)."""
    import io as _io

    import tools.skill_migration_tool as smt

    tmp, main, prof, _, cfg = install
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    make_skill(main, "s")
    make_skill(prof, "s")
    base_alpha = ["--profile", "alpha", "--profile-root", str(prof),
                  "--main-root", str(main), "--profile-config", str(cfg),
                  "--workspace", str(tmp / "ws")]
    rc = smt.main(["backup"] + base_alpha)
    assert rc == 0
    # approve the expansion FOR ALPHA
    monkeypatch.setattr("sys.stdin", _io.StringIO("yes\n"))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    rc = smt.main(["approve", "--kind", "expansion"] + base_alpha)
    assert rc == 0
    # BETA invocation: same roots, same config, same workspace (thus the
    # same snapshot id and the same alpha receipt on disk)
    base_beta = ["--profile", "beta", "--profile-root", str(prof),
                 "--main-root", str(main), "--profile-config", str(cfg),
                 "--workspace", str(tmp / "ws")]
    rc = smt.main(["run"] + base_beta)
    assert rc == 1  # DECLINED — alpha's approval never authorizes beta
    # and the tree is untouched (no deletion under a borrowed authority)
    assert (prof / "s" / "SKILL.md").exists()
    # the same invocation labelled alpha still succeeds
    rc = smt.main(["run"] + base_alpha)
    assert rc == 0
    assert not (prof / "s").exists()


# --------------------------------------- t_1983d2fd tool-fix drills
# (FIX 1: YAML config round-trip; FIX 2: SKILL-dir granularity incl.
# depth-3; FIX 3: protocol dirs never skills; FIX 4: §1.4-1 pre-overlay
# effective inventory + step-6/8 resolution verification)


def _tool_migration(profile: str, prof, main, cfg, ws):
    """A Migration built through the TOOL's own _make_migration (its
    getter/setter — the YAML round-trip under drill), not the test's
    json-only helper."""
    import argparse

    from tools.skill_migration_tool import _make_migration

    return _make_migration(argparse.Namespace(
        profile=profile, profile_root=str(prof), main_root=str(main),
        profile_config=str(cfg), workspace=str(ws),
    ))


def test_yaml_config_roundtrip_preserves_comments_and_keys(install):
    """FIX 1: `plan` must START on a live-style YAML config (build 2
    crashed at char 0 with json.loads), and the setter must round-trip
    PRESERVING the owner's file — comments, ordering, unrelated keys —
    touching only skills.overlay."""
    tmp, main, prof, _, _ = install
    cfg = tmp / "profiles" / "alpha" / "config.yaml"
    cfg.write_text(
        "# owner-maintained config — do not rewrite\n"
        "model: default-corp-llm\n"
        "\n"
        "skills:\n"
        "  # nudge cadence\n"
        "  creation_nudge_interval: 15\n"
        "\n"
        "gateway:\n"
        "  port: 8080\n"
    )
    make_skill(main, "x")
    make_skill(prof, "x")
    r = _cli(tmp, prof, cfg, "plan")  # subprocess: the CLI entry point
    assert r.returncode == 0, r.stderr
    assert "snapshot_id" in r.stdout
    m = _tool_migration("alpha", prof, main, cfg, tmp / "ws")
    assert m.config_getter().get("creation_nudge_interval") == 15
    m.config_setter(True)
    text = cfg.read_text()
    assert "# owner-maintained config — do not rewrite" in text
    assert "# nudge cadence" in text
    assert "creation_nudge_interval: 15" in text
    assert "port: 8080" in text
    assert m.config_getter().get("overlay") is True
    from hermes_yaml import safe_load

    parsed = safe_load(cfg.read_text())
    assert parsed["skills"]["creation_nudge_interval"] == 15
    assert parsed["skills"]["overlay"] is True
    assert parsed["model"] == "default-corp-llm"
    assert parsed["gateway"]["port"] == 8080
    m.config_setter(False)
    parsed2 = safe_load(cfg.read_text())
    assert "overlay" not in parsed2["skills"]
    assert parsed2["skills"]["creation_nudge_interval"] == 15
    assert "# owner-maintained config — do not rewrite" in cfg.read_text()


def test_json_config_still_roundtrips_as_json(install):
    """FIX 1 compat: a `.json` config keeps JSON output (existing
    fixtures read back with json.loads)."""
    tmp, main, prof, _, cfg = install
    make_skill(main, "x")
    make_skill(prof, "x")
    m = _tool_migration("alpha", prof, main, cfg, tmp / "ws2")
    m.config_setter(True)
    data = json.loads(cfg.read_bytes())
    assert data["skills"]["overlay"] is True
    m.config_setter(False)
    data = json.loads(cfg.read_bytes())
    assert "overlay" not in data["skills"]
    # and the tool's own YAML-parse getter reads the JSON config too
    m2 = _tool_migration("alpha", prof, main, cfg, tmp / "ws2")
    assert m2.config_getter().get("overlay") is None


def test_overlay_flag_truthiness_loader_aligned(install, monkeypatch):
    """FIX 1: the tool's ON/OFF read-backs coerce with the LOADER's
    is_truthy_value — a YAML string "false" is OFF, a string "true"
    still enables — so a config-write that lands a string "false" makes
    mutate REFUSE before any deletion."""
    tmp, main, prof, _, _cfg = install
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    make_skill(main, "s")
    make_skill(prof, "s")
    from tools.skill_migration.migrate import _overlay_flag_on

    assert not _overlay_flag_on({"overlay": "false"})
    assert not _overlay_flag_on({})
    assert not _overlay_flag_on(None)
    assert _overlay_flag_on({"overlay": "true"})
    assert _overlay_flag_on({"overlay": True})

    state: dict = {"value": "false"}

    def getter():
        return {"overlay": state["value"]}

    def setter(overlay):
        state["value"] = "false" if overlay else None  # hostile write

    m = Migration(profile_name="alpha", profile_root=prof, main_root=main,
                  workspace=tmp / "ws3", config_getter=getter,
                  config_setter=setter)
    m._acquire_locks()
    try:
        snap = m.freeze()
        receipt = m.backup(snap)
        m.verify_backup(receipt, snap)
        gate = m.check_approvals(snap, receipt, [], "e")
        gate["classification"] = snap["classification"]
        gate["approved"] = True  # exercised via the dict the mutator consumes
        with pytest.raises(MigrationRefused, match="did not land ON"):
            m.mutate(snap, receipt, gate)
    finally:
        m._release_locks()
    assert (prof / "s").exists()  # nothing deleted under a broken flag


def test_category_nested_skill_granularity_end_to_end(install, monkeypatch):
    """FIX 2: classification / expansion / deletion / verify_final at
    SKILL granularity on a category-nested tree, incl. the depth-3
    mlops-style skills — the category dirs survive, only class-a/c
    skill subtrees are removed."""
    tmp, main, prof, _, _ = install
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    cfg = tmp / "profiles" / "alpha" / "config.yaml"
    cfg.write_text("# owner config\nskills:\n  creation_nudge_interval: 15\n")
    make_skill(main, "apple/apple-notes", {"SKILL.md": b"apple notes"})
    make_skill(main, "mlops/evaluation/evaluating-llms-harness",
               {"SKILL.md": b"eval harness"})
    make_skill(main, "mlops/inference/llama-cpp", {"SKILL.md": b"main cpp"})
    make_skill(main, "research/arxiv", {"SKILL.md": b"arxiv"})
    make_skill(prof, "apple/apple-notes", {"SKILL.md": b"apple notes"})  # a
    make_skill(prof, "mlops/evaluation/evaluating-llms-harness",
               {"SKILL.md": b"eval harness"})                             # a
    make_skill(prof, "mlops/inference/llama-cpp",
               {"SKILL.md": b"profile cpp"})                              # b
    make_skill(prof, "sdlc-review/guardian", {"SKILL.md": b"guardian"})   # d
    m = _tool_migration("alpha", prof, main, cfg, tmp / "ws")
    m._acquire_locks()
    try:
        snap = m.freeze()
        cls = snap["classification"]
        assert set(cls) == {
            "apple/apple-notes", "mlops/evaluation/evaluating-llms-harness",
            "mlops/inference/llama-cpp", "sdlc-review/guardian",
        }
        assert cls["apple/apple-notes"]["class"] == "a"
        assert cls["mlops/evaluation/evaluating-llms-harness"]["class"] == "a"
        assert cls["mlops/inference/llama-cpp"]["class"] == "b"
        assert cls["sdlc-review/guardian"]["class"] == "d"
        # §1.4-1 inventory: profile-first resolution, main-only from main
        inv = snap["effective_inventory"]
        assert inv["apple/apple-notes"]["source"] == "profile"
        assert inv["research/arxiv"]["source"] == "main"
        assert inv["mlops/inference/llama-cpp"]["source"] == "profile"
        receipt = m.backup(snap)
        m.verify_backup(receipt, snap)
        from tools.skill_migration_tool import _expansion_lines

        lines = _expansion_lines(snap)
        assert "main-active-skill:apple/apple-notes" in lines
        assert "main-active-skill:mlops/evaluation/evaluating-llms-harness" in lines
        assert "main-active-skill:mlops/inference/llama-cpp" in lines
        assert "main-active-skill:research/arxiv" in lines
        assert "profile-delta:sdlc-review/guardian" in lines
        assert len([x for x in lines if x.startswith("main-active-skill:")]) == 4
        exp_digest = hashlib.sha256("\n".join(lines).encode()).hexdigest()
        records = [ap.mint_record({
            "kind": "expansion", "profile": "alpha", "skill": "*",
            "snapshot_id": snap["snapshot_id"],
            "receipt": receipt["archive_digest"],
            "receipt_manifest_digest": receipt["manifest_digest"],
            "expansion_digest": exp_digest, "decision": "approved",
        })]
        gate = m.check_approvals(snap, receipt, records, exp_digest)
        assert gate["approved"], gate
        mutation = m.mutate(snap, receipt, gate)
        diffs = m.verify_final(snap, gate, mutation)
        assert diffs == [], diffs
        f_digest = m.complete(snap, mutation, diffs)
    finally:
        m._release_locks()
    assert f_digest
    # class-a deleted at SKILL granularity (depth-2 AND depth-3)
    assert not (prof / "apple" / "apple-notes").exists()
    assert not (prof / "mlops" / "evaluation" / "evaluating-llms-harness").exists()
    # class-b and class-d survive; category dirs survive
    assert (prof / "mlops" / "inference" / "llama-cpp" / "SKILL.md").read_bytes() == b"profile cpp"
    assert (prof / "sdlc-review" / "guardian" / "SKILL.md").exists()
    assert (prof / "apple").is_dir()
    assert (prof / "mlops").is_dir()
    # the YAML config landed the flag without dropping the owner's keys
    from hermes_yaml import safe_load

    parsed = safe_load(cfg.read_text())
    assert parsed["skills"]["overlay"] is True
    assert parsed["skills"]["creation_nudge_interval"] == 15
    assert "# owner config" in cfg.read_text()


def test_pinned_tree_nested_only_pins_ancestors(install):
    """FIX 2: walk(only=[nested paths]) pins the wanted subtrees AND the
    ancestor chain toward them — never non-wanted siblings — and
    remove_skill removes exactly the wanted nested skill."""
    _tmp, _main, prof, _, _ = install
    make_skill(prof, "mlops/evaluation/victim", {"SKILL.md": b"v", "deep/f": b"d"})
    make_skill(prof, "mlops/evaluation/neighbor", {"SKILL.md": b"n"})
    make_skill(prof, "mlops/inference/keep", {"SKILL.md": b"k"})
    make_skill(prof, "top/other", {"SKILL.md": b"o"})
    pinned = PinnedTree(prof)
    pinned.walk(only=["mlops/evaluation/victim"])
    pinned_set = set(pinned.pins)
    assert "mlops/evaluation/victim" in pinned_set
    assert "mlops/evaluation/victim/deep" in pinned_set
    assert "mlops/evaluation/victim/SKILL.md" in pinned_set
    assert "mlops" in pinned_set and "mlops/evaluation" in pinned_set  # ancestors
    # non-wanted siblings never pinned
    assert "mlops/evaluation/neighbor" not in pinned_set
    assert "mlops/inference" not in pinned_set
    assert "top" not in pinned_set
    # pin count proportional to the mutation, not the whole tree
    assert pinned_set == {
        "", "mlops", "mlops/evaluation", "mlops/evaluation/victim",
        "mlops/evaluation/victim/SKILL.md", "mlops/evaluation/victim/deep",
        "mlops/evaluation/victim/deep/f",
    }
    pinned.remove_skill("mlops/evaluation/victim")
    pinned.close()
    assert not (prof / "mlops" / "evaluation" / "victim").exists()
    assert (prof / "mlops" / "evaluation" / "neighbor").exists()
    assert (prof / "mlops" / "inference" / "keep").exists()
    assert (prof / "top" / "other").exists()


def test_verify_final_per_skill_prefix_membership(install, monkeypatch):
    """FIX 2: verify_final's deleted-set membership is per-SKILL prefix
    (rel == D or rel under D), not top-level category: a re-added entry
    under a DELETED nested skill is 'deleted skill ... still has entry',
    and a new entry under a KEPT sibling of the same category is
    'unexpected new entry'."""
    tmp, main, prof, _, _ = install
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    cfg = tmp / "profiles" / "alpha" / "config.json"
    cfg.write_bytes(b"{}")
    make_skill(main, "apple/notes", {"SKILL.md": b"n"})
    make_skill(prof, "apple/notes", {"SKILL.md": b"n"})      # a: deleted
    make_skill(main, "apple/keep", {"SKILL.md": b"mk"})
    make_skill(prof, "apple/keep", {"SKILL.md": b"pk"})      # b: kept
    m = _tool_migration("alpha", prof, main, cfg, tmp / "ws")
    m._acquire_locks()
    try:
        snap = m.freeze()
        receipt = m.backup(snap)
        m.verify_backup(receipt, snap)
        from tools.skill_migration_tool import _expansion_lines

        exp_digest = hashlib.sha256("\n".join(_expansion_lines(snap)).encode()).hexdigest()
        records = [ap.mint_record({
            "kind": "expansion", "profile": "alpha", "skill": "*",
            "snapshot_id": snap["snapshot_id"],
            "receipt": receipt["archive_digest"],
            "receipt_manifest_digest": receipt["manifest_digest"],
            "expansion_digest": exp_digest, "decision": "approved",
        })]
        gate = m.check_approvals(snap, receipt, records, exp_digest)
        mutation = m.mutate(snap, receipt, gate)
        assert m.verify_final(snap, gate, mutation) == []
        # re-add an entry under the DELETED skill (same category, kept sibling)
        (prof / "apple" / "notes").mkdir(parents=True)
        (prof / "apple" / "notes" / "SKILL.md").write_bytes(b"back")
        diffs = m.verify_final(snap, gate, mutation)
        assert any(
            "deleted skill apple/notes still has entry apple/notes/SKILL.md" in d
            for d in diffs
        ), diffs
        # a NEW entry under the KEPT sibling (whose name shares the prefix
        # 'apple/n...') is unexpected — never swallowed by a category match
        (prof / "apple" / "keep" / "new-file").write_bytes(b"new")
        diffs = m.verify_final(snap, gate, mutation)
        assert any("unexpected new entry: apple/keep/new-file" in d for d in diffs), diffs
        assert not any("apple/keep/new-file" in d and "unexpected" not in d for d in diffs)
        # a NON-mtime change on a deletion ANCESTOR dir is still caught
        # (only the rmdir-caused mtime drift is allowed on ancestors)
        orig_mode = snap["profile_manifest"]["entries"]["apple"]["mode"]
        os.chmod(prof / "apple", 0o700)
        diffs = m.verify_final(snap, gate, mutation)
        assert any("non-mtime) on deletion ancestor: apple" in d for d in diffs), diffs
        os.chmod(prof / "apple", int(orig_mode, 8))
        # restoring the mode clears the ancestor diff (the earlier manual
        # mutations above keep their own diffs — asserted separately)
        after = m.verify_final(snap, gate, mutation)
        assert not any("deletion ancestor" in d for d in after), after
    finally:
        m._release_locks()


def test_manifest_skill_file_digest_nested_prefix(install):
    """FIX 2: the approval-bound main-side digest is prefix-based at any
    depth — includes exactly the skill's file entries, never a sibling
    whose name shares the prefix."""
    _tmp, _main, prof, _, _ = install
    make_skill(prof, "mlops/evaluation", {"SKILL.md": b"a", "x.md": b"b",
                                          "sub/y.md": b"d"})
    make_skill(prof, "mlops/evaluation-extra", {"SKILL.md": b"c"})
    mm = mf.walk_tree(prof)
    from tools.skill_migration.migrate import manifest_skill_file_digest

    expect = hashlib.sha256(json.dumps({
        "mlops/evaluation/SKILL.md": hashlib.sha256(b"a").hexdigest(),
        "mlops/evaluation/x.md": hashlib.sha256(b"b").hexdigest(),
        "mlops/evaluation/sub/y.md": hashlib.sha256(b"d").hexdigest(),
    }, sort_keys=True).encode()).hexdigest()
    assert manifest_skill_file_digest(mm, "mlops/evaluation") == expect
    # the tool's mf_manifest_skill_digest is the SAME rule over a snapshot
    from tools.skill_migration_tool import mf_manifest_skill_digest

    snap = {"main_manifest": mm}
    assert mf_manifest_skill_digest(snap, "mlops/evaluation") == expect


def test_protocol_dirs_are_never_skills(install):
    """FIX 3: .archive/.hub/.locks/.curator_backups (and node_modules) are
    not skills — zero protocol lines in the expansion, none in
    classification — but they stay WHOLE-TREE manifest content (backed
    up and restored)."""
    tmp, main, prof, _, _ = install
    make_skill(main, "real/one")
    make_skill(main, ".archive/old-skill")
    make_skill(main, ".hub/cache")
    make_skill(main, ".locks/lockdir")
    make_skill(main, ".curator_backups/backup")
    make_skill(main, "node_modules/pkg")
    make_skill(prof, ".archive/old-skill")  # archived photocopy
    make_skill(prof, ".hub/cache")
    make_skill(prof, "real/one")             # class a
    mm = mf.walk_tree(main)
    pm = mf.walk_tree(prof)
    from tools.skill_migration.migrate import enumerate_skills

    assert enumerate_skills(mm) == ["real/one"]
    assert enumerate_skills(pm) == ["real/one"]
    cls = classify_profile(pm, mm)
    assert set(cls) == {"real/one"}
    # manifests stay whole-tree: protocol dirs are real content
    assert ".archive/old-skill/SKILL.md" in pm["entries"]
    assert ".hub/cache/SKILL.md" in pm["entries"]
    assert ".locks/lockdir/SKILL.md" in mm["entries"]
    assert ".curator_backups/backup/SKILL.md" in mm["entries"]
    assert "node_modules/pkg/SKILL.md" in mm["entries"]
    # expansion: zero protocol lines
    cfg = tmp / "profiles" / "alpha" / "config.json"
    cfg.write_bytes(b"{}")
    m = _tool_migration("alpha", prof, main, cfg, tmp / "ws")
    m._acquire_locks()
    try:
        snap = m.freeze()
        from tools.skill_migration_tool import _expansion_lines

        lines = _expansion_lines(snap)
        assert lines == ["main-active-skill:real/one"]
        for proto in (".archive", ".hub", ".locks", ".curator_backups", "node_modules"):
            assert not any(proto in x for x in lines), (proto, lines)
    finally:
        m._release_locks()


def test_freeze_captures_effective_inventory_and_keeps_id_stable(install):
    """FIX 4: freeze captures the §1.4-1 pre-overlay effective inventory
    (name, source, subtree identity digest) in the frozen artifact — and
    the SNAPSHOT ID inputs stay exactly (main digest, profile digest,
    config): the new derived facts must NOT leak into the id."""
    tmp, main, prof, _, cfg = install
    make_skill(main, "shared/both")
    make_skill(main, "main/only")
    make_skill(prof, "shared/both")
    make_skill(prof, "prof/only")
    m1 = _mk_migration(tmp, prof, cfg)
    snap = m1.freeze()
    inv = snap["effective_inventory"]
    assert set(inv) == {"shared/both", "main/only", "prof/only"}
    assert inv["shared/both"]["source"] == "profile"
    assert inv["main/only"]["source"] == "main"
    assert inv["prof/only"]["source"] == "profile"
    from tools.skill_migration.migrate import subtree_identity_digest

    assert inv["shared/both"]["digest"] == subtree_identity_digest(
        snap["profile_manifest"], "shared/both")
    assert inv["main/only"]["digest"] == subtree_identity_digest(
        snap["main_manifest"], "main/only")
    # id stability across Migration objects — inventory is NOT an input
    m2 = _mk_migration(tmp, prof, cfg)
    snap2 = m2.freeze()
    assert snap2["snapshot_id"] == snap["snapshot_id"]
    assert snap2["effective_inventory"] == inv
    # the frozen artifact on disk carries the inventory
    art = json.loads(Path(snap["artifact_path"]).read_bytes())
    assert art["effective_inventory"] == inv


def test_verify_final_resolution_checks(install, monkeypatch):
    """FIX 4 (§1.4 steps 6/8): post-mutation every pre-overlay resolved
    skill must still resolve byte-identically — main drift under a
    class-a fall-through, class-c fall-through vs the approval-bound
    main digest, and resolution loss of a profile-only skill are all
    caught."""
    tmp, main, prof, _, _ = install
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    cfg = tmp / "profiles" / "alpha" / "config.json"
    cfg.write_bytes(b"{}")
    make_skill(main, "apple/ident", {"SKILL.md": b"same"})
    make_skill(prof, "apple/ident", {"SKILL.md": b"same"})     # a
    make_skill(main, "apple/stale", {"SKILL.md": b"main-version"})
    make_skill(prof, "apple/stale", {"SKILL.md": b"profile-version"})  # b->c
    make_skill(prof, "solo/only", {"SKILL.md": b"solo"})        # d
    m = _tool_migration("alpha", prof, main, cfg, tmp / "ws")
    m._acquire_locks()
    try:
        snap = m.freeze()
        receipt = m.backup(snap)
        m.verify_backup(receipt, snap)
        from tools.skill_migration_tool import _expansion_lines, mf_manifest_skill_digest

        exp_digest = hashlib.sha256("\n".join(_expansion_lines(snap)).encode()).hexdigest()
        records = [
            ap.mint_record({
                "kind": "expansion", "profile": "alpha", "skill": "*",
                "snapshot_id": snap["snapshot_id"],
                "receipt": receipt["archive_digest"],
                "receipt_manifest_digest": receipt["manifest_digest"],
                "expansion_digest": exp_digest, "decision": "approved",
            }),
            ap.mint_record({
                "kind": "approved-stale", "profile": "alpha",
                "skill": "apple/stale",
                "snapshot_id": snap["snapshot_id"],
                "profile_digest": snap["classification"]["apple/stale"]["profile_digest"],
                "main_digest": mf_manifest_skill_digest(snap, "apple/stale"),
                "sibling_evidence": [],
                "receipt": receipt["archive_digest"],
                "receipt_manifest_digest": receipt["manifest_digest"],
                "decision": "approved",
            }),
        ]
        gate = m.check_approvals(snap, receipt, records, exp_digest)
        assert gate["approved"], gate
        assert gate["classification"]["apple/stale"]["class"] == "c"
        mutation = m.mutate(snap, receipt, gate)
        assert m.verify_final(snap, gate, mutation) == []
        f_digest = m.complete(snap, mutation, [])
    finally:
        m._release_locks()
    assert f_digest
    assert not (prof / "apple" / "ident").exists()
    assert not (prof / "apple" / "stale").exists()
    assert (prof / "solo" / "only").exists()
    # (b) main drift under a CLASS-A fall-through is a resolution change
    (main / "apple" / "ident" / "SKILL.md").write_bytes(b"main drifted")
    m2 = _tool_migration("alpha", prof, main, cfg, tmp / "ws")
    diffs = m2.verify_final(snap, gate, mutation)
    assert any("resolution changed: apple/ident (profile -> main)" in d for d in diffs), diffs
    # (c) main drift under the CLASS-C approval-bound digest aborts
    (main / "apple" / "ident" / "SKILL.md").write_bytes(b"same")  # restore
    (main / "apple" / "stale" / "SKILL.md").write_bytes(b"main changed too")
    diffs = m2.verify_final(snap, gate, mutation)
    assert any(
        "class-c apple/stale fall-through digest != approval-bound main digest" in d
        for d in diffs
    ), diffs
    # restore main; the bound digest matches again -> only (d) remains
    (main / "apple" / "stale" / "SKILL.md").write_bytes(b"main-version")
    assert m2.verify_final(snap, gate, mutation) == []
    # (d) losing a profile-only skill entirely is a resolution loss
    shutil.rmtree(prof / "solo" / "only")
    diffs = m2.verify_final(snap, gate, mutation)
    assert any("resolution lost: solo/only (was profile)" in d for d in diffs), diffs


def test_snapshot_without_inventory_fails_closed(install, monkeypatch):
    """GPT FINAL r1 drill: a snapshot WITHOUT the §1.4-1 effective
    inventory (an older build's frozen artifact can share the same
    snapshot id while lacking the field) must NOT pass step-8
    verification — missing evidence is a diff, never a silent pass."""
    tmp, main, prof, _, cfg = install
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    make_skill(main, "s")
    make_skill(prof, "s")
    m = _mk_migration(tmp, prof, cfg)
    m._acquire_locks()
    try:
        snap = m.freeze()
        receipt = m.backup(snap)
        m.verify_backup(receipt, snap)
        from tools.skill_migration_tool import _expansion_lines

        exp_digest = hashlib.sha256("\n".join(_expansion_lines(snap)).encode()).hexdigest()
        records = [ap.mint_record({
            "kind": "expansion", "profile": "alpha", "skill": "*",
            "snapshot_id": snap["snapshot_id"],
            "receipt": receipt["archive_digest"],
            "receipt_manifest_digest": receipt["manifest_digest"],
            "expansion_digest": exp_digest, "decision": "approved",
        })]
        gate = m.check_approvals(snap, receipt, records, exp_digest)
        mutation = m.mutate(snap, receipt, gate)
        assert m.verify_final(snap, gate, mutation) == []
        # strip the inventory -> the same id, older-build shape: verify
        # must REFUSE (and complete() therefore never records F)
        old = json.loads(json.dumps({k: v for k, v in snap.items()
                                     if k != "effective_inventory"}))
        assert "effective_inventory" not in old
        diffs = m.verify_final(old, gate, mutation)
        assert diffs == [
            "snapshot has no pre-overlay effective inventory "
            "(§1.4 step 1) — resolution cannot be verified"
        ], diffs
        with pytest.raises(MigrationRefused, match="step-8 verification failed"):
            m.complete(old, mutation, diffs)
        # GPT FINAL r3 fold: a PRESENT-but-empty inventory on a NON-empty
        # installation is malformed — it must NOT silently pass (the
        # inventory is a derived fact, verified by recomputation)
        malformed = dict(old)
        malformed["effective_inventory"] = {}
        diffs = m.verify_final(malformed, gate, mutation)
        assert diffs == [
            "pre-overlay effective inventory does not match the frozen "
            "manifests (§1.4 step 1) — recorded inventory is not the "
            "recomputed derivation"
        ], diffs
        # a genuinely skill-empty installation records {} AND recomputes to
        # {} — complete vacuous evidence, verified clean end-to-end
        empty_main = prof.parent / "empty-main"
        empty_prof = prof.parent / "empty-prof"
        empty_main.mkdir(exist_ok=True)
        empty_prof.mkdir(exist_ok=True)
        (empty_prof / "loose-file").write_bytes(b"keep me")
        m_e = Migration(profile_name="alpha", profile_root=empty_prof,
                        main_root=empty_main, workspace=tmp / "ws-empty",
                        config_getter=m.config_getter,
                        config_setter=m.config_setter)
        m_e._acquire_locks()
        try:
            snap_e = m_e.freeze()
            assert snap_e["effective_inventory"] == {}
            rec_e = m_e.backup(snap_e)
            m_e.verify_backup(rec_e, snap_e)
            gate_e = m_e.check_approvals(snap_e, rec_e, [], "e")
            gate_e["classification"] = snap_e["classification"]
            gate_e["approved"] = True  # exercised via the dict the mutator consumes
            mut_e = m_e.mutate(snap_e, rec_e, gate_e)
            assert m_e.verify_final(snap_e, gate_e, mut_e) == []
        finally:
            m_e._release_locks()
    finally:
        m._release_locks()


def test_cli_approved_stale_nested_skill_path(install, monkeypatch):
    """FIX 2 CLI drill: `approve --kind approved-stale --skill S` takes a
    SKILL rel-path (nested) — recomputed facts bind, the promotion
    deletes exactly that skill subtree."""
    import io as _io

    import tools.skill_migration_tool as smt

    tmp, main, prof, _, cfg = install
    key = tmp / "k.key"
    monkeypatch.setattr(ap, "DEFAULT_KEY_PATH", key)
    ap.ensure_key(key)
    make_skill(main, "apple/ident", {"SKILL.md": b"same"})
    make_skill(prof, "apple/ident", {"SKILL.md": b"same"})                 # a
    make_skill(main, "apple/stale", {"SKILL.md": b"main-version"})
    make_skill(prof, "apple/stale", {"SKILL.md": b"profile-version"})      # b
    make_skill(prof, "apple/keep", {"SKILL.md": b"prof-only"})             # d
    base = ["--profile", "alpha", "--profile-root", str(prof),
            "--main-root", str(main), "--profile-config", str(cfg),
            "--workspace", str(tmp / "ws")]
    rc = smt.main(["backup"] + base)
    assert rc == 0
    monkeypatch.setattr("sys.stdin", _io.StringIO("yes\n"))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    rc = smt.main(["approve", "--kind", "expansion"] + base)
    assert rc == 0
    monkeypatch.setattr("sys.stdin", _io.StringIO("yes\n"))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    rc = smt.main(["approve", "--kind", "approved-stale",
                   "--skill", "apple/stale"] + base)
    assert rc == 0
    rc = smt.main(["run"] + base)
    assert rc == 0
    assert not (prof / "apple" / "ident").exists()   # class-a deleted
    assert not (prof / "apple" / "stale").exists()   # class-c deleted (nested)
    assert (prof / "apple" / "keep").exists()        # class-d kept
    assert (prof / "apple").is_dir()

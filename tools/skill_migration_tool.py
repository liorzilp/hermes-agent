"""CLI for the item-8 skill migration tool (§1.4 sequence, §1.7 approvals).

Subcommands:
  plan      freeze + classification report (no tree mutation; DOES write the
            frozen-manifest artifact under the workspace, like every freeze)
  backup    freeze + backup gate + verify (writes workspace artifacts only)
  approve   interactive owner approval minter (expansion / approved-stale)
  run       full migration (requires valid approvals; S1–S8b)
  recover   deterministic recovery decision + execution
  rollback  verified restore from a receipt-bound archive

All mutating paths hold the §1.9b locks (main first, then profile) and are
fail-closed: any failure refuses before mutation or halts in recovery.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover — import cycle avoidance for typing only
    from tools.skill_migration.migrate import Migration


def _load_json(path: str) -> dict | list:
    return json.loads(Path(path).read_bytes())


def _approval_store_path(workspace: Path) -> Path:
    from tools.skill_migration.durability import durable_ensure_dir

    d = workspace / "approvals"
    durable_ensure_dir(d)  # the store dir entry in ws is fsynced
    d.chmod(0o700)
    return d / "records.json"


def _load_approvals(workspace: Path) -> list[dict]:
    p = _approval_store_path(workspace)
    if not p.exists():
        return []
    return json.loads(p.read_bytes())


def _save_approval(workspace: Path, minted: dict) -> dict:
    """Mint a record with the epoch INSIDE the HMAC-covered payload. The
    epoch is LEDGER-DERIVED (this profile's XR count at mint time) and the
    CALLER supplies it in the payload — there is no default here, so a
    post-rollback CLI approval can never be silently stamped epoch 0."""
    from tools.skill_migration.approvals import mint_record
    from tools.skill_migration.durability import durable_replace_bytes

    p = _approval_store_path(workspace)
    payload = {k: v for k, v in minted.items() if k != "hmac"}
    if "epoch" not in payload:
        raise ValueError("approval payload must carry its ledger-derived epoch")
    record = mint_record(payload)
    records = _load_approvals(workspace)
    records.append(record)
    durable_replace_bytes(p, json.dumps(records, indent=1).encode())
    return record


def _parse_config(cfg_path: Path) -> dict:
    """Parse a profile config as YAML (a ``.json`` config parses too —
    YAML is a JSON superset). None/empty documents read as ``{}``."""
    from hermes_yaml import safe_load

    text = cfg_path.read_bytes()
    cfg = safe_load(text) if text.strip() else None
    if cfg is None:
        return {}
    if not isinstance(cfg, dict):
        raise ValueError(f"profile config is not a mapping: {cfg_path}")
    return cfg


def _make_migration(args) -> Migration:
    from tools.skill_migration.migrate import Migration

    def getter() -> dict:
        cfg_path = Path(args.profile_config)
        if cfg_path.exists():
            cfg = _parse_config(cfg_path)
        else:
            cfg = {}
        return cfg.get("skills", {}) or {}

    def setter(overlay: bool) -> None:
        from tools.skill_migration.durability import durable_replace_bytes

        cfg_path = Path(args.profile_config)
        if cfg_path.suffix == ".json":
            # JSON configs keep JSON output (fixtures read back with
            # json.loads); YAML is a superset, so the parse still works.
            cfg = _parse_config(cfg_path) if cfg_path.exists() else {}
            cfg.setdefault("skills", {})
            if overlay:
                cfg["skills"]["overlay"] = True
            else:
                cfg["skills"].pop("overlay", None)
            durable_replace_bytes(cfg_path, json.dumps(cfg, indent=1).encode())
            return
        # YAML config: round-trip PRESERVING the owner's file — comments,
        # ordering, and unrelated keys survive; only ``skills.overlay`` is
        # set or removed (a full-file rewrite that drops comments is NOT
        # acceptable for owner-maintained configs)
        from io import StringIO

        from hermes_yaml import roundtrip_yaml

        yaml = roundtrip_yaml()
        data = None
        if cfg_path.exists():
            text = cfg_path.read_text(encoding="utf-8")
            if text.strip():
                data = yaml.load(text)
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise ValueError(f"profile config is not a mapping: {cfg_path}")
        skills = data.get("skills")
        if skills is None:
            skills = {}
            data["skills"] = skills
        if not isinstance(skills, dict):
            raise ValueError(f"'skills' section is not a mapping: {cfg_path}")
        if overlay:
            skills["overlay"] = True
        else:
            skills.pop("overlay", None)
        out = StringIO()
        yaml.dump(data, out)
        durable_replace_bytes(cfg_path, out.getvalue().encode("utf-8"))

    return Migration(
        profile_name=args.profile,
        profile_root=args.profile_root,
        main_root=args.main_root,
        workspace=args.workspace,
        config_getter=getter,
        config_setter=setter,
    )


def cmd_plan(args) -> int:
    m = _make_migration(args)
    # §1.9b + N1: every command that freezes holds the locks — the sidecar
    # files' creation changes root mtimes, which are part of the snapshot
    # id; a later locked run must resolve the SAME id or approvals die
    m._acquire_locks()
    try:
        return _cmd_plan_locked(args, m)
    finally:
        m._release_locks()


def _cmd_plan_locked(args, m) -> int:
    snap = m.freeze()
    print(json.dumps({
        "snapshot_id": snap["snapshot_id"],
        "artifact_digest": snap["artifact_digest"],
        "classification": {
            name: {k: v for k, v in c.items() if not k.startswith("_")}
            for name, c in snap["classification"].items()
        },
    }, indent=1))
    return 0


def cmd_backup(args) -> int:
    m = _make_migration(args)
    # §1.9b + N1: every command that freezes holds the locks — the sidecar
    # files' creation changes root mtimes, which are part of the snapshot
    # id; a later locked run must resolve the SAME id or approvals die
    m._acquire_locks()
    try:
        return _cmd_backup_locked(args, m)
    finally:
        m._release_locks()


def _cmd_backup_locked(args, m) -> int:
    snap = m.freeze()
    receipt = m.backup(snap)
    m.verify_backup(receipt, snap)
    print(json.dumps({k: v for k, v in receipt.items()}, indent=1))
    return 0


def mf_manifest_skill_digest(snap: dict, skill: str) -> str:
    from tools.skill_migration.migrate import manifest_skill_file_digest

    return manifest_skill_file_digest(snap["main_manifest"], skill)


def _expansion_lines(snap: dict) -> list[str]:
    """§1.4-5 canonical expansion: main ACTIVE skills under the loader's
    discovery rule (any depth; protocol dirs like ``.archive`` are never
    skills) + class-d profile deltas. ONE shared rule with classification."""
    from tools.skill_migration.migrate import enumerate_skills

    cls = snap["classification"]
    active_main = enumerate_skills(snap["main_manifest"])  # sorted
    lines = [f"main-active-skill:{n}" for n in active_main]
    lines += [f"profile-delta:{n}" for n in sorted(cls) if cls[n]["class"] == "d"]
    return lines


def _compute_expansion(m) -> str:
    """In-process canonical ordered expansion list (no subprocess: sys.path
    fragility)."""
    snap = m.freeze()
    return "\n".join(_expansion_lines(snap))


def cmd_approve(args) -> int:
    from tools.skill_migration import approvals as ap

    if not sys.stdin.isatty():
        print("approve requires an owner TTY", file=sys.stderr)
        return 2
    m = _make_migration(args)
    # §1.9b + N1: approve freezes too — hold the locks (the record's
    # snapshot id must resolve identically in a later locked run)
    m._acquire_locks()
    try:
        return _cmd_approve_locked(args, m)
    finally:
        m._release_locks()


def _cmd_approve_locked(args, m) -> int:
    workspace = Path(args.workspace)
    snap = m.freeze()
    receipt_path = workspace / "receipts" / f"{snap['snapshot_id']}.json"
    if not receipt_path.exists():
        print("no verified receipt for this snapshot — run backup first", file=sys.stderr)
        return 2
    receipt = json.loads(receipt_path.read_bytes())
    epoch = m._xr_epoch() if hasattr(m, "_xr_epoch") else 0
    if args.kind == "expansion":
        expansion = _compute_expansion(m)
        digest = hashlib.sha256(expansion.encode()).hexdigest()
        print("EXPANSION (canonical ordered list):")
        print(expansion)
        ans = input(f"Approve EXACTLY this expansion for profile {args.profile}? [type yes] ")
        if ans.strip() != "yes":
            print("declined", file=sys.stderr)
            return 1
        _save_approval(workspace, {
            "kind": "expansion",
            "profile": args.profile,
            "skill": "*",
            "snapshot_id": snap["snapshot_id"],
            "receipt": receipt["archive_digest"],
            "receipt_manifest_digest": receipt["manifest_digest"],
            "expansion_digest": digest,
            "decision": "approved",
            "epoch": epoch,
        })
    elif not args.skill:
        print("--skill is required for --kind approved-stale", file=sys.stderr)
        return 2
    else:
        # digests are RECOMPUTED from the frozen snapshot at mint time —
        # never taken from CLI arguments (the owner approves facts, not
        # typed claims)
        from tools.skill_migration.migrate import classify_profile

        cls = classify_profile(snap["profile_manifest"], snap["main_manifest"])
        facts = cls.get(args.skill) or {}
        payload = {
            "kind": "approved-stale",
            "profile": args.profile,
            "skill": args.skill,
            "snapshot_id": snap["snapshot_id"],
            "profile_digest": facts.get("profile_digest", ""),
            "main_digest": mf_manifest_skill_digest(snap, args.skill),
            "sibling_evidence": facts.get("sibling_matches", []),
            "receipt": receipt["archive_digest"],
            "receipt_manifest_digest": receipt["manifest_digest"],
            "decision": "approved",
        }
        # print the RECOMPUTED facts and PROMPT FIRST — a DECLINED
        # approval must leave records.json UNCHANGED (persisting before the
        # owner answered made "no" act as "yes"; Claude v3 H1)
        print(f"approved-stale candidate: profile={args.profile} skill={args.skill}")
        print(f"  snapshot_id:          {payload['snapshot_id']}")
        print(f"  profile-side digest: {payload['profile_digest']}")
        print(f"  main-side digest:    {payload['main_digest']}")
        print(f"  sibling evidence:    {payload['sibling_evidence']}")
        print(f"  backup receipt:      {receipt['archive_digest']}")
        ans = input("Approve deletion of this skill? [type yes] ")
        if ans.strip() != "yes":
            print("declined", file=sys.stderr)
            return 1  # nothing was persisted
        payload["epoch"] = epoch
        _save_approval(workspace, payload)
    print("record minted")
    return 0


def cmd_expansion(args) -> int:
    """The canonical ordered expansion list (recomputed at validation time)."""
    m = _make_migration(args)
    # §1.9b + N1: expansion freezes too — hold the locks
    m._acquire_locks()
    try:
        return _cmd_expansion_locked(args, m)
    finally:
        m._release_locks()


def _cmd_expansion_locked(args, m) -> int:
    snap = m.freeze()
    print("\n".join(_expansion_lines(snap)))
    return 0


def cmd_run(args) -> int:
    m = _make_migration(args)
    # §1.9b: the WHOLE span from freeze to final verification holds the
    # locks — acquired BEFORE freeze so the sidecar's creation is inside the
    # frozen state (main root first, then profile; bounded per lock)
    m._acquire_locks()
    try:
        return _cmd_run_locked(args, m)
    finally:
        m._release_locks()


def _cmd_run_locked(args, m) -> int:
    from tools.skill_migration.migrate import MigrationRefused

    snap = m.freeze()
    try:
        receipt = m.backup(snap)
    except MigrationRefused as e:
        # a profile-bound receipt mismatch (or workspace damage) is a
        # DECLINE with the reason — never a traceback, never a mutation
        print(f"DECLINED: {e}", file=sys.stderr)
        return 1
    m.verify_backup(receipt, snap)
    expansion = _compute_expansion(m)
    expansion_digest = hashlib.sha256(expansion.encode()).hexdigest()
    gate = m.check_approvals(snap, receipt, _load_approvals(Path(args.workspace)), expansion_digest)
    if not gate["approved"]:
        print(f"DECLINED: {gate['reason']}", file=sys.stderr)
        return 1
    mutation = m.mutate(snap, receipt, gate)
    diffs = m.verify_final(snap, gate, mutation)
    f_digest = m.complete(snap, mutation, diffs)
    print(json.dumps({"status": "complete", "F_digest": f_digest,
                      "applied": mutation["applied"]}, indent=1))
    return 0


def cmd_recover(args) -> int:
    m = _make_migration(args)
    # recovery runs under the §1.9b locks: a recovery publishing OA between
    # a live run's RES and its I would otherwise create permanent R0 damage
    m._acquire_locks()
    try:
        decision = m.ledger.recover()
    except Exception as e:  # LedgerRefused
        print(f"FAIL-CLOSED: {e}", file=sys.stderr)
        return 1
    finally:
        m._release_locks()
    print(json.dumps(decision, indent=1, default=str))
    return 0


def cmd_rollback(args) -> int:
    m = _make_migration(args)
    # M1: the locks are held BEFORE the receipt is chosen — a run that
    # completes F during the lock wait can no longer make rollback sweep a
    # completed generation. NEVER re-freeze the mutated tree: the receipt
    # is recovered from the ledger's authority objects (I/C carry the
    # receipt digest).
    m._acquire_locks()
    try:
        found = m.find_receipt()
        if not found:
            if getattr(m, "last_find_receipt_skip", None):
                print(m.last_find_receipt_skip, file=sys.stderr)
            else:
                print("no ledger-recoverable receipt for this workspace", file=sys.stderr)
            return 2
        receipt, snap = found
        m.rollback(receipt, snap)
    finally:
        m._release_locks()
    print("verified restore complete; flag off")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="skill-migration")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, fn in (("plan", cmd_plan), ("backup", cmd_backup),
                     ("approve", cmd_approve), ("expansion", cmd_expansion),
                     ("run", cmd_run), ("recover", cmd_recover),
                     ("rollback", cmd_rollback)):
        sp = sub.add_parser(name)
        sp.add_argument("--profile", required=True)
        sp.add_argument("--profile-root", required=True)
        sp.add_argument("--main-root", required=True)
        sp.add_argument("--profile-config", required=True)
        sp.add_argument("--workspace", required=True)
        sp.set_defaults(fn=fn)
        if name == "approve":
            sp.add_argument("--kind", choices=["expansion", "approved-stale"], required=True)
            sp.add_argument("--skill")
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())

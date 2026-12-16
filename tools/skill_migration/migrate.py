"""Migration orchestration (§1.4, §1.8, §1.9, §1.9b, §1.9c).

The S1–S8b durable sequence, per profile:

  S1  freeze: manifests of main + ALL profiles + configs; pre-overlay
      inventory; frozen-manifest artifact durable
  S2  backup gate: archive from the frozen snapshot (outside migrated
      roots) -> receipt durable (binds manifest, archive, snapshot id)
  S2b owner approvals (expansion §1.4-5 + APPROVED-STALE §1.7) against the
      verified receipt only
  S3  reserve: allocate.log GEN line durable (RES first)
  S4  intent I.<g> durable
  S5  mutations: overlay flag ON; authorized deletions (pinned handles)
  S6  COMMIT C.<g> durable (mutations applied; final state NOT yet verified)
  S7  step-8 three-class final verification
  S8a FP.<g> final-state recovery package durable + validated
  S8b COMPLETION F.<g> durable

Locks: main root FIRST, then profile root (§1.9b), bounded acquisition.
Fail-closed: any failure restores from the verified archive and flips the
flag off, or halts in the recovery-required state.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import time
from pathlib import Path

from tools.skill_migration import approvals as ap
from tools.skill_migration import manifest as mf
from tools.skill_migration.archive import (
    ArchiveMemberError,
    create_archive,
    extract_to_staging,
    file_sha256,
    scan_archive,
    verify_members,
)
from tools.skill_migration.durability import (
    DurabilityError,
    durable_ensure_dir,
    durable_write_bytes,
    fsync_directory,
    lock_sidecar_acquire,
)
from tools.skill_migration.ledger import Ledger, LedgerRefused


class MigrationRefused(Exception):
    """Fail-closed refusal — the profile stays untouched."""


class RecoveryRequired(Exception):
    """A mutation failed mid-flight; recovery is mandatory before anything."""


def _canon(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


# ------------------------------------------------- skill discovery (shared)
# Mirror of the loader's scanner (agent/skill_utils.py): EXCLUDED_SKILL_DIRS
# prunes VCS/protocol/dependency/cache dirs at ANY depth, and a SKILL.md
# under a support dir (references/templates/assets/scripts) sitting directly
# inside another skill root is not a standalone skill. Protocol dirs
# (.archive/.hub/.locks/.curator_backups/...) stay WHOLE-TREE manifest
# content (§1.6: backed up and restored) — they are just never SKILLS.
EXCLUDED_SKILL_DIRS = frozenset((
    ".git", ".github", ".hub", ".archive", ".curator_backups", ".locks",
    ".hermes-dist", ".venv", "venv", "node_modules", "site-packages",
    "__pycache__", ".tox", ".nox", ".pytest_cache", ".mypy_cache",
    ".ruff_cache",
))
SKILL_SUPPORT_DIRS = frozenset(("references", "templates", "assets", "scripts"))


def enumerate_skills(manifest: dict) -> list[str]:
    """SKILL rel paths (sorted, any depth) under the loader's discovery
    rule, computed from a WHOLE-TREE manifest: a skill = a dir-type entry
    with a direct child file entry ``<dir>/SKILL.md``, where no path
    component is in EXCLUDED_SKILL_DIRS and the SKILL.md is not under a
    support dir inside another skill root (e.g. ``apple/apple-notes``,
    ``mlops/evaluation/evaluating-llms-harness``)."""
    entries = manifest["entries"]
    out = []
    for rel, e in entries.items():
        if e.get("type") != "dir":
            continue
        md = entries.get(rel + "/SKILL.md")
        if md is None or md.get("type") != "file":
            continue
        parts = rel.split("/")
        if any(p in EXCLUDED_SKILL_DIRS for p in parts):
            continue
        if _under_support_dir(entries, parts):
            continue
        out.append(rel)
    return sorted(out)


def _under_support_dir(entries: dict, parts: list[str]) -> bool:
    """True when the SKILL.md at ``<parts>/SKILL.md`` sits under a support
    dir directly inside another skill root (mirror of
    agent.skill_utils.is_skill_support_path: prefixes at idx >= 1 only — a
    top-level ``references/foo`` with no SKILL.md above stays discoverable)."""
    for idx in range(1, len(parts)):
        if parts[idx] in SKILL_SUPPORT_DIRS:
            anc = entries.get("/".join(parts[:idx]) + "/SKILL.md")
            if anc is not None and anc.get("type") == "file":
                return True
    return False


def subtree_digests(m: dict, top: str) -> dict:
    # RELATIVE artifact identity (paths inside the skill): file bytes
    # AND modes plus the directory set — keyed RELATIVE to the skill
    # root so a differently-NAMED sibling subtree can compare equal
    prefix = top + "/"
    per_entry = {}
    for rel, e in m["entries"].items():
        if rel == top:
            per_entry["."] = ("d", e["mode"])
        elif rel.startswith(prefix):
            inner = rel[len(prefix):]
            if e["type"] == "file":
                per_entry[inner] = ("f", e["mode"], e["sha256"])
            else:
                per_entry[inner] = ("d", e["mode"])
    return per_entry


def subtree_identity_digest(m: dict, top: str) -> str:
    return hashlib.sha256(_canon(subtree_digests(m, top))).hexdigest()


def manifest_skill_file_digest(m: dict, skill: str) -> str:
    """Main-side skill digest as BOUND in approved-stale records: sha256
    over the skill's file-entry sha256 map (prefix-based — any depth)."""
    subs = {
        rel: e["sha256"]
        for rel, e in m["entries"].items()
        if e.get("type") == "file" and (rel == skill or rel.startswith(skill + "/"))
    }
    return hashlib.sha256(json.dumps(subs, sort_keys=True).encode()).hexdigest()


def effective_inventory(profile_manifest: dict, main_manifest: dict) -> dict:
    """§1.4 step 1: pre-overlay effective-skill inventory under the §1.1
    resolver (profile first, else main ACTIVE), computed from the FROZEN
    manifests — the only record of pre-change resolution. Per skill:
    source (profile|main) + the subtree identity digest."""
    prof = set(enumerate_skills(profile_manifest))
    out = {}
    for name in sorted(prof | set(enumerate_skills(main_manifest))):
        if name in prof:
            out[name] = {"source": "profile",
                         "digest": subtree_identity_digest(profile_manifest, name)}
        else:
            out[name] = {"source": "main",
                         "digest": subtree_identity_digest(main_manifest, name)}
    return out


def _overlay_flag_on(skills_cfg: dict | None) -> bool:
    """Flag truthiness ALIGNED WITH THE LOADER: get_overlay_skills_dir
    coerces with utils.env.is_truthy_value — a YAML string "false" counts
    as OFF, a string "true" still enables (never bare truthiness)."""
    from utils.env import is_truthy_value

    return is_truthy_value((skills_cfg or {}).get("overlay"))


# ------------------------------------------------------------------ classify

def classify_profile(profile_manifest: dict, main_manifest: dict) -> dict:
    """§1.3 classification from frozen snapshots (order-independent).

    Returns {skill_name: {"class": a|b|c|d, ...facts}} for every skill in
    the profile tree under the loader's discovery rule (ANY depth — the
    unit is the SKILL directory, e.g. ``mlops/inference/llama-cpp``, not
    the top-level category). Class c (APPROVED-STALE) is never assigned
    here — only a valid approval record promotes b->c at authorization
    time (nothing promotes b->c automatically).
    """
    prof_names = enumerate_skills(profile_manifest)
    main_names = enumerate_skills(main_manifest)
    main_subtrees = {n: subtree_digests(main_manifest, n) for n in main_names}
    main_set = set(main_names)
    result = {}
    for name in prof_names:
        p_sub = subtree_digests(profile_manifest, name)
        entry: dict = {"class": "d", "profile_files": len(p_sub)}
        if name not in main_set:
            result[name] = entry  # UNIQUE-DELTA / PROFILE-ONLY: KEEP
            continue
        m_sub = main_subtrees[name]
        entry["main_files"] = len(m_sub)
        if p_sub == m_sub:
            entry["class"] = "a"  # IDENTICAL to main: auto-delete after approval
        else:
            # SHARED-NONMAIN (default KEEP / PENDING-OWNER) — sibling matches
            siblings = [
                other for other in main_names
                if other != name and main_subtrees[other] == p_sub
            ]
            entry["class"] = "b"
            entry["sibling_matches"] = siblings
            entry["profile_digest"] = hashlib.sha256(_canon(p_sub)).hexdigest()
            entry["_profile_sub"] = p_sub
            entry["_main_sub"] = m_sub
        result[name] = entry
    return result


# ------------------------------------------------------- pinned-handle walk

class PinnedTree:
    """Traversal + mutation bound to pinned, no-follow directory handles.

    During the identity walk, opens a dirfd (O_NOFOLLOW|O_DIRECTORY) for
    every directory it will later mutate and records (dev, ino, name,
    parent-dirfd) for every entry. EVERY destructive syscall operates
    descriptor-relatively and re-verifies dev+ino immediately before.
    """

    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        self._fds: list[int] = []
        self.pins: dict[str, dict] = {}

    def close(self) -> None:
        for fd in self._fds:
            try:
                os.close(fd)
            except OSError:
                pass
        self._fds = []

    def _open_dir(self, path: Path) -> int:
        fd = os.open(str(path), os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
        self._fds.append(fd)
        return fd

    def walk(self, only: list[str] | None = None) -> dict:
        """Pin the directories that will be mutated.

        ``only`` limits pinning to the named SKILL subtrees (the deletion
        set — rel paths at ANY depth) plus the ANCESTOR directories on the
        chain toward them; non-wanted siblings along that chain are never
        pinned. The fd count stays proportional to the MUTATION, not the
        whole tree (the macOS soft limit is 256 open descriptors —
        pinning every directory of a large profile would hit EMFILE after
        the flag is already ON).
        """
        root_fd = self._open_dir(self.root)
        self.pins[""] = {"dirfd": root_fd, "dev": os.fstat(root_fd).st_dev,
                         "ino": os.fstat(root_fd).st_ino}
        # `only is not None` (NOT truthiness): an EMPTY deletion set must
        # still pin only the root, not the whole tree
        wanted: set[str] | None = set(only) if only is not None else None
        # queue of (rel, below, free): free = every descendant is pinned
        # (no filter at all, or already INSIDE a wanted subtree); below =
        # wanted paths at-or-under rel (drives the ancestor chain toward
        # NESTED wanted paths like mlops/inference/llama-cpp)
        queue: list[tuple[str, frozenset[str] | None, bool]] = [
            ("", None if wanted is None else frozenset(wanted), wanted is None)
        ]
        while queue:
            rel, below, free = queue.pop(0)
            dirfd = self.pins[rel]["dirfd"]
            names = sorted(os.listdir(dirfd))
            for name in names:
                child_rel = f"{rel}/{name}" if rel else name
                st = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
                child_below, child_free = below, free
                if not free and wanted is not None:
                    if child_rel in wanted:
                        child_free = True  # inside the wanted subtree now
                    else:
                        child_below = frozenset(
                            w for w in (below or ()) if w.startswith(child_rel + "/")
                        )
                        if not child_below:
                            continue  # outside the mutation set — never pinned
                pin = {"dev": st.st_dev, "ino": st.st_ino, "name": name,
                       "parent_dirfd": dirfd}
                self.pins[child_rel] = pin
                if stat.S_ISDIR(st.st_mode):
                    child_fd = os.open(
                        name, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
                        dir_fd=dirfd,
                    )
                    self._fds.append(child_fd)
                    pin["dirfd"] = child_fd
                    queue.append((child_rel, child_below, child_free))
        return self.pins

    def remove_skill(self, skill_rel: str) -> None:
        """Descriptor-relative rmtree of a pinned skill directory.

        Immediately before each destructive syscall, re-verifies dev+ino
        against the pinned values; ANY mismatch skips the entry and halts
        further mutations (RecoveryRequired).
        """
        prefix = skill_rel.rstrip("/") + "/"
        children = sorted(
            (k for k in self.pins if k.startswith(prefix) or k == skill_rel),
            key=lambda k: -k.count("/"),
        )
        for rel in children:
            pin = self.pins[rel]
            parent_fd = pin["parent_dirfd"]
            name = pin["name"]
            try:
                st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                # the pinned parent no longer resolves this name — the entry
                # (or an ancestor) was replaced/removed after the walk
                raise RecoveryRequired(
                    f"pinned name vanished at {rel} — tree changed after walk"
                ) from None
            if st.st_dev != pin["dev"] or st.st_ino != pin["ino"]:
                raise RecoveryRequired(
                    f"pinned-handle mismatch at {rel}: "
                    f"({st.st_dev},{st.st_ino}) != ({pin['dev']},{pin['ino']})"
                )
            if stat.S_ISDIR(st.st_mode):
                os.rmdir(name, dir_fd=parent_fd)
            else:
                os.unlink(name, dir_fd=parent_fd)


# ----------------------------------------------------------------- migrate

class Migration:
    def __init__(self, *, profile_name: str, profile_root: str | Path,
                 main_root: str | Path, workspace: str | Path,
                 config_getter, config_setter):
        self.profile_name = profile_name
        self.profile_root = Path(profile_root)
        self.main_root = Path(main_root)
        self.ws = Path(workspace)
        self.ledger = Ledger(self.ws / "ledger")
        self.config_getter = config_getter  # -> current skills cfg dict
        self.config_setter = config_setter  # (overlay_flag: bool) -> None
        self.approval_store = self.ws / "approvals"
        self._locks: list[int] = []

    # ------------------------------------------------------------- helpers

    def _acquire_locks(self) -> None:
        """§1.9b: main root FIRST, then profile root; bounded 30s; abort on fail."""
        for root in (self.main_root, self.profile_root):
            fd = lock_sidecar_acquire(root, timeout=30.0)
            if fd is None:
                for f2 in self._locks:
                    os.close(f2)
                self._locks = []
                raise MigrationRefused(f"could not acquire migration lock on {root} in 30s")
            self._locks.append(fd)

    def _release_locks(self) -> None:
        for fd in self._locks:
            try:
                os.close(fd)
            except OSError:
                pass
        self._locks = []

    # ------------------------------------------------------- freeze (S1)

    def freeze(self) -> dict:
        """S1: frozen snapshot of main + this profile (+ configs) INCLUDING
        the §1.4 step-1 pre-overlay effective-skill inventory."""
        try:
            main_m = mf.walk_tree(self.main_root)
            prof_m = mf.walk_tree(self.profile_root)
        except mf.NonMigratable as e:
            raise MigrationRefused(f"profile non-migratable: {e}") from e
        # the snapshot id is CONTENT-DERIVED ONLY (no wall clock): an
        # unchanged tree re-freezes to the SAME id, so backup / approve /
        # run — each of which freezes — resolve the same frozen artifact,
        # receipt, and approval records across separate CLI invocations;
        # any content change (or a rollback followed by edits) yields a new
        # id, which per §1.7 invalidates prior approvals. The id inputs
        # stay EXACTLY (main manifest digest, profile manifest digest,
        # config): the classification shape and the effective inventory
        # are DERIVED facts and must NOT leak into the id.
        sid_input = _canon({
            "main": mf.manifest_digest(main_m),
            "profile": mf.manifest_digest(prof_m),
            # the config is part of the snapshot identity: a config-only
            # change is a NEW snapshot (never a frozen-artifact collision)
            "config": self.config_getter(),
        })
        snapshot = {
            "snapshot_id": "S-" + hashlib.sha256(sid_input).hexdigest()[:16],
            "main_manifest": main_m,
            "profile_manifest": prof_m,
            "profile_config": self.config_getter(),
            "classification": classify_profile(prof_m, main_m),
            # §1.4 step 1: the pre-overlay effective-skill inventory under
            # the §1.1 resolver (profile first, else main ACTIVE) — the
            # only record of pre-change resolution; part of the frozen
            # artifact but NOT of the snapshot id
            "effective_inventory": effective_inventory(prof_m, main_m),
        }
        # durable frozen-manifest artifact (idempotent: identical content
        # re-uses the existing artifact rather than failing no-overwrite)
        artifact = self.ws / "frozen" / f"{snapshot['snapshot_id']}.json"
        payload = _canon(snapshot)
        if artifact.is_file():
            if artifact.read_bytes() != payload:
                raise RuntimeError(
                    "frozen artifact collision: same id, different bytes"
                )
        else:
            durable_write_bytes(artifact, payload)
        snapshot["artifact_path"] = str(artifact)
        snapshot["artifact_digest"] = file_sha256(artifact)
        return snapshot

    # ------------------------------------------------------- backup (S2)

    def backup(self, snapshot: dict) -> dict:
        """S2: archive from the frozen snapshot OUTSIDE migrated roots + receipt.

        Idempotent (mirrors freeze()): if the archive and receipt for this
        snapshot id already exist, their digests are re-verified and reused —
        the documented run -> declined -> approve -> run flow must complete.
        """
        arch_dir = self.ws / "archives"
        arch_path = arch_dir / f"{snapshot['snapshot_id']}.tar"
        rpath = self.ws / "receipts" / f"{snapshot['snapshot_id']}.json"
        manifest_digest = mf.manifest_digest(snapshot["profile_manifest"])
        if arch_path.is_file() and rpath.is_file():
            prior = json.loads(rpath.read_bytes())
            if (
                prior.get("profile") == self.profile_name
                and prior.get("snapshot_id") == snapshot["snapshot_id"]
                and prior.get("manifest_digest") == manifest_digest
                and prior.get("frozen_artifact_digest") == snapshot["artifact_digest"]
                and file_sha256(arch_path) == prior.get("archive_digest")
            ):
                prior.setdefault("receipt_path", str(rpath))
                return prior
            if prior.get("profile") != self.profile_name:
                raise MigrationRefused(
                    f"existing receipt for snapshot {snapshot['snapshot_id']} "
                    f"belongs to profile {prior.get('profile')!r}, not "
                    f"{self.profile_name!r} — a shared workspace's receipts "
                    f"are profile-bound; re-run with that profile's label "
                    f"or a separate workspace"
                )
            raise MigrationRefused(
                "existing backup for this snapshot id does not match the "
                "frozen state — workspace damage; refuse"
            )
        durable_ensure_dir(arch_dir)
        create_archive(snapshot["profile_manifest"], self.profile_root, arch_path)
        arch_digest = file_sha256(arch_path)
        # the archive's NAME is durable BEFORE the receipt that binds it
        # (receipt durable while the archive name is not would strand the
        # receipt pointing at nothing)
        fsync_directory(arch_dir)
        receipt = {
            "schema": "skill-migration-receipt-v1",
            "snapshot_id": snapshot["snapshot_id"],
            "profile": self.profile_name,
            "manifest_digest": manifest_digest,
            "frozen_artifact_digest": snapshot["artifact_digest"],
            "archive_digest": arch_digest,
            "archive_path": str(arch_path),
            "created": time.time(),
        }
        durable_write_bytes(rpath, _canon(receipt))
        receipt["receipt_path"] = str(rpath)
        return receipt

    def verify_backup(self, receipt: dict, snapshot: dict) -> None:
        """The §1.9 safe-extraction validation at creation time, INCLUDING a
        throwaway TEST-EXTRACTION: a backup that cannot be materialized
        (e.g. read-only dir modes) must refuse at the gate, not at rollback
        time. The staging tree is discarded after verification."""
        arch = Path(receipt["archive_path"])
        if file_sha256(arch) != receipt["archive_digest"]:
            raise MigrationRefused("archive sha256 does not match receipt")
        entries = scan_archive(arch)  # grammar + path rules (raises)
        diffs = verify_members(entries, snapshot["profile_manifest"])
        if diffs:
            raise MigrationRefused(f"archive member mismatch: {diffs[:5]}")
        import tempfile

        with tempfile.TemporaryDirectory(
            dir=str(self.ws), prefix="verify-backup-"
        ) as td:
            staging = extract_to_staging(entries, Path(td) / "stage")
            entries_only = {"entries": snapshot["profile_manifest"]["entries"]}
            staged = mf.verify_tree(staging, entries_only)
            if staged:
                raise MigrationRefused(
                    f"test-extraction mismatch: {staged[:5]}"
                )

    # -------------------------------------------- approvals gate (S2b)

    def _xr_epoch(self) -> int:
        """Event epoch for this profile = its XR count in the ledger (the
        rollback events that invalidate approvals)."""
        st = self.ledger.discover()
        n = 0
        for g, objs in st["generations"].items():
            res = objs.get("RES") or {}
            if res.get("profile_id") in (None, self.profile_name) and "XR" in objs:
                n += 1
        return n

    def check_approvals(self, snapshot: dict, receipt: dict,
                        approval_records: list[dict],
                        expansion_digest: str) -> dict:
        """S2b: every approval validated against the VERIFIED receipt only."""
        valid = []
        # a NEW frozen snapshot INVALIDATES all prior approvals for this
        # profile (§1.7 rollback/re-run policy) — enforced explicitly
        records = ap.snapshot_invalidates(
            approval_records, self.profile_name, snapshot["snapshot_id"]
        )
        # ... and a ROLLBACK EVENT invalidates by epoch: records minted
        # before the last XR never re-authorize (content-derived snapshot
        # ids would otherwise survive a rollback unchanged). The epoch is
        # LEDGER-DERIVED (this profile's XR count) — deleting or replaying
        # an epoch FILE cannot resurrect stale approvals: deleting an XR
        # turns its generation back to restore-needed (fail-closed: mutate
        # refuses until it is resolved), never back to a usable epoch
        current_epoch = self._xr_epoch()
        records = [
            r for r in records
            if not isinstance(r, dict) or r.get("epoch", 0) == current_epoch
        ]
        for rec in records:
            # PROFILE-AUTHORITY BINDING: the record's profile field is
            # HMAC-covered and is enforced here — an approval minted for
            # another declared profile never validates for this one, even
            # with identical roots/snapshot (GPT FINAL r1)
            if isinstance(rec, dict) and rec.get("profile") != self.profile_name:
                continue
            ok = ap.validate_record(
                rec,
                expected={
                    "profile": self.profile_name,
                    "snapshot_id": snapshot["snapshot_id"],
                    "receipt": receipt["archive_digest"],
                    "receipt_manifest_digest": receipt["manifest_digest"],
                },
            )
            if ok:
                valid.append(rec)
        # expansion approval must exist and match the recomputed expansion
        # (ANY valid expansion record may match — no arbitrary first-pick)
        exp = [r for r in valid if r.get("kind") == "expansion"]
        if not exp:
            return {"approved": False, "reason": "no valid expansion approval"}
        if not any(r.get("expansion_digest") == expansion_digest for r in exp):
            return {"approved": False, "reason": "expansion digest mismatch"}
        # APPROVED-STALE (class c) promotion
        classification = dict(snapshot["classification"])
        for rec in valid:
            if rec.get("kind") == "approved-stale":
                name = rec.get("skill")
                if name in classification and classification[name]["class"] == "b":
                    # promotion to class c requires the record's bound
                    # profile_digest to EQUAL the recomputed classification
                    # fact for that skill (same-name-different-content under
                    # a tampered store must not silently promote)
                    bound = rec.get("profile_digest")
                    if bound is None or bound != classification[name].get("profile_digest"):
                        continue  # record does not attest THESE bytes
                    classification[name] = dict(classification[name])
                    classification[name]["class"] = "c"
                    classification[name]["approval_digest"] = bound
        return {"approved": True, "classification": classification,
                "valid_records": valid}

    # ------------------------------------------- mutations (S3-S6)

    def mutate(self, snapshot: dict, receipt: dict, authorized: dict) -> dict:
        """S3–S6: reserve, intent, flag ON, pinned-handle deletions, commit.

        The §1.4 frozen-manifest drift check runs BEFORE any ledger object
        is created: a drift refusal must leave NO I.<g> behind (branch-e
        restore-needed would otherwise delete the very edit the guard
        caught, since it was never archived).
        """
        # §1.4 pre-mutation gate FIRST — before reservation/intent
        drift = mf.verify_tree(self.profile_root, snapshot["profile_manifest"])
        if drift:
            raise MigrationRefused(
                f"profile tree drifted from the frozen snapshot since freeze: "
                f"{drift[:5]} — re-run from step 1 (the frozen snapshot is stale)"
            )
        # recovery must be clean before allocation
        decision = self.ledger.recover()
        if decision["kind"] not in ("ok", "verify-final"):
            raise MigrationRefused(
                f"recovery required before new allocation: {decision['kind']}"
            )
        g = self.ledger.next_generation(snapshot["snapshot_id"], self.profile_name)
        deletions = sorted(
            name for name, c in authorized["classification"].items()
            if c["class"] in ("a", "c")
        )
        i_digest = self.ledger.put(
            f"I.{g}",
            {
                "S": snapshot["snapshot_id"],
                "R_digest": file_sha256(receipt["receipt_path"]),
                "g": g,
                "planned_deletion_digests": [
                    hashlib.sha256(d.encode()).hexdigest() for d in deletions
                ],
            },
        )
        # S5: flag ON first, then deletions (the drift check already ran
        # BEFORE the reservation — no ledger object precedes it)
        self.config_setter(True)
        # verify the flag actually landed (no unverified config_result
        # claim) — LOADER-ALIGNED truthiness: a YAML string "false" is OFF
        if not _overlay_flag_on(self.config_getter()):
            raise MigrationRefused("overlay flag did not land ON after set")
        # pass the deletion set EXPLICITLY (even when empty): `only=[]`
        # pins just the root, never the whole tree (N3)
        pinned = PinnedTree(self.profile_root)
        applied = []
        try:
            pinned.walk(only=deletions)
            for skill in deletions:
                pinned.remove_skill(skill)
                applied.append(skill)
        except RecoveryRequired:
            # fail-closed: no commit; recovery path required
            raise
        finally:
            pinned.close()
        c_digest = self.ledger.put(
            f"C.{g}",
            {
                "I_digest": i_digest,
                "R_digest": file_sha256(receipt["receipt_path"]),
                "S": snapshot["snapshot_id"],
                "g": g,
                "attests": "every planned mutation applied against pinned handles; final verification NOT yet run",
            },
        )
        return {"g": g, "I_digest": i_digest, "C_digest": c_digest, "applied": applied}

    # ------------------------------------- step-8 verification (S7/S8)

    def verify_final(self, snapshot: dict, authorized: dict, mutation: dict) -> list[str]:
        """S7: THREE-class allowed-difference set against the frozen snapshot
        + the §1.4 step-6/step-8 resolution check (every pre-overlay
        resolved skill must still resolve byte-identically)."""
        diffs: list[str] = []
        # flag must be on (loader-aligned truthiness — a string "false" is OFF)
        if not _overlay_flag_on(self.config_getter()):
            diffs.append("overlay flag is not ON")
        # pre-existing skills byte-identical (everything not deleted)
        try:
            current = mf.walk_tree(self.profile_root)
        except mf.NonMigratable as e:
            return [f"non-migratable after migration: {e}"]
        want = snapshot["profile_manifest"]["entries"]
        got = current["entries"]
        deleted = set(
            name for name, c in authorized["classification"].items()
            if c["class"] in ("a", "c")
        )
        # ancestor dirs of deleted skills: the authorized rmdir updates
        # the parent directory's mtime as a mechanical consequence of the
        # DELETION itself — that mtime-only drift belongs to the deletion's
        # allowed-difference class (type/mode/content changes do not)
        ancestors = set()
        for d in deleted:
            parts = d.split("/")
            for i in range(1, len(parts)):
                ancestors.add("/".join(parts[:i]))
        ancestors -= deleted
        for rel in sorted(set(want) | set(got)):
            w, gv = want.get(rel), got.get(rel)
            # an entry belongs to deleted skill D iff rel == D or rel is
            # under D (per-SKILL prefix membership, any nesting depth)
            owner = next(
                (d for d in deleted if rel == d or rel.startswith(d + "/")), None
            )
            if owner is not None:
                if gv is not None:
                    diffs.append(f"deleted skill {owner} still has entry {rel}")
                continue
            if w is None:
                diffs.append(f"unexpected new entry: {rel}")
                continue
            if gv is None:
                diffs.append(f"missing entry: {rel}")
                continue
            if rel in ancestors:
                wa = {k: v for k, v in w.items() if k != "mtime_ns"}
                ga = {k: v for k, v in gv.items() if k != "mtime_ns"}
                if wa != ga:
                    diffs.append(
                        f"changed entry (non-mtime) on deletion ancestor: {rel}"
                    )
                continue
            if w != gv:
                diffs.append(f"changed entry: {rel}")
        diffs.extend(self._resolution_diffs(snapshot, authorized, current))
        return diffs

    def _resolution_diffs(self, snapshot: dict, authorized: dict,
                          current_profile: dict) -> list[str]:
        """§1.4 step 6/step 8: post-mutation, every skill the pre-overlay
        inventory resolved must STILL resolve byte-identically under the
        §1.1 rule (profile first, else main ACTIVE): class-a deletions fall
        through to main's identical copy; class-c deletions fall through to
        main's digest AS BOUND in the corresponding approval record (main
        changing under the approval aborts); skills that resolved from
        main pre-flag must still resolve from main."""
        # GPT FINAL r1 fold (fail-closed) + r3 fold (self-consistency): the
        # inventory is a DERIVED fact — absence of the field is MISSING
        # EVIDENCE (an older build's frozen artifact can share this
        # snapshot id while lacking the field), and a present inventory is
        # trusted ONLY when it equals the recomputation from the snapshot's
        # OWN frozen manifests (a malformed/truncated/tampered inventory —
        # e.g. {} on a non-empty installation — is a verification failure,
        # never a silent pass; a genuinely skill-empty installation
        # recomputes to {} and passes vacuously)
        if "effective_inventory" not in snapshot:
            return [
                "snapshot has no pre-overlay effective inventory "
                "(§1.4 step 1) — resolution cannot be verified"
            ]
        inv = snapshot["effective_inventory"]
        expected_inv = effective_inventory(
            snapshot["profile_manifest"], snapshot["main_manifest"]
        )
        if inv != expected_inv:
            return [
                "pre-overlay effective inventory does not match the frozen "
                "manifests (§1.4 step 1) — recorded inventory is not the "
                "recomputed derivation"
            ]
        try:
            main_now = mf.walk_tree(self.main_root)
        except mf.NonMigratable as e:
            return [f"main non-migratable at final verification: {e}"]
        profile_skills = set(enumerate_skills(current_profile))
        main_skills = set(enumerate_skills(main_now))
        # class-c approval bindings: skill -> the record's bound main digest
        bound_main: dict[str, str | None] = {}
        for rec in authorized.get("valid_records", []):
            if isinstance(rec, dict) and rec.get("kind") == "approved-stale":
                skill_key = rec.get("skill")
                if isinstance(skill_key, str):
                    bound_main[skill_key] = rec.get("main_digest")
        diffs: list[str] = []
        for name in sorted(inv):
            rec = inv[name]
            if name in profile_skills:
                src_now = "profile"
                dig_now = subtree_identity_digest(current_profile, name)
            elif name in main_skills:
                src_now = "main"
                dig_now = subtree_identity_digest(main_now, name)
            else:
                diffs.append(f"resolution lost: {name} (was {rec['source']})")
                continue
            cls = authorized["classification"].get(name, {}).get("class")
            if cls == "c":
                # the profile bytes were stale BY DEFINITION — the binding
                # is the approval record's main-side digest, never the
                # profile-side inventory digest
                bound = bound_main.get(name)
                if bound is None:
                    diffs.append(f"class-c {name} has no bound main digest")
                elif manifest_skill_file_digest(main_now, name) != bound:
                    diffs.append(
                        f"class-c {name} fall-through digest != "
                        f"approval-bound main digest (main changed under the approval)"
                    )
                continue
            if dig_now != rec["digest"]:
                diffs.append(
                    f"resolution changed: {name} "
                    f"({rec['source']} -> {src_now})"
                )
        return diffs

    def complete(self, snapshot: dict, mutation: dict, final_diffs: list[str]) -> str:
        """S8a + S8b: FP package then F completion (only if verification passed)."""
        if final_diffs:
            raise MigrationRefused(f"step-8 verification failed: {final_diffs[:5]}")
        g = mutation["g"]
        # S8a: final-state recovery package
        current = mf.walk_tree(self.profile_root)
        fp_dir = self.ws / "final-state"
        durable_ensure_dir(fp_dir)
        fp_arch = fp_dir / f"FP.{g}.tar"
        create_archive(current, self.profile_root, fp_arch)
        # S8a requires the package VALIDATED before F: scan + member verify
        fp_entries = scan_archive(fp_arch)
        fp_diffs = verify_members(fp_entries, current)
        if fp_diffs:
            raise MigrationRefused(f"FP archive validation failed: {fp_diffs[:5]}")
        fp_manifest = current
        config_snapshot = self.config_getter()
        fp_obj = {
            "g": g,
            "S": snapshot["snapshot_id"],
            "archive_digest": file_sha256(fp_arch),
            "final_manifest_digest": mf.manifest_digest(fp_manifest),
            "config_snapshot": config_snapshot,
        }
        # the FP archive's NAME is durable BEFORE the ledger records it
        # (FP.<g> and F must never attest to an unmaterialized archive)
        fsync_directory(fp_dir)
        fp_digest = self.ledger.put(f"FP.{g}", fp_obj)
        # S8b: completion
        f_digest = self.ledger.put(
            f"F.{g}",
            {
                "I_digest": mutation["I_digest"],
                "C_digest": mutation["C_digest"],
                "S": snapshot["snapshot_id"],
                "g": g,
                "final_inventory_digest": mf.manifest_digest(current),
                "overlay_config_digest": hashlib.sha256(
                    _canon(config_snapshot)
                ).hexdigest(),
                "FP_digest": fp_digest,
            },
        )
        return f_digest

    # ------------------------------------------------------------ rollback

    def find_receipt(self) -> tuple[dict, dict] | None:
        """Locate THIS profile's receipt + frozen snapshot via the LEDGER
        (never by re-freezing the mutated tree): the newest I/C object's
        R_digest is the sha256 of a receipt file; receipts carry the frozen
        artifact path. PROFILE-SCOPED: another profile's generations are
        never considered (a shared workspace must not cross-restore).
        Completed generations (F present) are skipped: rollback-after-F is
        the FP/RPI repair path, deliberately out of this build's bytes.
        Returns (receipt, snapshot) or None."""
        import hashlib as _h

        st = self.ledger.discover()
        # the walk STOPS at this profile's highest TERMINAL generation (F or
        # XR): only an UNRESOLVED generation strictly ABOVE every terminal
        # one may be rolled back — walking past an XR would restore an
        # older snapshot over a completed migration's later edits
        terminal_floor = 0
        for g in sorted(st["generations"], reverse=True):
            objs = st["generations"][g]
            res = objs.get("RES") or {}
            if res.get("profile_id") not in (None, self.profile_name):
                continue
            if "F" in objs or "XR" in objs:
                terminal_floor = g
                break
        for g in sorted(st["generations"], reverse=True):
            if g <= terminal_floor:
                break  # at or below the terminal floor — never a rollback target
            objs = st["generations"][g]
            res = objs.get("RES") or {}
            if res.get("profile_id") not in (None, self.profile_name):
                continue  # another profile's generation
            for key in ("C", "I"):
                if key in objs:
                    rdig = objs[key].get("R_digest")
                    if not rdig:
                        continue
                    for rp in sorted((self.ws / "receipts").glob("*.json")):
                        if _h.sha256(rp.read_bytes()).hexdigest() == rdig:
                            receipt = json.loads(rp.read_bytes())
                            if receipt.get("profile") != self.profile_name:
                                continue  # never restore another profile
                            receipt.setdefault("receipt_path", str(rp))
                            # frozen artifacts live under ws/frozen/<id>.json
                            art = self.ws / "frozen" / f"{receipt['snapshot_id']}.json"
                            if art.is_file():
                                snapshot = json.loads(art.read_bytes())
                                return receipt, snapshot
        # distinguish "terminal, repair path" from "nothing to restore"
        for g in sorted(st["generations"], reverse=True):
            objs = st["generations"][g]
            res = objs.get("RES") or {}
            if res.get("profile_id") not in (None, self.profile_name):
                continue
            if "F" in objs or "XR" in objs:
                self.last_find_receipt_skip = (
                    f"generation {g} is TERMINAL (F/XR present) — rollback "
                    f"past a completed or restored generation is the "
                    f"FP/RPI repair path, deliberately out of this build's "
                    f"bytes; the tree is not swept"
                )
                return None
        self.last_find_receipt_skip = None
        return None

    def rollback(self, receipt: dict, snapshot: dict) -> None:
        """Verified restore: archive sha recheck, staged extraction, manifest
        re-walk, flag off. Publishes XR.<g> for the mutating generation."""
        arch = Path(receipt["archive_path"])
        if file_sha256(arch) != receipt["archive_digest"]:
            raise RecoveryRequired("archive digest mismatch during rollback")
        entries = scan_archive(arch)
        diffs = verify_members(entries, snapshot["profile_manifest"])
        if diffs:
            raise RecoveryRequired(f"archive no longer matches frozen manifest: {diffs[:5]}")
        # stage INSIDE the profile root's filesystem (sibling temp dir) so
        # the final move is a same-device rename; the destination is swept
        # only AFTER the staged tree is fully materialized and verified
        staging = self.profile_root.parent / (
            f".restore-staging-{time.strftime('%H%M%S')}-{os.getpid()}"
        )
        extract_to_staging(entries, staging)
        # verify the staged ENTRIES against the frozen manifest BEFORE
        # sweeping (the staging root itself is fresh — its own mode/mtime
        # is restored onto the profile root explicitly after the sweep)
        entries_only = {"entries": snapshot["profile_manifest"]["entries"]}
        staged_diffs = mf.verify_tree(staging, entries_only)
        if staged_diffs:
            raise RecoveryRequired(f"staged tree mismatch: {staged_diffs[:5]}")
        # swap: profile root contents replaced by staging contents.
        # PERMISSION-SAFE sweep: a read-only directory (0o555) still has
        # children; rmtree needs u+w on the PARENT — retry after chmod, and
        # any failure is RecoveryRequired (never a bare PermissionError
        # mid-sweep with the tree half-removed and no recovery record)
        import shutil

        def _rm_onerror(function, path, exc_info):
            try:
                parent = Path(path).parent
                os.chmod(parent, os.stat(parent).st_mode | 0o200)
                function(path)
            except Exception as e:
                raise RecoveryRequired(
                    f"permission-safe sweep failed at {path}: {e}"
                ) from e

        for child in list(self.profile_root.iterdir()):
            if child.name == ".migration.lock":
                continue
            if child.is_dir() and not child.is_symlink():
                if stat.S_IMODE(os.stat(child).st_mode) & 0o200 == 0:
                    os.chmod(child, os.stat(child).st_mode | 0o200)
                shutil.rmtree(child, onerror=_rm_onerror)
            else:
                child.unlink()
        for child in staging.iterdir():
            # top-level dirs must be WRITABLE for the rename (some systems
            # need write on the moved dir to update '..'); archived modes
            # are re-applied below from the manifest
            if child.is_dir() and not child.is_symlink():
                os.chmod(child, os.stat(child).st_mode | 0o200)
            os.rename(child, self.profile_root / child.name)
        # re-apply archived directory modes deepest-first after the move
        for rel in sorted(
            (r for r, e in snapshot["profile_manifest"]["entries"].items()
             if e["type"] == "dir"),
            key=lambda r: r.count("/"),
            reverse=True,
        ):
            target = self.profile_root / rel
            if target.is_dir():
                os.chmod(target, int(snapshot["profile_manifest"]["entries"][rel]["mode"], 8))
        try:
            staging.rmdir()
        except OSError:
            pass
        # restore the profile ROOT's own mode + mtime from the frozen
        # manifest (the sweep's renames changed the root mtime)
        root_entry = snapshot["profile_manifest"].get("root_entry")
        if root_entry:
            os.chmod(self.profile_root, int(root_entry["mode"], 8))
            os.utime(self.profile_root, ns=(root_entry["mtime_ns"],) * 2)
        self.config_setter(False)
        # read back the flag: never record an unverified config_result
        # (loader-aligned truthiness — a string "true" still means ON)
        if _overlay_flag_on(self.config_getter()):
            raise RecoveryRequired("overlay flag still ON after rollback set")
        post = mf.walk_tree(self.profile_root)
        post_diffs = mf.verify_tree(self.profile_root, snapshot["profile_manifest"])
        if post_diffs:
            raise RecoveryRequired(f"post-restore verification failed: {post_diffs[:5]}")
        # §1.7 rollback policy: a rollback EVENT invalidates prior approvals
        # (the owner re-approves from the new report; digest coincidence
        # never carries an old approval forward). The epoch is LEDGER-DERIVED
        # (this profile's XR count) — publishing XR below IS the bump, so
        # there is no separate epoch file to delete or replay.
        # publish XR for EVERY unresolved mutating generation (correct-but-
        # iterative single-XR publication folded: all generations resolved
        # in one verified restore)
        st = self.ledger.discover()
        for g in sorted(st["generations"], reverse=True):
            objs = st["generations"][g]
            res = objs.get("RES") or {}
            if res.get("profile_id") not in (None, self.profile_name):
                continue  # never stamp another profile's generation
            if ("I" in objs) and ("F" not in objs) and ("XR" not in objs):
                src = "C" if "C" in objs else "I"
                self.ledger.put(
                    f"XR.{g}",
                    {
                        "g": g,
                        "source_digest": self.ledger.object_digest(f"{src}.{g}"),
                        "archive_digest": receipt["archive_digest"],
                        "receipt_digest": file_sha256(receipt["receipt_path"]),
                        "restored_manifest_digest": mf.manifest_digest(post),
                        "config_result": "flag-off-verified",
                        "outcome": "RESTORED",
                    },
                )

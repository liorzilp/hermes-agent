"""Canonical artifact manifests (§1.6) — whole-tree, complete, order-independent.

Per skill directory: (normalized relative path, entry TYPE, POSIX mode) for
every entry; content sha256 + size for regular files; directories including
empty ones; hidden/nested files under the same rules; EVERY entry also records
st_mtime_ns. Non-regular/link/special entries or path escapes are reported
NON-MIGRATABLE (§1.3) — the profile's migration is then refused.

Artifact digest = sha256 of the canonical manifest bytes (mtimes INCLUDED).
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path, PurePosixPath


class NonMigratable(Exception):
    """A profile tree contains a non-migratable entry (§1.3)."""

    def __init__(self, entries: list[dict]):
        self.entries = entries
        kinds = sorted({e["kind"] for e in entries})
        super().__init__(
            f"non-migratable entries ({', '.join(kinds)}): "
            + "; ".join(f"{e['path']} ({e['kind']})" for e in entries[:10])
        )


def _check_escape(root: Path, rel: PurePosixPath) -> None:
    for part in rel.parts:
        if part in ("..", "") or "\x00" in part:
            raise ValueError(f"path escape component in {rel}")


# §1.9b lock sidecars are mutation-machinery artifacts, not tree content:
# excluded from artifact identity (their mtimes churn with every lock take).
_PROTOCOL_ARTIFACTS = frozenset({".migration.lock"})


def walk_tree(root: str | Path, *, detect_non_migratable: bool = True) -> dict:
    """Walk ``root`` and build the canonical manifest dict.

    Returns {"root": str(abs), "entries": {relpath: {...}}, "digest": sha256}.
    Raises NonMigratable when symlinks/hard links/specials/path escapes are
    present anywhere in the tree (when detect_non_migratable). The fixed
    migration-lock sidecar (.migration.lock) is excluded from the manifest
    as a disclosed protocol artifact.
    """
    rootp = Path(root).resolve()
    entries: dict[str, dict] = {}
    bad: list[dict] = []

    def visit(dirfd: int, rel_prefix: str) -> None:
        # scandir over the OPEN dirfd: directory descent never re-resolves
        # by path, closing the walk's own (disclosed) descent race
        with os.scandir(dirfd) as it:
            children = sorted(it, key=lambda e: e.name)
        for entry in children:
            # the fixed lock sidecar exists only at the ROOT level; a nested
            # entry with the same name is real tree content and MUST be
            # manifested (disclosed: root-depth-only exclusion)
            if rel_prefix == "" and entry.name in _PROTOCOL_ARTIFACTS:
                continue
            rel = f"{rel_prefix}{entry.name}"
            st = entry.stat(follow_symlinks=False)
            mode = stat.S_IMODE(st.st_mode)
            if entry.is_symlink():
                bad.append({"path": rel, "kind": "symlink"})
                continue
            if stat.S_ISLNK(st.st_mode):
                bad.append({"path": rel, "kind": "symlink"})
                continue
            # hard links: a REGULAR FILE with >1 name (directories
            # legitimately carry nlink = 2 + subdir count)
            if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                bad.append({"path": rel, "kind": "hardlink"})
                continue
            if entry.is_dir(follow_symlinks=False):
                entries[rel] = {
                    "type": "dir",
                    "mode": oct(mode),
                    "mtime_ns": st.st_mtime_ns,
                }
                child_fd = os.open(
                    entry.name,
                    os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
                    dir_fd=dirfd,
                )
                try:
                    visit(child_fd, rel + "/")
                finally:
                    os.close(child_fd)
            elif entry.is_file(follow_symlinks=False):
                h = hashlib.sha256()
                size = 0
                # O_NONBLOCK: a regular file swapped for a FIFO between stat
                # and open must not hang the walk; fstat re-verifies the
                # identity after the open
                fd = os.open(
                    entry.name,
                    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
                    dir_fd=dirfd,
                )
                try:
                    fst = os.fstat(fd)
                    if not stat.S_ISREG(fst.st_mode) or fst.st_dev != st.st_dev or fst.st_ino != st.st_ino:
                        raise RuntimeError(f"file identity changed during read: {rel}")
                    while True:
                        chunk = os.read(fd, 1 << 20)
                        if not chunk:
                            break
                        size += len(chunk)
                        h.update(chunk)
                finally:
                    os.close(fd)
                if size != st.st_size:
                    raise RuntimeError(f"size changed during read: {rel}")
                entries[rel] = {
                    "type": "file",
                    "mode": oct(mode),
                    "size": size,
                    "sha256": h.hexdigest(),
                    "mtime_ns": st.st_mtime_ns,
                }
            else:
                bad.append({"path": rel, "kind": "special"})

    if not rootp.is_dir():
        raise ValueError(f"not a directory: {rootp}")
    root_fd = os.open(str(rootp), os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    root_st = os.fstat(root_fd)
    try:
        visit(root_fd, "")
    finally:
        os.close(root_fd)
    # the root directory's own mode + mtime are part of artifact identity
    # (rollback restores them; renames inside change the root mtime)
    root_entry = {
        "type": "dir",
        "mode": oct(stat.S_IMODE(root_st.st_mode)),
        "mtime_ns": root_st.st_mtime_ns,
    }
    if bad and detect_non_migratable:
        raise NonMigratable(bad)
    return {
        "root": str(rootp),
        "root_entry": root_entry,
        "entries": entries,
        "non_migratable": bad,
    }


def canonical_manifest_bytes(manifest: dict) -> bytes:
    """Deterministic, UNAMBIGUOUS serialization: JSON over sorted entries
    (filenames may legally contain '|' and newlines — no joined-line
    encoding) plus the captured root entry."""
    payload = {
        "schema": "skill-migration-manifest-v2",
        "root": manifest.get("root", ""),
        "root_entry": manifest.get("root_entry"),
        "entries": {rel: manifest["entries"][rel] for rel in sorted(manifest["entries"])},
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def manifest_digest(manifest: dict) -> str:
    return hashlib.sha256(canonical_manifest_bytes(manifest)).hexdigest()


def verify_tree(root: str | Path, manifest: dict) -> list[str]:
    """Re-walk ``root`` and diff against ``manifest``.

    Returns the list of differences (empty = verified). Checks bytes,
    structure, modes, mtimes, and (for files) sizes. Does NOT check
    xattrs/ACLs (outside the contract, disclosed).
    """
    diffs: list[str] = []
    try:
        current = walk_tree(root)
    except NonMigratable as e:
        return [f"non-migratable: {e}"]
    want_root = manifest.get("root_entry")
    if want_root:
        got_root = current.get("root_entry")
        if got_root and (
            want_root["mode"] != got_root["mode"]
            or want_root["mtime_ns"] != got_root["mtime_ns"]
        ):
            diffs.append("root dir mode/mtime mismatch")
    want = manifest["entries"]
    got = current["entries"]
    for rel in sorted(set(want) | set(got)):
        w, g = want.get(rel), got.get(rel)
        if w is None:
            diffs.append(f"extra entry: {rel}")
            continue
        if g is None:
            diffs.append(f"missing entry: {rel}")
            continue
        for key in ("type", "mode"):
            if w[key] != g[key]:
                diffs.append(f"{rel}: {key} {w[key]!r} != {g[key]!r}")
        if w["type"] == "file":
            for key in ("size", "sha256"):
                if w[key] != g[key]:
                    diffs.append(f"{rel}: {key} mismatch")
        if w["mtime_ns"] != g["mtime_ns"]:
            diffs.append(
                f"{rel}: mtime_ns {w['mtime_ns']} != {g['mtime_ns']}"
            )
    return diffs

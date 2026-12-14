"""Durable write protocol (§1.9c) — the exact authority-object sequence.

Protocol (no-overwrite, first publication):
  1. write to a unique temp file (O_CREAT|O_EXCL) in the destination directory
  2. write contents
  3. durability-sync the FILE (F_FULLFSYNC on Darwin; plain fsync elsewhere)
  4. close
  5. hard no-overwrite publish: os.link(tmp, final) — link(2) fails with
     EEXIST if the final name exists, so publication can NEVER clobber a
     concurrently-created file (no check-then-act window); the temp is then
     unlinked (its data is the same inode now named at final)
  6. durability-sync the PARENT DIRECTORY (dirfd)

Any sync failure is FATAL (raises DurabilityError; the tool refuses).
"""

from __future__ import annotations

import errno
import fcntl
import os
import secrets
import stat
from pathlib import Path

_IS_DARWIN = hasattr(fcntl, "F_FULLFSYNC")


class DurabilityError(RuntimeError):
    """A durability-sync or protocol step failed; the run must refuse."""


def _fsync_fd(fd: int, what: str) -> None:
    """Platform-exact durability sync: F_FULLFSYNC on Darwin, fsync elsewhere."""
    if _IS_DARWIN:
        rc = fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
        if rc != 0:
            raise DurabilityError(f"F_FULLFSYNC failed on {what}: rc={rc}")
    else:
        os.fsync(fd)


def fsync_directory(path: str | Path) -> None:
    """Durability-sync a directory's entries by dirfd."""
    fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        _fsync_fd(fd, f"dir:{path}")
    finally:
        os.close(fd)


def durable_ensure_dir(path: str | Path) -> None:
    """mkdir -p with the parent-chain durability-synced: every NEWLY
    created directory's parent is fsynced so the names survive a crash
    (mkdir(parents=True) alone syncs nothing)."""
    p = Path(path)
    if p.is_dir():
        return
    missing: list[Path] = []
    cur = p
    while not cur.is_dir():
        missing.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    p.mkdir(parents=True, exist_ok=True)
    for d in reversed(missing):
        fsync_directory(d.parent)


def durable_write_bytes(path: str | Path, data: bytes) -> Path:
    """Publish ``data`` at ``path`` under the exact durable protocol.

    The final name must not already exist (no-overwrite first publication).
    Returns the final path.
    """
    final = Path(path)
    durable_ensure_dir(final.parent)
    parent = final.parent
    if final.exists() or final.is_symlink():
        raise FileExistsError(f"no-overwrite protocol: {final} already exists")
    tmp = parent / f".tmp-{final.name}-{secrets.token_hex(8)}"
    fd = os.open(str(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        offset = 0
        mv = memoryview(data)
        while offset < len(data):
            offset += os.write(fd, mv[offset:])
        _fsync_fd(fd, f"file:{tmp}")
    finally:
        os.close(fd)
    try:
        # hard no-overwrite: link(2) fails EEXIST if final was created after
        # our pre-check — publication never clobbers a concurrent file
        os.link(tmp, final)
    except FileExistsError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise FileExistsError(f"no-overwrite protocol: {final} exists") from None
    except OSError as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise DurabilityError(f"durable link {tmp} -> {final} failed: {e}") from e
    try:
        os.unlink(tmp)
    except OSError as e:
        raise DurabilityError(f"temp cleanup after publish failed: {e}") from e
    fsync_directory(parent)
    return final


def durable_write_json(path: str | Path, canonical_bytes: bytes) -> Path:
    """Alias used by the ledger for canonical JSON bytes."""
    return durable_write_bytes(path, canonical_bytes)


def durable_replace_bytes(path: str | Path, data: bytes) -> Path:
    """Durable REPLACE for mutable stores (approval store, config files):
    unique temp -> write -> F_FULLFSYNC -> close -> atomic os.replace ->
    parent-dir sync. Unlike durable_write_bytes this MAY replace an existing
    file (it is not an authority object; the ledger protocol governs those).
    """
    import secrets as _secrets

    final = Path(path)
    existing_mode = None
    if final.exists():
        existing_mode = stat.S_IMODE(os.stat(final).st_mode)
    durable_ensure_dir(final.parent)
    tmp = final.parent / f".tmp-{final.name}-{_secrets.token_hex(8)}"
    fd = os.open(str(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        offset = 0
        mv = memoryview(data)
        while offset < len(data):
            offset += os.write(fd, mv[offset:])
        _fsync_fd(fd, f"file:{tmp}")
    finally:
        os.close(fd)
    os.replace(tmp, final)
    # preserve the destination's existing mode (a config file is not
    # silently switched to 0600 by a replace)
    if existing_mode is not None:
        os.chmod(final, existing_mode)
    fsync_directory(final.parent)
    return final


def verify_durable_readback(path: str | Path) -> bytes:
    """Direct read-back observation (the §1.9c bootstrap rule)."""
    with open(path, "rb") as fh:
        return fh.read()


def lock_sidecar_acquire(root: str | Path, timeout: float = 30.0):
    """Bounded advisory flock on a fixed sidecar file; returns the open fd.

    Callers hold the fd for the lock's lifetime. The bound is PER LOCK
    (each acquisition waits at most ``timeout``; the two-root order main ->
    profile can therefore wait up to 2x). Acquisition failure returns None
    — callers must refuse, not block.
    """
    import time as _time

    lock_path = Path(root) / ".migration.lock"
    # O_NOFOLLOW: a symlink planted at the sidecar name must not be followed
    fd = os.open(
        str(lock_path),
        os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    deadline = _time.monotonic() + timeout
    while True:
        try:
            import fcntl as _fcntl

            _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            return fd
        except OSError as e:
            if e.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                os.close(fd)
                raise
            if _time.monotonic() >= deadline:
                os.close(fd)
                return None
            _time.sleep(0.1)

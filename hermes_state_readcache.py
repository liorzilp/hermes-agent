"""Bounded pool of read-only ``SessionDB`` attaches for repeated polling reads.

``profiles.list`` (the roster poll, every 5 s per connection), the gateway's idle
gates and the heartbeat/loop watchers all read a profile's ``state.db`` through a
read-only attach. ``SessionDB(db_path, read_only=True)`` pays connect + pragma +
FTS probe SELECTs + a cold statement cache on EVERY attach, and the roster's
memo only holds while the store has not moved — under a fleet that is writing
sessions, the store moves every sweep, so the tui-rpc worker threads re-attached a
fresh connection per poll (the prepare-storm signature in the 2026-11-19 stall
samples: 155-363 sqlite frames per tui-rpc thread, deepest in statement PREPARE).

This module keeps a SMALL, bounded set of read-only handles alive across those
polls, keyed by canonical database path:

- One handle per CHECKOUT (exclusive): a read-only ``SessionDB`` is not safe for
  concurrent use, so a handle is checked out to one caller at a time and returned
  on exit. LIFO return keeps each polling thread tending to the same handle —
  the reuse the work order calls thread-affinity.
- Per-path ceiling (default 2) and a process-wide ceiling (default 16), both
  env-tunable. At the ceiling a caller gets a TRANSIENT attach (open, use, close)
  — the pre-pool behaviour — rather than queueing: a poll must never wait behind
  another poll, and descriptors stay bounded (#98573 discipline).
- Idle TTL (default 300 s): a handle unused past the TTL is closed at the next
  checkout sweep, so polling a profile that goes quiet releases its descriptor.
- File identity: the ``(st_dev, st_ino)`` recorded at open is re-checked on every
  checkout; a replaced file (backup restore, profile recreate) recycles the
  handle instead of reading a detached inode.

Not a replacement for the writable ``SessionDB``'s own WAL read pool
(``hermes_state_readpool``): this pool exists so repeated READ-ONLY attaches
stop paying the per-attach cost. Writers and one-shot reads are unchanged.
"""
from __future__ import annotations

import atexit
import logging
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

logger = logging.getLogger("hermes_state")


# Ceilings are deliberately small: the pool's job is cross-poll REUSE (a poll every
# few seconds), not parallel read throughput. Concurrent attach bursts beyond the
# per-path ceiling fall back to transient attaches, which is exactly the pre-pool
# behaviour and never blocks. Read per-checkout (an environ lookup, not a connect)
# so operators — and tests — can retune without a process restart.
_PER_PATH_DEFAULT = 2
_PROCESS_DEFAULT = 16
_IDLE_TTL_DEFAULT = 300


def _env_int(name: str, default: int, floor: int) -> int:
    try:
        return max(floor, int(os.environ.get(name) or default))
    except (TypeError, ValueError):
        return default


def _per_path_max() -> int:
    return _env_int("HERMES_RO_POOL_PER_PATH", _PER_PATH_DEFAULT, 1)


def _process_max() -> int:
    return _env_int("HERMES_RO_POOL_MAX", _PROCESS_DEFAULT, 1)


def _idle_ttl_s() -> float:
    return float(_env_int("HERMES_RO_POOL_IDLE_S", _IDLE_TTL_DEFAULT, 5))


class _PooledHandle:
    """One read-only ``SessionDB`` plus its bookkeeping (identity, idle stamp)."""

    __slots__ = ("db", "identity", "last_used")

    def __init__(self, db, identity):
        self.db = db
        self.identity = identity
        self.last_used = time.monotonic()


class _PathPool:
    """LIFO pool for one canonical path; guarded by its own lock (no global lock
    on checkout — profile pools never contend with each other)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.idle: list[_PooledHandle] = []  # LIFO: append/pop from the end
        self.live = 0                        # idle + checked out, for the per-path ceiling


_lock = threading.Lock()
_pools: dict[str, _PathPool] = {}
_process_live = 0


def _canonical(db_path) -> str:
    try:
        return str(Path(db_path).resolve())
    except OSError:
        return str(db_path)


def _file_identity(db_path) -> Optional[tuple]:
    try:
        stat = os.stat(db_path)
    except OSError:
        return None
    return (stat.st_dev, stat.st_ino)


def _open_handle(db_path) -> _PooledHandle:
    """Open one read-only attach. Raises whatever ``SessionDB`` raises (callers
    already treat an unavailable store as 'no fields')."""
    from hermes_state import SessionDB
    identity = _file_identity(db_path)
    db = SessionDB(db_path=Path(db_path), read_only=True)
    return _PooledHandle(db, identity)


def _close_quietly(handle: _PooledHandle) -> None:
    global _process_live
    try:
        handle.db.close()
    except Exception:  # pragma: no cover - a close failure must not break checkout
        logger.debug("read-cache handle close failed", exc_info=True)
    with _lock:
        _process_live = max(0, _process_live - 1)


def _reap_expired(pool: _PathPool) -> None:
    """Close idle handles past the TTL (caller holds pool.lock)."""
    now = time.monotonic()
    still: list[_PooledHandle] = []
    while pool.idle:
        handle = pool.idle.pop()
        if now - handle.last_used <= _idle_ttl_s():
            still.append(handle)
        else:
            pool.live -= 1
            _close_quietly(handle)
    # preserve LIFO order for the survivors
    still.reverse()
    pool.idle = still


@contextmanager
def pooled_read_only_db(db_path):
    """Yield a read-only ``SessionDB`` for *db_path*, reused across calls.

    Pool hit: no open, no pragma, no FTS probe — the queries run on a warm
    connection with a warm statement cache. At the per-path ceiling the caller
    gets a transient attach (open + close around the block), never a wait.
    A replaced file (identity change) recycles the stale handle first.
    """
    global _process_live
    path = _canonical(db_path)
    with _lock:
        pool = _pools.get(path)
        if pool is None:
            pool = _pools[path] = _PathPool()

    transient: Optional[_PooledHandle] = None
    handle: Optional[_PooledHandle] = None
    reserved = False
    def _alive(handle: _PooledHandle) -> bool:
        """Cheap liveness probe: an out-of-band close (``close_all_under`` during a profile
        delete, the test suite's leak sweep) leaves ``_conn = None``; detecting it here
        recycles the handle instead of handing the roster a closed store."""
        return getattr(handle.db, "_conn", None) is not None

    with pool.lock:
        _reap_expired(pool)
        while pool.idle:
            handle = pool.idle.pop()
            if _alive(handle) and _file_identity(path) == handle.identity:
                break
            # Replaced file (detached inode) or closed-out-from-under-us handle: retire it.
            pool.live -= 1
            _close_quietly(handle)
            handle = None
        if handle is not None:
            handle.last_used = time.monotonic()
        elif pool.live < _per_path_max() and _process_live < _process_max():
            # Reserve the slot before the open (a failed open must not leak it).
            pool.live += 1
            reserved = True
            with _lock:
                _process_live += 1
    # Opens run OUTSIDE pool.lock: connect + pragmas are blocking IO and must never
    # stall a concurrent checkout on the same path.
    if handle is None and reserved:
        try:
            handle = _open_handle(path)
        except BaseException:
            with pool.lock:
                pool.live -= 1
            with _lock:
                _process_live = max(0, _process_live - 1)
            raise
    elif handle is None:
        # Ceiling reached: transient attach, the pre-pool behaviour — never a wait.
        transient = _open_handle(path)
        handle = transient
    try:
        yield handle.db
    finally:
        if transient is not None:
            _close_quietly(transient)
        else:
            with pool.lock:
                handle.last_used = time.monotonic()
                pool.idle.append(handle)


def close_all() -> None:
    """Close every pooled handle (profile teardown, process exit). Test seams use
    this to isolate suites; production calls it from atexit."""
    with _lock:
        pools = list(_pools.values())
        _pools.clear()
    for pool in pools:
        with pool.lock:
            handles, pool.idle = pool.idle, []
            pool.live = 0
        for handle in handles:
            _close_quietly(handle)


atexit.register(close_all)

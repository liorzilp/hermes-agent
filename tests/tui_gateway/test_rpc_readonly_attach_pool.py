"""The roster poll's read-only ``state.db`` attach is POOLED, not one per request.

RED (pre-pool, 2026-11-19): every invalidated roster read opened a fresh
``SessionDB(read_only=True)`` — connect + pragmas + FTS probe SELECTs + a cold
statement cache per sweep. Under a writing fleet the store moves every sweep, so
the 5 s roster poll per connection re-attached a fresh connection each time; the
native stall samples showed the tui-rpc worker threads deep in statement PREPARE
(``resolveExprStep``/``sqlite3ExprDeleteNN``), the signature of empty statement
caches.

GREEN: the repeated poll reuses one pooled read-only handle per path; the
``sqlite3.connect`` count for N repeated roster reads is ~1 (the pool), not ~N
(the calls). A burst past the per-path ceiling falls back to a transient attach
(open + close), never a wait.
"""
from __future__ import annotations

import sqlite3

import pytest

import tui_gateway.server as srv
import hermes_state_readcache
from hermes_state import SessionDB
from tui_gateway import profile_roster_cache as cache


@pytest.fixture(autouse=True)
def _clean_pool_and_memo():
    cache.invalidate()
    hermes_state_readcache.close_all()
    yield
    hermes_state_readcache.close_all()
    cache.invalidate()


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "profiles" / "bob").mkdir(parents=True)
    return tmp_path


def _seed(profile_dir, session_id: str, title: str, text: str = "hello") -> None:
    db = SessionDB(db_path=profile_dir / "state.db")
    try:
        db.create_session(session_id=session_id, source="cli")
        db.set_session_title(session_id, title)
        db.append_message(session_id=session_id, role="user", content=text)
    finally:
        db.close()


def _row(name):
    rows = srv._methods["profiles.list"](1, {})["result"]["profiles"]
    return next(p for p in rows if p["name"] == name)


class _ConnectCounter:
    """Wrap ``sqlite3.connect`` process-wide, counting opens."""

    def __init__(self, monkeypatch):
        self.count = 0
        self._real = sqlite3.connect
        monkeypatch.setattr(sqlite3, "connect", self._connect)

    def _connect(self, *args, **kwargs):
        self.count += 1
        return self._real(*args, **kwargs)


def test_repeated_roster_polls_reuse_one_readonly_connection(home, monkeypatch):
    """N invalidated roster reads -> ~1 sqlite3.connect, not N (the pre-pool behaviour
    opened a fresh read-only attach per sweep: this is the RED discriminator)."""
    bob = home / "profiles" / "bob"
    _seed(bob, "20260920_000001_a", "first chat")
    # A warm writable handle the invalidation writes ride on: opened BEFORE counting
    # starts so its connect never lands in the window.
    writer = SessionDB(db_path=bob / "state.db")
    counter = _ConnectCounter(monkeypatch)

    for i in range(6):
        # Move the store so the roster memo (mtime/size signature) is invalidated —
        # the busy-fleet condition that made every poll a fresh attach.
        writer.append_message(session_id="20260920_000001_a", role="assistant",
                              content=f"reply {i}")
        row = _row("bob")
        assert row["last_session"]["title"] == "first chat"

    writer.close()
    # GREEN: the pooled read-only attach opens once; every later invalidated poll
    # reuses it. (Pre-pool: 6 polls -> 6 connects.)
    assert counter.count <= 1, (
        f"repeated roster polls opened {counter.count} connections; the read-only "
        "attach pool is not reusing handles")


def test_transient_fallback_past_the_per_path_ceiling(home, monkeypatch):
    """Past the per-path ceiling a checkout is a transient attach (open + close),
    never a wait — concurrent polls keep working and never queue."""
    bob = home / "profiles" / "bob"
    _seed(bob, "20260920_000001_a", "first chat")
    monkeypatch.setenv("HERMES_RO_POOL_PER_PATH", "1")
    outer = None
    with hermes_state_readcache.pooled_read_only_db(bob / "state.db") as db1:
        outer = db1.list_sessions_rich(source=None, limit=5, compact_rows=True)
        pool = hermes_state_readcache._pools[str((bob / "state.db").resolve())]
        assert pool.live == 1, "the outer checkout holds the one pooled slot"
        with hermes_state_readcache.pooled_read_only_db(bob / "state.db") as db2:
            inner = db2.list_sessions_rich(source=None, limit=5, compact_rows=True)
            assert pool.live == 1, "the inner checkout is transient and takes no slot"
    assert outer and inner


def test_a_replaced_store_file_recycles_the_pooled_handle(home):
    """A replaced state.db (backup restore) must not be read through a detached
    inode: the identity check retires the stale handle and opens the new file."""
    bob = home / "profiles" / "bob"
    _seed(bob, "20260920_000001_a", "first chat")
    with hermes_state_readcache.pooled_read_only_db(bob / "state.db") as db:
        assert db.get_session("20260920_000001_a") is not None

    # Replace the file out-of-band (new inode), then seed a different session.
    (bob / "state.db").unlink()
    import os
    import time
    time.sleep(0.01)
    _seed(bob, "20260920_000002_b", "second chat")

    with hermes_state_readcache.pooled_read_only_db(bob / "state.db") as db:
        assert db.get_session("20260920_000001_a") is None
        assert db.get_session("20260920_000002_b") is not None
    assert os.path.exists(bob / "state.db")


def test_an_idle_handle_past_the_ttl_is_reaped(home, monkeypatch):
    """An idle pooled handle is closed at the next checkout once past the TTL, so a
    profile that goes quiet releases its descriptor."""
    bob = home / "profiles" / "bob"
    _seed(bob, "20260920_000001_a", "first chat")
    monkeypatch.setenv("HERMES_RO_POOL_IDLE_S", "5")
    with hermes_state_readcache.pooled_read_only_db(bob / "state.db") as db:
        assert db.get_session("20260920_000001_a") is not None
    pool = hermes_state_readcache._pools[str((bob / "state.db").resolve())]
    assert pool.idle, "the handle should be pooled after checkout"

    # Age the idle stamp past the TTL without sleeping: rewind the clock.
    stale = pool.idle[-1]
    stale.last_used -= 3600.0
    with hermes_state_readcache.pooled_read_only_db(bob / "state.db") as db:
        assert db.get_session("20260920_000001_a") is not None
    # The aged handle was reaped and a fresh one took its place.
    assert pool.idle and pool.idle[-1] is not stale

"""The assembled SQLite backend: handles bound to one profile, one registry holder per file, read-only assemblies,
sweep recovery, error translation and the executor behind the awaitable form."""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import os
import shutil
import sqlite3
import threading

import pytest

from persistence import (
    CorruptStoreError, MalformedSchema, PermanentStoreError, ProfileScope, SearchIndexCorrupt, StoreContention,
    StoreQuarantined, StoreReplaced, StoreUnavailable, TransientStoreError,
)
import persistence_assembly
from persistence.sqlite import SQLiteBackend, translated
from persistence.sqlite import _registry
from hermes_constants import get_hermes_home
from persistence.sqlite._state.errors import StateDbCorruptError, StateDbReplacedError
from tests.persistence_sqlite.conftest import store_for


def test_a_profile_the_backend_holds_no_store_for_is_refused(backend):
    foreign = ProfileScope(profile_dir="/contract-homes/elsewhere", name="elsewhere")
    with pytest.raises(ValueError):
        backend.open(foreign)
    assert _registry.stats()["live_generations"] == 0


@pytest.fixture(scope="module")
def process_cached_handle_from_an_earlier_file(tmp_path_factory):
    """One process-cached store handle planted the way an earlier file in this process
    leaves one behind: its session flows opened a home's state.db through the
    per-profile process caches (the recovery cache and the assembly's shared backends),
    which hold the handle for the process lifetime by design. Module scope plants it
    before this module's per-test registry reset, exactly as cross-file state arrives --
    after the file that opened it, before the test that must not see it. The home is a
    module-private temporary directory (not the session sandbox), so the simulation
    writes nothing outside its own containment; the module-end teardown unwinds the
    process-cache entry and removes the home so the simulation itself leaves no residue
    for later files (the reset the cure adds is what must do the hiding, not absence)."""
    home = tmp_path_factory.mktemp("leftover-process-cache-home")
    handle = persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=home))
    handle.state_meta.set("k", "left")  # the touch that mints the generation
    yield handle
    handle.close()
    shutil.rmtree(home, ignore_errors=True)


def test_a_process_cached_handle_an_earlier_file_left_never_reaches_a_test(
        process_cached_handle_from_an_earlier_file):
    # The publish-reconcile interaction: the gateway guard suite's four session flows
    # each left one live generation, and this file's first test asserted a global zero.
    # The suite's per-test reset owns the cure; the census assertion itself stands.
    assert _registry.stats()["live_generations"] == 0


def test_opening_a_handle_touches_no_file(backend, scope_a):
    store = backend.open(scope_a)
    assert store.scope == scope_a and store.store_path == store_for(scope_a)
    assert not store_for(scope_a).exists()
    assert _registry.stats()["live_generations"] == 0


def test_verbs_take_no_scope(backend, scope_a):
    store = backend.open(scope_a)
    for repository in (store.state_meta, store.health):
        for name, verb in inspect.getmembers(repository, inspect.ismethod):
            if not name.startswith("_"):
                assert "scope" not in inspect.signature(verb).parameters, name


def test_each_profile_has_its_own_file(backend, scope_a, scope_b):
    backend.open(scope_a).state_meta.set("k", "a")
    assert store_for(scope_a).exists() and not store_for(scope_b).exists()
    row = sqlite3.connect(store_for(scope_a)).execute("SELECT value FROM state_meta WHERE key = 'k'").fetchone()
    assert row == ("a",)


def test_handles_and_backends_on_one_file_share_the_registry_holder(scope_a, scope_b, backend):
    other = SQLiteBackend({scope_a.hermes_home_key: store_for(scope_a)})
    try:
        first, second = backend.open(scope_a), backend.open(scope_a)
        first.state_meta.set("k", "1")
        other.open(scope_a).state_meta.set("k", "2")
        assert first.holder() is second.holder() is other.open(scope_a).holder()
        assert _registry.stats() == {"live_generations": 1, "retired_generations": 0, "total_refcounts": 2}
        assert second.state_meta.get("k") == "2"
    finally:
        other.close()
    assert _registry.stats()["total_refcounts"] == 1
    backend.close()
    assert _registry.stats() == {"live_generations": 0, "retired_generations": 0, "total_refcounts": 0}


def test_reopen_drops_the_reference_and_keeps_the_data(backend, scope_a):
    store = backend.open(scope_a)
    store.state_meta.set("k", "kept")
    backend.reopen()
    assert _registry.stats()["live_generations"] == 0
    assert store.state_meta.get("k") == "kept"


def test_a_swept_holder_is_acquired_again(backend, scope_a):
    store = backend.open(scope_a)
    store.state_meta.set("k", "before")
    swept = store.holder()
    assert _registry.close_all_under(store_for(scope_a).parent) == 1
    store.state_meta.set("k", "after")
    assert store.holder() is not swept
    assert store.state_meta.get("k") == "after"


@pytest.mark.platforms("posix")
def test_a_handle_opened_after_its_file_is_replaced_writes_the_replacement_while_older_handles_stay_fenced(backend, scope_a):
    old = backend.open(scope_a)
    old.state_meta.set("k", "original")
    path = store_for(scope_a)
    copy = path.with_name("replacement.db")
    shutil.copyfile(path, copy)
    os.replace(copy, path)
    new = backend.open(scope_a)
    new.state_meta.set("k", "new")
    assert new.state_meta.get("k") == "new"
    with pytest.raises(StoreReplaced):
        old.state_meta.set("k", "old")
    assert sqlite3.connect(path).execute("SELECT value FROM state_meta WHERE key = 'k'").fetchone() == ("new",)
    backend.close()
    assert _registry.stats() == {"live_generations": 0, "retired_generations": 0, "total_refcounts": 0}


@pytest.mark.parametrize("read_only", [False, True])
def test_a_store_opens_with_its_own_profiles_database_settings_whichever_profile_the_caller_runs_as(backend, scope_a, read_only):
    (get_hermes_home() / "config.yaml").write_text("database:\n  synchronous: OFF\n  cache_size: -1111\n")
    (store_for(scope_a).parent / "config.yaml").write_text("database:\n  synchronous: EXTRA\n  cache_size: -2222\n")
    backend.open(scope_a).state_meta.set("k", "v")
    if read_only:
        backend.close()
        backend = SQLiteBackend({scope_a.hermes_home_key: store_for(scope_a)}, read_only=True)
    try:
        conn = backend.open(scope_a).holder()._conn
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 3
        assert conn.execute("PRAGMA cache_size").fetchone()[0] == -2222
    finally:
        backend.close()


def test_a_store_in_a_folder_without_its_own_settings_opens_without_setting_the_folder_up_as_a_home(backend, scope_a):
    folder = store_for(scope_a).parent
    before = set(os.listdir(folder))
    backend.open(scope_a).state_meta.set("k", "v")
    backend.close()
    added = set(os.listdir(folder)) - before
    assert not added & {"sessions", "cron", "logs", "memories", "skills", "SOUL.md"}, sorted(added)


def test_close_refuses_further_use(backend, scope_a):
    store = backend.open(scope_a)
    store.state_meta.set("k", "v")
    backend.close()
    with pytest.raises(RuntimeError):
        store.state_meta.get("k")
    with pytest.raises(RuntimeError):
        backend.open(scope_a)


def test_read_only_backend_reads_refuses_writes_and_never_creates(backend, scope_a, scope_b):
    backend.open(scope_a).state_meta.set("k", "v")
    backend.close()
    reader = SQLiteBackend({s.hermes_home_key: store_for(s) for s in (scope_a, scope_b)}, read_only=True)
    try:
        store_a = reader.open(scope_a)
        assert store_a.read_only and store_a.state_meta.get("k") == "v"
        with pytest.raises(PermanentStoreError):
            store_a.state_meta.set("k", "w")
        assert store_a.state_meta.get("k") == "v"
        with pytest.raises(StoreUnavailable):
            reader.open(scope_b).state_meta.get("k")
        assert not store_for(scope_b).exists()
        assert _registry.stats()["live_generations"] == 0
    finally:
        reader.close()


def test_list_prefix_answers_the_store_range_rows_in_key_order(backend, scope_a):
    # M2's LIKE->range conversion (80b3e0e619): the prefix door is the half-open BINARY key range
    # key >= prefix AND key < prefix_upper_bound(prefix), so matching is case-SENSITIVE -- 'LOOP:x'
    # is stored but no longer answers 'loop:' (the retired ASCII case-fold matched it) -- and the
    # rows answer in the store's BINARY key order, the PRIMARY KEY order the range seeks, not the
    # order they were stored: 'loop:a' before 'loop:b' although 'loop:b' was stored first.
    repository = backend.open(scope_a).state_meta
    for key in ("loop:b", "LOOP:x", "loop:a", "loopy"):
        repository.set(key, key.upper())
    repository.set("loop:b", "again")
    assert repository.get("LOOP:x") == "LOOP:X"
    assert [(entry.key, entry.value) for entry in repository.list_prefix("loop:")] == [
        ("loop:a", "LOOP:A"), ("loop:b", "again")]


@pytest.mark.parametrize(("raised", "expected"), [
    (StateDbReplacedError("replaced"), StoreReplaced),
    (StateDbCorruptError("corrupt"), StoreQuarantined),
    (sqlite3.OperationalError("database is locked"), StoreContention),
    (sqlite3.OperationalError("attempt to write a readonly database"), PermanentStoreError),
    (sqlite3.OperationalError("unable to open database file"), StoreUnavailable),
    (sqlite3.OperationalError("disk I/O error"), TransientStoreError),
    (sqlite3.DatabaseError("fts5: corruption found reading blob 7 from table \"messages_fts\""), SearchIndexCorrupt),
    (sqlite3.DatabaseError("malformed database schema (idx_sessions) - near \"x\": syntax error"), MalformedSchema),
    (sqlite3.DatabaseError("database disk image is malformed"), CorruptStoreError),
])
def test_store_errors_cross_the_boundary_typed(raised, expected):
    with pytest.raises(expected) as caught:
        with translated():
            raise raised
    # CONTRACT: each SQLite failure crosses as its own contract class, not a parent: a lost branch falls to a wider one.
    assert type(caught.value) is expected
    assert caught.value.__cause__ is raised


def test_value_errors_pass_through_untranslated():
    with pytest.raises(ValueError) as caught:
        with translated():
            raise ValueError("bad input")
    assert type(caught.value) is ValueError


_marker: contextvars.ContextVar[str] = contextvars.ContextVar("marker", default="unset")


def test_awaitable_form_runs_on_the_backend_executor_with_the_callers_context(backend, scope_a, monkeypatch):
    store = backend.open(scope_a)
    store.state_meta.set("k", "v")
    holder, seen = store.holder(), []
    real_get_meta = holder.get_meta

    def get_meta(key):
        seen.append((threading.current_thread().name, threading.get_ident(), _marker.get()))
        return real_get_meta(key)

    monkeypatch.setattr(holder, "get_meta", get_meta)

    async def call():
        _marker.set("caller")
        return threading.get_ident(), await store.aio.state_meta.get("k")

    loop_thread, value = asyncio.run(call())
    [(name, ident, marker)] = seen
    assert name.startswith("hermes-sqlite-store") and ident != loop_thread
    assert (marker, value) == ("caller", "v")
    assert _marker.get() == "unset"


def test_awaitable_form_returns_the_verbs_exception(backend, scope_a):
    backend.open(scope_a).state_meta.set("k", "v")
    backend.close()
    reader = SQLiteBackend({scope_a.hermes_home_key: store_for(scope_a)}, read_only=True)
    try:
        store = reader.open(scope_a)
        with pytest.raises(ValueError):
            asyncio.run(store.aio.state_meta.get(""))
        with pytest.raises(PermanentStoreError) as refused:
            asyncio.run(store.aio.state_meta.set("k", "w"))
        assert isinstance(refused.value.__cause__, sqlite3.OperationalError)
    finally:
        reader.close()


def test_awaitable_calls_share_one_bounded_pool(backend, scope_a, monkeypatch):
    store = backend.open(scope_a)
    store.state_meta.set("k", "v")
    holder, names = store.holder(), set()
    real_get_meta = holder.get_meta

    def get_meta(key):
        names.add(threading.current_thread().name)
        return real_get_meta(key)

    monkeypatch.setattr(holder, "get_meta", get_meta)

    async def burst():
        return await asyncio.gather(*(store.aio.state_meta.get("k") for _ in range(64)))

    assert asyncio.run(burst()) == ["v"] * 64
    assert names and all(name.startswith("hermes-sqlite-store") for name in names)
    assert len(names) <= min(32, (os.cpu_count() or 1) + 4)

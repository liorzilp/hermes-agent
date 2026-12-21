"""Guest ledger connections must inherit the configured database.synchronous.

apply_durability_barriers() is the guest-connection entry point (secondary
state.db users that must NOT touch journal mode). The configured
``database.synchronous`` level normally rides on apply_database_pragmas()
during the owner's journal-mode setup — a path guests deliberately skip — so
the guest entry point applies it directly.
"""

import sqlite3

import pytest

from sqlite_support import apply_durability_barriers


def _config(monkeypatch, database_section):
    import hermes_cli.config as config_mod

    cfg = {"database": database_section}
    monkeypatch.setattr(config_mod, "load_config_readonly", lambda *a, **k: cfg)
    return cfg


def test_guest_barriers_apply_configured_synchronous(monkeypatch, tmp_path):
    _config(monkeypatch, {"synchronous": "FULL"})
    conn = sqlite3.connect(tmp_path / "state.db")
    try:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA synchronous=1")
        apply_durability_barriers(conn)
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2
        # And the journal mode was NOT touched — that is the whole contract.
        assert (
            str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            == "delete"
        )
    finally:
        conn.close()


@pytest.mark.platforms("linux")
def test_guest_barriers_leave_synchronous_alone_when_unset(monkeypatch, tmp_path):
    """Unset config means no write: a guest's chosen level stays (off Darwin)."""
    _config(monkeypatch, {})
    conn = sqlite3.connect(tmp_path / "state.db")
    try:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA synchronous=1")
        apply_durability_barriers(conn)
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
    finally:
        conn.close()


@pytest.mark.platforms("macos")
def test_guest_barriers_enforce_the_darwin_floor_when_unset(monkeypatch, tmp_path):
    """On Darwin the barrier, not the config, owns the level when unset.

    apply_durability_barriers() re-applies the macOS write barriers, and
    synchronous=FULL is the btree-page protection of #64355 - the same floor
    _apply_synchronous_pragma() enforces for configured values on the owner
    path (see TestMacOSFloor: raising above FULL is allowed, lowering below
    it is refused). A guest that walked in at NORMAL is raised to the floor,
    not left below it: the guest ledger writes to the same state.db whose
    launchd-shutdown guarantees the barriers exist for.
    """
    _config(monkeypatch, {})
    conn = sqlite3.connect(tmp_path / "state.db")
    try:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA synchronous=1")
        apply_durability_barriers(conn)
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2
        # And the journal mode was NOT touched - that is the whole contract.
        assert (
            str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            == "delete"
        )
    finally:
        conn.close()


def test_guest_barriers_survive_config_failure(monkeypatch, tmp_path):
    import hermes_cli.config as config_mod

    def _boom(*a, **k):
        raise RuntimeError("config unavailable")

    monkeypatch.setattr(config_mod, "load_config_readonly", _boom)
    conn = sqlite3.connect(tmp_path / "state.db")
    try:
        conn.execute("PRAGMA journal_mode=DELETE")
        # Must not raise; best-effort like every other pragma path.
        apply_durability_barriers(conn)
    finally:
        conn.close()

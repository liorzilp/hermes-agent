"""``list_meta_prefix`` is an indexed range scan, not a LIKE scan (2026-11-19).

``state_meta.key`` is a TEXT PRIMARY KEY under BINARY collation. A
``key LIKE 'prefix%'`` can never index-seek it — it plans as a full COVERING-INDEX
SCAN, which measured ~22 ms per pass on the 90k-row store while the idle gates,
the heartbeat watch restore and the loop watchers all probe on this cadence (the
residual of the fix-#1 family; the same conversion as upstream #156962's
``key_prefix_range``). The half-open range ``key >= ? AND key < ?`` plans as a
SEARCH and returns the identical key set.

RED (pre-fix): the plan says ``SCAN state_meta USING COVERING INDEX``.
GREEN: the plan says ``SEARCH state_meta … (key>? AND key<?)``.
"""
from __future__ import annotations

import pytest

from hermes_state import SessionDB, _prefix_upper_bound


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    handle = SessionDB(db_path=tmp_path / "state.db")
    yield handle
    handle.close()


def _plan(db, sql, params):
    with db._read_ctx() as conn:
        rows = conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    return " | ".join(str(r[3]) for r in rows)


def test_the_prefix_probe_plans_as_an_index_search(db):
    """EXPLAIN QUERY PLAN must show SEARCH (index seek), never a SCAN."""
    plan = _plan(db, "SELECT key, value FROM state_meta WHERE key >= ? AND key < ?",
                 ("heartbeat:", "heartbeat;"))
    assert "SEARCH state_meta" in plan, plan
    assert "SCAN state_meta" not in plan, plan


def test_the_legacy_like_probe_plans_as_a_full_scan(db):
    """The pre-fix shape this change retires: a LIKE over a BINARY primary key can
    never index-seek. Kept as the RED discriminator's documentation — the LIKE plan
    is the SCAN the store must not ship."""
    plan = _plan(db, "SELECT key, value FROM state_meta WHERE key LIKE ? ESCAPE '\\'",
                 ("heartbeat:%",))
    assert "SCAN state_meta" in plan, plan


def test_range_results_equal_the_literal_prefix_match(db):
    """The range returns exactly the keys starting with ``prefix`` — including keys
    whose bodies carry LIKE wildcards (the old escape handling's reason to exist)."""
    keys = [
        "heartbeat:20260920_000001_a", "heartbeat:with%percent", "heartbeat:with_under_score",
        "heartbeat:x" * 3, "heartbeat:", "heartbeat:;", "heartbeatz:other-namespace",
        "loop:20260920_000002_b", "unrelated:key",
    ]
    for key in keys:
        db.set_meta(key, "v:" + key)
    got = db.list_meta_prefix("heartbeat:")
    expected = sorted(k for k in keys if k.startswith("heartbeat:"))
    assert sorted(k for k, _v in got) == expected
    # Values ride along, and the empty prefix is a fast empty list.
    assert dict(got)["heartbeat:with%percent"] == "v:heartbeat:with%percent"
    assert db.list_meta_prefix("") == []


def test_prefix_upper_bound_arithmetic():
    """The exclusive upper bound: a storable string strictly above every ``prefix*`` key."""
    assert _prefix_upper_bound("heartbeat:") == "heartbeat;"
    assert _prefix_upper_bound("loop:\x7f") == "loop:\x80"
    # The max-BMP tail is NOT exhausted: incrementing it stays tight (and storable).
    tight = _prefix_upper_bound("a\uffff")
    assert tight == "a" + chr(0x10000), tight
    # An exhausted \\U0010FFFF tail strips to the previous character; an all-max prefix
    # has no storable upper bound at all (open-ended range).
    assert _prefix_upper_bound("a\U0010FFFF") == "b"
    assert _prefix_upper_bound("\U0010FFFF") is None
    # The bound never lands inside the surrogate gap (unstoreable chars).
    for bound in (_tight_or_none(p) for p in ("x\uffff", "x\U0010FFFF", "x\U0010FFFF\U0010FFFF")):
        assert bound is None or all(not (0xD800 <= ord(c) <= 0xDFFF) for c in bound)


def _tight_or_none(prefix):
    from hermes_state import _prefix_upper_bound
    return _prefix_upper_bound(prefix)

"""``list_meta_prefix`` is an indexed range scan, not a LIKE scan (2026-11-19; rebuilt
for the persistence-interface tree 2026-12-10).

``state_meta.key`` is a TEXT PRIMARY KEY under BINARY collation. A
``key LIKE 'prefix%'`` can never index-seek it — it plans as a full COVERING-INDEX
SCAN, which measured ~22 ms per pass on the 90k-row store while the idle gates,
the heartbeat watch restore and the loop watchers all probe on this cadence (the
residual of the fix-#1 family; the same conversion as upstream #156962's
``key_prefix_range``). The half-open range ``key >= ? AND key < ?`` plans as a
SEARCH and returns the identical key set.

RED (pre-conversion): the plan says ``SCAN state_meta USING COVERING INDEX`` — the
shipped door runs the LIKE form, so the SEARCH assertion below fails on the
captured SQL: the recorded refusal this probe is named for. GREEN (post-conversion):
the plan says ``SEARCH state_meta … (key>? AND key<?)``.

The M1 law (E1): the prefix probe keeps its EXPLAIN QUERY PLAN SEARCH plan —
asserted against the live store, not assumed. This probe captures the exact SELECT
the shipped implementation runs (the store holder's read door) and EXPLAIN QUERY
PLANs THAT statement, so the assertion binds the implementation's own bytes, never
a hand-written lookalike.
"""
from __future__ import annotations

import pytest

from tests.fixtures.storage_holder import raw_holder


@pytest.fixture
def store(tmp_path):
    from persistence_assembly import open_persistence, profile_scope
    handle = open_persistence(profile_scope(home=tmp_path))
    yield handle
    handle.close()


@pytest.fixture
def prefix_reads(monkeypatch, store):
    """Capture the exact SELECTs the state_meta prefix door runs (the store holder's
    read choke point), then leave them for EXPLAIN against the same live store."""
    from persistence.sqlite._holder import StoreHolder
    reads: list[tuple[str, tuple]] = []
    real = StoreHolder._read_all

    def spying(self, sql, params=()):
        if 'FROM state_meta' in sql and sql.lstrip().upper().startswith('SELECT'):
            reads.append((sql, tuple(params)))
        return real(self, sql, params)
    monkeypatch.setattr(StoreHolder, '_read_all', spying)
    return reads


def _plan(store, sql, params):
    with raw_holder(store)._read_ctx() as conn:
        rows = conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    return " | ".join(str(r[3]) for r in rows)


def test_the_prefix_probe_plans_as_an_index_search(store, prefix_reads):
    """EXPLAIN QUERY PLAN of the statement the shipped prefix door runs must show
    SEARCH (index seek), never a SCAN."""
    store.state_meta.list_prefix("heartbeat:")
    assert prefix_reads, 'the prefix door ran no state_meta SELECT to assert over'
    for sql, params in prefix_reads:
        plan = _plan(store, sql, params)
        assert "SEARCH state_meta" in plan, plan
        assert "SCAN state_meta" not in plan, plan


def test_the_legacy_like_probe_plans_as_a_full_scan(store):
    """The pre-fix shape this change retires: a LIKE over a BINARY primary key can
    never index-seek. Kept as the RED discriminator's documentation — the LIKE plan
    is the SCAN the store must not ship as its prefix door."""
    plan = _plan(store, "SELECT key, value FROM state_meta WHERE key LIKE ? ESCAPE '\\\\'",
                 ("heartbeat:%",))
    assert "SCAN state_meta" in plan, plan


def test_range_results_equal_the_literal_prefix_match(store):
    """The range returns exactly the keys starting with ``prefix`` — including keys
    whose bodies carry LIKE wildcards (the old escape handling's reason to exist).
    The empty prefix is refused before any store access: a bounded read, never an
    enumeration."""
    keys = [
        "heartbeat:20260920_000001_a", "heartbeat:with%percent", "heartbeat:with_under_score",
        "heartbeat:x" * 3, "heartbeat:", "heartbeat:;", "heartbeatz:other-namespace",
        "loop:20260920_000002_b", "unrelated:key",
    ]
    for key in keys:
        store.state_meta.set(key, "v:" + key)
    got = [(entry.key, entry.value) for entry in store.state_meta.list_prefix("heartbeat:")]
    expected = sorted((key, "v:" + key) for key in keys if key.startswith("heartbeat:"))
    assert sorted(got) == expected
    # Values ride along, and the empty prefix never enumerates the table.
    with pytest.raises(ValueError):
        store.state_meta.list_prefix("")

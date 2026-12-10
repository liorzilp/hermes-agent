"""``prefix_upper_bound`` arithmetic: the exclusive bound of the prefix range (E1 M2).

The M2 LIKE→range conversion (``StoreHolder.list_meta_prefix``) halves the key space with
the bound this module's subject computes; the M1 prefix probe asserts the resulting plan is
a SEARCH, and this file pins the bound's own arithmetic — the prior art's proof, restored
for the persistence-interface tree (the 2026-11-19 snapshot's
``tests/hermes_state/test_list_meta_prefix_range_scan.py`` carried it; this tree's M1 probe
is byte-frozen, so M2's own proof lands here as a separate file).

The bound must be the TIGHTEST storable string strictly above every ``prefix*`` key under
BINARY (UTF-8 byte) order: increment the last codepoint; a ``\\uffff`` tail is exhausted, so
strip it and increment the previous character; a prefix that is all ``\\uffff`` has no
storable upper bound at all (the range is open-ended: ``key >= prefix``).
"""
from __future__ import annotations

from persistence.sqlite._state.common import prefix_upper_bound


def test_the_bound_is_the_next_storable_string():
    assert prefix_upper_bound("heartbeat:") == "heartbeat;"
    assert prefix_upper_bound("loop:\x7f") == "loop:\x80"


def test_the_max_bmp_tail_is_not_stripped():
    """The max-BMP tail is NOT exhausted: incrementing it stays tight (and storable)."""
    tight = prefix_upper_bound("a\uffff")
    assert tight == "a" + chr(0x10000), tight


def test_an_exhausted_tail_strips_to_the_previous_character():
    """An exhausted ``\\U0010FFFF`` tail strips to the previous character; an all-max prefix
    has no storable upper bound at all (open-ended range)."""
    assert prefix_upper_bound("a\U0010FFFF") == "b"
    assert prefix_upper_bound("\U0010FFFF") is None

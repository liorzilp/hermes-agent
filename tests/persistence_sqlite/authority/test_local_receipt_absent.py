"""``local_receipt`` must tell provably-absent sessions from torn states.

A local session's receipt (``state_meta`` POLICY row) and its ``sessions`` row are written in
ONE transaction, so "receipt missing AND session row missing" is stable: the session was fully
deleted (a store cleanup, a concurrent client) and nothing will bring the receipt back. Callers
that keep offering work for such a session (the desktop's open-tab poll, the notification
drain's requeue, a restore tick) need the CLEAN answer — ``not_found``, which the wake drain
treats as a permanent refusal (``gateway.wake.PERMANENT_REFUSAL_REASONS``) and the clients
treat as a deleted conversation — not ``storage_unavailable``, which every caller retries
forever (observed: a renderer poll turned one half-deleted session into ~3 refusals every
5 s, indefinitely, across gateway restarts).

Receipt missing BUT session row present is the opposite: a torn state an admin can repair by
restoring the receipt, so it keeps the repairable ``storage_unavailable`` code.
"""
import pytest

from persistence.sqlite.authority._runtime_ends import begin_runtime_epoch
from tests.persistence_sqlite.housekeeping._local_session import _local_session


def _receipt(db, sid):
    from persistence.sqlite.authority._local import local_receipt
    return local_receipt(db, sid)


def _refusal(db, sid):
    from persistence.core.errors import AuthorityRefusal
    from persistence.sqlite.authority._local import local_receipt
    try:
        local_receipt(db, sid)
    except AuthorityRefusal as exc:
        return exc
    raise AssertionError('local_receipt did not refuse')


def _drop_receipt_row(db, sid):
    from persistence.sqlite.conversation._store.local import POLICY_PREFIX
    db._write_sql('DELETE FROM state_meta WHERE key=?', (POLICY_PREFIX + sid,))


def test_absent_session_refuses_not_found(backend, scope_a, tmp_path):
    """Receipt row AND session row both gone: the session is provably absent — refuse
    ``not_found`` (clean gone), never ``storage_unavailable`` (which callers retry forever)."""
    store = backend.open(scope_a)
    db = store.holder()
    sid = 'local-' + 'ee' * 16
    exc = _refusal(db, sid)
    assert exc.reason == 'not_found', (
        f'an absent session (no receipt, no row) must refuse not_found, got {exc.reason!r}')


def test_deleted_session_refuses_not_found_after_both_rows_gone(backend, scope_a, tmp_path):
    """A really-created session whose receipt AND row were deleted (the incident shape):
    same clean ``not_found``."""
    store = backend.open(scope_a)
    db = store.holder()
    epoch = begin_runtime_epoch(db, instance_id='owner')
    sid = _local_session(db, epoch, tmp_path)
    _drop_receipt_row(db, sid)
    db._write_sql('DELETE FROM sessions WHERE id=?', (sid,))
    exc = _refusal(db, sid)
    assert exc.reason == 'not_found', (
        f'a fully-deleted session must refuse not_found, got {exc.reason!r}')


def test_torn_state_keeps_storage_unavailable(backend, scope_a, tmp_path):
    """Receipt missing while the session row EXISTS: a torn state a repair could restore the
    receipt for — keep ``storage_unavailable`` so it is not mistaken for a deleted session."""
    store = backend.open(scope_a)
    db = store.holder()
    epoch = begin_runtime_epoch(db, instance_id='owner')
    sid = _local_session(db, epoch, tmp_path)
    _drop_receipt_row(db, sid)
    with db._read_ctx() as conn:
        present = conn.execute('SELECT COUNT(*) FROM sessions WHERE id=?', (sid,)).fetchone()[0]
    assert present == 1, 'fixture: the session row must still exist for the torn state'
    exc = _refusal(db, sid)
    assert exc.reason == 'storage_unavailable', (
        f'a torn state (row exists, receipt gone) must keep storage_unavailable, got {exc.reason!r}')


def test_intact_session_receipt_roundtrip_survives(backend, scope_a, tmp_path):
    """Guard: the change must not weaken the happy path — an intact receipt still decodes."""
    store = backend.open(scope_a)
    db = store.holder()
    epoch = begin_runtime_epoch(db, instance_id='owner')
    sid = _local_session(db, epoch, tmp_path)
    receipt = _receipt(db, sid)
    assert receipt['session_id'] == sid

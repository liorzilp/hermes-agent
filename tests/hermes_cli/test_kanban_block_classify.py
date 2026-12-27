"""block_task() classifies an untyped breaker block in place (#117363)."""
import os
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _time_out_once(conn, tid: str) -> None:
    kb.claim_task(conn, tid)
    kbd._set_worker_pid(conn, tid, os.getpid())
    started = int(time.time()) - 30
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET started_at = ? WHERE id = ?", (started, tid))
        conn.execute(
            "UPDATE task_runs SET started_at = ? "
            "WHERE id = (SELECT current_run_id FROM tasks WHERE id = ?)",
            (started, tid),
        )
    assert tid in kbd.enforce_max_runtime(conn, signal_fn=lambda pid, sig: None)


def test_typed_block_classifies_untyped_breaker_block(kanban_home, monkeypatch):
    """Two timeouts trip the breaker untyped; the supervisor's typed block then
    attaches the kind without a status flap, a synthetic run, or lost evidence."""
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="ceiling", assignee="worker", max_runtime_seconds=1)
        _time_out_once(conn, tid)
        assert kb.get_task(conn, tid).status == "ready"
        _time_out_once(conn, tid)
        parked = kb.get_task(conn, tid)
        assert (parked.status, parked.block_kind, parked.block_recurrences) == ("blocked", None, 0)

        assert kb.block_task(conn, tid, reason="needs a human decision", kind="needs_input") is True

        after = kb.get_task(conn, tid)
        assert (after.status, after.block_kind, after.block_recurrences) == ("blocked", "needs_input", 1)
        assert after.consecutive_failures == parked.consecutive_failures
        assert after.last_failure_error == parked.last_failure_error
        assert after.current_run_id is None
        kinds = [e.kind for e in kb.list_events(conn, tid)]
        assert (kinds.count("blocked"), kinds.count("gave_up"), kinds.count("timed_out")) == (1, 1, 2)
        assert len(kb.list_runs(conn, tid)) == 2


def test_typed_block_still_refuses_typed_or_live_blocked_cards(kanban_home, monkeypatch):
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    with kbc.connect() as conn:
        parked = kb.create_task(conn, title="parked", assignee="worker", max_runtime_seconds=1)
        _time_out_once(conn, parked)
        _time_out_once(conn, parked)
        assert kb.get_task(conn, parked).status == "blocked"
        stale_run_id = conn.execute(
            "SELECT MAX(id) FROM task_runs WHERE task_id = ?", (parked,)).fetchone()[0]
        assert stale_run_id is not None
        # A worker asserting ownership of its (ended) run cannot classify a parked card.
        assert kb.block_task(conn, parked, reason="mine", kind="needs_input",
                             expected_run_id=stale_run_id) is False
        assert kb.get_task(conn, parked).block_kind is None

        typed = kb.create_task(conn, title="typed once", assignee="worker")
        kb.claim_task(conn, typed)
        assert kb.block_task(conn, typed, reason="decision", kind="needs_input") is True
        assert kb.block_task(conn, typed, reason="again", kind="capability") is False
        assert kb.get_task(conn, typed).block_kind == "needs_input"

        live = kb.create_task(conn, title="live run", assignee="worker")
        kb.claim_task(conn, live)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (live,))
        assert kb.block_task(conn, live, reason="race", kind="needs_input") is False
        assert kb.block_task(conn, live, reason="no kind") is False
        assert kb.get_task(conn, live).block_kind is None


def test_breaker_park_reclassifies_with_prior_kind_and_counts_recurrences(kanban_home, monkeypatch):
    """A card parked by the breaker a second time still carries the old
    block_kind (the breaker does not clear it; unblock keeps it on purpose).
    The in-place path must classify it again and COUNT the same-kind
    recurrence, routing the card to triage at BLOCK_RECURRENCE_LIMIT."""
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="flappy", assignee="worker", max_runtime_seconds=1)
        _time_out_once(conn, tid)
        _time_out_once(conn, tid)
        assert kb.get_task(conn, tid).status == "blocked"

        assert kb.block_task(conn, tid, reason="auto", kind="transient") is True
        first = kb.get_task(conn, tid)
        assert (first.status, first.block_kind, first.block_recurrences) == ("blocked", "transient", 1)

        assert kb.unblock_task(conn, tid) is True
        _time_out_once(conn, tid)
        _time_out_once(conn, tid)
        parked = kb.get_task(conn, tid)
        assert (parked.status, parked.block_kind, parked.block_recurrences) == ("blocked", "transient", 1)

        assert kb.block_task(conn, tid, reason="auto again", kind="transient") is True
        after = kb.get_task(conn, tid)
        assert (after.status, after.block_kind, after.block_recurrences) == ("triage", "transient", 2)
        kinds = [e.kind for e in kb.list_events(conn, tid)]
        assert kinds.count("block_loop_detected") == 1


def test_breaker_park_with_different_kind_resets_recurrence(kanban_home, monkeypatch):
    """A different kind on the next breaker park starts a fresh run of one."""
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="flappy-two", assignee="worker", max_runtime_seconds=1)
        _time_out_once(conn, tid)
        _time_out_once(conn, tid)
        assert kb.block_task(conn, tid, reason="auto", kind="transient") is True
        assert kb.unblock_task(conn, tid) is True
        _time_out_once(conn, tid)
        _time_out_once(conn, tid)

        assert kb.block_task(conn, tid, reason="now human", kind="needs_input") is True
        after = kb.get_task(conn, tid)
        assert (after.status, after.block_kind, after.block_recurrences) == ("blocked", "needs_input", 1)


def test_classified_in_place_card_reclassifies_without_intervening_unblock(kanban_home, monkeypatch):
    """The live stuck shape: breaker park -> in-place classification whose
    rescue unblock never ran. The newest policy event is that
    ``classified_in_place`` blocked event (not ``gave_up``); block_task must
    still classify again and count the recurrence to triage."""
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="stuck", assignee="worker", max_runtime_seconds=1)
        _time_out_once(conn, tid)
        _time_out_once(conn, tid)
        assert kb.block_task(conn, tid, reason="auto", kind="transient") is True
        first = kb.get_task(conn, tid)
        assert (first.status, first.block_kind, first.block_recurrences) == ("blocked", "transient", 1)

        assert kb.block_task(conn, tid, reason="auto again", kind="transient") is True
        after = kb.get_task(conn, tid)
        assert (after.status, after.block_kind, after.block_recurrences) == ("triage", "transient", 2)
        kinds = [e.kind for e in kb.list_events(conn, tid)]
        assert kinds.count("block_loop_detected") == 1


def test_in_place_classification_is_not_retyped_by_a_different_kind(kanban_home, monkeypatch):
    """An in-place classification is a person's decision: a later block of a
    different kind on the same parked card must not overwrite it (fold 1 of
    the Claude FINAL round)."""
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="human-wait", assignee="worker", max_runtime_seconds=1)
        _time_out_once(conn, tid)
        _time_out_once(conn, tid)
        assert kb.block_task(conn, tid, reason="parked", kind="needs_input") is True
        assert kb.block_task(conn, tid, reason="retry", kind="transient") is False
        after = kb.get_task(conn, tid)
        assert (after.status, after.block_kind, after.block_recurrences) == ("blocked", "needs_input", 1)

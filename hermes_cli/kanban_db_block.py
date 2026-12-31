"""Blocking transitions (``block_task`` / ``_route_block``): running/ready -> blocked / todo / triage.

Split out of ``hermes_cli.kanban_db``; origin-resident helpers are reached
late-bound via ``_kb`` (import-cycle breaking) so monkeypatching
``kanban_db.<name>`` keeps working.
"""

from __future__ import annotations

import sqlite3
from typing import Optional

from hermes_cli.kanban_constants import VALID_BLOCK_KINDS


def block_task(
    conn: sqlite3.Connection, task_id: str, *, reason: Optional[str] = None,
    kind: Optional[str] = None, expected_run_id: Optional[int] = None,
) -> bool:
    """``running``/``ready`` -> ``blocked`` (or ``todo`` / ``triage``, see
    :func:`_route_block`). ``kind='dependency'`` with no incomplete parent is
    re-kinded to ``needs_input`` (sticky) so ``recompute_ready`` cannot
    promote it into a context-free respawn. ``transient`` still counts
    toward the loop breaker so a forever-flaky task escalates. True on any
    transition.

    An already-``blocked`` card that the failure breaker parked (its newest
    policy event is ``gave_up``, or a ``blocked`` event carrying
    ``classified_in_place`` of the SAME kind when the rescue's unblock half
    never ran, no live run) is classified in place when *kind* is supplied:
    ``block_kind``/
    ``block_recurrences`` are set and a ``blocked`` audit event is appended,
    while failure evidence and the terminal runs stay exactly as the breaker
    left them. The breaker parks cards without clearing ``block_kind`` and
    ``unblock_task`` keeps it on purpose, so a card parked a second time still
    carries its old kind: the in-place path therefore counts a same-kind
    recurrence instead of resetting it, and at ``BLOCK_RECURRENCE_LIMIT``
    routes the card to ``triage`` (``block_loop_detected``). A repeated
    same-kind classification on a card that was never unblocked still counts
    as a recurrence -- deliberate: it escalates to triage, which is a person.
    A typed block that did not come from the breaker, a different kind on an
    in-place classified card, a card with a live run, or a kind-less call on a
    blocked card are still refused.
    """
    if kind is not None and kind not in VALID_BLOCK_KINDS:
        raise ValueError(f"block kind must be one of {sorted(VALID_BLOCK_KINDS)} or None")
    with _kb.write_txn(conn):
        cur_row = conn.execute(
            "SELECT status, block_kind, block_recurrences FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()
        if cur_row is None:
            return False
        # The breaker (``_record_task_failure``) parks cards ``blocked`` with no
        # ``blocked`` event -- the policy is the supervisor's, not the kernel's
        # -- but the transition guard below only matches running/ready, so that
        # policy could never be attached later (#117363). Classify in place;
        # never re-type or flap status. A caller asserting run ownership
        # (``expected_run_id``) cannot own a parked card -- its run is over --
        # so it is refused like any stale worker. The breaker does not clear
        # ``block_kind`` and ``unblock_task`` keeps it on purpose, so a card
        # parked a second time still carries its old kind: allow the in-place
        # classification when the newest policy event is a fresh breaker park
        # (``gave_up``, any kind) or this card's own in-place classification
        # of the same kind (a recurrence, never a re-type), and count a
        # same-kind recurrence instead of resetting it so
        # BLOCK_RECURRENCE_LIMIT can route the card to triage.
        if cur_row["status"] == "blocked":
            if kind is None or expected_run_id is not None:
                return False
            prev_kind = _kb._row_get(cur_row, "block_kind")
            last = conn.execute(
                "SELECT kind, payload FROM task_events WHERE task_id = ? AND kind IN "
                "('blocked', 'block_loop_detected', 'unblocked', 'gave_up') "
                "ORDER BY id DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            # The newest policy event decides whether the card may be classified
            # again. ``gave_up`` is a fresh breaker park: any kind (a new cause)
            # is legitimate. A ``blocked`` event carrying ``classified_in_place``
            # is a card still sitting on an earlier in-place classification (the
            # rescue's unblock half never ran -- the exact live stuck shape):
            # allowed only for the SAME kind, so it counts as a recurrence and
            # can never re-type a person's classification. Anything else is a
            # typed block that did not come from the breaker: refused.
            fresh_park = last is not None and last["kind"] == "gave_up"
            on_in_place = (last is not None and last["kind"] == "blocked"
                           and bool(_kb._json_dict(_kb._row_get(last, "payload")).get("classified_in_place")))
            if prev_kind is not None and not fresh_park and not (on_in_place and kind == prev_kind):
                return False
            recurrences = (int(_kb._row_get(cur_row, "block_recurrences") or 0) + 1
                           if prev_kind == kind else 1)
            to_triage = recurrences >= _kb.BLOCK_RECURRENCE_LIMIT
            classified = conn.execute(
                "UPDATE tasks SET status = ?, block_kind = ?, block_recurrences = ? "
                "WHERE id = ? AND status = 'blocked' AND current_run_id IS NULL",
                ("triage" if to_triage else "blocked", kind, recurrences, task_id),
            ).rowcount
            if classified != 1:
                return False
            payload = {"kind": kind, "reason": reason,
                       "recurrences": recurrences, "classified_in_place": True}
            if to_triage:
                payload["limit"] = _kb.BLOCK_RECURRENCE_LIMIT
            _kb._append_event(conn, task_id,
                          "block_loop_detected" if to_triage else "blocked", payload)
            blocked_task = _kb.get_task(conn, task_id)
            run_id = None
        else:
            source_status = _kb._retry_status_for_run(conn, task_id) if cur_row["status"] == "running" else "ready"
            requested_kind = kind
            rekind_reason = None
            # ``dependency`` only waits on incomplete parents. A worker filing that
            # kind with none open would park in ``todo`` and ``recompute_ready``
            # would promote+respawn it context-free on the next tick. Re-kind to
            # ``needs_input`` so it is sticky until a human unblocks.
            if kind == "dependency" and _kb._parents_satisfied(conn, task_id):
                kind = "needs_input"
                rekind_reason = "no_open_parent"
            new_status, event_kind, set_sql, params, payload = _kb._route_block(
                kind, reason, source_status, prev_kind=_kb._row_get(cur_row, "block_kind"),
                prev_recurrences=int(_kb._row_get(cur_row, "block_recurrences") or 0),
            )
            if rekind_reason:
                payload["requested_kind"] = requested_kind
                payload["rekind_reason"] = rekind_reason
            sql = f"""
                    UPDATE tasks
                       SET status        = '{new_status}',
                           claim_lock    = NULL,
                           claim_expires = NULL,
                           worker_pid    = NULL,
                           {set_sql}
                     WHERE id = ?
                       AND status IN ('running', 'ready')
                    """
            params = (*params, task_id)
            if expected_run_id is not None:
                sql += " AND current_run_id = ?"
                params = (*params, int(expected_run_id))
            if conn.execute(sql, params).rowcount != 1:
                return False
            run_id = _kb._end_or_synthesize_run(
                conn, task_id, outcome="blocked", status="blocked", summary=reason, synthesize=bool(reason),
            )
            _kb._append_event(conn, task_id, event_kind, payload, run_id=run_id)
            blocked_task = _kb.get_task(conn, task_id)
    _kb._fire_task_hook("kanban_task_blocked", blocked_task, task_id, run_id, reason=reason)
    return True


def _route_block(
    kind: Optional[str], reason: Optional[str], source_status: str, *,
    prev_kind: Optional[str], prev_recurrences: int,
) -> tuple[str, str, str, tuple, dict]:
    """``(new_status, event_kind, set_sql, params, payload)`` for :func:`block_task`.

    ``dependency`` never enters the human ``blocked`` bucket: it waits in
    ``todo`` for ``recompute_ready``, so a cron never sees a dependency-wait
    as something to "unblock". Callers that pass ``dependency`` with no
    incomplete parent are re-kinded to ``needs_input`` before this runs
    (see :func:`block_task`). Every other kind counts unblock-loop
    recurrences: block_task only fires from running/ready (AFTER an unblock
    returned the task to the pool), so a stored ``block_kind`` equal to the
    incoming one means blocked -> unblocked -> re-block for the same cause
    (un-typed None compares equal to a prior un-typed block). At
    ``BLOCK_RECURRENCE_LIMIT`` the task routes to ``triage`` for a human.
    """
    payload = {"reason": reason, "kind": kind, "source_status": source_status}
    if kind == "dependency":
        return "todo", "dependency_wait", "block_kind    = ?", (kind,), payload
    recurrences = prev_recurrences + 1 if prev_kind == kind else 1
    set_sql = "block_kind    = ?,\n                       block_recurrences = ?"
    payload = {"reason": reason, "kind": kind, "recurrences": recurrences, "source_status": source_status}
    if recurrences >= _kb.BLOCK_RECURRENCE_LIMIT:
        payload["limit"] = _kb.BLOCK_RECURRENCE_LIMIT
        return "triage", "block_loop_detected", set_sql, (kind, recurrences), payload
    return "blocked", "blocked", set_sql, (kind, recurrences), payload


# Late-bound origin namespace (see module docstring); imported LAST so this
# module is fully populated before ``kanban_db`` imports from it.
from hermes_cli import kanban_db as _kb

"""Tests for hermes_cli.kanban_diagnostics — rule-engine that produces
structured distress signals (diagnostics) for kanban tasks.

These tests exercise each rule in isolation using minimal in-memory
task/event/run fixtures (no DB) plus a few integration-style cases
that round-trip through the real kanban_db to make sure the rule
engine works on sqlite3.Row objects as well as dataclasses.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_diagnostics as kd


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _task(**overrides):
    base = {
        "id": "t_demo00",
        "title": "demo task",
        "assignee": "demo",
        "status": "ready",
        "consecutive_failures": 0,
        "last_failure_error": None,
    }
    base.update(overrides)
    return base


def _event(kind, ts=None, **payload):
    return {
        "kind": kind,
        "created_at": int(ts if ts is not None else time.time()),
        "payload": payload or None,
    }


def _run(outcome="completed", run_id=1, error=None, ended_at=None, metadata=None):
    return {
        "id": run_id,
        "outcome": outcome,
        "error": error,
        "ended_at": ended_at,
        "metadata": metadata,
    }


# ---------------------------------------------------------------------------
# Each rule — positive + negative + clearing
# ---------------------------------------------------------------------------
















def test_running_with_open_parents_fires_only_while_running():
    """A running card whose parent is not terminal is flagged; the same graph
    on a ready/todo card (the gate is holding it) and a done parent are not."""
    graph = {"parents": [{"id": "t_parent", "title": "p", "status": "todo"}], "children": []}
    diags = kd.compute_task_diagnostics(_task(status="running", started_at=100), [], [], graph=graph)
    assert [d.kind for d in diags] == ["running_with_open_parents"]
    assert diags[0].data["open_parents"] == [{"id": "t_parent", "status": "todo"}]
    assert "hermes kanban unlink t_parent t_demo00" in diags[0].actions[0].payload["command"]
    assert kd.compute_task_diagnostics(_task(status="todo"), [], [], graph=graph) == []
    done_graph = {"parents": [{"id": "t_parent", "title": "p", "status": "done"}], "children": []}
    assert kd.compute_task_diagnostics(_task(status="running"), [], [], graph=done_graph) == []


def test_stuck_in_blocked_fires_past_threshold():
    now = int(time.time())
    task = _task(status="blocked")
    events = [
        _event("blocked", ts=now - 3600 * 48, reason="needs approval"),
    ]
    diags = kd.compute_task_diagnostics(
        task, events, [], now=now,
    )
    assert len(diags) == 1
    d = diags[0]
    assert d.kind == "stuck_in_blocked"
    assert d.severity == "warning"
    assert d.data["age_hours"] >= 48








# ---------------------------------------------------------------------------
# Severity sorting
# ---------------------------------------------------------------------------




# ---------------------------------------------------------------------------
# Integration — runs through real kanban_db so sqlite.Row fields work
# ---------------------------------------------------------------------------


def test_engine_works_on_sqlite_row_objects(kanban_home):
    """Regression: the rule functions must handle sqlite3.Row (which
    supports mapping access but not attribute access and isn't a dict)
    as well as dataclass Task / plain dict. The API layer passes Row
    objects directly.
    """
    conn = kbc.connect()
    try:
        parent = kb.create_task(conn, title="p", assignee="w")
        real = kb.create_task(conn, title="r", assignee="x", created_by="w")
        with pytest.raises(kb.HallucinatedCardsError):
            kb.complete_task(
                conn, parent,
                summary="with phantom", created_cards=[real, "t_deadbeef1"],
            )
        # Pull Row objects the way the API helper does.
        row = conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (parent,),
        ).fetchone()
        events = list(conn.execute(
            "SELECT * FROM task_events WHERE task_id = ? ORDER BY id",
            (parent,),
        ).fetchall())
        runs = list(conn.execute(
            "SELECT * FROM task_runs WHERE task_id = ? ORDER BY id",
            (parent,),
        ).fetchall())
        diags = kd.compute_task_diagnostics(row, events, runs)
        assert len(diags) == 1
        assert diags[0].kind == "hallucinated_cards"
        assert "t_deadbeef1" in diags[0].data["phantom_ids"]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Error-tolerance: a broken rule shouldn't 500 the whole compute call
# ---------------------------------------------------------------------------




# ---------------------------------------------------------------------------
# stranded_in_ready
#
# Surfaces ready tasks that nobody has claimed within the threshold.
# Identity-agnostic by design: catches typo'd assignees, deleted profiles,
# down external worker pools, and misconfigured dispatchers in one rule.
# ---------------------------------------------------------------------------


def test_stranded_in_ready_fires_when_age_exceeds_threshold():
    """Default threshold = 30 min. A ready task promoted 45 min ago
    with no claim should fire as a warning."""
    now = 100_000
    task = _task(status="ready", assignee="demo", claim_lock=None)
    # 45 min = 2700s, threshold = 1800s.
    events = [_event("created", ts=now - 45 * 60)]
    diags = kd.compute_task_diagnostics(task, events, [], now=now)
    stranded = [d for d in diags if d.kind == "stranded_in_ready"]
    assert len(stranded) == 1
    assert stranded[0].severity == "warning"
    assert stranded[0].data["age_seconds"] == 45 * 60
    assert stranded[0].data["assignee"] == "demo"




# ---------------------------------------------------------------------------
# triage_aux_unavailable rule — auto-decompose aware
# ---------------------------------------------------------------------------


def _triage_task():
    return _task(id="t_triage1", status="triage")








def test_severity_at_or_above_uses_threshold_semantics():
    assert kd.severity_at_or_above("warning", "warning") is True
    assert kd.severity_at_or_above("error", "warning") is True
    assert kd.severity_at_or_above("critical", "warning") is True
    assert kd.severity_at_or_above("critical", "error") is True
    assert kd.severity_at_or_above("warning", "error") is False
    assert kd.severity_at_or_above("error", "critical") is False
    assert kd.severity_at_or_above("mystery", "warning") is False
    assert kd.severity_at_or_above("warning", None) is True


# ---------------------------------------------------------------------------
# respawn-guard verdict awareness in _rule_stranded_in_ready (#165337)
#
# The dispatcher records why it skipped a ready card as a ``respawn_guarded``
# event. A card the guard is holding on purpose must not be reported as
# stranded ("assignee misspelled / profile deleted / worker pool down") —
# reassigning it does not help.
# ---------------------------------------------------------------------------


def test_guarded_ready_card_reports_held_by_guard_instead_of_stranded(monkeypatch):
    """A ready card whose latest dispatcher verdict is an in-window
    ``respawn_guarded`` event (here: a rate-limit cooldown) must fire
    ``held_by_guard`` with the reason, never ``stranded_in_ready``."""
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "600")
    now = 100_000
    task = _task(status="ready", assignee="demo", claim_lock=None)
    # 6h ready — deep in the "critical" age band on the stranded scale.
    events = [
        _event("created", ts=now - 6 * 3600),
        _event("respawn_guarded", ts=now - 120, reason="rate_limit_cooldown"),
    ]
    diags = kd.compute_task_diagnostics(task, events, [], now=now)
    kinds = [d.kind for d in diags]
    assert kinds.count("held_by_guard") == 1, f"kinds: {kinds}"
    assert "stranded_in_ready" not in kinds, f"kinds: {kinds}"
    held = next(d for d in diags if d.kind == "held_by_guard")
    assert held.severity == "warning"
    assert held.data["guard_reason"] == "rate_limit_cooldown"
    assert "rate_limit_cooldown" in held.title


def test_held_by_guard_carries_reason_and_absolute_expiry():
    """The held diagnostic carries the guard reason and the absolute epoch its
    window lapses at — for ``recent_success`` the dispatcher's 1h success
    window (kanban_db_respawn_guard._RESPAWN_GUARD_SUCCESS_WINDOW) anchored to
    the COMPLETED RUN the guard measured, never to the verdict event (which
    the dispatcher re-stamps on every tick it skips the card)."""
    now = 100_000
    run_ended = now - 1800  # completed 30 min ago
    guard_ts = now - 600  # verdict re-stamped 10 min ago — AFTER the run
    task = _task(status="ready", assignee="demo", claim_lock=None)
    events = [
        _event("created", ts=now - 6 * 3600),
        _event("respawn_guarded", ts=guard_ts, reason="recent_success"),
    ]
    runs = [_run(outcome="completed", run_id=1, ended_at=run_ended)]
    diags = kd.compute_task_diagnostics(task, events, runs, now=now)
    held = [d for d in diags if d.kind == "held_by_guard"]
    assert len(held) == 1, f"kinds: {[d.kind for d in diags]}"
    assert held[0].data["guard_reason"] == "recent_success"
    assert held[0].data["guard_event_ts"] == guard_ts
    # Independent literal: the dispatcher guard's success window is 3600s,
    # anchored to the run's end — NOT to the (newer) verdict event.
    assert held[0].data["guard_expires_at"] == run_ended + 3600
    assert held[0].data["guard_expires_at"] != guard_ts + 3600


def test_repeated_verdicts_do_not_extend_derived_expiry():
    """The dispatcher appends a fresh respawn_guarded verdict on every tick it
    skips a card. Re-stamping must not move the reported expiry: it is
    anchored to the run evidence, so two verdicts 10 minutes apart report the
    identical lapse time (review of #165337)."""
    now = 100_000
    run_ended = now - 1800
    task = _task(status="ready", assignee="demo", claim_lock=None)
    runs = [_run(outcome="completed", run_id=1, ended_at=run_ended)]

    def _expiry(events):
        diags = kd.compute_task_diagnostics(task, events, runs, now=now)
        held = next(d for d in diags if d.kind == "held_by_guard")
        return held.data["guard_expires_at"]

    first = _expiry([
        _event("created", ts=now - 6 * 3600),
        _event("respawn_guarded", ts=now - 1700, reason="recent_success"),
    ])
    second = _expiry([
        _event("created", ts=now - 6 * 3600),
        _event("respawn_guarded", ts=now - 1700, reason="recent_success"),
        _event("respawn_guarded", ts=now - 100, reason="recent_success"),
    ])
    assert first == second == run_ended + 3600


def test_fresh_verdict_cannot_hold_past_derived_expiry():
    """A verdict stamped RIGHT NOW cannot hold a card whose underlying guard
    evidence has already lapsed: the completed run is older than the success
    window, so the card reports normally as stranded, not held (the verdict
    is stale evidence — exactly the re-stamping trap from the #165337
    review)."""
    now = 100_000
    run_ended = now - 3700  # completed over the 1h window ago
    task = _task(status="ready", assignee="demo", claim_lock=None)
    events = [
        _event("created", ts=now - 6 * 3600),
        _event("respawn_guarded", ts=now, reason="recent_success"),
    ]
    runs = [_run(outcome="completed", run_id=1, ended_at=run_ended)]
    diags = kd.compute_task_diagnostics(task, events, runs, now=now)
    kinds = [d.kind for d in diags]
    assert "held_by_guard" not in kinds, f"kinds: {kinds}"
    assert kinds == ["stranded_in_ready"]


def test_active_pr_reports_no_absolute_expiry():
    """``active_pr`` anchors to a PR comment the diagnostics rule cannot see,
    so it must not invent an absolute expiry: verdict freshness bounds the
    hold and the text says the dispatcher re-evaluates it every tick."""
    now = 100_000
    task = _task(status="ready", assignee="demo", claim_lock=None)
    events = [
        _event("created", ts=now - 6 * 3600),
        _event("respawn_guarded", ts=now - 120, reason="active_pr"),
    ]
    diags = kd.compute_task_diagnostics(task, events, [], now=now)
    held = [d for d in diags if d.kind == "held_by_guard"]
    assert len(held) == 1, f"kinds: {[d.kind for d in diags]}"
    assert held[0].data["guard_reason"] == "active_pr"
    assert held[0].data["guard_expires_at"] is None
    assert "lapses in" not in held[0].detail


def test_rate_limit_expiry_is_anchored_to_the_rate_limited_run(monkeypatch):
    """``rate_limit_cooldown`` expires when the latest rate-limited run's
    cooldown elapses — anchored to that run's end, not the verdict. A
    superseding run of a different outcome means no derivable anchor and the
    verdict-freshness fallback applies."""
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "3600")
    now = 100_000
    task = _task(status="ready", assignee="demo", claim_lock=None)
    events = [
        _event("created", ts=now - 6 * 3600),
        _event("respawn_guarded", ts=now - 100, reason="rate_limit_cooldown"),
    ]
    run_ended = now - 1200
    runs = [_run(outcome="rate_limited", run_id=1, ended_at=run_ended)]
    diags = kd.compute_task_diagnostics(task, events, runs, now=now)
    held = next(d for d in diags if d.kind == "held_by_guard")
    assert held.data["guard_expires_at"] == run_ended + 3600
    # A superseding completed run: the rate-limit verdict is stale evidence,
    # no anchor is derivable, and the hold falls back to verdict freshness.
    superseded = [_run(outcome="completed", run_id=2, ended_at=now - 200)]
    diags2 = kd.compute_task_diagnostics(task, events, superseded, now=now)
    kinds2 = [d.kind for d in diags2]
    assert "held_by_guard" in kinds2  # fresh verdict, freshness fallback
    held2 = next(d for d in diags2 if d.kind == "held_by_guard")
    assert held2.data["guard_expires_at"] is None


def test_guard_expiry_is_run_anchored_through_real_db(kanban_home):
    """Integration: through the real kanban_db (sqlite Row objects, the shape
    the API layer passes), a completed run plus a respawn_guarded verdict
    reports the expiry anchored to the run's end — and re-stamping the verdict
    a second time does not move it (the dispatcher emits one verdict per tick
    it skips the card; review of #165337)."""
    conn = kbc.connect()
    try:
        task_id = kb.create_task(conn, title="guard probe", assignee="demo")
        now = int(time.time())
        run_ended = now - 1800
        # Make the card old-and-ready so the stranded rule reaches its
        # guard-verdict check (age well past its threshold).
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET created_at = ?, status = 'ready' WHERE id = ?",
                (now - 7200, task_id),
            )
            conn.execute(
                "UPDATE task_events SET created_at = ? WHERE task_id = ? AND kind = 'created'",
                (now - 7200, task_id),
            )
        with kb.write_txn(conn):
            conn.execute(
                "INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (task_id, "demo", "done", now - 3010, run_ended, "completed"),
            )
        with kb.write_txn(conn):
            kb._append_event(conn, task_id, "respawn_guarded", {"reason": "recent_success"})
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        events = list(conn.execute(
            "SELECT * FROM task_events WHERE task_id = ? ORDER BY id", (task_id,)))
        runs = list(conn.execute(
            "SELECT * FROM task_runs WHERE task_id = ? ORDER BY id", (task_id,)))
        diags = kd.compute_task_diagnostics(row, events, runs, now=now)
        held = next(d for d in diags if d.kind == "held_by_guard")
        assert held.data["guard_expires_at"] == run_ended + 3600

        # The dispatcher's next tick re-stamps the verdict; the expiry must not move.
        with kb.write_txn(conn):
            kb._append_event(conn, task_id, "respawn_guarded", {"reason": "recent_success"})
        events = list(conn.execute(
            "SELECT * FROM task_events WHERE task_id = ? ORDER BY id", (task_id,)))
        diags2 = kd.compute_task_diagnostics(row, events, runs, now=now)
        held2 = next(d for d in diags2 if d.kind == "held_by_guard")
        assert held2.data["guard_expires_at"] == run_ended + 3600
    finally:
        conn.close()


def test_guard_anchor_matches_dispatcher_selection(kanban_home, monkeypatch):
    """The derived anchor must agree with the guard's own run selection:
    ``ended_at DESC, id DESC`` (a same-second later-inserted run supersedes),
    and ``infrastructure_cooldown`` requires the run's ``metadata.infrastructure``
    flag — a plain newer ``spawn_failed`` run is superseding evidence, not an
    anchor (review of #165337)."""
    from hermes_cli import kanban_db_respawn_guard as rg

    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "3600")
    conn = kbc.connect()
    try:
        now = int(time.time())

        def _mk(title, runs_rows, verdict_reason):
            tid = kb.create_task(conn, title=title, assignee="demo")
            with kb.write_txn(conn):
                conn.execute(
                    "UPDATE tasks SET created_at = ?, status = 'ready' WHERE id = ?",
                    (now - 7200, tid),
                )
                conn.execute(
                    "UPDATE task_events SET created_at = ? WHERE task_id = ? AND kind = 'created'",
                    (now - 7200, tid),
                )
                for (started, ended, outcome, metadata) in runs_rows:
                    conn.execute(
                        "INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, metadata) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (tid, "demo", "done", started, ended, outcome,
                         json.dumps(metadata) if metadata is not None else None),
                    )
                kb._append_event(conn, tid, "respawn_guarded", {"reason": verdict_reason})
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
            events = list(conn.execute(
                "SELECT * FROM task_events WHERE task_id = ? ORDER BY id", (tid,)))
            runs = list(conn.execute(
                "SELECT * FROM task_runs WHERE task_id = ? ORDER BY id", (tid,)))
            return row, events, runs, tid

        # A: agreement with the real guard — a rate-limited run 20m ago makes
        # the guard itself return the reason, and the diagnostic anchor is
        # that run's end.
        row, events, runs, tid = _mk("agree", [(now - 3000, now - 1200, "rate_limited", None)],
                                     "rate_limit_cooldown")
        assert rg.check_respawn_guard(conn, tid) == "rate_limit_cooldown"
        held = next(d for d in kd.compute_task_diagnostics(row, events, runs, now=now)
                    if d.kind == "held_by_guard")
        assert held.data["guard_expires_at"] == now - 1200 + 3600

        # B: same-second tie — the later-inserted run (higher id) supersedes
        # the rate-limited one, so the verdict is stale evidence: no absolute
        # expiry is claimed.
        row, events, runs, tid = _mk(
            "tie",
            [(now - 1201, now - 1200, "rate_limited", None),
             (now - 1201, now - 1200, "completed", None)],
            "rate_limit_cooldown")
        held = next(d for d in kd.compute_task_diagnostics(row, events, runs, now=now)
                    if d.kind == "held_by_guard")
        assert held.data["guard_expires_at"] is None

        # C: infrastructure flag gating — a verdict of infrastructure_cooldown
        # with a plain (non-infrastructure) newer spawn_failed run must NOT
        # derive an anchor; the flagged run does.
        row, events, runs, tid = _mk(
            "infra-plain",
            [(now - 1201, now - 1200, "spawn_failed", None)],
            "infrastructure_cooldown")
        held = next(d for d in kd.compute_task_diagnostics(row, events, runs, now=now)
                    if d.kind == "held_by_guard")
        assert held.data["guard_expires_at"] is None

        row, events, runs, tid = _mk(
            "infra-flagged",
            [(now - 1201, now - 1200, "spawn_failed", {"infrastructure": True})],
            "infrastructure_cooldown")
        held = next(d for d in kd.compute_task_diagnostics(row, events, runs, now=now)
                    if d.kind == "held_by_guard")
        assert held.data["guard_expires_at"] == now - 1200 + 3600
    finally:
        conn.close()


def test_held_by_guard_without_fixed_window_reports_no_expiry():
    """``blocker_auth`` has no time window — the breaker or an operator unblock
    owns the release — so the diagnostic must say so instead of inventing one."""
    now = 100_000
    task = _task(status="ready", assignee="demo", claim_lock=None)
    events = [
        _event("created", ts=now - 6 * 3600),
        _event("respawn_guarded", ts=now - 120, reason="blocker_auth"),
    ]
    diags = kd.compute_task_diagnostics(task, events, [], now=now)
    held = [d for d in diags if d.kind == "held_by_guard"]
    assert len(held) == 1, f"kinds: {[d.kind for d in diags]}"
    assert held[0].data["guard_reason"] == "blocker_auth"
    assert held[0].data["guard_expires_at"] is None


def test_same_second_ready_then_guard_verdict_still_holds():
    """Events have one-second resolution; the dispatcher's tie policy is
    fail-closed (a same-second tie stays guarded). A guard event that arrives
    after the ready entry in the same second must still hold the card."""
    now = 100_000
    task = _task(status="ready", assignee="demo", claim_lock=None)
    events = [
        _event("created", ts=now - 6 * 3600),
        _event("unblocked", ts=now - 45 * 60),
        _event("respawn_guarded", ts=now - 45 * 60, reason="active_pr"),
    ]
    diags = kd.compute_task_diagnostics(task, events, [], now=now)
    kinds = [d.kind for d in diags]
    assert kinds.count("held_by_guard") == 1, f"kinds: {kinds}"
    assert "stranded_in_ready" not in kinds, f"kinds: {kinds}"


def test_guard_verdict_older_than_its_window_keeps_stranded_reporting(monkeypatch):
    """Control (regression guard): once the guard's own window has lapsed, the
    latest verdict is stale — the card goes back to normal stranded reporting
    (the dispatcher may simply not be ticking)."""
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "600")
    now = 100_000
    task = _task(status="ready", assignee="demo", claim_lock=None)
    events = [
        _event("created", ts=now - 7 * 3600),
        _event("respawn_guarded", ts=now - 3600, reason="rate_limit_cooldown"),
    ]
    diags = kd.compute_task_diagnostics(task, events, [], now=now)
    assert [d.kind for d in diags] == ["stranded_in_ready"]
    assert "guard_reason" not in diags[0].data


def test_ready_entry_after_guard_clears_the_hold():
    """Control (regression guard): an operator unblock/requeue after the guard
    verdict supersedes it — the card is measured (and reported) as normally
    stranded-in-ready, not held by the stale verdict."""
    now = 100_000
    task = _task(status="ready", assignee="demo", claim_lock=None)
    events = [
        _event("created", ts=now - 6 * 3600),
        _event("respawn_guarded", ts=now - 2 * 3600, reason="active_pr"),
        _event("unblocked", ts=now - 45 * 60),
    ]
    diags = kd.compute_task_diagnostics(task, events, [], now=now)
    assert [d.kind for d in diags] == ["stranded_in_ready"]
    assert diags[0].data["ready_since"] == now - 45 * 60
    assert "guard_reason" not in diags[0].data


# ---------------------------------------------------------------------------
# compute_task_diagnostics error tolerance (#165337)
#
# A broken rule must never 500 a whole /board request — but the lost coverage
# has to stay visible: log the failure and surface a diagnostic naming the
# rule instead of swallowing it silently.
# ---------------------------------------------------------------------------


def _rule_always_boom(task, events, runs, now, cfg):
    raise RuntimeError("synthetic diagnostics rule failure")


def test_broken_rule_is_surfaced_as_diagnostics_rule_error(monkeypatch):
    """A raising rule yields a ``diagnostics_rule_error`` diagnostic carrying
    the rule name and error text, while the surviving rules keep reporting."""
    now = 100_000
    monkeypatch.setattr(kd, "_RULES", [_rule_always_boom, kd._rule_stranded_in_ready])
    task = _task(status="ready", assignee="demo", claim_lock=None)
    events = [_event("created", ts=now - 45 * 60)]
    diags = kd.compute_task_diagnostics(task, events, [], now=now)
    errors = [d for d in diags if d.kind == "diagnostics_rule_error"]
    assert len(errors) == 1, f"kinds: {[d.kind for d in diags]}"
    assert errors[0].data["rule"] == "_rule_always_boom"
    assert "synthetic diagnostics rule failure" in errors[0].data["error"]
    # Lost coverage is additional visibility, not a shutdown of the engine.
    assert [d.kind for d in diags if d.kind == "stranded_in_ready"] == ["stranded_in_ready"]


def test_broken_rule_exception_is_logged(monkeypatch, caplog):
    """The rule failure is also logged with the rule name, so the traceback
    lands in the hermes logs instead of vanishing."""
    import logging

    def _rule_always_boom_logged(task, events, runs, now, cfg):
        raise RuntimeError("logged synthetic diagnostics failure")

    monkeypatch.setattr(kd, "_RULES", [_rule_always_boom_logged])
    with caplog.at_level(logging.WARNING, logger="hermes_cli.kanban_diagnostics"):
        kd.compute_task_diagnostics(_task(), [], [], now=100_000)
    assert "_rule_always_boom_logged" in caplog.text
    assert "logged synthetic diagnostics failure" in caplog.text

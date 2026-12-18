"""A permanently refused kanban wake must drop its subscription, not retry forever.

Regression for the not_found restore-storm residual: a kanban_notify_subs row
whose destination session was deleted retried its wake once per notifier tick
for 11 days (one not_found refusal per sub per 5s tick) because deliver()
rewound every WakeNotAccepted unconditionally. A permanent refusal (gateway.wake
PERMANENT_REFUSAL_REASONS, or a proven-permanent admission conflict) can never
be admitted; the destination cannot receive the notice, so the subscription is
dropped instead of rewound. Refutable reasons (startup, full queue, a draining
gateway) keep the historical rewind.
"""

import asyncio
from types import SimpleNamespace

import gateway.kanban_watchers_notifier as kwn
import gateway.wake as wake_mod
from gateway.config import Platform
from gateway.kanban_watchers_notifier import _KanbanNotification
from gateway.wake import WakeNotAccepted


class _RecorderRunner:
    """Records the durable sub ops the notifier performs (blocking body)."""

    def __init__(self):
        self.unsubs = []
        self.advances = []
        self.rewinds = []
        self.sub_ops = []

    def _kanban_unsub(self, sub, board_slug):
        self.unsubs.append((dict(sub), board_slug))

    def _kanban_advance(self, sub, cursor, board_slug):
        self.advances.append(cursor)

    def _kanban_rewind(self, sub, cursor, old_cursor, board_slug):
        self.rewinds.append(cursor)

    def _kanban_sub_op(self, board_slug, op, sub, **kwargs):
        self.sub_ops.append((board_slug, op, kwargs))


class _PingAdapter:
    """Accepts the passive text ping; the wake itself is monkeypatched."""

    def __init__(self):
        self.sent = []

    async def send(self, chat_id, text, metadata=None):
        self.sent.append({"chat_id": chat_id, "text": text, "metadata": metadata or {}})


def _notification(runner, mode="notify+wake"):
    sub = {"task_id": "t_subdrop", "platform": "telegram", "chat_id": "local-dead",
           "thread_id": "", "delivery_mode": mode, "notifier_profile": ""}
    task = SimpleNamespace(title="T", assignee="worker", session_id="local-dead", status="done",
                           result="done summary")
    d = {"sub": sub, "task": task, "board": "default",
         "events": [SimpleNamespace(id=9, kind="completed", payload={})],
         "cursor": 5, "old_cursor": 4}
    return _KanbanNotification(runner, d, platform_cls=Platform, sub_fail_counts={})


async def _passthrough(fn, *args, **kwargs):
    return fn(*args, **kwargs)


def _drive(monkeypatch, exc_factory):
    async def scenario():
        runner = _RecorderRunner()
        adapter = _PingAdapter()
        notif = _notification(runner)

        monkeypatch.setattr(kwn._KanbanNotification, "wake", exc_factory)
        monkeypatch.setattr(kwn, "_adapter_for_subscription", lambda *a, **k: adapter)
        monkeypatch.setattr(wake_mod, "adapter_supports_push", lambda adapter: True)

        import gateway.warning_notifications as wn
        monkeypatch.setattr(wn, "warning_notifications_enabled", lambda platform: False)
        monkeypatch.setattr(kwn, "_to_thread_process_service", _passthrough)

        await notif.deliver()
        return runner, adapter

    return asyncio.run(scenario())


def _refusal_exc(reason, permanent=False):
    async def factory(self):
        exc = WakeNotAccepted(f"refused: {reason}", reason=reason)
        exc.permanent = permanent
        raise exc
    return factory


def test_permanent_wake_refusal_drops_subscription(monkeypatch):
    runner, adapter = _drive(monkeypatch, _refusal_exc("not_found"))
    assert len(adapter.sent) == 1, "the passive ping must still have been attempted"
    assert len(runner.unsubs) == 1, (
        "a permanent (not_found) wake refusal must drop the subscription; "
        f"got unsubs={runner.unsubs!r} rewinds={runner.rewinds!r}")
    assert runner.rewinds == []


def test_retryable_wake_refusal_keeps_subscription(monkeypatch):
    runner, _ = _drive(monkeypatch, _refusal_exc("runtime_draining"))
    assert runner.unsubs == []
    assert len(runner.rewinds) == 1


def test_proven_permanent_conflict_drops_subscription(monkeypatch):
    runner, _ = _drive(monkeypatch, _refusal_exc("admission_conflict", permanent=True))
    assert len(runner.unsubs) == 1, (
        "a proven-permanent admission conflict must drop the subscription; "
        f"got unsubs={runner.unsubs!r} rewinds={runner.rewinds!r}")
    assert runner.rewinds == []

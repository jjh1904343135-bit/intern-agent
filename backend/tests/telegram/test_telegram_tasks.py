from __future__ import annotations

import asyncio

from app.features.telegram import worker as telegram_tasks
from app.jobs.worker import WorkerSettings


def test_worker_has_no_poll_loop_or_thread_state() -> None:
    # 调度交给 arq cron；模块内不应再有 while True / threading / monotonic 节流。
    source = open(telegram_tasks.__file__, encoding="utf-8").read()
    assert "while True" not in source
    assert "threading" not in source
    assert "monotonic" not in source


def test_cron_jobs_are_unique_and_cover_all_periodic_tasks() -> None:
    names = {job.name for job in WorkerSettings.cron_jobs}
    assert {
        "cron:run_due_scheduled_tasks",
        "cron:poll_telegram",
        "cron:proactive_notifications",
        "cron:dream_memory",
        "cron:sync_job_catalog",
        "cron:sweep_pending_resumes",
    } <= names
    assert all(job.unique for job in WorkerSettings.cron_jobs)


def test_telegram_tasks_are_noop_when_disabled(monkeypatch) -> None:
    monkeypatch.setattr(telegram_tasks.settings, "telegram_enabled", False)
    assert asyncio.run(telegram_tasks.poll_telegram_updates()) == 0
    assert asyncio.run(telegram_tasks.run_proactive_notifications()) == 0


def test_force_proactive_tick_uses_probability_one(monkeypatch) -> None:
    captured: dict[str, float] = {}

    class FakeClient:
        def __init__(self, *, token: str):
            self.token = token

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return None

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return None

    class FakeService:
        def __init__(self, **kwargs):
            captured["tick_prob"] = kwargs["tick_prob"]

        async def tick_once(self):
            return 0

    monkeypatch.setattr(telegram_tasks.settings, "telegram_enabled", True)
    monkeypatch.setattr(telegram_tasks.settings, "telegram_bot_token", "test-token")
    monkeypatch.setattr(telegram_tasks.settings, "proactive_tick_prob", 0.05)
    monkeypatch.setattr(telegram_tasks, "TelegramBotClient", FakeClient)
    monkeypatch.setattr(telegram_tasks, "session_local", lambda: FakeSession())
    monkeypatch.setattr(telegram_tasks, "ProactiveNotificationService", FakeService)
    monkeypatch.setattr(telegram_tasks, "get_provider", lambda: object())

    asyncio.run(telegram_tasks.run_proactive_notifications(force=True))

    assert captured["tick_prob"] == 1.0


def test_poll_telegram_advances_offset_per_update(monkeypatch) -> None:
    class MemoryOffsetStore:
        def __init__(self):
            self.value = 5
            self.writes: list[int] = []

        async def read(self):
            return self.value

        async def write(self, offset: int):
            self.writes.append(offset)

    class FakeClient:
        def __init__(self, *, token: str):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

        def get_updates(self, *, offset, timeout_seconds, limit):
            assert offset == 5
            return [{"update_id": 5}, {"update_id": 6}]

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

    class Result:
        processed = True

    class FakeBridge:
        def __init__(self, **kwargs):
            pass

        async def handle_update(self, update):
            return Result()

    monkeypatch.setattr(telegram_tasks.settings, "telegram_enabled", True)
    monkeypatch.setattr(telegram_tasks.settings, "telegram_bot_token", "t")
    monkeypatch.setattr(telegram_tasks, "TelegramBotClient", FakeClient)
    monkeypatch.setattr(telegram_tasks, "session_local", lambda: FakeSession())
    monkeypatch.setattr(telegram_tasks, "TelegramBridgeService", FakeBridge)

    store = MemoryOffsetStore()
    assert asyncio.run(telegram_tasks.poll_telegram_updates(store)) == 2
    assert store.writes == [6, 7]

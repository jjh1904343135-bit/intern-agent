from __future__ import annotations

import asyncio

from app import main
from app.jobs import tasks


class _DummySession:
    def __enter__(self):
        return object()

    def __exit__(self, exc_type, exc, traceback):
        return False


def test_lifespan_only_seeds_admin_and_does_not_start_background_work(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(main, "session_local", lambda: _DummySession())
    monkeypatch.setattr(main, "ensure_default_admin_user", lambda db: calls.append("admin"))

    async def run_lifespan() -> None:
        async with main.lifespan(main.app):
            pass

    asyncio.run(run_lifespan())

    # 岗位同步与索引重建已迁到 arq 任务，API 进程启动不再触发。
    assert calls == ["admin"]


def test_sync_job_catalog_task_bootstraps_before_reindex(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr("app.commands.bootstrap_jobs.bootstrap_job_catalog", lambda: calls.append("jobs") or {})
    monkeypatch.setattr("app.commands.reindex_embeddings.rebuild_search_indexes", lambda: calls.append("index") or {})

    asyncio.run(tasks.sync_job_catalog({}))

    assert calls == ["jobs", "index"]

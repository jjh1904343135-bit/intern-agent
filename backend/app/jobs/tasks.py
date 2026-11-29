"""arq 任务体。每个任务的第一个参数是 arq 的 ctx。

失败语义：任务内部抛异常 → arq 按 WorkerSettings.max_tries 指数退避重试；
重试耗尽后 ``on_job_failed`` 把任务写入 Redis 死信列表，供排查与人工重放。
"""

from __future__ import annotations

import anyio

from app.features.resumes.worker import process_pending_resumes, process_resume
from app.features.telegram import worker as telegram


async def parse_resume(ctx: dict, resume_id: str) -> str:
    return await process_resume(resume_id)


async def sweep_pending_resumes(ctx: dict) -> int:
    return await process_pending_resumes(limit=20)


async def poll_telegram(ctx: dict) -> int:
    return await telegram.poll_telegram_updates()


async def proactive_notifications(ctx: dict) -> int:
    return await telegram.run_proactive_notifications()


async def run_due_scheduled_tasks(ctx: dict) -> int:
    return await telegram.run_scheduled_tasks()


async def dream_memory(ctx: dict) -> int:
    # Dream 内部有 git 子进程与同步 DB，整体放线程池执行。
    return await anyio.to_thread.run_sync(telegram.run_dream_tick)


async def sync_job_catalog(ctx: dict) -> dict:
    from app.commands.bootstrap_jobs import bootstrap_job_catalog
    from app.commands.reindex_embeddings import rebuild_search_indexes

    def _run() -> dict:
        return {"catalog": bootstrap_job_catalog(), "indexes": rebuild_search_indexes()}

    return await anyio.to_thread.run_sync(_run)

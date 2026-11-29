"""arq worker 入口：``arq app.jobs.worker.WorkerSettings``。

替代旧的三个 ``while True + sleep`` 进程与 API 内的 daemon thread：
- 事件任务：简历解析（上传后入队）。
- 周期任务：cron 声明式调度；``unique=True`` 保证同一时刻只跑一份。
"""

from __future__ import annotations

import json
import logging
import time

from arq import cron

from app.core.observability import configure_logging
from app.core.settings import settings
from app.jobs import tasks
from app.jobs.queue import QUEUE_NAME, redis_settings

logger = logging.getLogger("app.jobs")

DEAD_LETTER_KEY = "intern-agent:dead-letter"
EVERY_MINUTE = set(range(60))


async def on_startup(ctx: dict) -> None:
    configure_logging(settings.log_level, json_output=settings.log_json)
    logger.info("worker_started")


async def record_dead_letter(ctx: dict, function: str, error: str) -> None:
    await ctx["redis"].lpush(
        DEAD_LETTER_KEY,
        json.dumps({"function": function, "job_id": ctx.get("job_id"), "error": error, "ts": time.time()}),
    )
    await ctx["redis"].ltrim(DEAD_LETTER_KEY, 0, 999)


def _with_dead_letter(func):
    """包装任务：最后一次重试失败时写入死信列表，再把异常抛给 arq 记录。"""

    async def wrapper(ctx: dict, *args, **kwargs):
        try:
            return await func(ctx, *args, **kwargs)
        except Exception as exc:
            if ctx.get("job_try", 1) >= WorkerSettings.max_tries:
                await record_dead_letter(ctx, func.__name__, f"{type(exc).__name__}: {exc}")
                logger.exception("job_dead_lettered", extra={"function": func.__name__})
            raise

    wrapper.__name__ = func.__name__
    wrapper.__qualname__ = func.__qualname__
    return wrapper


TASKS = [
    tasks.parse_resume,
    tasks.sweep_pending_resumes,
    tasks.poll_telegram,
    tasks.proactive_notifications,
    tasks.run_due_scheduled_tasks,
    tasks.dream_memory,
    tasks.sync_job_catalog,
    tasks.extract_memories,
    tasks.compress_session,
]


class WorkerSettings:
    redis_settings = redis_settings()
    queue_name = QUEUE_NAME
    functions = [_with_dead_letter(func) for func in TASKS]
    max_tries = 3
    job_timeout = 600
    keep_result = 3600
    on_startup = on_startup
    cron_jobs = [
        cron(_with_dead_letter(tasks.run_due_scheduled_tasks), minute=EVERY_MINUTE, unique=True, run_at_startup=True),
        cron(_with_dead_letter(tasks.sweep_pending_resumes), minute={0, 10, 20, 30, 40, 50}, unique=True),
        cron(_with_dead_letter(tasks.poll_telegram), second={0, 10, 20, 30, 40, 50}, unique=True),
        cron(_with_dead_letter(tasks.proactive_notifications), minute={0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55}, unique=True),
        cron(_with_dead_letter(tasks.dream_memory), hour={0, 2, 4, 6, 8, 10, 12, 14, 16, 18, 20, 22}, minute={17}, unique=True),
        cron(_with_dead_letter(tasks.sync_job_catalog), hour={3}, minute={0}, unique=True, run_at_startup=True),
    ]

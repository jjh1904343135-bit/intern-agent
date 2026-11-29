from __future__ import annotations

import asyncio
import logging
import weakref
from functools import lru_cache

from arq.connections import ArqRedis, RedisSettings, create_pool

from app.core.settings import settings

logger = logging.getLogger("app.jobs")

QUEUE_NAME = "intern-agent:queue"


@lru_cache(maxsize=1)
def redis_settings() -> RedisSettings:
    return RedisSettings.from_dsn(settings.redis_url)


# 与 app.core.redis 同理：连接池绑定事件循环，按 loop 缓存。
_pools: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, ArqRedis]" = weakref.WeakKeyDictionary()


async def get_pool() -> ArqRedis:
    loop = asyncio.get_running_loop()
    pool = _pools.get(loop)
    if pool is None:
        pool = await create_pool(redis_settings(), default_queue_name=QUEUE_NAME)
        _pools[loop] = pool
    return pool


async def enqueue(function: str, *args, job_id: str | None = None, **kwargs) -> bool:
    """入队任务；Redis 不可用时返回 False 并告警（由 cron 兜底扫描补偿）。

    ``job_id`` 让同一业务对象的任务天然去重，例如 ``resume:{id}``。
    """
    try:
        pool = await get_pool()
        job = await pool.enqueue_job(function, *args, _job_id=job_id, **kwargs)
        return job is not None
    except Exception as exc:  # noqa: BLE001 - 入队失败不能让 HTTP 请求失败
        logger.warning("enqueue_failed", extra={"function": function, "error": type(exc).__name__})
        return False

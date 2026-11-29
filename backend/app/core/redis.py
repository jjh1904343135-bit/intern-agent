"""Redis 客户端与基于 Redis 的滑动窗口限流。

限流用有序集合（ZSET）实现滑动窗口：key=维度+主体，score=时间戳。
一次 MULTI 管道完成「清过期 → 计数 → 写入 → 续期」，多副本部署下也是全局一致的。
Redis 不可用时 fail-open（放行并告警），避免缓存故障拖垮核心业务。
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
import weakref

from fastapi import Depends, Request
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.errors import AppError
from app.core.settings import settings

logger = logging.getLogger("app.redis")

RATE_LIMITED_CODE = 4290


_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Redis]" = weakref.WeakKeyDictionary()


def get_redis() -> Redis:
    """按事件循环缓存客户端：redis.asyncio 的连接绑定创建它的 loop，跨 loop 复用会报
    "Event loop is closed"（测试客户端、arq worker、脚本里都会出现多个 loop）。"""
    loop = asyncio.get_running_loop()
    client = _clients.get(loop)
    if client is None:
        client = Redis.from_url(settings.redis_url, decode_responses=True, socket_timeout=2, socket_connect_timeout=2)
        _clients[loop] = client
    return client


def _clear_clients() -> None:
    _clients.clear()


get_redis.cache_clear = _clear_clients  # type: ignore[attr-defined]  # 测试用


async def hit_sliding_window(redis: Redis, key: str, *, limit: int, window_seconds: int) -> tuple[bool, int]:
    """记录一次访问；返回 (是否允许, 窗口内已用次数)。"""
    now = time.time()
    member = f"{now:.6f}:{uuid.uuid4().hex[:8]}"
    async with redis.pipeline(transaction=True) as pipe:
        pipe.zremrangebyscore(key, 0, now - window_seconds)
        pipe.zcard(key)
        pipe.zadd(key, {member: now})
        pipe.expire(key, window_seconds + 1)
        _, count_before, _, _ = await pipe.execute()
    if count_before >= limit:
        # 超限的这次不计入窗口，避免被拒请求无限延长封禁。
        await redis.zrem(key, member)
        return False, int(count_before)
    return True, int(count_before) + 1


def rate_limit(scope: str, *, limit: int, window_seconds: int, by: str = "user_or_ip"):
    """FastAPI 依赖：按用户（已登录）或客户端 IP 限流。"""

    async def _dependency(request: Request) -> None:
        if not settings.rate_limit_enabled:
            return
        subject = _subject(request, by)
        key = f"ratelimit:{scope}:{subject}"
        try:
            allowed, _ = await hit_sliding_window(get_redis(), key, limit=limit, window_seconds=window_seconds)
        except (RedisError, OSError, RuntimeError) as exc:
            logger.warning("rate_limit_unavailable", extra={"scope": scope, "error": type(exc).__name__})
            return
        if not allowed:
            raise AppError(status_code=429, code=RATE_LIMITED_CODE, message="Too many requests, please retry later")

    return Depends(_dependency)


def _subject(request: Request, by: str) -> str:
    if by == "user_or_ip":
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            # 用 token 尾部做主体即可，无需在限流层解码 JWT。
            return "tok:" + auth[-24:]
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return "ip:" + forwarded.split(",")[0].strip()
    return "ip:" + (request.client.host if request.client else "unknown")

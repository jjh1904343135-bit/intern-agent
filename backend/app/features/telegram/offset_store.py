from __future__ import annotations

from redis.asyncio import Redis

from app.core.redis import get_redis

OFFSET_KEY = "telegram:update_offset"


class RedisOffsetStore:
    """Telegram getUpdates 的 offset 存 Redis：容器重建不丢、多副本共享。"""

    def __init__(self, redis: Redis | None = None, key: str = OFFSET_KEY) -> None:
        self._redis = redis
        self.key = key

    @property
    def redis(self) -> Redis:
        return self._redis or get_redis()

    async def read(self) -> int | None:
        value = await self.redis.get(self.key)
        try:
            return int(value) if value else None
        except (TypeError, ValueError):
            return None

    async def write(self, offset: int) -> None:
        await self.redis.set(self.key, str(offset))

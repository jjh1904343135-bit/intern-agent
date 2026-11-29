"""平台横切能力：统一错误信封、request-id、Redis 滑动窗口限流、死信。"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from redis.asyncio import Redis

from app.core.errors import AppError, register_exception_handlers
from app.core.observability import RequestContextMiddleware
from app.core.redis import hit_sliding_window, rate_limit
from app.core.settings import settings
from app.main import app


def _mini_app() -> FastAPI:
    mini = FastAPI()
    mini.add_middleware(RequestContextMiddleware)
    register_exception_handlers(mini)

    @mini.get("/domain-error")
    def domain_error():
        raise AppError(status_code=409, code=7001, message="conflict")

    @mini.get("/boom")
    def boom():
        raise RuntimeError("secret internals")

    return mini


def test_domain_error_becomes_envelope_with_request_id() -> None:
    client = TestClient(_mini_app())
    resp = client.get("/domain-error", headers={"X-Request-ID": "req-123"})
    assert resp.status_code == 409
    assert resp.json() == {"code": 7001, "message": "conflict", "request_id": "req-123"}
    assert resp.headers["X-Request-ID"] == "req-123"


def test_unhandled_error_does_not_leak_internals() -> None:
    client = TestClient(_mini_app(), raise_server_exceptions=False)
    resp = client.get("/boom")
    assert resp.status_code == 500
    assert "secret" not in resp.text
    assert resp.json()["code"] == 5000


def test_real_app_returns_request_id_header() -> None:
    resp = TestClient(app).get("/health")
    assert len(resp.headers["X-Request-ID"]) == 32


def _redis_or_skip() -> Redis:
    client = Redis.from_url(settings.redis_url, decode_responses=True)
    try:
        asyncio.run(client.ping())
    except Exception:
        pytest.skip("redis not available")
    return client


def test_sliding_window_blocks_after_limit_and_does_not_count_rejections() -> None:
    _redis_or_skip()

    async def scenario():
        redis = Redis.from_url(settings.redis_url, decode_responses=True)
        key = f"test:rl:{uuid.uuid4().hex}"
        results = [await hit_sliding_window(redis, key, limit=3, window_seconds=60) for _ in range(5)]
        size = await redis.zcard(key)
        await redis.delete(key)
        await redis.aclose()
        return results, size

    results, size = asyncio.run(scenario())
    assert [allowed for allowed, _ in results] == [True, True, True, False, False]
    assert size == 3  # 被拒绝的请求不进入窗口


def test_rate_limit_dependency_returns_429(monkeypatch) -> None:
    _redis_or_skip()
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    from app.core import redis as redis_module

    redis_module.get_redis.cache_clear()
    mini = FastAPI()
    register_exception_handlers(mini)
    scope = f"t{uuid.uuid4().hex[:6]}"

    @mini.get("/limited", dependencies=[rate_limit(scope, limit=2, window_seconds=60, by="ip")])
    def limited():
        return {"ok": True}

    with TestClient(mini) as client:
        codes = [client.get("/limited").status_code for _ in range(3)]
    redis_module.get_redis.cache_clear()
    assert codes == [200, 200, 429]


def test_rate_limit_fails_open_when_redis_down(monkeypatch) -> None:
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    from app.core import redis as redis_module

    monkeypatch.setattr(redis_module, "get_redis", lambda: Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=0.2))
    mini = FastAPI()
    register_exception_handlers(mini)

    @mini.get("/limited", dependencies=[rate_limit("down", limit=1, window_seconds=60)])
    def limited():
        return {"ok": True}

    client = TestClient(mini)
    assert [client.get("/limited").status_code for _ in range(2)] == [200, 200]


def test_failed_job_is_dead_lettered_on_last_try() -> None:
    from app.jobs.worker import DEAD_LETTER_KEY, WorkerSettings, _with_dead_letter

    class FakeRedis:
        def __init__(self):
            self.items: list[str] = []

        async def lpush(self, key, value):
            assert key == DEAD_LETTER_KEY
            self.items.insert(0, value)

        async def ltrim(self, key, start, end):
            pass

    async def flaky(ctx):
        raise ValueError("bad input")

    wrapped = _with_dead_letter(flaky)
    redis = FakeRedis()
    for attempt in range(1, WorkerSettings.max_tries + 1):
        with pytest.raises(ValueError):
            asyncio.run(wrapped({"redis": redis, "job_try": attempt, "job_id": "j1"}))
    assert len(redis.items) == 1 and "bad input" in redis.items[0]

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.core.providers.base import LLMProvider
from app.core.providers.factory import get_provider
from app.core.providers.fallback_provider import FallbackProvider
from app.core.providers.models import AgentMessage
from app.main import app
from app.core.settings import settings


client = TestClient(app)


class BrokenProvider(LLMProvider):
    def __init__(self, name: str = "broken", *, configured: bool = True) -> None:
        self._name = name
        self._configured = configured
        self.calls = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def configured(self) -> bool:
        return self._configured

    @property
    def supports_stream(self) -> bool:
        return True

    async def generate(self, prompt: str, system_prompt: str | None = None, **kwargs) -> str:
        self.calls += 1
        raise RuntimeError("primary model timeout")

    async def stream_generate(self, prompt: str, system_prompt: str | None = None):
        self.calls += 1
        raise RuntimeError("primary stream timeout")
        yield ""

    async def diagnose(self) -> dict:
        return {"reachable": False, "last_error": "primary model timeout"}


class EmptyProvider(BrokenProvider):
    async def generate(self, prompt: str, system_prompt: str | None = None, **kwargs) -> str:
        self.calls += 1
        return ""


class WorkingProvider(LLMProvider):
    def __init__(self, name: str = "qwen", content: str = "fallback answer") -> None:
        self._name = name
        self.content = content
        self.calls = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def configured(self) -> bool:
        return True

    @property
    def supports_stream(self) -> bool:
        return True

    @property
    def model(self) -> str:
        return f"{self._name}-model"

    async def generate(self, prompt: str, system_prompt: str | None = None, **kwargs) -> str:
        self.calls += 1
        return self.content

    async def stream_generate(self, prompt: str, system_prompt: str | None = None):
        self.calls += 1
        for chunk in ["fallback", " answer"]:
            yield chunk

    async def diagnose(self) -> dict:
        return {"reachable": True, "last_error": None}


@pytest.mark.asyncio
async def test_generate_falls_back_when_primary_raises() -> None:
    primary = BrokenProvider("claude")
    fallback = WorkingProvider("qwen")
    provider = FallbackProvider([primary, fallback])

    result = await provider.generate("你好")

    assert result == "fallback answer"
    assert primary.calls == 1
    assert fallback.calls == 1
    assert provider.last_successful_provider == "qwen"


@pytest.mark.asyncio
async def test_generate_treats_empty_response_as_failure() -> None:
    primary = EmptyProvider("claude")
    fallback = WorkingProvider("anthropic_proxy", "proxy answer")
    provider = FallbackProvider([primary, fallback])

    result = await provider.generate("你好")

    assert result == "proxy answer"
    assert provider.last_successful_provider == "anthropic_proxy"


@pytest.mark.asyncio
async def test_stream_falls_back_when_primary_fails_before_first_delta() -> None:
    primary = BrokenProvider("claude")
    fallback = WorkingProvider("qwen")
    provider = FallbackProvider([primary, fallback])

    chunks = [chunk async for chunk in provider.stream_generate("你好")]

    assert chunks == ["fallback", " answer"]
    assert provider.last_successful_provider == "qwen"


@pytest.mark.asyncio
async def test_diagnose_reports_chain_status() -> None:
    provider = FallbackProvider([BrokenProvider("claude"), WorkingProvider("qwen")])

    body = await provider.diagnose()

    assert body["reachable"] is True
    assert body["last_error"] is None
    assert [item["provider"] for item in body["chain"]] == ["claude", "qwen"]
    assert body["chain"][0]["reachable"] is False
    assert body["chain"][1]["reachable"] is True


@pytest.mark.asyncio
async def test_complete_pins_successful_provider_for_same_run() -> None:
    primary = BrokenProvider("primary")
    fallback = WorkingProvider("fallback")
    provider = FallbackProvider([primary, fallback])

    first = await provider.complete([AgentMessage(role="user", content="第一轮")], run_id="run-1")
    second = await provider.complete([AgentMessage(role="user", content="第二轮")], run_id="run-1")

    assert first.content == "fallback answer"
    assert second.content == "fallback answer"
    assert primary.calls == 1
    assert fallback.calls == 2


def test_factory_can_build_fallback_provider_from_settings() -> None:
    original_provider = settings.llm_provider
    original_chain = settings.llm_fallback_chain
    try:
        settings.llm_provider = "fallback"
        settings.llm_fallback_chain = "claude,qwen,anthropic_proxy"

        provider = get_provider()

        assert provider.name == "fallback"
        assert provider.transport == "fallback_chain"
    finally:
        settings.llm_provider = original_provider
        settings.llm_fallback_chain = original_chain


def test_provider_health_exposes_fallback_chain(monkeypatch) -> None:
    original_provider = settings.llm_provider
    original_chain = settings.llm_fallback_chain
    try:
        settings.llm_provider = "fallback"
        settings.llm_fallback_chain = "claude,qwen"

        async def fake_diagnose(self) -> dict:
            return {
                "reachable": True,
                "last_error": None,
                "chain": [
                    {"provider": "claude", "reachable": False, "last_error": "timeout"},
                    {"provider": "qwen", "reachable": True, "last_error": None},
                ],
            }

        monkeypatch.setattr(FallbackProvider, "diagnose", fake_diagnose, raising=False)

        response = client.get("/health/provider")

        assert response.status_code == 200
        assert response.json()["chain"][0]["provider"] == "claude"
        assert response.json()["chain"][1]["provider"] == "qwen"
    finally:
        settings.llm_provider = original_provider
        settings.llm_fallback_chain = original_chain

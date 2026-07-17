from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
import re
from uuid import uuid4

from app.core.providers.base import LLMProvider
from app.core.providers.models import AgentMessage, ModelTurn, ToolCall, ToolSpec
from app.services.streaming import chunk_text


class MockProvider(LLMProvider):
    @property
    def name(self) -> str:
        return "mock"

    @property
    def model(self) -> str:
        return "mock-local"

    @property
    def transport(self) -> str:
        return "mock"

    @property
    def supports_stream(self) -> bool:
        return True

    async def diagnose(self) -> dict[str, Any]:
        return {"reachable": True, "last_error": None}

    async def generate(self, prompt: str, **kwargs: Any) -> str:
        # Deterministic output for local verification without external API keys.
        return f"[MOCK_RESPONSE] {prompt[:120]}"

    async def stream_generate(self, prompt: str, **kwargs: Any) -> AsyncIterator[str]:
        for chunk in chunk_text(await self.generate(prompt, **kwargs), size=16):
            yield chunk

    async def complete(
        self,
        messages: list[AgentMessage],
        *,
        tools: list[ToolSpec] | None = None,
        response_schema: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> ModelTurn:
        del response_schema, kwargs
        prompt = next((item.content for item in reversed(messages) if item.role == "user"), "")
        if tools and not any(item.role == "tool" for item in messages):
            query_match = re.search(r"User question:\s*([^\n]+)", prompt)
            query = (query_match.group(1) if query_match else prompt).strip()[:500]
            calls: list[ToolCall] = []
            for tool in tools:
                arguments: dict[str, Any] = {}
                if tool.name in {"knowledge_search", "news_search"}:
                    arguments["query"] = query
                calls.append(ToolCall(id=f"call-{uuid4()}", name=tool.name, arguments=arguments))
            if calls:
                return ModelTurn(
                    tool_calls=tuple(calls),
                    finish_reason="tool_calls",
                    provider=self.name,
                    model=self.model,
                )
        observed_tools = [item.name for item in messages if item.role == "tool" and item.name]
        prefix = "八股知识库参考：\n" if "knowledge_search" in observed_tools else ""
        return ModelTurn(content=prefix + await self.generate(prompt), provider=self.name, model=self.model)

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from typing import Any

from app.agent_runtime.contracts import AgentMessage, ModelTurn, StreamChunk, ToolCall, ToolSpec


class ProviderError(RuntimeError):
    """所有模型供应商错误的基类。业务代码只捕获它，不依赖具体供应商（之前捕获 ClaudeProviderError，
    切到 Ollama 后供应商故障不再被兜底，直接把请求打挂）。"""

    def __init__(self, message: str = "", error_type: str = "provider_error") -> None:
        super().__init__(message)
        self.message = message
        self.error_type = error_type


class LLMProvider(ABC):
    """Provider abstraction kept stable from Day 1 so model vendors can be swapped later."""

    @property
    @abstractmethod
    def name(self) -> str:
        raise NotImplementedError

    @property
    def configured(self) -> bool:
        return False

    @property
    def supports_stream(self) -> bool:
        return False

    @property
    def supports_native_tools(self) -> bool:
        """是否原生支持 function calling；否则 complete() 走 JSON 动作协议兜底。"""
        return False

    async def stream(
        self,
        messages: list[AgentMessage],
        *,
        tools: list[ToolSpec] | None = None,
        response_schema: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[StreamChunk]:
        """流式接口。默认实现退化为 complete() 一次性产出，保证所有 provider 都可被 Runtime 驱动；
        原生流式的 provider（Ollama、OpenAI 兼容）覆盖此方法逐 token 产出。"""
        turn = await self.complete(messages, tools=tools, response_schema=response_schema, **kwargs)
        if turn.content:
            yield StreamChunk(kind="token", text=turn.content)
        if turn.tool_calls:
            yield StreamChunk(kind="tool_calls", tool_calls=turn.tool_calls)
        yield StreamChunk(kind="done", finish_reason=turn.finish_reason)

    @property
    def base_url(self) -> str | None:
        return None

    @property
    def model(self) -> str | None:
        return None

    @property
    def transport(self) -> str | None:
        return None

    async def diagnose(self) -> dict[str, Any]:
        return {
            "reachable": self.configured,
            "last_error": None if self.configured else "provider not configured",
        }

    @abstractmethod
    async def _generate_text(self, prompt: str, **kwargs: Any) -> str:
        raise NotImplementedError

    async def complete(
        self,
        messages: list[AgentMessage],
        *,
        tools: list[ToolSpec] | None = None,
        response_schema: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> ModelTurn:
        """Provider-neutral completion.

        Providers without native tool calling receive a strict JSON action
        protocol. AgentRuntime validates and repairs that protocol; providers
        only normalize the model response into ModelTurn.
        """
        import json
        from uuid import uuid4

        system_parts: list[str] = []
        transcript: list[str] = []
        for message in messages:
            if message.role == "system":
                system_parts.append(message.content)
                continue
            if message.role == "tool":
                transcript.append(f"tool[{message.name or message.tool_call_id}]: {message.content}")
            else:
                transcript.append(f"{message.role}: {message.content}")

        if tools:
            manifest = [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                    "access": tool.access,
                }
                for tool in tools
            ]
            system_parts.append(
                "You are operating under a JSON action protocol. Return JSON only. "
                'Use {"type":"tool_calls","calls":[{"id":"call-1","name":"tool","arguments":{}}]} '
                'to call tools, or {"type":"final","content":"answer"} to finish. '
                "Never call a write tool. Available tools: "
                + json.dumps(manifest, ensure_ascii=False)
            )
        if response_schema:
            system_parts.append("Required response JSON schema: " + json.dumps(response_schema, ensure_ascii=False))

        content = await self._generate_text(
            "\n".join(transcript),
            system_prompt="\n\n".join(part for part in system_parts if part),
            **kwargs,
        )
        if not tools:
            return ModelTurn(content=content, provider=self.name, model=self.model)

        try:
            payload = json.loads(_strip_json_fence(content))
        except (TypeError, json.JSONDecodeError):
            return ModelTurn(
                content=content,
                finish_reason="invalid_action",
                provider=self.name,
                model=self.model,
            )
        if payload.get("type") == "tool_calls" and isinstance(payload.get("calls"), list):
            calls: list[ToolCall] = []
            for item in payload["calls"]:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip()
                arguments = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
                if name:
                    calls.append(ToolCall(id=str(item.get("id") or f"call-{uuid4()}"), name=name, arguments=arguments))
            return ModelTurn(
                tool_calls=tuple(calls),
                finish_reason="tool_calls" if calls else "invalid_action",
                provider=self.name,
                model=self.model,
            )
        if payload.get("type") == "final":
            return ModelTurn(content=str(payload.get("content") or ""), provider=self.name, model=self.model)
        return ModelTurn(content=content, finish_reason="invalid_action", provider=self.name, model=self.model)

def _strip_json_fence(value: str) -> str:
    text = (value or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines:
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text

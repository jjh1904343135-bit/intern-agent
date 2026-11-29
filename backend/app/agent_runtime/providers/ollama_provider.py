"""Ollama 原生 provider：``/api/chat`` + 原生 tools + 流式 + JSON Schema 结构化输出。

取代旧 ClaudeProvider 的 ``/api/generate`` 文本拼接方案：
- 历史以真实 messages 数组传递（含 assistant.tool_calls 与 role=tool 观察），不再压平成一段文本；
- 工具走 Ollama 原生 ``tools`` 参数，模型返回结构化 ``message.tool_calls``，不再靠提示词约定 JSON 再解析；
- ``stream: true`` 逐行 NDJSON，文本增量实时产出；
- 结构化输出用 ``format: <json schema>``，由 Ollama 做约束解码。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import httpx

from app.agent_runtime.contracts import AgentMessage, ModelTurn, StreamChunk, ToolCall, ToolSpec
from app.agent_runtime.providers.base import LLMProvider
from app.core.settings import settings


def ollama_format(schema: dict[str, Any]) -> dict[str, Any] | str:
    """决定 Ollama ``format`` 参数。

    Ollama 用 schema 做**约束解码**：schema 中没有声明的字段根本不会被生成。很多调用方的 schema
    只列了“需要校验的字段”（例如只声明 ``explanation``，下游却还读 ``matched_skills``），直接透传会让
    这些字段永远缺失（真实模型测试中发现面试官的 next_question 一直为空）。

    规则：调用方在顶层显式写 ``additionalProperties: false``，表示“这就是全部字段”，才透传做严格约束解码；
    否则用 ``"json"``——保证输出合法 JSON 而不限制字段，必填字段仍由 Runtime 校验。
    """
    if isinstance(schema, dict) and schema.get("additionalProperties") is False:
        return schema
    return "json"


def _with_schema_instruction(messages: list[AgentMessage], schema: dict[str, Any]) -> list[AgentMessage]:
    required = schema.get("required") or []
    instruction = (
        "\n\n输出格式：只输出一个 JSON 对象，符合以下 JSON Schema"
        + (f"，且必须包含字段：{', '.join(required)}" if required else "")
        + "。schema 未列出的有用字段也可以保留。\n"
        + json.dumps(schema, ensure_ascii=False)
    )
    result = list(messages)
    for index in range(len(result) - 1, -1, -1):
        if result[index].role == "system":
            item = result[index]
            result[index] = AgentMessage(role="system", content=item.content + instruction, name=item.name)
            return result
    return [AgentMessage(role="system", content=instruction.strip()), *result]


class OllamaProviderError(RuntimeError):
    def __init__(self, message: str, *, error_type: str = "provider_error") -> None:
        super().__init__(message)
        self.message = message
        self.error_type = error_type


class OllamaProvider(LLMProvider):
    def __init__(
        self,
        *,
        base_url: str | None = None,
        model: str | None = None,
        timeout_seconds: float | None = None,
        think: bool | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = (base_url or settings.ollama_base_url or "").rstrip("/")
        self._model = model or settings.ollama_model
        self._timeout = timeout_seconds or settings.ollama_timeout_seconds
        # qwen3 系列默认会输出 <think>；对话场景关闭以降低首 token 延迟，评测可单独打开。
        self._think = settings.ollama_think if think is None else think
        self._transport = transport

    @property
    def name(self) -> str:
        return "ollama"

    @property
    def configured(self) -> bool:
        return bool(self._base_url and self._model)

    @property
    def supports_stream(self) -> bool:
        return True

    @property
    def supports_native_tools(self) -> bool:
        return True

    @property
    def base_url(self) -> str | None:
        return self._base_url or None

    @property
    def model(self) -> str | None:
        return self._model

    @property
    def transport(self) -> str:
        return "ollama_chat"

    # ------------------------------------------------------------------ requests

    def _client(self) -> httpx.AsyncClient:
        # 连接/读取分开设置：本地大模型冷启动加载可能很慢，但连接失败要快速失败以便降级。
        timeout = httpx.Timeout(self._timeout, connect=5.0)
        return httpx.AsyncClient(timeout=timeout, transport=self._transport)

    def _payload(
        self,
        messages: list[AgentMessage],
        *,
        tools: list[ToolSpec] | None,
        response_schema: dict[str, Any] | None,
        stream: bool,
        kwargs: dict[str, Any],
    ) -> dict[str, Any]:
        options: dict[str, Any] = {}
        if kwargs.get("temperature") is not None:
            options["temperature"] = kwargs["temperature"]
        if kwargs.get("max_tokens"):
            options["num_predict"] = int(kwargs["max_tokens"])
        if settings.ollama_num_ctx:
            options["num_ctx"] = settings.ollama_num_ctx
        fmt = ollama_format(response_schema) if response_schema else None
        if fmt == "json":
            # 开放 schema 不做约束解码（否则未声明字段会被丢弃），但必须把字段契约告诉模型，
            # 否则模型不知道哪些字段必填（简历优化实测漏字段 → invalid_structured_response）。
            messages = _with_schema_instruction(messages, response_schema)
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": [self._message_dict(item) for item in messages],
            "stream": stream,
            "think": self._think,
            "keep_alive": settings.ollama_keep_alive,
        }
        if options:
            payload["options"] = options
        if tools:
            payload["tools"] = [tool.to_provider_dict() for tool in tools]
        if fmt is not None:
            payload["format"] = fmt
        return payload

    @staticmethod
    def _message_dict(message: AgentMessage) -> dict[str, Any]:
        payload: dict[str, Any] = {"role": message.role, "content": message.content or ""}
        if message.role == "assistant" and message.tool_calls:
            # Ollama 期望 arguments 为对象而非 JSON 字符串（与 OpenAI 不同）。
            payload["tool_calls"] = [
                {"function": {"name": call.name, "arguments": call.arguments}} for call in message.tool_calls
            ]
        if message.role == "tool":
            if message.name:
                payload["tool_name"] = message.name
        return payload

    @staticmethod
    def _parse_tool_calls(raw: Any) -> tuple[ToolCall, ...]:
        calls: list[ToolCall] = []
        for item in raw or []:
            function = item.get("function") if isinstance(item, dict) else None
            if not isinstance(function, dict) or not function.get("name"):
                continue
            arguments = function.get("arguments")
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except json.JSONDecodeError:
                    arguments = {"_raw": arguments}
            calls.append(
                ToolCall(
                    id=str(item.get("id") or f"call-{uuid4().hex[:12]}"),
                    name=str(function["name"]),
                    arguments=arguments if isinstance(arguments, dict) else {},
                )
            )
        return tuple(calls)

    # ------------------------------------------------------------------ public API

    async def stream(
        self,
        messages: list[AgentMessage],
        *,
        tools: list[ToolSpec] | None = None,
        response_schema: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[StreamChunk]:
        if not self.configured:
            raise OllamaProviderError("ollama provider not configured", error_type="not_configured")
        payload = self._payload(messages, tools=tools, response_schema=response_schema, stream=True, kwargs=kwargs)
        try:
            async with self._client() as client:
                async with client.stream("POST", f"{self._base_url}/api/chat", json=payload) as response:
                    if response.status_code >= 400:
                        body = (await response.aread()).decode("utf-8", "replace")[:300]
                        raise OllamaProviderError(f"ollama HTTP {response.status_code}: {body}", error_type="http_error")
                    async for line in response.aiter_lines():
                        if not line.strip():
                            continue
                        data = json.loads(line)
                        if data.get("error"):
                            raise OllamaProviderError(str(data["error"]), error_type="model_error")
                        message = data.get("message") or {}
                        if message.get("content"):
                            yield StreamChunk(kind="token", text=message["content"])
                        calls = self._parse_tool_calls(message.get("tool_calls"))
                        if calls:
                            yield StreamChunk(kind="tool_calls", tool_calls=calls)
                        if data.get("done"):
                            yield StreamChunk(
                                kind="done",
                                finish_reason=str(data.get("done_reason") or "stop"),
                                usage={
                                    "prompt_tokens": int(data.get("prompt_eval_count") or 0),
                                    "completion_tokens": int(data.get("eval_count") or 0),
                                },
                            )
                            return
        except httpx.HTTPError as exc:
            raise OllamaProviderError(f"{type(exc).__name__}: {exc}", error_type="network_error") from exc

    async def complete(
        self,
        messages: list[AgentMessage],
        *,
        tools: list[ToolSpec] | None = None,
        response_schema: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> ModelTurn:
        kwargs.pop("run_id", None)
        content: list[str] = []
        calls: list[ToolCall] = []
        finish_reason = "stop"
        usage: dict[str, int] = {}
        async for chunk in self.stream(messages, tools=tools, response_schema=response_schema, **kwargs):
            if chunk.kind == "token":
                content.append(chunk.text)
            elif chunk.kind == "tool_calls":
                calls.extend(chunk.tool_calls)
            elif chunk.kind == "done":
                finish_reason, usage = chunk.finish_reason, chunk.usage
        return ModelTurn(
            content="".join(content),
            tool_calls=tuple(calls),
            finish_reason="tool_calls" if calls else finish_reason,
            provider=self.name,
            model=self.model,
            raw_metadata={"usage": usage},
        )

    async def _generate_text(self, prompt: str, **kwargs: Any) -> str:
        system_prompt = kwargs.pop("system_prompt", None)
        messages = [AgentMessage(role="system", content=system_prompt)] if system_prompt else []
        messages.append(AgentMessage(role="user", content=prompt))
        return (await self.complete(messages, **kwargs)).content

    async def diagnose(self) -> dict[str, Any]:
        if not self.configured:
            return {"reachable": False, "last_error": "provider not configured"}
        try:
            async with self._client() as client:
                response = await client.get(f"{self._base_url}/api/tags")
                response.raise_for_status()
                names = {item.get("name") for item in response.json().get("models", [])}
        except httpx.HTTPError as exc:
            return {"reachable": False, "last_error": f"{type(exc).__name__}: {exc}"}
        if self._model not in names:
            return {"reachable": False, "tag_reachable": True, "last_error": f"model '{self._model}' not found"}
        return {"reachable": True, "last_error": None, "native_tools": True}

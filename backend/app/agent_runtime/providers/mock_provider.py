"""确定性 Mock Provider：本地开发与测试用，不需要模型或 API Key。

模拟一个“会用工具”的模型：第一轮按用户消息中的线索选择至多一个工具并给出参数，
看到工具观察后输出带 ``[MOCK_RESPONSE]`` 标记的最终回答；支持逐 token 流式。
它只用于保证链路可跑通，不代表真实模型的决策质量——真实质量由 evals 用真实模型衡量。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

from app.agent_runtime.contracts import AgentMessage, ModelTurn, StreamChunk, ToolCall, ToolSpec
from app.agent_runtime.providers.base import LLMProvider

# (线索词, 工具名, 参数构造)；按顺序匹配第一个命中的可用工具。
_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("提醒", "定时", "每天", "每周", "分钟后", "小时后", "明天", "列出我的定时任务"), "manage_scheduled_task"),
    (("投递记录", "投了", "进度", "跟进"), "application_list"),
    (("新闻", "动态", "最新", "趋势"), "news_search"),
    (("jvm", "redis", "mysql", "八股", "原理", "是什么", "讲一下"), "knowledge_search"),
    (("岗位", "实习", "职位", "招聘", "job"), "job_search"),
    (("简历", "resume"), "resume_profile"),
)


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

    @property
    def supports_native_tools(self) -> bool:
        return True

    async def diagnose(self) -> dict[str, Any]:
        return {"reachable": True, "last_error": None}

    async def _generate_text(self, prompt: str, **kwargs: Any) -> str:
        return f"[MOCK_RESPONSE] {prompt[:120]}"

    async def complete(
        self,
        messages: list[AgentMessage],
        *,
        tools: list[ToolSpec] | None = None,
        response_schema: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> ModelTurn:
        del kwargs
        user_text = next((item.content for item in reversed(messages) if item.role == "user"), "")
        observed = [item.name for item in messages if item.role == "tool" and item.name]
        if response_schema:
            return ModelTurn(content=json.dumps(_schema_stub(response_schema), ensure_ascii=False), provider=self.name, model=self.model)
        if tools and not observed:
            call = _pick_tool(user_text, tools)
            if call is not None:
                return ModelTurn(tool_calls=(call,), finish_reason="tool_calls", provider=self.name, model=self.model)
        # 像真实模型一样转述工具给出的结果说明（如定时任务的 reply）。
        relayed = _relayed_reply(messages)
        if relayed:
            return ModelTurn(content=f"[MOCK_RESPONSE] {relayed}", provider=self.name, model=self.model)
        prefix = "八股知识库参考：\n" if "knowledge_search" in observed else ""
        return ModelTurn(content=prefix + await self._generate_text(user_text), provider=self.name, model=self.model)

    async def stream(
        self,
        messages: list[AgentMessage],
        *,
        tools: list[ToolSpec] | None = None,
        response_schema: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[StreamChunk]:
        turn = await self.complete(messages, tools=tools, response_schema=response_schema, **kwargs)
        if turn.tool_calls:
            yield StreamChunk(kind="tool_calls", tool_calls=turn.tool_calls)
            yield StreamChunk(kind="done", finish_reason="tool_calls")
            return
        for index in range(0, len(turn.content), 12):
            yield StreamChunk(kind="token", text=turn.content[index : index + 12])
        yield StreamChunk(kind="done", usage={"prompt_tokens": 0, "completion_tokens": len(turn.content) // 2})


def _pick_tool(text: str, tools: list[ToolSpec]) -> ToolCall | None:
    available = {tool.name for tool in tools}
    lowered = text.lower()
    for cues, name in _RULES:
        if name in available and any(cue in lowered for cue in cues):
            return ToolCall(id=f"call-{uuid4().hex[:8]}", name=name, arguments=_arguments(name, text))
    return None


def _arguments(name: str, text: str) -> dict[str, Any]:
    query = text.strip()[:200]
    if name in {"knowledge_search", "news_search"}:
        return {"query": query}
    if name == "job_search":
        return {"keyword": query[:40]}
    if name == "manage_scheduled_task":
        return {"action": "create", "request": query}
    return {}


def _schema_stub(schema: dict[str, Any]) -> Any:
    kind = schema.get("type")
    if kind == "object":
        properties = schema.get("properties") or {}
        return {key: _schema_stub(value) for key, value in properties.items() if key in (schema.get("required") or properties)}
    if kind == "array":
        return []
    if kind in {"integer", "number"}:
        return 0
    if kind == "boolean":
        return False
    if isinstance(schema.get("enum"), list) and schema["enum"]:
        return schema["enum"][0]
    return "mock"


def _relayed_reply(messages: list[AgentMessage]) -> str | None:
    for item in reversed(messages):
        if item.role != "tool":
            continue
        try:
            payload = json.loads(item.content)
        except (TypeError, json.JSONDecodeError):
            return None
        reply = payload.get("reply") if isinstance(payload, dict) else None
        return str(reply) if reply else None
    return None

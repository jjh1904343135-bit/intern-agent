from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from app.agents.runtime import AgentContext, AgentMessage, AgentPolicy, AgentRunner, ModelTurn, ToolCall, ToolSpec
from app.core.providers.base import LLMProvider


class TurnProvider(LLMProvider):
    def __init__(self, turns: list[ModelTurn]) -> None:
        self.turns = list(turns)
        self.seen_tools: list[list[str]] = []

    @property
    def name(self) -> str:
        return "turn-provider"

    @property
    def model(self) -> str:
        return "turn-model"

    async def generate(self, prompt: str, **kwargs) -> str:
        return prompt

    async def stream_generate(self, prompt: str, **kwargs) -> AsyncIterator[str]:
        yield prompt

    async def complete(self, messages, *, tools=None, response_schema=None, **kwargs) -> ModelTurn:
        del messages, response_schema, kwargs
        self.seen_tools.append([tool.name for tool in tools or []])
        return self.turns.pop(0)


class MemoryRecorder:
    def __init__(self) -> None:
        self.started = None
        self.steps = []
        self.finished = None

    def start(self, **payload) -> None:
        self.started = payload

    def record_step(self, step) -> None:
        self.steps.append(step)

    def finish(self, **payload) -> None:
        self.finished = payload


@pytest.mark.asyncio
async def test_runtime_executes_model_requested_read_tool_and_feeds_observation_back() -> None:
    provider = TurnProvider(
        [
            ModelTurn(tool_calls=(ToolCall(id="call-1", name="knowledge_search", arguments={"query": "JVM"}),), finish_reason="tool_calls"),
            ModelTurn(content="根据知识库证据回答。", finish_reason="stop"),
        ]
    )
    calls: list[ToolCall] = []

    async def execute(call: ToolCall) -> dict:
        calls.append(call)
        return {"total": 1, "hits": [{"question": "JVM"}]}

    result = await AgentRunner().execute(
        agent_name="chat_assistant",
        context=AgentContext(provider=provider, request_id="run-1", assistant_type="ai_assistant"),
        messages=[AgentMessage(role="user", content="JVM 怎么答")],
        tools=[
            ToolSpec(
                name="knowledge_search",
                description="知识库检索",
                parameters={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
            )
        ],
        tool_executor=execute,
        policy=AgentPolicy(mode="autonomous", max_model_rounds=4, max_tool_calls=6),
    )

    assert result.status == "completed"
    assert result.content == "根据知识库证据回答。"
    assert calls[0].arguments == {"query": "JVM"}
    assert result.tool_results["knowledge_search"]["total"] == 1
    assert [step.kind for step in result.steps] == ["model", "tool_call", "tool_result", "model"]


@pytest.mark.asyncio
async def test_runtime_does_not_expose_write_tools_and_rejects_forged_call() -> None:
    provider = TurnProvider(
        [
            ModelTurn(tool_calls=(ToolCall(id="call-1", name="create_application", arguments={}),), finish_reason="tool_calls"),
            ModelTurn(content="无法执行写操作。", finish_reason="stop"),
        ]
    )

    async def should_not_run(call: ToolCall) -> dict:
        raise AssertionError(f"write tool executed: {call.name}")

    result = await AgentRunner().execute(
        agent_name="chat_assistant",
        context=AgentContext(provider=provider, request_id="run-2", assistant_type="ai_assistant"),
        messages=[AgentMessage(role="user", content="自动投递")],
        tools=[ToolSpec(name="create_application", description="写入投递", parameters={"type": "object", "properties": {}}, access="write")],
        tool_executor=should_not_run,
    )

    assert provider.seen_tools[0] == []
    rejected = [step for step in result.steps if step.kind == "tool_call"]
    assert rejected[0].error_code == "unknown_or_unavailable_tool"
    assert result.content == "无法执行写操作。"


@pytest.mark.asyncio
async def test_runtime_allows_one_invalid_action_repair_then_fails() -> None:
    provider = TurnProvider(
        [
            ModelTurn(content="bad", finish_reason="invalid_action"),
            ModelTurn(content="still bad", finish_reason="invalid_action"),
        ]
    )
    result = await AgentRunner().execute(
        agent_name="chat_assistant",
        context=AgentContext(provider=provider, request_id="run-3", assistant_type="ai_assistant"),
        messages=[AgentMessage(role="user", content="查资料")],
        tools=[ToolSpec(name="knowledge_search", description="检索", parameters={"type": "object", "properties": {}})],
        tool_executor=lambda call: None,  # type: ignore[arg-type]
    )

    assert result.status == "failed"
    assert result.finish_reason == "invalid_model_action"
    assert result.issues.count("invalid_model_action") == 2


@pytest.mark.asyncio
async def test_runtime_records_safe_ordered_run_steps() -> None:
    provider = TurnProvider([ModelTurn(content="完成", finish_reason="stop")])
    recorder = MemoryRecorder()
    result = await AgentRunner().execute(
        agent_name="resume_scorer",
        context=AgentContext(
            provider=provider,
            request_id="request-1",
            assistant_type="resume_assistant",
            metadata={"run_key": "resume-run-1", "workflow": "resume_score", "user_id": None, "run_recorder": recorder},
        ),
        messages=[AgentMessage(role="user", content="敏感简历原文不会进入运行摘要")],
    )

    assert result.status == "completed"
    assert recorder.started["run_key"] == "resume-run-1"
    assert [step.sequence for step in recorder.steps] == [1]
    assert recorder.steps[0].input_summary == {"round": 1, "message_count": 1, "tool_count": 0}
    assert recorder.finished["status"] == "completed"

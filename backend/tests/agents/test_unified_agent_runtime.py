from __future__ import annotations

import asyncio

import pytest

from app.agent_runtime import AgentMessage, AgentRuntime, ModelTurn, RuntimePolicy, RuntimeRequest, ToolCall, ToolSpec


class SequenceProvider:
    name = "test"
    model = "test-model"

    def __init__(self, turns: list[ModelTurn]):
        self.turns = list(turns)
        self.messages: list[list[AgentMessage]] = []

    async def complete(self, messages, **kwargs):
        self.messages.append(list(messages))
        turn = self.turns.pop(0)
        return ModelTurn(content=turn.content, tool_calls=turn.tool_calls, finish_reason=turn.finish_reason, provider=self.name, model=self.model)


def make_request(provider, *, tools=(), policy=None, mode="agent"):
    return RuntimeRequest(
        run_key="chat:test",
        request_id="request-test",
        workflow="chat",
        component="chat_agent",
        assistant_type="ai_assistant",
        mode=mode,
        messages=(AgentMessage(role="user", content="find jobs"),),
        tools=tuple(tools),
        policy=policy or RuntimePolicy(),
    )


@pytest.mark.asyncio
async def test_runtime_preserves_repeated_tool_calls_by_call_id_and_feeds_observations_back():
    provider = SequenceProvider([
        ModelTurn(tool_calls=(ToolCall("call-1", "job_search", {"keyword": "Java"}),), finish_reason="tool_calls"),
        ModelTurn(tool_calls=(ToolCall("call-2", "job_search", {"keyword": "Python"}),), finish_reason="tool_calls"),
        ModelTurn(content="done"),
    ])
    seen: list[str] = []

    async def execute(call):
        seen.append(call.id)
        return {"jobs": [{"title": call.arguments["keyword"]}]}

    tool = ToolSpec("job_search", "search", {"type": "object", "properties": {"keyword": {"type": "string"}}, "required": ["keyword"]})
    result = await AgentRuntime(provider=provider).execute(make_request(provider, tools=(tool,)), tool_executor=execute)

    assert result.content == "done"
    assert seen == ["call-1", "call-2"]
    assert [item.call_id for item in result.observations.all("job_search")] == ["call-1", "call-2"]
    assert result.observations.latest("job_search").call_id == "call-2"
    assert [message.tool_call_id for message in provider.messages[-1] if message.role == "tool"] == ["call-1", "call-2"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "call", "error"),
    [
        (ToolSpec("known", "known", {"type": "object", "properties": {}}), ToolCall("x", "unknown", {}), "unknown_or_unavailable_tool"),
        (ToolSpec("write_db", "write", {"type": "object", "properties": {}}, access="write"), ToolCall("x", "write_db", {}), "write_tool_forbidden"),
        (ToolSpec("known", "known", {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}), ToolCall("x", "known", {}), "invalid_tool_arguments"),
    ],
)
async def test_runtime_returns_policy_rejections_as_observations(tool, call, error):
    provider = SequenceProvider([ModelTurn(tool_calls=(call,), finish_reason="tool_calls"), ModelTurn(content="safe answer")])
    executed = False

    async def execute(_call):
        nonlocal executed
        executed = True
        return {}

    result = await AgentRuntime(provider=provider).execute(make_request(provider, tools=(tool,)), tool_executor=execute)
    assert executed is False
    assert result.observations.items[0].error_code == error
    assert result.observations.items[0].call_id == "x"


@pytest.mark.asyncio
async def test_runtime_reports_timeout_and_truncates_model_observation():
    provider = SequenceProvider([ModelTurn(tool_calls=(ToolCall("slow", "read", {}),), finish_reason="tool_calls"), ModelTurn(content="fallback")])

    async def execute(_call):
        await asyncio.sleep(0.02)
        return {"content": "x" * 100}

    policy = RuntimePolicy(tool_timeout_seconds=0.001, tool_result_char_limit=20)
    result = await AgentRuntime(provider=provider).execute(make_request(provider, tools=(ToolSpec("read", "read", {"type": "object", "properties": {}}),), policy=policy), tool_executor=execute)
    assert result.observations.items[0].error_code == "tool_timeout"
    assert len(result.observations.items[0].model_content) <= 20


@pytest.mark.asyncio
async def test_runtime_stops_at_model_round_limit():
    provider = SequenceProvider([
        ModelTurn(tool_calls=(ToolCall("1", "read", {}),), finish_reason="tool_calls"),
        ModelTurn(tool_calls=(ToolCall("2", "read", {}),), finish_reason="tool_calls"),
    ])
    policy = RuntimePolicy(max_model_rounds=2)
    result = await AgentRuntime(provider=provider).execute(
        make_request(provider, tools=(ToolSpec("read", "read", {"type": "object", "properties": {}}),), policy=policy),
        tool_executor=lambda _call: asyncio.sleep(0, result={"ok": True}),
    )
    assert result.status == "limit_exceeded"
    assert result.finish_reason == "model_round_limit_exceeded"


@pytest.mark.asyncio
async def test_model_task_rejects_tools():
    provider = SequenceProvider([ModelTurn(content="unused")])
    with pytest.raises(ValueError, match="cannot expose tools"):
        await AgentRuntime(provider=provider).execute(make_request(provider, mode="model_task", tools=(ToolSpec("read", "", {}),)))

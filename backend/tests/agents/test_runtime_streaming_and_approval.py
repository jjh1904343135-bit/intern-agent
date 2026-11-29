"""新版 Runtime 能力：事件流、错误即观察的自我纠正、写工具审批挂起与断点恢复。"""

from __future__ import annotations

import json

import pytest

from app.agent_runtime import (
    AgentMessage,
    AgentRuntime,
    ApprovalDecision,
    RuntimeCheckpoint,
    RuntimeRequest,
    ToolCall,
    ToolSpec,
)
from app.agent_runtime.contracts import StreamChunk
from app.agent_runtime.runtime import _RunState


class StreamingProvider:
    """按脚本逐轮产出 StreamChunk，模拟原生流式 provider。"""

    name = "stream-test"
    model = "stream-model"

    def __init__(self, rounds: list[list[StreamChunk]]):
        self.rounds = list(rounds)
        self.seen: list[list[AgentMessage]] = []
        self.seen_tools: list[list[str]] = []

    async def stream(self, messages, *, tools=None, response_schema=None, **kwargs):
        self.seen.append(list(messages))
        self.seen_tools.append([tool.name for tool in tools or []])
        for chunk in self.rounds.pop(0):
            yield chunk


def tokens(*parts: str) -> list[StreamChunk]:
    return [StreamChunk(kind="token", text=part) for part in parts] + [
        StreamChunk(kind="done", usage={"completion_tokens": len(parts)})
    ]


def calls(*items: ToolCall) -> list[StreamChunk]:
    return [StreamChunk(kind="tool_calls", tool_calls=tuple(items)), StreamChunk(kind="done", finish_reason="tool_calls")]


SEARCH = ToolSpec("job_search", "search", {"type": "object", "properties": {"keyword": {"type": "string"}}, "required": ["keyword"]})
UPDATE = ToolSpec(
    "update_application_status",
    "update",
    {
        "type": "object",
        "properties": {"application_id": {"type": "string"}, "status": {"type": "string", "enum": ["applied", "closed"]}},
        "required": ["application_id", "status"],
    },
    access="write",
    requires_approval=True,
)
WRITE_CALL = ToolCall("w1", "update_application_status", {"application_id": "a1", "status": "applied"})


def request(*tools: ToolSpec) -> RuntimeRequest:
    return RuntimeRequest(
        run_key="run-1",
        request_id="req-1",
        workflow="chat",
        component="chat_agent",
        assistant_type="ai_assistant",
        mode="agent",
        messages=(AgentMessage(role="user", content="hi"),),
        tools=tools,
    )


async def collect(gen):
    return [event async for event in gen]


@pytest.mark.asyncio
async def test_run_streams_tokens_tool_events_and_done_in_order():
    provider = StreamingProvider([calls(ToolCall("c1", "job_search", {"keyword": "agent"})), tokens("找到", "3 个岗位")])

    async def executor(call):
        return {"jobs": [1, 2, 3]}

    events = await collect(AgentRuntime(provider=provider).run(request(SEARCH), tool_executor=executor))

    assert [e.type for e in events] == ["round", "tool_call", "tool_result", "round", "token", "token", "done"]
    assert "".join(e.data["text"] for e in events if e.type == "token") == "找到3 个岗位"
    assert events[-1].data["status"] == "completed"
    assert events[-1].data["usage"]["completion_tokens"] == 2
    # 第二轮模型看到 assistant.tool_calls 与 tool 观察：真实多轮消息，而非压平文本
    assert [m.role for m in provider.seen[1]] == ["user", "assistant", "tool"]


@pytest.mark.asyncio
async def test_invalid_arguments_are_fed_back_so_model_can_self_correct():
    provider = StreamingProvider([
        calls(ToolCall("bad", "job_search", {"query": "agent"})),  # 参数名错误
        calls(ToolCall("good", "job_search", {"keyword": "agent"})),
        tokens("ok"),
    ])
    executed: list[str] = []

    async def executor(call):
        executed.append(call.id)
        return {"jobs": []}

    events = await collect(AgentRuntime(provider=provider).run(request(SEARCH), tool_executor=executor))

    assert executed == ["good"]
    feedback = json.loads(provider.seen[1][-1].content)
    assert feedback["error"] == "invalid_tool_arguments"
    assert feedback["expected_schema"]["required"] == ["keyword"]
    assert events[-1].data["status"] == "completed"


@pytest.mark.asyncio
async def test_write_tool_suspends_for_approval_and_is_not_executed():
    provider = StreamingProvider([calls(WRITE_CALL)])
    executed: list[str] = []

    async def executor(call):
        executed.append(call.id)
        return {"ok": True}

    state = _RunState()
    events = await collect(AgentRuntime(provider=provider).run(request(SEARCH, UPDATE), tool_executor=executor, _state=state))

    assert executed == []
    approval = next(e for e in events if e.type == "approval_required")
    assert approval.data["calls"][0]["tool_name"] == "update_application_status"
    assert events[-1].data["status"] == "awaiting_approval"
    assert "update_application_status" in provider.seen_tools[0]
    assert state.checkpoint is not None and state.checkpoint.pending_calls[0].id == "w1"


@pytest.mark.asyncio
async def test_resume_after_approval_executes_with_edited_args_and_continues():
    state = _RunState()
    await collect(AgentRuntime(provider=StreamingProvider([calls(WRITE_CALL)])).run(request(UPDATE), _state=state))
    # 断点可 JSON 序列化落库后还原
    restored = RuntimeCheckpoint.from_dict(json.loads(json.dumps(state.checkpoint.to_dict())))

    executed: list[dict] = []

    async def executor(call):
        executed.append(call.arguments)
        return {"ok": True, "status": call.arguments["status"]}

    second = StreamingProvider([tokens("已更新为 closed")])
    events = await collect(
        AgentRuntime(provider=second).run(
            request(UPDATE),
            tool_executor=executor,
            checkpoint=restored,
            decisions=[ApprovalDecision(call_id="w1", approved=True, arguments={"application_id": "a1", "status": "closed"})],
        )
    )

    assert executed == [{"application_id": "a1", "status": "closed"}]
    assert [e.type for e in events][:2] == ["tool_call", "tool_result"]
    assert events[-1].data["status"] == "completed"
    assert [m.role for m in second.seen[0]] == ["user", "assistant", "tool"]


@pytest.mark.asyncio
async def test_rejected_approval_becomes_observation_and_tool_never_runs():
    state = _RunState()
    await collect(AgentRuntime(provider=StreamingProvider([calls(WRITE_CALL)])).run(request(UPDATE), _state=state))

    async def executor(call):
        raise AssertionError("must not run")

    second = StreamingProvider([tokens("好的，不修改")])
    events = await collect(
        AgentRuntime(provider=second).run(
            request(UPDATE),
            tool_executor=executor,
            checkpoint=state.checkpoint,
            decisions=[ApprovalDecision(call_id="w1", approved=False, reason="先不改")],
        )
    )
    observation = json.loads(second.seen[0][-1].content)
    assert observation["error"] == "approval_rejected"
    assert observation["reason"] == "先不改"
    assert events[-1].data["status"] == "completed"


@pytest.mark.asyncio
async def test_execute_without_approver_hides_and_forbids_write_tools():
    provider = StreamingProvider([calls(WRITE_CALL), tokens("done")])
    result = await AgentRuntime(provider=provider).execute(request(UPDATE), tool_executor=None)
    assert provider.seen_tools[0] == []  # 非交互调用方看不到写工具
    assert result.observations.items[0].error_code == "write_tool_forbidden"


@pytest.mark.asyncio
async def test_provider_failure_emits_error_and_failed_done():
    class Broken:
        name, model = "broken", "x"

        async def stream(self, *args, **kwargs):
            raise ConnectionError("down")
            yield  # pragma: no cover

    events = await collect(AgentRuntime(provider=Broken()).run(request(SEARCH)))
    assert [e.type for e in events] == ["round", "error", "done"]
    assert events[-1].data["finish_reason"] == "provider_error"


@pytest.mark.asyncio
async def test_truncated_model_view_keeps_full_structured_result_for_program():
    # 回归：真实知识库结果超过截断上限后，下游从截断 JSON 反解析得到 str 导致崩溃
    from app.agent_runtime import RuntimePolicy

    provider = StreamingProvider([calls(ToolCall("c1", "job_search", {"keyword": "x"})), tokens("ok")])
    big = {"jobs": [{"title": "t" * 200} for _ in range(50)]}

    async def executor(call):
        return big

    req = RuntimeRequest(
        run_key="r", request_id="r", workflow="chat", component="c", assistant_type="a", mode="agent",
        messages=(AgentMessage(role="user", content="hi"),), tools=(SEARCH,), policy=RuntimePolicy(tool_result_char_limit=500),
    )
    result = await AgentRuntime(provider=provider).execute(req, tool_executor=executor)
    observation = result.observations.items[0]
    assert len(observation.model_content) == 500
    assert result.observations.latest_payloads()["job_search"] == big

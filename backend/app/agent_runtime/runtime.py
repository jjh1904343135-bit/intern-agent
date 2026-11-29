"""Agent Runtime：模型 → 工具 → 观察 的循环，以事件流对外暴露。

设计要点（面试可讲）：
1. **事件流**：``run()`` 是 async generator，逐个产出 token / tool_call / tool_result /
   approval_required / done 事件；HTTP 层直接转 SSE，前端看到真实的逐 token 输出与工具轨迹。
   ``execute()`` 只是把事件流消费完、聚合成 RuntimeResult，供非交互调用方（面试评分、简历解析等）复用。
2. **错误即观察**：未知工具、参数不合法、超时、异常都转成 role=tool 的观察回灌给模型，
   让模型自我纠正，而不是直接终止整个运行。
3. **人在回路（HITL）**：``requires_approval`` 的写工具不会被执行，Runtime 把完整状态
   （对话、待执行调用、计数器）打包成 ``RuntimeCheckpoint`` 并挂起；审批后 ``resume()``
   从断点继续——与 LangGraph interrupt 同构，但完全自研、可序列化落库。
4. **预算**：模型轮数、工具调用数、单工具超时、观察截断均由 RuntimePolicy 约束。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.agent_runtime.contracts import (
    AgentEvent,
    AgentMessage,
    ModelTurn,
    ObservationCollection,
    RuntimeRequest,
    RuntimeResult,
    RuntimeStep,
    StreamChunk,
    ToolCall,
    ToolObservation,
    ToolSpec,
)

ToolExecutor = Callable[[ToolCall], Awaitable[dict[str, Any]]]

FINAL_STRUCTURED_INSTRUCTION = "基于以上对话与工具观察，按要求的 JSON schema 输出最终结果。只输出 JSON。"


@dataclass
class RuntimeCheckpoint:
    """可序列化的运行快照：审批挂起时落库，恢复时据此重建循环状态。"""

    conversation: list[AgentMessage]
    pending_calls: list[ToolCall]
    round_index: int
    tool_call_count: int
    observations: list[ToolObservation] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "conversation": [_message_to_dict(item) for item in self.conversation],
            "pending_calls": [_call_to_dict(item) for item in self.pending_calls],
            "round_index": self.round_index,
            "tool_call_count": self.tool_call_count,
            "observations": [
                {
                    "call_id": item.call_id,
                    "tool_name": item.tool_name,
                    "status": item.status,
                    "model_content": item.model_content,
                    "safe_summary": item.safe_summary,
                    "error_code": item.error_code,
                }
                for item in self.observations
            ],
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "RuntimeCheckpoint":
        return cls(
            conversation=[_message_from_dict(item) for item in payload["conversation"]],
            pending_calls=[_call_from_dict(item) for item in payload["pending_calls"]],
            round_index=int(payload["round_index"]),
            tool_call_count=int(payload["tool_call_count"]),
            observations=[ToolObservation(**item) for item in payload.get("observations", [])],
        )


@dataclass(frozen=True)
class ApprovalDecision:
    call_id: str
    approved: bool
    arguments: dict[str, Any] | None = None  # 允许审批人修改参数后再执行
    reason: str | None = None


class AgentRuntime:
    """唯一模型执行入口。

    ``agent`` 模式拥有模型—工具—观察循环；``model_task`` 模式只执行一次
    受约束模型调用。业务工作流负责创建和结束 trace，Runtime 只追加真实步骤。
    """

    def __init__(self, *, provider=None) -> None:
        self.provider = provider

    # ------------------------------------------------------------------ public

    async def execute(self, request: RuntimeRequest, *, tool_executor: ToolExecutor | None = None) -> RuntimeResult:
        """非交互执行：消费完整事件流并聚合结果。没有审批人，所以写工具一律拒绝。"""
        state = _RunState()
        async for event in self.run(request, tool_executor=tool_executor, allow_approval=False, _state=state):
            del event
        return state.result

    async def run(
        self,
        request: RuntimeRequest,
        *,
        tool_executor: ToolExecutor | None = None,
        allow_approval: bool = True,
        checkpoint: RuntimeCheckpoint | None = None,
        decisions: list[ApprovalDecision] | None = None,
        _state: "_RunState | None" = None,
    ) -> AsyncIterator[AgentEvent]:
        """流式执行。传入 ``checkpoint`` + ``decisions`` 即为从审批断点恢复。"""
        if request.mode == "model_task" and request.tools:
            raise ValueError("model_task mode cannot expose tools")
        state = _state or _RunState()
        provider = self._resolve_provider()
        loop = _Loop(self, request, provider, tool_executor, allow_approval, state)
        async for event in loop.drive(checkpoint=checkpoint, decisions=decisions or []):
            yield event

    def _resolve_provider(self):
        if self.provider is not None:
            return self.provider
        from app.agent_runtime.providers.factory import get_provider

        return get_provider()

    # ------------------------------------------------------------------ validation (static, reused)

    @staticmethod
    def _validate_tool_call(*, tool: ToolSpec | None, call: ToolCall, allow_write: bool = False) -> str | None:
        if tool is None:
            return "unknown_or_unavailable_tool"
        if tool.access != "read" and not allow_write:
            return "write_tool_forbidden"
        schema = tool.parameters or {}
        required = schema.get("required") if isinstance(schema.get("required"), list) else []
        if any(key not in call.arguments for key in required):
            return "invalid_tool_arguments"
        properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        if any(key not in properties for key in call.arguments):
            return "invalid_tool_arguments"
        for key, value in call.arguments.items():
            definition = properties.get(key) or {}
            if not AgentRuntime._matches_json_type(value, definition.get("type")):
                return "invalid_tool_arguments"
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                if definition.get("minimum") is not None and value < definition["minimum"]:
                    return "invalid_tool_arguments"
                if definition.get("maximum") is not None and value > definition["maximum"]:
                    return "invalid_tool_arguments"
            if isinstance(value, str):
                if definition.get("minLength") is not None and len(value) < definition["minLength"]:
                    return "invalid_tool_arguments"
                if definition.get("maxLength") is not None and len(value) > definition["maxLength"]:
                    return "invalid_tool_arguments"
            if definition.get("enum") is not None and value not in definition["enum"]:
                return "invalid_tool_arguments"
            if isinstance(value, list) and isinstance(definition.get("items"), dict):
                if any(not AgentRuntime._matches_json_type(item, definition["items"].get("type")) for item in value):
                    return "invalid_tool_arguments"
        return None

    @staticmethod
    def _describe_validation_error(tool: ToolSpec | None, call: ToolCall, error: str) -> dict[str, Any]:
        """给模型看的可操作错误信息，帮助它在下一轮修正调用。"""
        payload: dict[str, Any] = {"ok": False, "error": error}
        if error == "invalid_tool_arguments" and tool is not None:
            payload["hint"] = "参数不符合 schema，请按 expected_schema 重新调用，或改为直接回答。"
            payload["expected_schema"] = tool.parameters
            payload["received_arguments"] = call.arguments
        elif error == "unknown_or_unavailable_tool":
            payload["hint"] = "该工具不存在或不可用，请只使用已提供的工具。"
        elif error == "write_tool_forbidden":
            payload["hint"] = "当前会话不允许执行写操作，请告知用户需要在应用内手动完成。"
        return payload

    @staticmethod
    def _matches_json_type(value: Any, expected: Any) -> bool:
        if expected is None:
            return True
        choices = expected if isinstance(expected, list) else [expected]
        pairs = {
            "null": value is None,
            "string": isinstance(value, str),
            "boolean": isinstance(value, bool),
            "integer": isinstance(value, int) and not isinstance(value, bool),
            "number": isinstance(value, (int, float)) and not isinstance(value, bool),
            "array": isinstance(value, list),
            "object": isinstance(value, dict),
        }
        return any(bool(pairs.get(str(choice))) for choice in choices)

    @classmethod
    def _matches_response_schema(cls, content: str, schema: dict[str, Any]) -> bool:
        text = _strip_fence(content)
        try:
            payload = json.loads(text)
        except (TypeError, json.JSONDecodeError):
            return False
        if not cls._matches_json_type(payload, schema.get("type")):
            return False
        if isinstance(payload, dict):
            required = schema.get("required") if isinstance(schema.get("required"), list) else []
            if any(key not in payload for key in required):
                return False
            properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
            for key, definition in properties.items():
                if key in payload and isinstance(definition, dict) and not cls._matches_json_type(payload[key], definition.get("type")):
                    return False
        return True

    @staticmethod
    def _safe_summary(value: dict[str, Any]) -> dict[str, Any]:
        blocked = {"raw_prompt", "prompt", "messages", "resume_text", "raw_jd", "content", "api_key", "token", "secret"}
        summary: dict[str, Any] = {}
        for key, item in value.items():
            if str(key).lower() in blocked:
                continue
            if isinstance(item, (str, int, float, bool)) or item is None:
                summary[str(key)] = item[:240] if isinstance(item, str) else item
            elif isinstance(item, list):
                summary[str(key)] = {"count": len(item)}
                if key in {"items", "results", "hits", "jobs"}:
                    summary["result_count"] = len(item)
            elif isinstance(item, dict):
                summary[str(key)] = {"keys": list(item)[:20]}
        return summary


# ---------------------------------------------------------------------- loop internals


@dataclass
class _RunState:
    """run() 过程中累积的结果，execute() 和 workflow 读取它构造最终响应。"""

    content: str = ""
    status: str = "running"
    finish_reason: str = ""
    provider: str | None = None
    model: str | None = None
    steps: list[RuntimeStep] = field(default_factory=list)
    observations: list[ToolObservation] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=lambda: {"prompt_tokens": 0, "completion_tokens": 0})
    checkpoint: RuntimeCheckpoint | None = None

    @property
    def result(self) -> RuntimeResult:
        return RuntimeResult(
            content=self.content,
            status=self.status,
            finish_reason=self.finish_reason,
            provider=self.provider,
            model=self.model,
            steps=tuple(self.steps),
            observations=ObservationCollection(tuple(self.observations)),
            issues=tuple(self.issues),
        )


class _Loop:
    def __init__(self, runtime: AgentRuntime, request: RuntimeRequest, provider, tool_executor, allow_approval: bool, state: _RunState):
        self.runtime = runtime
        self.request = request
        self.provider = provider
        self.tool_executor = tool_executor
        self.allow_approval = allow_approval
        self.state = state
        self.tool_map = {tool.name: tool for tool in request.tools}
        # 写工具只在交互会话（allow_approval=True，有用户在场）中对模型可见：
        # 低风险写工具直接执行，高风险写工具（requires_approval）挂起等待审批。
        self.visible_tools = [tool for tool in request.tools if tool.access == "read" or allow_approval]
        self.max_rounds = max(1, request.policy.max_model_rounds if request.mode == "agent" else 1)
        # agent 模式 + 工具 + 结构化输出：schema 只约束最终轮，否则模型第一轮就被迫输出 JSON、无法调用工具。
        self.structured_after_tools = bool(request.mode == "agent" and request.response_schema and self.visible_tools)

    # -------------------------------------------------------------- driver

    async def drive(self, *, checkpoint: RuntimeCheckpoint | None, decisions: list[ApprovalDecision]) -> AsyncIterator[AgentEvent]:
        if checkpoint is None:
            conversation = list(self.request.messages)
            round_index, tool_call_count = 0, 0
        else:
            conversation = list(checkpoint.conversation)
            round_index, tool_call_count = checkpoint.round_index, checkpoint.tool_call_count
            self.state.observations.extend(checkpoint.observations)
            # 恢复：先按审批结果处理挂起的调用，再继续正常循环。
            by_id = {item.call_id: item for item in decisions}
            for call in checkpoint.pending_calls:
                decision = by_id.get(call.id)
                async for event in self._resolve_pending(call, decision, conversation):
                    yield event

        while round_index < self.max_rounds:
            round_index += 1
            yield AgentEvent("round", {"round": round_index})
            turn: ModelTurn | None = None
            async for item in self._model_round(conversation, round_index):
                if isinstance(item, AgentEvent):
                    yield item
                else:
                    turn = item
            if turn is None:  # provider 失败，_model_round 已写入终态
                yield self._done_event()
                return

            if self.request.mode == "model_task" and turn.tool_calls:
                self._finish("", "failed", "tool_call_forbidden_in_model_task", issue="tool_call_forbidden_in_model_task")
                yield self._done_event()
                return

            if not turn.tool_calls:
                if self.structured_after_tools:
                    # ReAct + 结构化抽取：工具轮自由推理，结束后再用一轮带 schema 约束、无工具的调用产出最终 JSON。
                    conversation.append(AgentMessage(role="assistant", content=turn.content))
                    conversation.append(AgentMessage(role="user", content=FINAL_STRUCTURED_INSTRUCTION))
                    final: ModelTurn | None = None
                    async for item in self._model_round(conversation, round_index + 1, structured=True):
                        if isinstance(item, AgentEvent):
                            yield item
                        else:
                            final = item
                    if final is None:
                        yield self._done_event()
                        return
                    turn = final
                self._finish_with_content(turn)
                yield self._done_event()
                return

            conversation.append(AgentMessage(role="assistant", content=turn.content, tool_calls=turn.tool_calls))
            pending: list[ToolCall] = []
            for call in turn.tool_calls:
                tool_call_count += 1
                if tool_call_count > self.request.policy.max_tool_calls:
                    self._finish("", "limit_exceeded", "tool_call_limit_exceeded", issue="tool_call_limit_exceeded")
                    yield self._done_event()
                    return
                tool = self.tool_map.get(call.name)
                needs_approval = bool(tool and tool.access == "write" and tool.requires_approval and self.allow_approval)
                if needs_approval:
                    error = self.runtime._validate_tool_call(tool=tool, call=call, allow_write=True)
                    if error is None:
                        pending.append(call)
                        continue
                # 交互会话中的低风险写工具可直接执行；非交互调用一律禁止写。
                async for event in self._execute_call(call, conversation, approved=self.allow_approval):
                    yield event

            if pending:
                # 挂起：保存断点，等待审批。审批 API 会以 checkpoint + decisions 调用 run() 恢复。
                self.state.checkpoint = RuntimeCheckpoint(
                    conversation=conversation,
                    pending_calls=pending,
                    round_index=round_index,
                    tool_call_count=tool_call_count,
                    observations=list(self.state.observations),
                )
                self.state.status = "awaiting_approval"
                self.state.finish_reason = "awaiting_approval"
                for call in pending:
                    self._record("approval", "pending", tool_name=call.name, input_summary={"argument_keys": sorted(call.arguments)})
                yield AgentEvent(
                    "approval_required",
                    {
                        "calls": [
                            {
                                "call_id": call.id,
                                "tool_name": call.name,
                                "arguments": call.arguments,
                                "description": self.tool_map[call.name].description,
                            }
                            for call in pending
                        ]
                    },
                )
                yield self._done_event()
                return

        self._finish("", "limit_exceeded", "model_round_limit_exceeded", issue="model_round_limit_exceeded")
        yield self._done_event()

    # -------------------------------------------------------------- model round

    async def _model_round(self, conversation: list[AgentMessage], round_index: int, *, structured: bool | None = None) -> AsyncIterator[AgentEvent | ModelTurn]:
        started = time.perf_counter()
        content_parts: list[str] = []
        calls: list[ToolCall] = []
        finish_reason = "stop"
        usage: dict[str, int] = {}
        if structured is None:
            structured = bool(self.request.response_schema) and not self.structured_after_tools
        stream_tokens = not structured and self.request.response_schema is None  # 结构化输出不逐 token 外发
        try:
            async for chunk in self._provider_stream(conversation, structured=structured):
                if chunk.kind == "token":
                    content_parts.append(chunk.text)
                    if stream_tokens:
                        yield AgentEvent("token", {"text": chunk.text, "round": round_index})
                elif chunk.kind == "tool_calls":
                    calls.extend(chunk.tool_calls)
                elif chunk.kind == "done":
                    finish_reason, usage = chunk.finish_reason, chunk.usage
        except Exception as exc:  # noqa: BLE001 - provider 错误在边界统一归一化
            self._record("model", "failed", duration_ms=_ms(started), error_code="provider_error", output_summary={"error_type": type(exc).__name__})
            self._finish("", "failed", "provider_error", issue="provider_error")
            yield AgentEvent("error", {"code": "provider_error", "error_type": type(exc).__name__})
            return

        self.state.provider = getattr(self.provider, "name", None)
        self.state.model = getattr(self.provider, "model", None)
        for key, value in usage.items():
            self.state.usage[key] = self.state.usage.get(key, 0) + int(value)
        note_provider = getattr(self.request.recorder, "note_provider", None)
        if callable(note_provider):
            note_provider(provider=self.state.provider, model=self.state.model)
        self._record(
            "model",
            "completed",
            duration_ms=_ms(started),
            input_summary={"round": round_index, "message_count": len(conversation), "tool_count": len(self.visible_tools)},
            output_summary={"finish_reason": finish_reason, "tool_call_count": len(calls), "content_chars": sum(map(len, content_parts)), **usage},
        )
        yield ModelTurn(
            content="".join(content_parts),
            tool_calls=tuple(calls),
            finish_reason="tool_calls" if calls else finish_reason,
            provider=self.state.provider,
            model=self.state.model,
        )

    async def _provider_stream(self, conversation: list[AgentMessage], *, structured: bool) -> AsyncIterator[StreamChunk]:
        kwargs = dict(self.request.model_options)
        # 结构化轮：带 schema、不给工具；工具轮：给工具、不带 schema。
        tools = None if (structured and self.structured_after_tools) else (self.visible_tools or None)
        schema = self.request.response_schema if structured else None
        stream = getattr(self.provider, "stream", None)
        if callable(stream):
            async for chunk in stream(conversation, tools=tools, response_schema=schema, run_id=self.request.run_key, **kwargs):
                yield chunk
            return
        # 兼容只实现 complete() 的 provider（测试桩、旧适配器）。
        turn = await self.provider.complete(conversation, tools=tools, response_schema=schema, run_id=self.request.run_key, **kwargs)
        if turn.content:
            yield StreamChunk(kind="token", text=turn.content)
        if turn.tool_calls:
            yield StreamChunk(kind="tool_calls", tool_calls=turn.tool_calls)
        yield StreamChunk(kind="done", finish_reason=turn.finish_reason)

    # -------------------------------------------------------------- tools

    async def _execute_call(self, call: ToolCall, conversation: list[AgentMessage], *, approved: bool = False) -> AsyncIterator[AgentEvent]:
        tool = self.tool_map.get(call.name)
        error = self.runtime._validate_tool_call(tool=tool, call=call, allow_write=approved)
        self._record("tool_call", "rejected" if error else "completed", tool_name=call.name, input_summary={"argument_keys": sorted(call.arguments)}, error_code=error)
        yield AgentEvent("tool_call", {"call_id": call.id, "tool_name": call.name, "arguments": call.arguments, "status": "rejected" if error else "running"})

        started = time.perf_counter()
        result_error: str | None = error
        if error or self.tool_executor is None:
            raw = self.runtime._describe_validation_error(tool, call, error) if error else {"ok": False, "error": "tool_executor_unavailable"}
            status = "rejected"
            result_error = error or "tool_executor_unavailable"
        else:
            try:
                raw = await asyncio.wait_for(self.tool_executor(call), timeout=self.request.policy.tool_timeout_seconds)
                if not isinstance(raw, dict):
                    raw = {"ok": True, "result": raw}
                status = "completed"
            except TimeoutError:
                raw, status, result_error = {"ok": False, "error": "tool_timeout"}, "failed", "tool_timeout"
            except Exception as exc:  # noqa: BLE001 - 工具异常转为安全观察
                raw = {"ok": False, "error": "tool_execution_error", "error_type": type(exc).__name__}
                status, result_error = "failed", "tool_execution_error"

        async for event in self._observe(call, tool, raw, status, result_error, _ms(started), conversation):
            yield event

    async def _resolve_pending(self, call: ToolCall, decision: ApprovalDecision | None, conversation: list[AgentMessage]) -> AsyncIterator[AgentEvent]:
        if decision is not None and decision.approved:
            effective = ToolCall(id=call.id, name=call.name, arguments=decision.arguments if decision.arguments is not None else call.arguments)
            self._record("approval", "approved", tool_name=call.name)
            async for event in self._execute_call(effective, conversation, approved=True):
                yield event
            return
        reason = (decision.reason if decision else None) or "用户拒绝了该操作"
        self._record("approval", "rejected", tool_name=call.name, error_code="approval_rejected")
        yield AgentEvent("tool_call", {"call_id": call.id, "tool_name": call.name, "arguments": call.arguments, "status": "rejected"})
        raw = {"ok": False, "error": "approval_rejected", "reason": reason, "hint": "不要重试该操作，向用户确认后再说明替代方案。"}
        async for event in self._observe(call, self.tool_map.get(call.name), raw, "rejected", "approval_rejected", 0, conversation):
            yield event

    async def _observe(self, call, tool, raw, status, error_code, duration_ms, conversation) -> AsyncIterator[AgentEvent]:
        summary = tool.summarizer(raw) if tool is not None and tool.summarizer else self.runtime._safe_summary(raw)
        self._record("tool_result", status, tool_name=call.name, duration_ms=duration_ms, output_summary=summary, error_code=error_code)
        model_content = json.dumps(raw, ensure_ascii=False, default=str)[: self.request.policy.tool_result_char_limit]
        self.state.observations.append(
            ToolObservation(call_id=call.id, tool_name=call.name, status=status, model_content=model_content, safe_summary=summary, error_code=error_code, raw=raw if isinstance(raw, dict) else None)
        )
        conversation.append(AgentMessage(role="tool", name=call.name, tool_call_id=call.id, content=model_content))
        yield AgentEvent(
            "tool_result",
            {"call_id": call.id, "tool_name": call.name, "status": status, "error_code": error_code, "duration_ms": duration_ms, "summary": summary},
        )

    # -------------------------------------------------------------- bookkeeping

    def _finish_with_content(self, turn: ModelTurn) -> None:
        content = turn.content.strip()
        schema = self.request.response_schema
        if schema and not self.runtime._matches_response_schema(content, schema):
            self._record("validation", "failed", error_code="invalid_structured_response")
            self._finish("", "failed", "invalid_structured_response", issue="invalid_structured_response")
            return
        if not content:
            self._finish("", "failed", "empty_response", issue="empty_response")
            return
        self._finish(content, "completed", turn.finish_reason)

    def _finish(self, content: str, status: str, finish_reason: str, *, issue: str | None = None) -> None:
        self.state.content = content
        self.state.status = status
        self.state.finish_reason = finish_reason
        if issue:
            self.state.issues.append(issue)

    def _done_event(self) -> AgentEvent:
        return AgentEvent(
            "done",
            {"status": self.state.status, "finish_reason": self.state.finish_reason, "usage": dict(self.state.usage)},
        )

    def _record(self, kind: str, status: str, **fields: Any) -> None:
        recorder = self.request.recorder
        next_sequence = getattr(recorder, "next_sequence", None)
        sequence = int(next_sequence()) if callable(next_sequence) else len(self.state.steps) + 1
        step = RuntimeStep(sequence=sequence, component=self.request.component, kind=kind, status=status, **fields)
        self.state.steps.append(step)
        if recorder is not None:
            recorder.record_step(step)


# ---------------------------------------------------------------------- serialization helpers


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def _strip_fence(content: str) -> str:
    text = content.strip()
    if text.startswith("```"):
        lines = text.splitlines()[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def _call_to_dict(call: ToolCall) -> dict[str, Any]:
    return {"id": call.id, "name": call.name, "arguments": call.arguments}


def _call_from_dict(payload: dict[str, Any]) -> ToolCall:
    return ToolCall(id=payload["id"], name=payload["name"], arguments=dict(payload.get("arguments") or {}))


def _message_to_dict(message: AgentMessage) -> dict[str, Any]:
    return {
        "role": message.role,
        "content": message.content,
        "name": message.name,
        "tool_call_id": message.tool_call_id,
        "tool_calls": [_call_to_dict(item) for item in message.tool_calls],
    }


def _message_from_dict(payload: dict[str, Any]) -> AgentMessage:
    return AgentMessage(
        role=payload["role"],
        content=payload.get("content") or "",
        name=payload.get("name"),
        tool_call_id=payload.get("tool_call_id"),
        tool_calls=tuple(_call_from_dict(item) for item in payload.get("tool_calls") or []),
    )


__all__ = ["AgentRuntime", "ApprovalDecision", "RuntimeCheckpoint", "ToolExecutor"]

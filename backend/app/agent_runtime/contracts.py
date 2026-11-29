from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Literal, Protocol


RuntimeMode = Literal["agent", "model_task"]


@dataclass(frozen=True)
class AgentMessage:
    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: tuple["ToolCall", ...] = ()

    def to_provider_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"role": self.role, "content": self.content}
        if self.name:
            payload["name"] = self.name
        if self.tool_call_id:
            payload["tool_call_id"] = self.tool_call_id
        if self.tool_calls:
            payload["tool_calls"] = [item.to_provider_dict() for item in self.tool_calls]
        return payload


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)

    def to_provider_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": "function",
            "function": {
                "name": self.name,
                "arguments": json.dumps(self.arguments, ensure_ascii=False),
            },
        }


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    access: Literal["read", "write"] = "read"
    # 写工具默认需要人工审批：Runtime 遇到调用即挂起，审批通过后才执行。
    requires_approval: bool = False
    summarizer: Callable[[dict[str, Any]], dict[str, Any]] | None = field(default=None, repr=False, compare=False)

    def to_provider_dict(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


@dataclass(frozen=True)
class ModelTurn:
    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    finish_reason: str = "stop"
    provider: str | None = None
    model: str | None = None
    raw_metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def is_final(self) -> bool:
        return not self.tool_calls


@dataclass(frozen=True)
class StreamChunk:
    """Provider 流式输出的最小单元。

    - ``token``：一段文本增量；
    - ``tool_calls``：模型决定调用的工具（Ollama 一次性给出完整调用）；
    - ``done``：本轮结束，附 finish_reason 与用量。
    """

    kind: Literal["token", "tool_calls", "done"]
    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    finish_reason: str = "stop"
    usage: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class AgentEvent:
    """Runtime 对外的事件流，workflow 直接转成 SSE。

    type: token | tool_call | tool_result | approval_required | round | done | error
    """

    type: str
    data: dict[str, Any] = field(default_factory=dict)


class CompletionProvider(Protocol):
    name: str
    model: str | None

    async def complete(
        self,
        messages: list[AgentMessage],
        *,
        tools: list[ToolSpec] | None = None,
        response_schema: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> ModelTurn: ...


@dataclass(frozen=True)
class RuntimePolicy:
    max_model_rounds: int = 4
    max_tool_calls: int = 6
    tool_timeout_seconds: float = 30.0
    tool_result_char_limit: int = 12_000


@dataclass(frozen=True)
class RuntimeStep:
    sequence: int
    component: str
    kind: str
    status: str
    tool_name: str | None = None
    duration_ms: int | None = None
    input_summary: dict[str, Any] = field(default_factory=dict)
    output_summary: dict[str, Any] = field(default_factory=dict)
    error_code: str | None = None

    def public_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "sequence": self.sequence,
            "component": self.component,
            "kind": self.kind,
            "status": self.status,
        }
        if self.tool_name:
            payload["tool_name"] = self.tool_name
        if self.duration_ms is not None:
            payload["duration_ms"] = self.duration_ms
        if self.error_code:
            payload["error_code"] = self.error_code
        result_count = self.output_summary.get("result_count")
        if isinstance(result_count, int):
            payload["result_count"] = result_count
        return payload


@dataclass(frozen=True)
class ToolObservation:
    call_id: str
    tool_name: str
    status: str
    model_content: str
    safe_summary: dict[str, Any] = field(default_factory=dict)
    error_code: str | None = None
    # 程序侧消费的完整结构化结果。model_content 是给模型看的、可能被截断的文本——
    # 截断后的 JSON 无法解析，若下游从它反解析就会拿到字符串（真实知识库结果超长时实测崩溃）。
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)

    def model_payload(self) -> dict[str, Any]:
        if self.raw is not None:
            value: Any = self.raw
        else:
            try:
                value = json.loads(self.model_content)
            except (TypeError, json.JSONDecodeError):
                value = self.model_content
        return {
            "call_id": self.call_id,
            "tool_name": self.tool_name,
            "status": self.status,
            "result": value,
            **({"error_code": self.error_code} if self.error_code else {}),
        }


@dataclass(frozen=True)
class ObservationCollection:
    items: tuple[ToolObservation, ...] = ()

    def all(self, tool_name: str) -> tuple[ToolObservation, ...]:
        return tuple(item for item in self.items if item.tool_name == tool_name)

    def latest(self, tool_name: str) -> ToolObservation | None:
        matches = self.all(tool_name)
        return matches[-1] if matches else None

    def latest_payloads(self) -> dict[str, Any]:
        payloads: dict[str, Any] = {}
        for item in self.items:
            payloads[item.tool_name] = item.model_payload().get("result")
        return payloads


class RuntimeRecorder(Protocol):
    def record_step(self, step: RuntimeStep) -> None: ...


@dataclass(frozen=True)
class RuntimeRequest:
    run_key: str
    request_id: str
    workflow: str
    component: str
    assistant_type: str
    mode: RuntimeMode
    messages: tuple[AgentMessage, ...]
    tools: tuple[ToolSpec, ...] = ()
    response_schema: dict[str, Any] | None = None
    policy: RuntimePolicy = field(default_factory=RuntimePolicy)
    recorder: RuntimeRecorder | None = None
    model_options: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RuntimeResult:
    content: str
    status: str
    finish_reason: str
    observations: ObservationCollection = field(default_factory=ObservationCollection)
    steps: tuple[RuntimeStep, ...] = ()
    provider: str | None = None
    model: str | None = None
    issues: tuple[str, ...] = ()

    def public_trace(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "finish_reason": self.finish_reason,
            "steps": [step.public_dict() for step in self.steps],
        }


__all__ = [
    "AgentEvent",
    "AgentMessage",
    "CompletionProvider",
    "StreamChunk",
    "ModelTurn",
    "ObservationCollection",
    "RuntimeMode",
    "RuntimePolicy",
    "RuntimeRecorder",
    "RuntimeRequest",
    "RuntimeResult",
    "RuntimeStep",
    "ToolCall",
    "ToolObservation",
    "ToolSpec",
]

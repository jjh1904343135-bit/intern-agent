from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

from app.agent_runtime.contracts import (
    AgentMessage,
    ObservationCollection,
    RuntimeRequest,
    RuntimeResult,
    RuntimeStep,
    ToolCall,
    ToolObservation,
    ToolSpec,
)


ToolExecutor = Callable[[ToolCall], Awaitable[dict[str, Any]]]


class AgentRuntime:
    """唯一模型执行入口。

    ``agent`` 模式拥有模型—工具—观察循环；``model_task`` 模式只执行一次
    受约束模型调用。业务工作流负责创建和结束 trace，Runtime 只追加真实步骤。
    """

    def __init__(self, *, provider=None) -> None:
        self.provider = provider

    async def execute(
        self,
        request: RuntimeRequest,
        *,
        tool_executor: ToolExecutor | None = None,
    ) -> RuntimeResult:
        if request.mode == "model_task" and request.tools:
            raise ValueError("model_task mode cannot expose tools")
        provider = self.provider
        if provider is None:
            from app.agent_runtime.providers.factory import get_provider

            provider = get_provider()

        visible_tools = [tool for tool in request.tools if tool.access == "read"]
        # Hidden write definitions remain in the validation map so attempted
        # calls are recorded as explicit policy rejections.
        tool_map = {tool.name: tool for tool in request.tools}
        conversation = list(request.messages)
        steps: list[RuntimeStep] = []
        observations: list[ToolObservation] = []
        issues: list[str] = []
        tool_call_count = 0
        repair_used = False
        last_provider: str | None = None
        last_model: str | None = None
        max_rounds = request.policy.max_model_rounds if request.mode == "agent" else 1

        for round_index in range(1, max(1, max_rounds) + 1):
            started = time.perf_counter()
            try:
                turn = await provider.complete(
                    conversation,
                    tools=visible_tools or None,
                    response_schema=request.response_schema,
                    run_id=request.run_key,
                    **request.model_options,
                )
            except Exception as exc:  # noqa: BLE001 - Provider errors are normalized at the boundary.
                self._append_step(
                    request,
                    steps,
                    RuntimeStep(
                        sequence=self._next_sequence(request, steps),
                        component=request.component,
                        kind="model",
                        status="failed",
                        duration_ms=int((time.perf_counter() - started) * 1000),
                        error_code="provider_error",
                        output_summary={"error_type": type(exc).__name__},
                    ),
                )
                return self._result(
                    content="",
                    status="failed",
                    finish_reason="provider_error",
                    provider=last_provider,
                    model=last_model,
                    steps=steps,
                    observations=observations,
                    issues=[*issues, "provider_error"],
                )

            last_provider, last_model = turn.provider, turn.model
            note_provider = getattr(request.recorder, "note_provider", None)
            if callable(note_provider):
                note_provider(provider=turn.provider, model=turn.model)
            self._append_step(
                request,
                steps,
                RuntimeStep(
                    sequence=self._next_sequence(request, steps),
                    component=request.component,
                    kind="model",
                    status="completed",
                    duration_ms=int((time.perf_counter() - started) * 1000),
                    input_summary={
                        "round": round_index,
                        "message_count": len(conversation),
                        "tool_count": len(visible_tools),
                    },
                    output_summary={
                        "finish_reason": turn.finish_reason,
                        "tool_call_count": len(turn.tool_calls),
                        "content_chars": len(turn.content),
                    },
                ),
            )

            if request.mode == "model_task" and turn.tool_calls:
                issues.append("tool_call_forbidden_in_model_task")
                return self._result(
                    content="",
                    status="failed",
                    finish_reason="tool_call_forbidden_in_model_task",
                    provider=last_provider,
                    model=last_model,
                    steps=steps,
                    observations=observations,
                    issues=issues,
                )

            if turn.finish_reason == "invalid_action" and visible_tools:
                issues.append("invalid_model_action")
                self._append_step(
                    request,
                    steps,
                    RuntimeStep(
                        sequence=self._next_sequence(request, steps),
                        component=request.component,
                        kind="validation",
                        status="failed",
                        error_code="invalid_model_action",
                    ),
                )
                if repair_used:
                    return self._result(
                        content="",
                        status="failed",
                        finish_reason="invalid_model_action",
                        provider=last_provider,
                        model=last_model,
                        steps=steps,
                        observations=observations,
                        issues=issues,
                    )
                repair_used = True
                conversation.append(
                    AgentMessage(
                        role="user",
                        content=(
                            '上一个动作格式无效。只返回约定 JSON：'
                            '{"type":"tool_calls","calls":[...]} 或 '
                            '{"type":"final","content":"..."}。'
                        ),
                    )
                )
                continue

            if not turn.tool_calls:
                content = turn.content.strip()
                if request.response_schema and not self._matches_response_schema(content, request.response_schema):
                    self._append_step(
                        request,
                        steps,
                        RuntimeStep(
                            sequence=self._next_sequence(request, steps),
                            component=request.component,
                            kind="validation",
                            status="failed",
                            error_code="invalid_structured_response",
                        ),
                    )
                    return self._result(
                        content="",
                        status="failed",
                        finish_reason="invalid_structured_response",
                        provider=last_provider,
                        model=last_model,
                        steps=steps,
                        observations=observations,
                        issues=[*issues, "invalid_structured_response"],
                    )
                return self._result(
                    content=content,
                    status="completed" if content else "failed",
                    finish_reason=turn.finish_reason if content else "empty_response",
                    provider=last_provider,
                    model=last_model,
                    steps=steps,
                    observations=observations,
                    issues=issues + ([] if content else ["empty_response"]),
                )

            conversation.append(AgentMessage(role="assistant", content=turn.content, tool_calls=turn.tool_calls))
            for call in turn.tool_calls:
                tool_call_count += 1
                if tool_call_count > request.policy.max_tool_calls:
                    return self._result(
                        content="",
                        status="limit_exceeded",
                        finish_reason="tool_call_limit_exceeded",
                        provider=last_provider,
                        model=last_model,
                        steps=steps,
                        observations=observations,
                        issues=[*issues, "tool_call_limit_exceeded"],
                    )

                tool = tool_map.get(call.name)
                error_code = self._validate_tool_call(tool=tool, call=call)
                self._append_step(
                    request,
                    steps,
                    RuntimeStep(
                        sequence=self._next_sequence(request, steps),
                        component=request.component,
                        kind="tool_call",
                        status="rejected" if error_code else "completed",
                        tool_name=call.name,
                        input_summary={"argument_keys": sorted(call.arguments)},
                        error_code=error_code,
                    ),
                )

                if error_code or tool_executor is None:
                    raw_observation: dict[str, Any] = {
                        "ok": False,
                        "error": error_code or "tool_executor_unavailable",
                    }
                    result_status = "rejected"
                    result_error = error_code or "tool_executor_unavailable"
                    duration_ms = 0
                else:
                    tool_started = time.perf_counter()
                    result_error: str | None = None
                    try:
                        raw_observation = await asyncio.wait_for(
                            tool_executor(call),
                            timeout=request.policy.tool_timeout_seconds,
                        )
                        if not isinstance(raw_observation, dict):
                            raw_observation = {"ok": True, "result": raw_observation}
                        result_status = "completed"
                    except TimeoutError:
                        raw_observation = {"ok": False, "error": "tool_timeout"}
                        result_status, result_error = "failed", "tool_timeout"
                    except Exception as exc:  # noqa: BLE001 - Tool failures become safe observations.
                        raw_observation = {
                            "ok": False,
                            "error": "tool_execution_error",
                            "error_type": type(exc).__name__,
                        }
                        result_status, result_error = "failed", "tool_execution_error"
                    duration_ms = int((time.perf_counter() - tool_started) * 1000)

                safe_summary = tool.summarizer(raw_observation) if tool is not None and tool.summarizer else self._safe_summary(raw_observation)
                self._append_step(
                    request,
                    steps,
                    RuntimeStep(
                        sequence=self._next_sequence(request, steps),
                        component=request.component,
                        kind="tool_result",
                        status=result_status,
                        tool_name=call.name,
                        duration_ms=duration_ms,
                        output_summary=safe_summary,
                        error_code=result_error,
                    ),
                )
                serialized = json.dumps(raw_observation, ensure_ascii=False, default=str)
                model_content = serialized[: request.policy.tool_result_char_limit]
                observation = ToolObservation(
                    call_id=call.id,
                    tool_name=call.name,
                    status=result_status,
                    model_content=model_content,
                    safe_summary=safe_summary,
                    error_code=result_error,
                )
                observations.append(observation)
                conversation.append(
                    AgentMessage(
                        role="tool",
                        name=call.name,
                        tool_call_id=call.id,
                        content=model_content,
                    )
                )

        return self._result(
            content="",
            status="limit_exceeded",
            finish_reason="model_round_limit_exceeded",
            provider=last_provider,
            model=last_model,
            steps=steps,
            observations=observations,
            issues=[*issues, "model_round_limit_exceeded"],
        )

    @staticmethod
    def _validate_tool_call(*, tool: ToolSpec | None, call: ToolCall) -> str | None:
        if tool is None:
            return "unknown_or_unavailable_tool"
        if tool.access != "read":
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
        text = content.strip()
        if text.startswith("```"):
            lines = text.splitlines()[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            text = "\n".join(lines).strip()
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
    def _next_sequence(request: RuntimeRequest, steps: list[RuntimeStep]) -> int:
        next_sequence = getattr(request.recorder, "next_sequence", None)
        if callable(next_sequence):
            return int(next_sequence())
        return len(steps) + 1

    @staticmethod
    def _append_step(request: RuntimeRequest, steps: list[RuntimeStep], step: RuntimeStep) -> None:
        steps.append(step)
        if request.recorder is not None:
            request.recorder.record_step(step)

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

    @staticmethod
    def _result(
        *,
        content: str,
        status: str,
        finish_reason: str,
        provider: str | None,
        model: str | None,
        steps: list[RuntimeStep],
        observations: list[ToolObservation],
        issues: list[str],
    ) -> RuntimeResult:
        return RuntimeResult(
            content=content,
            status=status,
            finish_reason=finish_reason,
            provider=provider,
            model=model,
            steps=tuple(steps),
            observations=ObservationCollection(tuple(observations)),
            issues=tuple(issues),
        )


__all__ = ["AgentRuntime", "ToolExecutor"]

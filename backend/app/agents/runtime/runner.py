from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from app.agents.runtime.base import AgentContext, AgentPolicy, AgentResult, AgentRunResult, AgentStep, LLMAgent
from app.core.providers.base import LLMProvider
from app.core.providers.models import AgentMessage, ModelTurn, ToolCall, ToolSpec
from app.services.streaming import chunk_text


AutonomousToolExecutor = Callable[[ToolCall], Awaitable[dict[str, Any]]]


class AgentRunner:
    """统一模型执行入口；旧 run/stream 暂时保留用于渐进迁移。"""

    async def run(self, agent: LLMAgent, *, prompt: str, context: AgentContext, **kwargs: Any) -> AgentResult:
        if getattr(agent, "runtime_owned", False):
            system_prompt = kwargs.pop("system_prompt", None)
            template_id = getattr(agent, "system_template_id", None)
            template = None
            if system_prompt is None and template_id:
                from app.prompts import PromptRegistry

                template = PromptRegistry().load(template_id)
                system_prompt = template.system
            run_result = await self.execute(
                agent_name=agent.agent_name,
                context=context,
                messages=[
                    *([AgentMessage(role="system", content=str(system_prompt))] if system_prompt else []),
                    AgentMessage(role="user", content=prompt),
                ],
                policy=AgentPolicy(mode=getattr(agent, "runtime_mode", "structured"), max_model_rounds=1),
                temperature=kwargs.pop("temperature", getattr(agent, "temperature", 0.1)),
                max_tokens=kwargs.pop("max_tokens", getattr(agent, "max_tokens", 800)),
                **kwargs,
            )
            metadata: dict[str, Any] = {"finish_reason": run_result.finish_reason, "step_count": len(run_result.steps)}
            if template is not None:
                metadata.update({"prompt_template_id": template.id, "prompt_template_version": template.version})
            return AgentResult.from_context(context=context, agent_name=agent.agent_name, content=run_result.content, metadata=metadata)
        return await agent.run(prompt=prompt, context=context, **kwargs)

    async def stream(self, agent: LLMAgent, *, prompt: str, context: AgentContext, **kwargs: Any) -> AsyncIterator[str]:
        if getattr(agent, "runtime_owned", False):
            result = await self.run(agent, prompt=prompt, context=context, **kwargs)
            for chunk in chunk_text(result.content):
                yield chunk
            return
        async for chunk in agent.stream(prompt=prompt, context=context, **kwargs):
            yield chunk

    async def complete_text(
        self,
        *,
        agent_name: str,
        context: AgentContext,
        prompt: str,
        system_prompt: str | None = None,
        response_schema: dict[str, Any] | None = None,
        mode: str = "structured",
        **kwargs: Any,
    ) -> str:
        result = await self.execute(
            agent_name=agent_name,
            context=context,
            messages=[
                *([AgentMessage(role="system", content=system_prompt)] if system_prompt else []),
                AgentMessage(role="user", content=prompt),
            ],
            response_schema=response_schema,
            policy=AgentPolicy(mode=mode if mode in {"autonomous", "state_machine", "structured"} else "structured", max_model_rounds=1),
            **kwargs,
        )
        if result.status != "completed":
            raise RuntimeError(result.finish_reason)
        return result.content

    async def execute(
        self,
        *,
        agent_name: str,
        context: AgentContext,
        messages: list[AgentMessage],
        tools: list[ToolSpec] | None = None,
        tool_executor: AutonomousToolExecutor | None = None,
        response_schema: dict[str, Any] | None = None,
        policy: AgentPolicy | None = None,
        **kwargs: Any,
    ) -> AgentRunResult:
        policy = policy or AgentPolicy(mode="autonomous" if tools else "structured")
        visible_tools = [tool for tool in (tools or []) if tool.access == "read"]
        tool_map = {tool.name: tool for tool in visible_tools}
        conversation = list(messages)
        steps: list[AgentStep] = []
        tool_results: dict[str, Any] = {}
        issues: list[str] = []
        tool_call_count = 0
        repair_used = False
        last_provider: str | None = None
        last_model: str | None = None
        recorder = context.metadata.get("run_recorder")

        if recorder is not None:
            recorder.start(
                run_key=str(context.metadata.get("run_key") or context.request_id),
                request_id=context.request_id,
                workflow=str(context.metadata.get("workflow") or agent_name),
                assistant_type=context.assistant_type,
                user_id=context.metadata.get("user_id"),
            )

        for round_index in range(1, max(1, policy.max_model_rounds) + 1):
            started = time.perf_counter()
            try:
                turn = await self._complete_provider(
                    context.provider,
                    conversation,
                    tools=visible_tools or None,
                    response_schema=response_schema,
                    run_id=str(context.metadata.get("run_key") or context.request_id),
                    **kwargs,
                )
            except Exception as exc:  # noqa: BLE001
                self._append_step(
                    steps,
                    AgentStep(
                        sequence=len(steps) + 1,
                        component=agent_name,
                        kind="model",
                        status="failed",
                        duration_ms=int((time.perf_counter() - started) * 1000),
                        error_code="provider_error",
                        output_summary={"error_type": type(exc).__name__},
                    ),
                    recorder,
                )
                issues.append("provider_error")
                return self._finish(recorder, "", "failed", "provider_error", last_provider, last_model, steps, tool_results, issues)

            last_provider, last_model = turn.provider, turn.model
            self._append_step(
                steps,
                AgentStep(
                    sequence=len(steps) + 1,
                    component=agent_name,
                    kind="model",
                    status="completed",
                    duration_ms=int((time.perf_counter() - started) * 1000),
                    input_summary={"round": round_index, "message_count": len(conversation), "tool_count": len(visible_tools)},
                    output_summary={"finish_reason": turn.finish_reason, "tool_call_count": len(turn.tool_calls), "content_chars": len(turn.content)},
                ),
                recorder,
            )

            if turn.finish_reason == "invalid_action" and visible_tools:
                issues.append("invalid_model_action")
                self._append_step(
                    steps,
                    AgentStep(
                        sequence=len(steps) + 1,
                        component=agent_name,
                        kind="validation",
                        status="failed",
                        error_code="invalid_model_action",
                    ),
                    recorder,
                )
                if repair_used:
                    return self._finish(recorder, "", "failed", "invalid_model_action", last_provider, last_model, steps, tool_results, issues)
                repair_used = True
                conversation.append(
                    AgentMessage(
                        role="user",
                        content='上一个动作格式无效。只返回约定 JSON：{"type":"tool_calls","calls":[...]} 或 {"type":"final","content":"..."}。',
                    )
                )
                continue

            if not turn.tool_calls:
                content = turn.content.strip()
                return self._finish(
                    recorder,
                    content,
                    "completed" if content else "failed",
                    turn.finish_reason if content else "empty_response",
                    last_provider,
                    last_model,
                    steps,
                    tool_results,
                    issues + ([] if content else ["empty_response"]),
                )

            conversation.append(AgentMessage(role="assistant", content=turn.content, tool_calls=turn.tool_calls))
            for call in turn.tool_calls:
                tool_call_count += 1
                if tool_call_count > policy.max_tool_calls:
                    issues.append("tool_call_limit_exceeded")
                    return self._finish(recorder, "", "limit_exceeded", "tool_call_limit_exceeded", last_provider, last_model, steps, tool_results, issues)

                tool = tool_map.get(call.name)
                error_code = self._validate_tool_call(tool=tool, call=call)
                self._append_step(
                    steps,
                    AgentStep(
                        sequence=len(steps) + 1,
                        component=agent_name,
                        kind="tool_call",
                        status="rejected" if error_code else "completed",
                        tool_name=call.name,
                        input_summary={"argument_keys": sorted(call.arguments)},
                        error_code=error_code,
                    ),
                    recorder,
                )
                if error_code or tool_executor is None:
                    observation: dict[str, Any] = {"ok": False, "error": error_code or "tool_executor_unavailable"}
                else:
                    tool_started = time.perf_counter()
                    result_error: str | None = None
                    try:
                        observation = await asyncio.wait_for(tool_executor(call), timeout=policy.tool_timeout_seconds)
                        if not isinstance(observation, dict):
                            observation = {"ok": True, "result": observation}
                        result_status = "completed"
                    except TimeoutError:
                        observation = {"ok": False, "error": "tool_timeout"}
                        result_status, result_error = "failed", "tool_timeout"
                    except Exception as exc:  # noqa: BLE001
                        observation = {"ok": False, "error": "tool_execution_error", "error_type": type(exc).__name__}
                        result_status, result_error = "failed", "tool_execution_error"
                    self._append_step(
                        steps,
                        AgentStep(
                            sequence=len(steps) + 1,
                            component=agent_name,
                            kind="tool_result",
                            status=result_status,
                            tool_name=call.name,
                            duration_ms=int((time.perf_counter() - tool_started) * 1000),
                            output_summary=self._safe_summary(observation),
                            error_code=result_error,
                        ),
                        recorder,
                    )
                tool_results[call.name] = observation
                serialized = json.dumps(observation, ensure_ascii=False, default=str)
                conversation.append(
                    AgentMessage(
                        role="tool",
                        name=call.name,
                        tool_call_id=call.id,
                        content=serialized[: policy.tool_result_char_limit],
                    )
                )

        issues.append("model_round_limit_exceeded")
        return self._finish(recorder, "", "limit_exceeded", "model_round_limit_exceeded", last_provider, last_model, steps, tool_results, issues)

    @staticmethod
    async def _complete_provider(
        provider: Any,
        messages: list[AgentMessage],
        *,
        tools: list[ToolSpec] | None,
        response_schema: dict[str, Any] | None,
        **kwargs: Any,
    ) -> ModelTurn:
        """Keep legacy generate-only providers behind the unified runtime boundary."""

        complete = getattr(provider, "complete", None)
        if callable(complete):
            return await complete(messages, tools=tools, response_schema=response_schema, **kwargs)
        generate = getattr(provider, "generate", None)
        if not callable(generate):
            raise TypeError("provider must implement complete() or generate()")
        return await LLMProvider.complete(
            provider,
            messages,
            tools=tools,
            response_schema=response_schema,
            **kwargs,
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
            if not AgentRunner._matches_json_type(value, definition.get("type")):
                return "invalid_tool_arguments"
        return None

    @staticmethod
    def _matches_json_type(value: Any, expected: Any) -> bool:
        if expected is None:
            return True
        choices = expected if isinstance(expected, list) else [expected]
        for choice in choices:
            if choice == "null" and value is None:
                return True
            if choice == "string" and isinstance(value, str):
                return True
            if choice == "boolean" and isinstance(value, bool):
                return True
            if choice == "integer" and isinstance(value, int) and not isinstance(value, bool):
                return True
            if choice == "number" and isinstance(value, (int, float)) and not isinstance(value, bool):
                return True
            if choice == "array" and isinstance(value, list):
                return True
            if choice == "object" and isinstance(value, dict):
                return True
        return False

    @staticmethod
    def _append_step(steps: list[AgentStep], step: AgentStep, recorder: Any) -> None:
        steps.append(step)
        if recorder is not None:
            recorder.record_step(step)

    @staticmethod
    def _safe_summary(value: dict[str, Any]) -> dict[str, Any]:
        blocked = {"raw_prompt", "prompt", "messages", "resume_text", "raw_jd", "content"}
        summary: dict[str, Any] = {}
        for key, item in value.items():
            if key in blocked:
                continue
            if isinstance(item, (str, int, float, bool)) or item is None:
                summary[str(key)] = item[:240] if isinstance(item, str) else item
            elif isinstance(item, list):
                summary[str(key)] = {"count": len(item)}
            elif isinstance(item, dict):
                summary[str(key)] = {"keys": list(item)[:20]}
        return summary

    @staticmethod
    def _finish(
        recorder: Any,
        content: str,
        status: str,
        finish_reason: str,
        provider: str | None,
        model: str | None,
        steps: list[AgentStep],
        tool_results: dict[str, Any],
        issues: list[str],
    ) -> AgentRunResult:
        if recorder is not None:
            recorder.finish(status=status, provider=provider, model=model, error_code=None if status == "completed" else finish_reason)
        return AgentRunResult(
            content=content,
            status=status,
            finish_reason=finish_reason,
            provider=provider,
            model=model,
            steps=tuple(steps),
            tool_results=tool_results,
            issues=tuple(issues),
        )

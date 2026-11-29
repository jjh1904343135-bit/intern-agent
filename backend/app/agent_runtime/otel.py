"""OpenTelemetry 导出：把 Agent 运行轨迹以 GenAI 语义约定发到任意 OTLP 后端（Langfuse / Jaeger / Tempo）。

- 每个 SqlRuntimeTrace run → 一个根 span（``invoke_agent {workflow}``）；
- 每个 RuntimeStep → 子 span：模型轮为 ``chat {model}``，工具调用为 ``execute_tool {name}``，其余为工作流节点；
- 属性遵循 OpenTelemetry GenAI semantic conventions（``gen_ai.operation.name``、``gen_ai.request.model``、
  ``gen_ai.usage.input_tokens``、``gen_ai.tool.name`` 等），Langfuse 等平台可直接识别为 LLM 调用与工具调用；
- 步骤在完成后才上报，因此子 span 用 “完成时刻 − duration_ms” 回填开始时间，不需要改动 Runtime。

未配置 ``OTEL_EXPORTER_OTLP_ENDPOINT`` 时不初始化任何导出器，开销为零。
SQL 中的 agent_runs / agent_steps 仍是产品内审计的事实来源；OTel 用于跨服务可观测与调试。
"""

from __future__ import annotations

import logging
import os
import time
from functools import lru_cache
from typing import Any

logger = logging.getLogger("app.otel")

_SKIP_ATTRS = {"prompt", "messages", "content", "resume_text", "raw_jd"}


@lru_cache(maxsize=1)
def get_tracer():
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    if not endpoint:
        return None
    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError:  # pragma: no cover - 可选依赖
        logger.warning("otel_not_installed")
        return None
    provider = TracerProvider(resource=Resource.create({"service.name": os.environ.get("OTEL_SERVICE_NAME", "qingcheng-ai")}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))  # 读取 OTEL_EXPORTER_OTLP_* 环境变量
    trace.set_tracer_provider(provider)
    return trace.get_tracer("qingcheng.agent_runtime")


def set_tracer_for_tests(tracer) -> None:
    get_tracer.cache_clear()
    globals()["get_tracer"] = lambda: tracer  # type: ignore[assignment]


class OtelRunSpan:
    """与一次 SqlRuntimeTrace 生命周期对应的根 span。tracer 不可用时所有方法为空操作。"""

    def __init__(self, *, workflow: str, run_key: str, request_id: str, user_id: str | None, metadata: dict[str, Any]) -> None:
        self.tracer = get_tracer()
        self.span = None
        if self.tracer is None:
            return
        self.span = self.tracer.start_span(
            f"invoke_agent {workflow}",
            attributes={
                "gen_ai.operation.name": "invoke_agent",
                "gen_ai.agent.name": workflow,
                "qingcheng.run_key": run_key,
                "qingcheng.request_id": request_id,
                **({"user.id": user_id} if user_id else {}),
                **{f"qingcheng.meta.{k}": _scalar(v) for k, v in metadata.items() if _scalar(v) is not None},
            },
        )

    def record_step(self, step, *, model: str | None, provider: str | None) -> None:
        if self.span is None:
            return
        from opentelemetry import trace

        end_ns = time.time_ns()
        start_ns = end_ns - int((step.duration_ms or 0) * 1_000_000)
        name, attrs = _step_span(step, model=model, provider=provider)
        ctx = trace.set_span_in_context(self.span)
        child = self.tracer.start_span(name, context=ctx, start_time=start_ns, attributes=attrs)
        if step.status in {"failed", "rejected"} or step.error_code:
            from opentelemetry.trace import Status, StatusCode

            child.set_status(Status(StatusCode.ERROR, step.error_code or step.status))
        child.end(end_time=end_ns)

    def finish(self, *, status: str, provider: str | None, model: str | None, error_code: str | None) -> None:
        if self.span is None:
            return
        self.span.set_attribute("qingcheng.status", status)
        if model:
            self.span.set_attribute("gen_ai.request.model", model)
        if provider:
            self.span.set_attribute("gen_ai.system", provider)
        if error_code or status in {"failed", "interrupted"}:
            from opentelemetry.trace import Status, StatusCode

            self.span.set_status(Status(StatusCode.ERROR, error_code or status))
        self.span.end()
        self.span = None


def _step_span(step, *, model: str | None, provider: str | None) -> tuple[str, dict[str, Any]]:
    attrs: dict[str, Any] = {"qingcheng.component": step.component, "qingcheng.step.kind": step.kind, "qingcheng.step.status": step.status}
    if step.kind == "model":
        out = step.output_summary or {}
        attrs.update(
            {
                "gen_ai.operation.name": "chat",
                **({"gen_ai.request.model": model} if model else {}),
                **({"gen_ai.system": provider} if provider else {}),
                "gen_ai.usage.input_tokens": int(out.get("prompt_tokens") or 0),
                "gen_ai.usage.output_tokens": int(out.get("completion_tokens") or 0),
                "gen_ai.response.finish_reasons": [str(out.get("finish_reason") or "")],
                "qingcheng.tool_call_count": int(out.get("tool_call_count") or 0),
            }
        )
        return f"chat {model or 'model'}", attrs
    if step.kind in {"tool_call", "tool_result"} and step.tool_name:
        attrs.update({"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": step.tool_name})
        for key, value in (step.output_summary or {}).items():
            if key not in _SKIP_ATTRS and _scalar(value) is not None:
                attrs[f"qingcheng.tool.{key}"] = _scalar(value)
        return f"execute_tool {step.tool_name}" if step.kind == "tool_result" else f"tool_call {step.tool_name}", attrs
    for key, value in (step.output_summary or {}).items():
        if key not in _SKIP_ATTRS and _scalar(value) is not None:
            attrs[f"qingcheng.{key}"] = _scalar(value)
    return f"{step.component} {step.kind}", attrs


def _scalar(value: Any) -> Any:
    if isinstance(value, (str, bool, int, float)):
        return value[:240] if isinstance(value, str) else value
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return [v[:120] for v in value[:20]]
    return None

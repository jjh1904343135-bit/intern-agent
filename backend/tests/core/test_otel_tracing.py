"""OTel 导出：运行 → 根 span，步骤 → 带 GenAI 语义约定属性的子 span。"""

from __future__ import annotations

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.agent_runtime import otel
from app.agent_runtime.contracts import RuntimeStep
from app.agent_runtime.otel import OtelRunSpan


def test_run_and_steps_become_genai_spans(monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(otel, "get_tracer", lambda: provider.get_tracer("test"))

    run = OtelRunSpan(workflow="chat", run_key="chat-1", request_id="req-1", user_id="u1", metadata={"channel": "web"})
    run.record_step(
        RuntimeStep(sequence=1, component="chat_agent", kind="model", status="completed", duration_ms=120,
                    output_summary={"prompt_tokens": 900, "completion_tokens": 40, "finish_reason": "tool_calls", "tool_call_count": 1}),
        model="qwen3.8:27b", provider="ollama",
    )
    run.record_step(
        RuntimeStep(sequence=2, component="chat_agent", kind="tool_result", status="failed", tool_name="job_search", duration_ms=30,
                    output_summary={"jobs_count": 0, "content": "secret"}, error_code="tool_timeout"),
        model="qwen3.8:27b", provider="ollama",
    )
    run.finish(status="completed", provider="ollama", model="qwen3.8:27b", error_code=None)

    spans = {span.name: span for span in exporter.get_finished_spans()}
    root, chat, tool = spans["invoke_agent chat"], spans["chat qwen3.8:27b"], spans["execute_tool job_search"]
    assert chat.parent.span_id == root.context.span_id and tool.parent.span_id == root.context.span_id
    assert chat.attributes["gen_ai.operation.name"] == "chat"
    assert chat.attributes["gen_ai.usage.input_tokens"] == 900
    assert chat.end_time - chat.start_time == 120_000_000
    assert tool.attributes["gen_ai.tool.name"] == "job_search"
    assert tool.attributes["qingcheng.tool.jobs_count"] == 0
    assert "qingcheng.tool.content" not in tool.attributes  # 不导出可能含用户内容的字段
    assert tool.status.status_code.name == "ERROR"
    assert root.attributes["qingcheng.meta.channel"] == "web"


def test_no_endpoint_means_no_tracer(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    otel.get_tracer.cache_clear()
    assert otel.get_tracer() is None
    span = OtelRunSpan(workflow="chat", run_key="r", request_id="r", user_id=None, metadata={})
    span.record_step(RuntimeStep(sequence=1, component="c", kind="model", status="completed"), model=None, provider=None)
    span.finish(status="completed", provider=None, model=None, error_code=None)  # 全部空操作

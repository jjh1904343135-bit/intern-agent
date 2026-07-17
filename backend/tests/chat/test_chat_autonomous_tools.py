from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from app.agents.chat.complexity import AGENTIC_TASK, ChatComplexityDecision, ChatComplexityService
from app.agents.chat.plan_schema import ChatPlan
from app.agents.chat.planner import ChatPlannerService
from app.core.providers.base import LLMProvider
from app.core.providers.models import ModelTurn, ToolCall
from app.core.settings import settings
from app.services.chat_service import ChatService
from app.services.chat_tool_service import ChatToolExecutor
from app.services.reflection_service import ReflectionResult, ReflectionService


class FakeRepository:
    db = None

    def __init__(self) -> None:
        self.persisted = None

    def create(self, **kwargs):
        return type("Session", (), {"id": "chat-tool-session", "messages": [], "agent_states": {}, "created_at": None, "updated_at": None})()

    def append_turn(self, **kwargs):
        self.persisted = kwargs
        return kwargs["session"]


class ToolCallingProvider(LLMProvider):
    def __init__(self) -> None:
        self.turns = [
            ModelTurn(
                tool_calls=(ToolCall(id="call-1", name="knowledge_search", arguments={"query": "JVM"}),),
                finish_reason="tool_calls",
                provider="agent-test",
                model="agent-test-model",
            ),
            ModelTurn(content="基于知识库证据：JVM 包含类加载与运行时内存区域。", provider="agent-test", model="agent-test-model"),
        ]

    @property
    def name(self) -> str:
        return "agent-test"

    @property
    def model(self) -> str:
        return "agent-test-model"

    async def generate(self, prompt: str, **kwargs) -> str:
        return prompt

    async def stream_generate(self, prompt: str, **kwargs) -> AsyncIterator[str]:
        yield prompt

    async def complete(self, messages, *, tools=None, response_schema=None, **kwargs) -> ModelTurn:
        del messages, tools, response_schema, kwargs
        return self.turns.pop(0)


@pytest.mark.asyncio
async def test_chat_executes_tool_only_after_model_call_and_returns_trace(monkeypatch, tmp_path) -> None:
    provider = ToolCallingProvider()
    repository = FakeRepository()
    monkeypatch.setattr("app.services.chat_service.get_provider", lambda: provider)
    monkeypatch.setattr(settings, "ai_assistant_memory_dir", str(tmp_path))

    async def classify(self, message, **kwargs):
        return ChatComplexityDecision(complexity=AGENTIC_TASK, confidence=1.0, source="test")

    async def plan(self, **kwargs):
        return ChatPlan(intent="career_coaching", steps=["检索证据", "回答"], tools=["knowledge_search"], source="rule")

    async def run_tool(self, **kwargs):
        assert kwargs["tools"] == ["knowledge_search"]
        assert kwargs["tool_args"] == {"knowledge_search": {"query": "JVM"}}
        return {"knowledge_search": {"source": "knowledge_rag", "total": 1, "hits": [{"question": "JVM"}]}}

    async def review(self, *, candidate, **kwargs):
        return ReflectionResult(
            content=candidate,
            verdict="pass",
            status="passed",
            scores={},
            issues=[],
            attempts=0,
            model="test",
            evidence_refs=[],
        )

    monkeypatch.setattr(ChatComplexityService, "classify", classify)
    monkeypatch.setattr(ChatPlannerService, "plan", plan)
    monkeypatch.setattr(ChatToolExecutor, "run_async", run_tool)
    monkeypatch.setattr(ReflectionService, "review_or_degrade", review)

    events = [
        event
        async for event in ChatService(repository).stream_events(  # type: ignore[arg-type]
            user_id="user-1",
            message="JVM 怎么答",
            skip_scheduled_task_detection=True,
        )
    ]

    metadata = events[-1]["metadata"]
    assert events[-1]["full_content"].startswith("基于知识库证据")
    assert [step["kind"] for step in metadata["agent_steps"]] == ["model", "tool_call", "tool_result", "model"]
    assert metadata["tool_calls_summary"][0]["name"] == "knowledge_search"
    assert repository.persisted is not None

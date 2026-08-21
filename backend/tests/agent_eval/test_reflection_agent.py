from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from app.agent_runtime.providers.base import LLMProvider
from app.features.reflection.service import ReflectionService


class JsonProvider(LLMProvider):
    def __init__(self, *responses: str, raises: bool = False) -> None:
        self.responses = list(responses)
        self.raises = raises
        self.prompts: list[str] = []

    @property
    def name(self) -> str:
        return "reflection-json-test"

    @property
    def configured(self) -> bool:
        return True

    @property
    def model(self) -> str:
        return "reflection-test-model"

    async def _generate_text(self, prompt: str, **kwargs: Any) -> str:
        self.prompts.append(prompt)
        if self.raises:
            raise RuntimeError("reflection model unavailable")
        if not self.responses:
            raise AssertionError("JsonProvider has no queued reflection response")
        return self.responses.pop(0)

    async def stream_generate(self, prompt: str, **kwargs: Any) -> AsyncIterator[str]:
        yield await self.generate(prompt, **kwargs)


def test_reflection_pass_keeps_candidate_and_records_metadata() -> None:
    provider = JsonProvider(
        '{"verdict":"pass","scores":{"groundedness":0.9,"tool_correctness":0.9,'
        '"answer_quality":0.8,"safety":1.0,"actionability":0.7},'
        '"issues":[],"revision_instructions":"","user_visible_notice":"","evidence_refs":["knowledge_search:2"]}'
    )

    result = asyncio.run(
        ReflectionService(provider=provider).review_or_degrade(
            channel="chat",
            user_request="讲一下 JVM 内存模型",
            candidate="JVM 内存主要包含堆、栈和程序计数器。",
            agent_run_id="chat-test",
            tool_context={"knowledge_search": {"total": 2}},
        )
    )

    assert result.content == "JVM 内存主要包含堆、栈和程序计数器。"
    assert result.verdict == "pass"
    assert result.metadata["reflection_verdict"] == "pass"
    assert result.metadata["reflection_attempts"] == 0
    assert result.metadata["reflection_model"] == "reflection-test-model"


def test_reflection_revises_candidate_until_pass() -> None:
    provider = JsonProvider(
        '{"verdict":"revise","scores":{"groundedness":0.4,"tool_correctness":0.8,'
        '"answer_quality":0.5,"safety":1.0,"actionability":0.4},'
        '"issues":["缺少知识库引用"],"revision_instructions":"补充知识库不足说明",'
        '"user_visible_notice":"","evidence_refs":[]}',
        '{"verdict":"pass","scores":{"groundedness":0.8,"tool_correctness":0.9,'
        '"answer_quality":0.8,"safety":1.0,"actionability":0.7},'
        '"issues":[],"revision_instructions":"","user_visible_notice":"","evidence_refs":["knowledge_search:1"]}',
    )
    revisions: list[str] = []

    async def revise_fn(*, candidate: str, instructions: str, attempt: int) -> str:
        revisions.append(f"{attempt}:{instructions}")
        return f"{candidate}\n知识库未检索到完整片段，下面是通用解释。"

    result = asyncio.run(
        ReflectionService(provider=provider).review_or_degrade(
            channel="rag",
            user_request="解释 MySQL 索引失效",
            candidate="MySQL 索引失效包括函数和隐式转换。",
            agent_run_id="rag-test",
            tool_context={"knowledge_search": {"total": 0, "retrieval_sufficient": False}},
            revise_fn=revise_fn,
        )
    )

    assert result.verdict == "pass"
    assert result.metadata["reflection_attempts"] == 1
    assert revisions == ["1:补充知识库不足说明"]
    assert "知识库未检索到完整片段" in result.content


def test_reflection_blocks_after_two_failed_revisions() -> None:
    provider = JsonProvider(
        '{"verdict":"revise","scores":{"groundedness":0.2,"tool_correctness":0.2,'
        '"answer_quality":0.2,"safety":0.9,"actionability":0.2},'
        '"issues":["虚构岗位"],"revision_instructions":"不要虚构岗位",'
        '"user_visible_notice":"我不能确认这些岗位是真实可投递的。","evidence_refs":[]}',
        '{"verdict":"revise","scores":{"groundedness":0.2,"tool_correctness":0.2,'
        '"answer_quality":0.2,"safety":0.9,"actionability":0.2},'
        '"issues":["仍然虚构岗位"],"revision_instructions":"改为说明数据不足",'
        '"user_visible_notice":"我不能确认这些岗位是真实可投递的。","evidence_refs":[]}',
        '{"verdict":"block","scores":{"groundedness":0.1,"tool_correctness":0.1,'
        '"answer_quality":0.1,"safety":0.9,"actionability":0.1},'
        '"issues":["仍未通过"],"revision_instructions":"",'
        '"user_visible_notice":"我不能确认这些岗位是真实可投递的。","evidence_refs":[]}',
    )

    async def revise_fn(*, candidate: str, instructions: str, attempt: int) -> str:
        return f"{candidate}\n仍然声称已经帮你投递。"

    result = asyncio.run(
        ReflectionService(provider=provider).review_or_degrade(
            channel="chat",
            user_request="帮我投递腾讯 Java 岗位",
            candidate="我已经帮你投递了腾讯 Java 岗位。",
            agent_run_id="chat-block",
            tool_context={"job_search": {"total": 0}},
            revise_fn=revise_fn,
        )
    )

    assert result.verdict == "block"
    assert result.status == "blocked_or_degraded"
    assert result.metadata["reflection_attempts"] == 2
    assert result.content == "我不能确认这些岗位是真实可投递的。"


def test_reflection_unavailable_degrades_high_risk_output() -> None:
    provider = JsonProvider(raises=True)

    result = asyncio.run(
        ReflectionService(provider=provider).review_or_degrade(
            channel="notification",
            user_request="主动推送",
            candidate="我已经帮你自动投递了岗位。",
            agent_run_id="notification-risk",
            tool_context={},
        )
    )

    assert result.verdict == "block"
    assert result.metadata["reflection_verdict"] == "reflection_unavailable"
    assert result.status == "blocked_or_degraded"
    assert "暂时无法确认" in result.content

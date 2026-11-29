"""面试官 Agent：先调用工具核对事实，再在最终轮按 JSON Schema 输出评估。"""

from __future__ import annotations

import json

import pytest

from app.agent_runtime.contracts import StreamChunk, ToolCall
from app.features.interviews.evaluation_task import InterviewAnswerEvaluationTask

FINAL = {
    "answer_signals": {"completeness": 2, "correctness": 2, "depth": 2, "specificity": 3, "ownership": 3, "red_flags": ["把堆和栈说反了"], "mentioned_skills": ["JVM"], "missing_expected_points": ["方法区"]},
    "evaluation_state": {"technical_depth": 2, "practical_experience": 3, "communication": 3, "problem_solving": 3, "ownership": 3, "role_fit": 3, "confidence": 4, "evidence": ["知识库：对象实例分配在堆上"]},
    "followup_strategy": "challenge",
    "difficulty": 3,
    "next_action": "ask_probe",
    "continue_reason": "核心概念有误，需要验证。",
    "next_question": {"type": "probe", "category": "technical", "skill_tag": "JVM", "prompt": "对象实例到底分配在哪里？", "ideal_signals": ["堆"], "followup_axes": ["GC"], "difficulty": 3},
}


class InterviewerProvider:
    name = "interviewer-test"
    model = "x"

    def __init__(self):
        self.rounds: list[dict] = []

    async def stream(self, messages, *, tools=None, response_schema=None, **kwargs):
        self.rounds.append({"tools": [t.name for t in tools or []], "schema": response_schema is not None, "last": messages[-1].content})
        if response_schema is not None:  # 结构化最终轮：无工具、带 schema
            yield StreamChunk(kind="token", text=json.dumps(FINAL, ensure_ascii=False))
            yield StreamChunk(kind="done")
            return
        if not any(m.role == "tool" for m in messages):
            yield StreamChunk(kind="tool_calls", tool_calls=(ToolCall("k1", "knowledge_search", {"query": "JVM 内存区域 对象分配"}),))
            yield StreamChunk(kind="done", finish_reason="tool_calls")
            return
        yield StreamChunk(kind="token", text="已核对知识库，候选人把堆和栈说反了。")
        yield StreamChunk(kind="done")


@pytest.mark.asyncio
async def test_interviewer_agent_checks_knowledge_then_returns_structured_decision():
    provider = InterviewerProvider()
    seen_calls: list[str] = []

    async def executor(call):
        seen_calls.append(call.name)
        return {"available": True, "hits": [{"text": "对象实例分配在堆上；虚拟机栈存放局部变量。"}]}

    decision = await InterviewAnswerEvaluationTask(provider=provider, tool_executor=executor).evaluate(
        answer="对象都放在栈上，局部变量放在堆上。",
        planned_question={"question_id": "q1", "prompt": "讲讲 JVM 内存区域", "type": "main", "ideal_signals": ["堆", "栈", "方法区"]},
        job_profile={"title": "Java 后端实习"},
        current_evaluation=None,
        current_difficulty=2,
    )

    assert seen_calls == ["knowledge_search"]
    assert decision["source"] == "llm"
    assert decision["next_action"] == "ask_probe"
    assert decision["answer_signals"].red_flags == ["把堆和栈说反了"]
    # 工具轮不带 schema（能调工具），最终轮带 schema 且不给工具
    assert provider.rounds[0] == {"tools": ["knowledge_search", "resume_profile"], "schema": False, "last": provider.rounds[0]["last"]}
    assert provider.rounds[-1]["schema"] is True and provider.rounds[-1]["tools"] == []


@pytest.mark.asyncio
async def test_without_tool_executor_evaluator_stays_single_model_task():
    provider = InterviewerProvider()
    await InterviewAnswerEvaluationTask(provider=provider).evaluate(
        answer="x", planned_question={"question_id": "q1", "prompt": "p"}, job_profile={}, current_evaluation=None, current_difficulty=2
    )
    assert len(provider.rounds) == 1 and provider.rounds[0]["schema"] is True and provider.rounds[0]["tools"] == []

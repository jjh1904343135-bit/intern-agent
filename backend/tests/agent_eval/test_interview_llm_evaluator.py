from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from app.features.interviews.evaluation_task import InterviewAnswerEvaluationTask
from app.features.interviews.engine import process_answer_with_llm
from app.agent_runtime.providers.base import LLMProvider


class JsonProvider(LLMProvider):
    def __init__(self, response: str) -> None:
        self.response = response
        self.prompts: list[str] = []

    @property
    def name(self) -> str:
        return "json-test"

    @property
    def configured(self) -> bool:
        return True

    @property
    def model(self) -> str:
        return "fake-json-model"

    async def _generate_text(self, prompt: str, **kwargs: Any) -> str:
        self.prompts.append(prompt)
        return self.response

    async def stream_generate(self, prompt: str, **kwargs: Any) -> AsyncIterator[str]:
        yield await self.generate(prompt, **kwargs)


def test_interview_answer_evaluation_service_prefers_llm_policy() -> None:
    provider = JsonProvider(
        '''{
          "answer_signals": {"completeness":4,"correctness":4,"depth":5,"specificity":4,"ownership":4,
            "red_flags":[],"mentioned_skills":["RAG","Qdrant"],"missing_expected_points":["线上指标"]},
          "evaluation_state": {"technical_depth":5,"practical_experience":4,"communication":4,"problem_solving":4,"ownership":4,"role_fit":5,"confidence":4,
            "evidence":["回答说明了 RAG 检索和 Qdrant 落库"]},
          "followup_strategy":"challenge",
          "difficulty":4,
          "next_prompt":"如果 Qdrant 召回不稳定，你会如何定位是 chunk、embedding 还是 rerank 的问题？"
        }'''
    )

    decision = asyncio.run(
        InterviewAnswerEvaluationTask(provider=provider).evaluate(
            answer="我负责 RAG 检索链路，用 Qdrant 存向量，并补了回归评测。",
            planned_question={"id":"q-1","skill_tag":"RAG","ideal_signals":["工程化","指标"]},
            job_profile={"title":"AI Agent 工程师","must_have_skills":["RAG","Qdrant"]},
            current_evaluation={},
            current_difficulty=3,
        )
    )

    assert decision["source"] == "llm"
    assert decision["followup_strategy"] == "challenge"
    assert decision["difficulty"] == 4
    assert decision["answer_signals"].mentioned_skills == ["RAG", "Qdrant"]
    assert "Qdrant" in decision["next_prompt"]


def test_process_answer_with_llm_updates_state_from_model_output() -> None:
    provider = JsonProvider(
        '''{
          "answer_signals": {"completeness":2,"correctness":2,"depth":1,"specificity":1,"ownership":1,
            "red_flags":["回答过短"],"mentioned_skills":[],"missing_expected_points":["本人动作"]},
          "evaluation_state": {"technical_depth":1,"practical_experience":1,"communication":2,"problem_solving":1,"ownership":1,"role_fit":1,"confidence":2,
            "evidence":["第一轮回答过短"]},
          "followup_strategy":"clarify",
          "difficulty":1,
          "next_prompt":"请补充一个具体项目：目标、你做了什么、结果是什么？"
        }'''
    )
    state = {
        "session_id": "s1",
        "job_profile": {"title": "后端实习", "must_have_skills": ["Java"]},
        "candidate_profile": {"skills": ["Java"], "projects": []},
        "question_plan": [{"id":"q-1","skill_tag":"Java","ideal_signals":["本人动作"],"prompt":"讲项目","difficulty":2}],
        "asked_questions": [],
        "evaluation_state": {},
        "difficulty": 2,
        "remaining_focus": ["项目经历"],
    }

    update = asyncio.run(process_answer_with_llm(agent_state=state, round_index=1, question_id="q-1", answer="做过。", provider=provider))

    assert update["source"] == "llm"
    assert update["followup_strategy"] == "clarify"
    assert update["difficulty"] == 1
    assert update["agent_state"]["asked_questions"][0]["answer_signals"]["red_flags"] == ["回答过短"]

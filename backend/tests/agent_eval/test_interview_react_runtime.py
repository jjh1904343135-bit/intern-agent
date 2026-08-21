from __future__ import annotations

import asyncio
import json

from app.features.interviews.evaluation_task import InterviewAnswerEvaluationTask
from app.features.interviews.state_models import AnswerSignals, EvaluationState
from app.features.interviews.engine import MAX_MAIN_QUESTIONS, process_answer_with_llm
from app.agent_runtime.providers.base import LLMProvider


class JsonProvider(LLMProvider):
    @property
    def name(self) -> str:
        return "json-test"

    @property
    def configured(self) -> bool:
        return True

    async def _generate_text(self, prompt: str, **kwargs) -> str:
        return json.dumps(
            {
                "answer_signals": {
                    "completeness": 2,
                    "correctness": 2,
                    "depth": 2,
                    "specificity": 2,
                    "ownership": 2,
                    "red_flags": ["回答缺少证据"],
                    "mentioned_skills": [],
                    "missing_expected_points": ["缺少具体结果"],
                },
                "evaluation_state": {
                    "technical_depth": 2,
                    "practical_experience": 2,
                    "communication": 2,
                    "problem_solving": 2,
                    "ownership": 2,
                    "role_fit": 2,
                    "confidence": 3,
                    "evidence": ["候选人回答较泛，缺少项目结果。"],
                },
                "followup_strategy": "clarify",
                "difficulty": 2,
                "next_action": "ask_probe",
                "continue_reason": "需要补充证据。",
                "next_question": {
                    "type": "probe",
                    "category": "experience",
                    "skill_tag": "项目经历",
                    "prompt": "请补充一个具体结果。",
                    "ideal_signals": ["结果"],
                    "followup_axes": ["clarify"],
                    "difficulty": 2,
                },
            },
            ensure_ascii=False,
        )


def test_llm_evaluation_can_lower_scores() -> None:
    decision = asyncio.run(
        InterviewAnswerEvaluationTask(provider=JsonProvider()).evaluate(
            answer="做过。",
            planned_question={"id": "q-1", "skill_tag": "项目经历", "ideal_signals": ["结果"]},
            job_profile={"title": "产品经理实习生"},
            current_evaluation={
                "technical_depth": 5,
                "practical_experience": 5,
                "communication": 5,
                "problem_solving": 5,
                "ownership": 5,
                "role_fit": 5,
                "confidence": 5,
                "evidence": ["上一轮表现较好。"],
            },
            current_difficulty=4,
        )
    )

    assert decision["evaluation_state"].technical_depth == 2
    assert decision["evaluation_state"].practical_experience == 2


def test_hidden_main_question_limit_forces_summary(monkeypatch) -> None:
    async def fake_evaluate(self, **kwargs):
        return {
            "source": "llm",
            "answer_signals": AnswerSignals(4, 4, 4, 4, 4, mentioned_skills=["SQL"]),
            "evaluation_state": EvaluationState(4, 4, 4, 4, 4, 4, 4, evidence=["回答完整。"]),
            "followup_strategy": "challenge",
            "difficulty": 4,
            "next_action": "ask_main_question",
            "continue_reason": "模型仍想继续。",
            "next_question": {
                "type": "main",
                "prompt": "继续问一个新问题。",
                "category": "technical",
                "skill_tag": "SQL",
                "ideal_signals": ["优化"],
                "followup_axes": ["challenge"],
                "difficulty": 4,
            },
        }

    monkeypatch.setattr(InterviewAnswerEvaluationTask, "evaluate", fake_evaluate)
    ledger = [
        {
            "id": f"q-{index}",
            "question_id": f"q-{index}",
            "type": "main",
            "round_index": index,
            "prompt": f"主问题 {index}",
            "skill_tag": "SQL",
            "status": "evaluated" if index < MAX_MAIN_QUESTIONS else "asked",
        }
        for index in range(1, MAX_MAIN_QUESTIONS + 1)
    ]
    state = {
        "session_id": "eval-session",
        "job_profile": {"title": "数据分析实习生", "interview_focus": ["SQL"]},
        "candidate_profile": {"summary": "会 SQL"},
        "question_plan": [],
        "question_ledger": ledger,
        "current_question": ledger[-1],
        "main_question_count": MAX_MAIN_QUESTIONS,
        "probe_count": 0,
        "evaluation_state": {},
        "difficulty": 3,
        "coverage_state": {"SQL": {"status": "partial", "evidence_count": 1}},
    }

    update = asyncio.run(
        process_answer_with_llm(
            agent_state=state,
            round_index=MAX_MAIN_QUESTIONS,
            question_id=f"q-{MAX_MAIN_QUESTIONS}",
            answer="我会分析执行计划和索引。",
            provider=JsonProvider(),
        )
    )

    assert update["next_action"] == "summarize"
    assert update["agent_state"]["interview_status"] == "summary_ready"
    assert update["agent_state"]["current_question"] is None

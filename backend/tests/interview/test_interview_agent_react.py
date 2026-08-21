from __future__ import annotations

import pytest

from app.features.interviews.evaluation_task import InterviewAnswerEvaluationTask
from app.features.interviews.state_models import AnswerSignals, EvaluationState
from app.core.settings import settings

from tests.interview.test_interview_session import _parse_sse_events, _prepare_user_and_job, client


def _decision(*, next_action: str, prompt: str, difficulty: int = 2) -> dict:
    return {
        "source": "llm",
        "answer_signals": AnswerSignals(
            completeness=3,
            correctness=3,
            depth=3,
            specificity=3,
            ownership=3,
            red_flags=[],
            mentioned_skills=["Java"],
            missing_expected_points=[],
        ),
        "evaluation_state": EvaluationState(
            technical_depth=3,
            practical_experience=3,
            communication=3,
            problem_solving=3,
            ownership=3,
            role_fit=3,
            confidence=3,
            evidence=["候选人回答中提到了 Java 项目经验。"],
        ),
        "followup_strategy": "clarify" if next_action == "ask_probe" else "challenge",
        "difficulty": difficulty,
        "next_action": next_action,
        "continue_reason": "还需要验证候选人是否有具体项目证据。",
        "next_question": {
            "type": "probe" if next_action == "ask_probe" else "main",
            "prompt": prompt,
            "category": "experience",
            "skill_tag": "Java",
            "ideal_signals": ["具体场景", "本人动作", "结果"],
            "followup_axes": ["clarify", "challenge"],
            "difficulty": difficulty,
        },
    }


def test_probe_question_becomes_next_evaluation_target(monkeypatch) -> None:
    original_provider = settings.llm_provider
    settings.llm_provider = "mock"
    headers, job_id, _resume_id = _prepare_user_and_job(title="Java 后端实习生", jd_text="Java Redis SQL 后端接口")
    seen_question_ids: list[str] = []

    async def fake_evaluate(self, *, planned_question, **kwargs):
        seen_question_ids.append(str(planned_question.get("id")))
        if len(seen_question_ids) == 1:
            return _decision(next_action="ask_probe", prompt="你刚才提到 Java 项目，请补充一个具体场景、你的动作和结果。")
        return _decision(next_action="ask_main_question", prompt="我们换一个方向：如果 Redis 缓存击穿，你会如何设计保护方案？", difficulty=3)

    monkeypatch.setattr(InterviewAnswerEvaluationTask, "evaluate", fake_evaluate)

    try:
        start_resp = client.post(
            "/api/v1/interview/session/start",
            headers=headers,
            json={"job_id": job_id, "mode": "standard", "force_new": True},
        )
        session_id = start_resp.json()["data"]["session_id"]

        first_resp = client.post(
            f"/api/v1/interview/session/{session_id}/answer",
            headers=headers,
            json={"answer": "我做过 Java。"},
        )
        assert first_resp.status_code == 200
        first_data = first_resp.json()["data"]
        current_question = first_data["agent_state"]["current_question"]
        assert current_question["type"] == "probe"
        assert current_question["parent_question_id"] == "q-1"
        assert current_question["prompt"].startswith("你刚才提到 Java 项目")

        second_resp = client.post(
            f"/api/v1/interview/session/{session_id}/answer",
            headers=headers,
            json={"answer": "在订单项目里我负责 Java 接口和 Redis 缓存，最终把查询延迟降下来。"},
        )
        assert second_resp.status_code == 200
        assert seen_question_ids == ["q-1", current_question["question_id"]]
    finally:
        settings.llm_provider = original_provider


def test_finish_endpoint_generates_user_stopped_report_and_blocks_more_answers() -> None:
    original_provider = settings.llm_provider
    settings.llm_provider = "mock"
    headers, job_id, _resume_id = _prepare_user_and_job(title="产品经理实习生", jd_text="需求分析 用户研究 数据分析")

    try:
        start_resp = client.post(
            "/api/v1/interview/session/start",
            headers=headers,
            json={"job_id": job_id, "mode": "case", "force_new": True},
        )
        session_id = start_resp.json()["data"]["session_id"]

        finish_resp = client.post(f"/api/v1/interview/session/{session_id}/finish", headers=headers)

        assert finish_resp.status_code == 200
        data = finish_resp.json()["data"]
        assert data["status"] == "user_stopped"
        assert data["report"]["summary_report"]["ended_by"] == "user"
        assert "覆盖度可能不足" in data["report"]["summary_report"]["notice"]

        answer_resp = client.post(
            f"/api/v1/interview/session/{session_id}/answer",
            headers=headers,
            json={"answer": "我还想继续回答这个问题。"},
        )
        assert answer_resp.status_code == 400
    finally:
        settings.llm_provider = original_provider


def test_stream_end_metadata_contains_react_control_fields(monkeypatch) -> None:
    original_provider = settings.llm_provider
    settings.llm_provider = "mock"
    headers, job_id, _resume_id = _prepare_user_and_job(title="Java 后端实习生", jd_text="Java Redis SQL 后端接口")

    async def fake_evaluate(self, *, planned_question, **kwargs):
        return _decision(next_action="ask_main_question", prompt="下一题：请说明你如何定位一个慢 SQL 问题。", difficulty=3)

    monkeypatch.setattr(InterviewAnswerEvaluationTask, "evaluate", fake_evaluate)

    try:
        start_resp = client.post(
            "/api/v1/interview/session/start",
            headers=headers,
            json={"job_id": job_id, "mode": "pressure", "force_new": True},
        )
        session_id = start_resp.json()["data"]["session_id"]

        with client.stream(
            "POST",
            f"/api/v1/interview/session/{session_id}/answer/stream",
            headers=headers,
            json={"answer": "我会先看执行计划，再看索引和慢日志。"},
        ) as response:
            assert response.status_code == 200
            body = "".join(response.iter_text())

        events = _parse_sse_events(body)
        metadata = events[-1]["metadata"]["agent"]
        assert metadata["next_action"] == "ask_main_question"
        assert metadata["main_question_count"] == 2
        assert metadata["current_question_id"] == "q-2"
        assert metadata["evaluation_source"] == "llm"
        assert metadata["coverage_state"]
    finally:
        settings.llm_provider = original_provider

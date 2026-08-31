from __future__ import annotations

import inspect

import app.features.interviews.workflow as workflow_module
from app.features.interviews.workflow import InterviewWorkflow


def test_interview_memory_scope_is_current_session_only() -> None:
    scope = InterviewWorkflow._interview_memory_scope()

    assert scope["short_term"] == "interview_sessions.report.agent_state"
    assert scope["long_term"] is None
    assert scope["compression"] == "agent_state.session_summary"


def test_interview_workflow_has_no_long_term_memory_dependency() -> None:
    source = inspect.getsource(workflow_module)
    assert "features.memory" not in source
    assert "assistant_memories" not in source


def test_interview_context_contains_current_session_state_only() -> None:
    service = InterviewWorkflow(interview_repository=None, job_repository=None, resume_repository=None)  # type: ignore[arg-type]
    session = type("Session", (), {
        "id": "s1", "job_id": "j1", "resume_id": "r1",
        "report": {"agent_state": {"difficulty": 3}},
    })()
    result = service._interview_session_memory(
        session=session, job_id="j1", resume_id="r1",
    )
    assert result["session_id"] == "s1"
    assert result["agent_state"] == {"difficulty": 3}
    assert result["storage"] == "interview_sessions.report.agent_state"


def test_interview_agent_state_soft_compression_keeps_session_summary() -> None:
    agent_state = {
        "asked_questions": [
            {"question_id": f"q-{index}", "answer": "很长的回答" * 80, "signals": {"depth": 0.5}}
            for index in range(5)
        ],
        "evaluation_state": {"technical_depth": 3},
    }

    compacted = InterviewWorkflow._soft_compress_agent_state(agent_state)

    assert compacted["session_summary"]["compressed_round_count"] >= 1
    assert "q-0" in compacted["session_summary"]["summary"]
    assert len(str(compacted["asked_questions"][0].get("answer", ""))) < 260

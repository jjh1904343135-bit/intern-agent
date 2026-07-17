from __future__ import annotations

from app.agents.supervisor import SupervisorAgent


def test_job_search_prompt_uses_only_resume_job_and_memory_skills() -> None:
    turn = SupervisorAgent().plan_turn(message="帮我找北京 Java 后端实习")
    prompt = f"{turn.system_prompt}\n{turn.prompt}"

    assert turn.tools == ["resume_profile", "job_search"]
    assert "resume-profile-tool" in prompt
    assert "job-search-tool" in prompt
    assert "assistant-memory-tool" in prompt
    assert "application-list-tool" not in prompt
    assert "news-search-tool" not in prompt


def test_resume_review_prompt_does_not_load_job_or_application_skills() -> None:
    turn = SupervisorAgent().plan_turn(message="帮我看看简历风险")
    prompt = f"{turn.system_prompt}\n{turn.prompt}"

    assert turn.tools == ["resume_profile", "resume_optimization_report"]
    assert "resume-profile-tool" in prompt
    assert "assistant-memory-tool" in prompt
    assert "job-search-tool" not in prompt
    assert "application-list-tool" not in prompt
    assert "telegram-notification-tool" not in prompt


def test_technical_question_uses_knowledge_not_job_search() -> None:
    turn = SupervisorAgent().plan_turn(message="JVM 怎么答")
    prompt = f"{turn.system_prompt}\n{turn.prompt}"

    assert "knowledge_search" in turn.tools
    assert "knowledge-search-tool" in prompt
    assert "job-search-tool" not in prompt


def test_general_career_coaching_keeps_tool_scope_narrow() -> None:
    turn = SupervisorAgent().plan_turn(message="怎么规划后端学习")
    prompt = f"{turn.system_prompt}\n{turn.prompt}"

    assert turn.tools == ["resume_profile", "resume_optimization_report", "knowledge_search"]
    assert "resume-profile-tool" in prompt
    assert "knowledge-search-tool" in prompt
    assert "job-search-tool" not in prompt
    assert "news-search-tool" not in prompt
    assert "application-list-tool" not in prompt

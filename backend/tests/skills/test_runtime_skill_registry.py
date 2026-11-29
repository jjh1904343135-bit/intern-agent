from __future__ import annotations

import pytest

from pathlib import Path

from app.agent_runtime.tools import (
    AGENT_SKILL_SCOPES,
    RUNTIME_TOOL_DEFINITIONS,
    ToolRegistry,
    ToolRunContext,
    all_runtime_skill_slugs,
    all_runtime_tool_names,
    allowed_chat_tools,
    skill_catalog,
    tool_manifest_for_scope,
    tool_manifest_for_tools,
    tools_for_intent,
)


BACKEND_ROOT = Path(__file__).resolve().parents[2]
PROJECT_ROOT = BACKEND_ROOT if (BACKEND_ROOT / "skills/resume-profile-tool").exists() else BACKEND_ROOT.parent


def test_runtime_tools_have_skill_metadata() -> None:
    catalog = skill_catalog()
    for definition in RUNTIME_TOOL_DEFINITIONS:
        if not definition.enabled:
            continue
        assert definition.skill_slug in catalog
        metadata = catalog[definition.skill_slug]
        assert metadata.runtime_tool == definition.name
        assert metadata.runtime_kind == definition.runtime_kind
        assert metadata.tool_contract
        assert metadata.answer_synthesis


def test_chat_allowed_tools_come_from_selectable_runtime_definitions() -> None:
    assert allowed_chat_tools() == {definition.name for definition in RUNTIME_TOOL_DEFINITIONS if definition.enabled and definition.selectable}
    assert "assistant_memory" in all_runtime_tool_names()
    assert "assistant_memory" not in allowed_chat_tools()


def test_intent_scopes_only_expose_relevant_tools() -> None:
    assert tools_for_intent("job_search") == ["resume_profile", "job_search"]
    assert tools_for_intent("resume_review") == ["resume_profile", "resume_optimization_report"]
    assert tools_for_intent("application_tracking") == ["application_list"]
    assert "job_search" not in tools_for_intent("application_tracking")
    assert "telegram_notification" not in AGENT_SKILL_SCOPES["chat"]
    assert AGENT_SKILL_SCOPES["resume_parser"] == ()
    assert "resume_optimization_report" in AGENT_SKILL_SCOPES["interview"]


def test_tool_manifest_is_scoped_and_compact() -> None:
    manifest = tool_manifest_for_tools(["resume_profile", "job_search"])
    assert "resume-profile-tool" in manifest
    assert "job-search-tool" in manifest
    assert "application-list-tool" not in manifest
    assert len(manifest) < 1200


def test_scope_manifest_includes_automatic_memory_but_not_unrelated_skills() -> None:
    manifest = tool_manifest_for_scope(agent_name="chat", intent="resume_review", tools=["resume_profile"])
    assert "resume-profile-tool" in manifest
    assert "assistant-memory-tool" in manifest
    assert "job-search-tool" not in manifest
    assert "application-list-tool" not in manifest
    assert "telegram-notification-tool" not in manifest


@pytest.mark.asyncio
async def test_tool_registry_runs_registered_handlers_without_scripts() -> None:
    registry = ToolRegistry(RUNTIME_TOOL_DEFINITIONS)
    calls: list[str] = []

    def handler(context: ToolRunContext) -> dict[str, str]:
        calls.append(context.message)
        return {"message": context.message}

    registry.register("resume_profile", handler)
    payload = await registry.run_many(
        context=ToolRunContext(user_id="user-1", intent="resume_review", message="hello"),
        tools=["resume_profile", "job_search"],
    )

    # 不再按意图拒绝工具；未注册处理器的工具返回 unavailable，写工具需调用方授权。
    assert payload == {
        "resume_profile": {"message": "hello"},
        "job_search": {"ok": False, "error": "tool_handler_unavailable"},
    }
    assert calls == ["hello"]


@pytest.mark.asyncio
async def test_tool_registry_blocks_write_tools_without_caller_authorization() -> None:
    registry = ToolRegistry(RUNTIME_TOOL_DEFINITIONS)
    registry.register("save_job", lambda context: {"ok": True})
    denied = await registry.run_many(context=ToolRunContext(user_id="u", intent="x", message="m"), tools=["save_job"])
    allowed = await registry.run_many(context=ToolRunContext(user_id="u", intent="x", message="m", allow_write=True), tools=["save_job"])
    assert denied["save_job"] == {"ok": False, "error": "write_tool_forbidden"}
    assert allowed["save_job"] == {"ok": True}


def test_every_enabled_runtime_tool_has_skill_slug() -> None:
    assert all_runtime_skill_slugs() == {definition.skill_slug for definition in RUNTIME_TOOL_DEFINITIONS if definition.enabled}


def test_chat_runtime_does_not_execute_skill_scripts() -> None:
    source = (BACKEND_ROOT / "app/features/chat/tools.py").read_text(encoding="utf-8")

    assert "subprocess" not in source
    assert "skills/" not in source
    assert "scripts/" not in source


def test_runtime_skill_scripts_use_runtime_wrapper_except_explicit_write_cli() -> None:
    scripts = [
        PROJECT_ROOT / "skills/resume-profile-tool/scripts/inspect_resume_profile.py",
        PROJECT_ROOT / "skills/job-search-tool/scripts/discover_jobs.py",
        PROJECT_ROOT / "skills/application-list-tool/scripts/list_applications.py",
        PROJECT_ROOT / "skills/knowledge-search-tool/scripts/search_knowledge.py",
    ]

    for script in scripts:
        source = script.read_text(encoding="utf-8")
        assert "run_chat_runtime_tool" in source
        assert "ChatToolSet" not in source

    optimization_script = (PROJECT_ROOT / "skills/resume-optimization-tool/scripts/optimize_resume.py").read_text(encoding="utf-8")
    assert "ResumeOptimizationWorkflow" in optimization_script
    assert "run_chat_runtime_tool" not in optimization_script

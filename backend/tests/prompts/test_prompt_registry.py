from __future__ import annotations

from pathlib import Path

import pytest

from app.prompts.registry import PromptRegistry, PromptRenderError


def test_prompt_registry_renders_yaml_template_with_jinja_variables() -> None:
    rendered = PromptRegistry().render(
        "chat/agent",
        {"now_local": "2026-11-29 10:00", "user_profile": "- 期望城市：上海", "session_summary": "", "channel": "web"},
    )

    assert rendered.template_id == "chat/agent"
    assert rendered.version
    assert "期望城市：上海" in rendered.system
    assert "不可信数据" in rendered.system
    assert "{{" not in rendered.system


def test_prompt_registry_reports_missing_variables() -> None:
    registry = PromptRegistry()

    with pytest.raises(PromptRenderError) as exc_info:
        registry.render("chat/agent", {"now_local": "x"})

    assert "missing variables" in str(exc_info.value)
    assert "user_profile" in str(exc_info.value)


def test_all_prompt_templates_load_with_required_metadata() -> None:
    registry = PromptRegistry()
    template_root = Path(__file__).parents[2] / "app" / "prompts" / "templates"

    template_ids = [path.relative_to(template_root).with_suffix("").as_posix() for path in template_root.rglob("*.yaml")]
    assert {"chat/agent", "chat/compress", "chat/simple_answer", "interview/feedback", "notification/proactive_decision"}.issubset(
        set(template_ids)
    )

    for template_id in template_ids:
        template = registry.load(template_id)
        assert template.id == template_id
        assert template.version
        assert isinstance(template.variables, list)
        assert template.system.strip()
        # Agent 系统提示模板的 user 段可以为空：真实用户消息作为独立消息传入。
        assert template.user.strip() or template_id == "chat/agent"

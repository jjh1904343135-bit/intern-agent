from pathlib import Path


def test_business_code_does_not_call_provider_generation_directly() -> None:
    app_root = Path(__file__).resolve().parents[2] / "app"
    offenders: list[str] = []
    for path in app_root.rglob("*.py"):
        relative = path.relative_to(app_root).as_posix()
        if relative.startswith("agent_runtime/"):
            continue
        source = path.read_text(encoding="utf-8")
        forbidden_calls = (
            "provider.complete(",
            "provider._generate_text(",
            "provider.generate(",
            "provider.stream_generate(",
        )
        if any(call in source for call in forbidden_calls):
            offenders.append(relative)

    assert offenders == []


def test_removed_runtime_and_fake_agent_concepts_do_not_return() -> None:
    app_root = Path(__file__).resolve().parents[2] / "app"
    source = "\n".join(path.read_text(encoding="utf-8") for path in app_root.rglob("*.py"))
    forbidden_symbols = (
        "class SupervisorAgent",
        "class ChatComplexityService",
        "class ChatPlannerService",
        "class RuleBasedChatPlanner",
        "class ChatPlanValidator",
        "class AgentRunner",
        "class AgentResult",
    )
    assert [symbol for symbol in forbidden_symbols if symbol in source] == []

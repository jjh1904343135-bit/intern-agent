from __future__ import annotations

from dataclasses import dataclass, field

from app.agents.skills_registry import allowed_chat_tools


ALLOWED_CHAT_INTENTS = {
    "job_search",
    "resume_review",
    "interview_practice",
    "application_tracking",
    "career_coaching",
}

ALLOWED_CHAT_TOOLS = allowed_chat_tools()


@dataclass(frozen=True)
class ChatPlan:
    intent: str
    steps: list[str]
    tools: list[str]
    confidence: float = 1.0
    source: str = "rule"
    issues: list[str] = field(default_factory=list)

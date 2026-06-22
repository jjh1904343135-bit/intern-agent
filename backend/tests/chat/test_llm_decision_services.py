from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

from app.agents.chat.complexity import AGENTIC_TASK, ChatComplexityService
from app.core.providers.base import LLMProvider
from app.services.chat_tool_service import ChatToolArgumentExtractor
from app.services.scheduled_task_parser import ScheduledTaskLLMExtractor


class JsonProvider(LLMProvider):
    def __init__(self, *responses: str) -> None:
        self.responses = list(responses)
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

    async def generate(self, prompt: str, **kwargs: Any) -> str:
        self.prompts.append(prompt)
        if not self.responses:
            raise AssertionError("JsonProvider has no queued response")
        return self.responses.pop(0)

    async def stream_generate(self, prompt: str, **kwargs: Any) -> AsyncIterator[str]:
        yield await self.generate(prompt, **kwargs)


def test_chat_complexity_service_prefers_llm_for_ambiguous_task() -> None:
    provider = JsonProvider('{"complexity":"agentic_task","confidence":0.93,"reason":"requires job tools"}')

    decision = asyncio.run(ChatComplexityService(provider=provider).classify("帮我看看腾讯 Java 机会"))

    assert decision.complexity == AGENTIC_TASK
    assert decision.source == "llm"
    assert decision.confidence == 0.93
    assert provider.prompts


def test_chat_tool_argument_extractor_uses_llm_structured_args() -> None:
    provider = JsonProvider(
        '{"job_search":{"keyword":"Java 后端","city":"北京","experience":"intern","skills":["Java","Redis"]}}'
    )

    args = asyncio.run(
        ChatToolArgumentExtractor(provider=provider).extract(
            message="我想找北京 Java 后端实习，最好用到 Redis",
            intent="job_search",
            tools=["resume_profile", "job_search"],
        )
    )

    assert args["job_search"]["keyword"] == "Java 后端"
    assert args["job_search"]["city"] == "北京"
    assert args["job_search"]["experience"] == "intern"
    assert args["job_search"]["skills"] == ["Java", "Redis"]


def test_scheduled_task_llm_extractor_handles_natural_language_once_task() -> None:
    provider = JsonProvider(
        '{"action":"create","schedule_type":"once","title":"提醒查看投递状态",'
        '"instruction":"查看 Java 岗位投递状态","run_at_local":"2026-06-12T09:00:00",'
        '"confidence":0.91}'
    )

    intent = asyncio.run(
        ScheduledTaskLLMExtractor(provider=provider).extract(
            "明天早上帮我看看 Java 岗位投递状态",
            now=datetime(2026, 6, 11, 20, 0, 0),
            timezone_name="Asia/Shanghai",
        )
    )

    assert intent.handled is True
    assert intent.action == "create"
    assert intent.schedule_type == "once"
    assert intent.title == "提醒查看投递状态"
    assert intent.instruction == "查看 Java 岗位投递状态"
    assert intent.next_run_at_local == "2026-06-12T09:00:00"

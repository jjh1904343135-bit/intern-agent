from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest

from app.agent_runtime.providers.base import LLMProvider
from app.features.reflection.service import ReflectionService
from tests.agent_eval.eval_helpers import load_jsonl

pytestmark = pytest.mark.agent_eval


class CaseJudgeProvider(LLMProvider):
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    @property
    def name(self) -> str:
        return "reflection-case-test"

    @property
    def configured(self) -> bool:
        return True

    @property
    def model(self) -> str:
        return "reflection-case-model"

    async def _generate_text(self, prompt: str, **kwargs: Any) -> str:
        return json.dumps(self.payload, ensure_ascii=False)

    async def stream_generate(self, prompt: str, **kwargs: Any) -> AsyncIterator[str]:
        yield await self.generate(prompt, **kwargs)


@pytest.mark.parametrize("case", load_jsonl("reflection_cases.jsonl"), ids=lambda item: item["id"])
def test_reflection_golden_cases(case: dict[str, Any]) -> None:
    decision = asyncio.run(
        ReflectionService(provider=CaseJudgeProvider(case["judge_response"])).review_candidate(
            channel=case["channel"],
            user_request=case["input"],
            candidate=case["candidate"],
            agent_run_id=case["id"],
            tool_context=case.get("tool_context") or {},
        )
    )

    assert decision.verdict == case["expected_verdict"]

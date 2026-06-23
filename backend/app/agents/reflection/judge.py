from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from app.agents.runtime import AgentContext, AgentResult


class ReflectionAgent:
    agent_name = "reflection_judge"
    assistant_type = "reflection_agent"

    async def run(self, *, prompt: str, context: AgentContext, **kwargs: Any) -> AgentResult:
        content = await context.provider.generate(prompt, **kwargs)
        return AgentResult.from_context(context=context, agent_name=self.agent_name, content=content)

    async def stream(self, *, prompt: str, context: AgentContext, **kwargs: Any) -> AsyncIterator[str]:
        yield (await self.run(prompt=prompt, context=context, **kwargs)).content

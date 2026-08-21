from __future__ import annotations

from app.agent_runtime import AgentMessage, AgentRuntime, RuntimePolicy, RuntimeRequest
from app.agent_runtime.tools import tool_specs_for_names
from app.core.settings import settings
from app.features.chat.prompting import ChatTurn


class ChatAgent:
    """The project's only autonomous Agent: model → read tool → observation → model."""

    agent_name = "chat_agent"
    assistant_type = "ai_assistant"
    mode = "agent"

    def __init__(self, *, provider) -> None:
        self.provider = provider
        self.runtime = AgentRuntime(provider=provider)

    async def execute(self, *, turn: ChatTurn, run_key: str, request_id: str, trace, tool_executor):
        return await self.runtime.execute(
            RuntimeRequest(
                run_key=run_key,
                request_id=request_id,
                workflow="chat",
                component=self.agent_name,
                assistant_type=self.assistant_type,
                mode=self.mode,
                messages=(
                    AgentMessage(role="system", content=turn.system_prompt),
                    AgentMessage(role="user", content=turn.prompt),
                ),
                tools=tuple(tool_specs_for_names(list(turn.tools))),
                policy=RuntimePolicy(
                    max_model_rounds=settings.agent_max_model_rounds,
                    max_tool_calls=settings.agent_max_tool_calls,
                    tool_timeout_seconds=settings.agent_tool_timeout_seconds,
                    tool_result_char_limit=settings.agent_tool_result_char_limit,
                ),
                recorder=trace,
                model_options={"temperature": 0.2, "max_tokens": 700},
            ),
            tool_executor=tool_executor,
        )

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from app.core.providers.base import LLMProvider
from app.core.providers.models import AgentMessage, ModelTurn, ToolCall, ToolSpec


@dataclass(frozen=True)
class AgentContext:
    # Per-call context shared by the agent, provider, and tracing layer.
    provider: LLMProvider
    request_id: str
    assistant_type: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AgentPolicy:
    mode: Literal["autonomous", "state_machine", "structured"] = "structured"
    max_model_rounds: int = 4
    max_tool_calls: int = 6
    tool_timeout_seconds: float = 30.0
    tool_result_char_limit: int = 12_000


@dataclass(frozen=True)
class AgentStep:
    sequence: int
    component: str
    kind: str
    status: str
    tool_name: str | None = None
    duration_ms: int | None = None
    input_summary: dict[str, Any] = field(default_factory=dict)
    output_summary: dict[str, Any] = field(default_factory=dict)
    error_code: str | None = None


@dataclass(frozen=True)
class AgentRunResult:
    content: str
    status: str
    finish_reason: str
    provider: str | None
    model: str | None
    steps: tuple[AgentStep, ...] = ()
    tool_results: dict[str, Any] = field(default_factory=dict)
    issues: tuple[str, ...] = ()


@dataclass(frozen=True)
class AgentResult:
    content: str
    agent_name: str
    assistant_type: str
    provider: str
    model: str | None
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_context(
        cls,
        *,
        context: AgentContext,
        agent_name: str,
        content: str,
        metadata: dict[str, Any] | None = None,
    ) -> "AgentResult":
        return cls(
            content=content,
            agent_name=agent_name,
            assistant_type=context.assistant_type,
            provider=context.provider.name,
            model=context.provider.model,
            metadata=metadata or {},
        )

    def to_metadata(self) -> dict[str, Any]:
        return {
            "agent_name": self.agent_name,
            "assistant_type": self.assistant_type,
            "provider": self.provider,
            "model": self.model,
            **self.metadata,
        }


class LLMAgent(Protocol):
    agent_name: str
    assistant_type: str

    async def run(self, *, prompt: str, context: AgentContext, **kwargs: Any) -> AgentResult:
        raise NotImplementedError

    async def stream(self, *, prompt: str, context: AgentContext, **kwargs: Any) -> AsyncIterator[str]:
        raise NotImplementedError


__all__ = [
    "AgentContext",
    "AgentMessage",
    "AgentPolicy",
    "AgentResult",
    "AgentRunResult",
    "AgentStep",
    "LLMAgent",
    "ModelTurn",
    "ToolCall",
    "ToolSpec",
]

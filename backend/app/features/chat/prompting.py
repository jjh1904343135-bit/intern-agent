from __future__ import annotations

from dataclasses import dataclass

from app.agent_runtime.tools import tool_manifest_for_tools
from app.prompts import PromptRegistry


@dataclass(frozen=True)
class ChatTurn:
    intent: str
    tools: tuple[str, ...]
    system_prompt: str
    prompt: str
    prompt_template_id: str
    prompt_template_version: str


class ChatPromptBuilder:
    def __init__(self, registry: PromptRegistry | None = None) -> None:
        self.registry = registry or PromptRegistry()

    def build(
        self,
        *,
        message: str,
        history: list[dict],
        memory_text: str,
        intent: str,
        tools: tuple[str, ...],
        response_contract: str,
    ) -> ChatTurn:
        rendered = self.registry.render(
            "chat/assistant",
            {
                "message": message,
                "intent": intent,
                "history_text": self._history_text(history),
                "memory_text": memory_text,
                "response_contract": response_contract,
                "tool_guidance": tool_manifest_for_tools(list(tools)),
            },
        )
        return ChatTurn(
            intent=intent,
            tools=tools,
            system_prompt=rendered.system,
            prompt=rendered.user,
            prompt_template_id=rendered.template_id,
            prompt_template_version=rendered.version,
        )

    @staticmethod
    def fallback_text(*, message: str, error: str | None = None) -> str:
        reason = f"模型返回异常：{error}" if error else "模型暂时没有返回稳定内容"
        return f"{reason}。你可以补充目标岗位、城市、简历或具体问题，我会基于项目内可验证信息继续处理。原问题：{message}"

    @staticmethod
    def _history_text(history: list[dict]) -> str:
        return "\n".join(
            f"{item.get('role', 'message')}: {str(item.get('content') or '')[:600]}"
            for item in history[-6:]
            if item.get("content")
        )

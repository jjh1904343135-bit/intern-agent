"""对话上下文工程：真实多轮消息 + token 预算 + 滚动摘要压缩。

旧实现把最近 6 条消息各截 600 字压平成一段文本塞进 user prompt，模型看不到
真实的轮次结构，也看不到更早的对话。新实现：

1. 历史以 user/assistant 消息数组传给模型（Ollama /api/chat 原生多轮）；
2. 按 token 预算从最近往前装，超出预算的更早轮次不丢弃，而是由
   ``ConversationCompressor`` 在**回复结束后**异步压缩进 session 摘要（不占用户等待时间）；
3. 系统提示里注入：当前时间、长期记忆核心画像、更早对话摘要。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from app.agent_runtime.contracts import AgentMessage
from app.core.settings import settings
from app.prompts import PromptRegistry


def estimate_tokens(text: str) -> int:
    """粗略估算：中文约 1 字 ≈ 1 token，英文约 4 字符 ≈ 1 token。用于预算而非计费。"""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "一" <= ch <= "鿿")
    return cjk + (len(text) - cjk) // 4 + 1


@dataclass(frozen=True)
class ConversationWindow:
    messages: tuple[AgentMessage, ...]
    included_turns: int
    overflow: tuple[dict[str, Any], ...]  # 未装入窗口、需要并入摘要的较早消息


def build_window(history: list[dict[str, Any]], *, budget_tokens: int, max_messages: int = 40) -> ConversationWindow:
    """从最近往前装入历史消息，直到 token 预算或条数上限。"""
    usable = [item for item in history if item.get("role") in {"user", "assistant"} and item.get("content")]
    selected: list[dict[str, Any]] = []
    used = 0
    for item in reversed(usable):
        cost = estimate_tokens(str(item["content"]))
        if selected and (used + cost > budget_tokens or len(selected) >= max_messages):
            break
        selected.append(item)
        used += cost
    selected.reverse()
    # 保证窗口从 user 消息开始，避免模型看到“没有提问的回答”。
    while selected and selected[0].get("role") != "user":
        selected.pop(0)
    overflow = tuple(usable[: len(usable) - len(selected)])
    messages: list[AgentMessage] = []
    for item in selected:
        messages.append(AgentMessage(role=item["role"], content=str(item["content"])))
        note = _tool_note(item)
        if note:
            messages.append(AgentMessage(role="system", content=note))
    return ConversationWindow(messages=tuple(messages), included_turns=len(selected) // 2, overflow=overflow)


def _tool_note(item: dict[str, Any]) -> str | None:
    """该轮助手回复背后真实的工具执行记录。作为独立的 system 消息插在助手消息之后，
    而不是拼进助手内容——拼进去会被模型当成回答格式模仿并泄漏给用户。"""
    if item.get("role") != "assistant":
        return None
    trace = ((item.get("metadata") or {}).get("tool_trace")) or []
    if not trace:
        return "（上一条助手回复没有调用任何工具，其中提到的查询/设置并未真正执行。）"
    parts = []
    for entry in trace[:8]:
        detail = ", ".join(f"{k}={v}" for k, v in (entry.get("summary") or {}).items())
        parts.append(f"{entry.get('tool')} {entry.get('status')}{(' ' + detail) if detail else ''}")
    return "（上一条助手回复实际执行的工具：" + "；".join(parts) + "）"


class AgentPromptBuilder:
    def __init__(self, registry: PromptRegistry | None = None) -> None:
        self.registry = registry or PromptRegistry()

    def system_prompt(self, *, user_profile: str, session_summary: str | None, channel: str) -> tuple[str, str]:
        now = datetime.now(ZoneInfo(settings.telegram_timezone)).strftime("%Y-%m-%d %H:%M %A")
        rendered = self.registry.render(
            "chat/agent",
            {"now_local": now, "user_profile": user_profile, "session_summary": session_summary or "", "channel": channel},
        )
        return rendered.system, rendered.version

    def build_messages(
        self,
        *,
        history: list[dict[str, Any]],
        message: str,
        user_profile: str,
        session_summary: str | None,
        channel: str,
    ) -> tuple[tuple[AgentMessage, ...], ConversationWindow, str]:
        system, version = self.system_prompt(user_profile=user_profile, session_summary=session_summary, channel=channel)
        budget = max(512, settings.chat_history_token_budget - estimate_tokens(system) - estimate_tokens(message))
        window = build_window(history, budget_tokens=budget)
        messages = (AgentMessage(role="system", content=system), *window.messages, AgentMessage(role="user", content=message))
        return messages, window, version


class ConversationCompressor:
    """把溢出窗口的较早对话压缩进滚动摘要。在回复完成后调用，不阻塞首 token。"""

    def __init__(self, provider, registry: PromptRegistry | None = None) -> None:
        self.provider = provider
        self.registry = registry or PromptRegistry()

    async def compress(self, *, previous_summary: str | None, overflow: list[dict[str, Any]]) -> str | None:
        if not overflow:
            return previous_summary
        transcript = "\n".join(f"{item['role']}: {str(item['content'])[:800]}" for item in overflow[-30:])
        rendered = self.registry.render("chat/compress", {"previous_summary": previous_summary or "", "transcript": transcript})
        from app.agent_runtime import AgentRuntime, RuntimeRequest

        result = await AgentRuntime(provider=self.provider).execute(
            RuntimeRequest(
                run_key="chat-compress",
                request_id="chat-compress",
                workflow="chat_compress",
                component="conversation_compressor",
                assistant_type="ai_assistant",
                mode="model_task",
                messages=(AgentMessage(role="system", content=rendered.system), AgentMessage(role="user", content=rendered.user)),
                model_options={"temperature": 0.1, "max_tokens": 500},
            )
        )
        return result.content.strip()[:1200] if result.status == "completed" and result.content.strip() else previous_summary

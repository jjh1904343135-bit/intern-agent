from __future__ import annotations

from dataclasses import dataclass

from app.agents.runtime import AgentContext, AgentRunner
from app.core.providers.base import LLMProvider
from app.prompts import PromptRegistry
from app.utils.llm_json import LLMJsonError, extract_json_object


SIMPLE_ANSWER = "simple_answer"
AGENTIC_TASK = "agentic_task"


@dataclass(frozen=True)
class ChatComplexityClassifier:
    """Separate direct answers from tasks that need planning or tools."""

    def classify(self, message: str) -> str:
        text = (message or "").strip()
        lowered = text.lower()
        if not text:
            return SIMPLE_ANSWER

        # 命中这些词时，大概率需要读取项目事实或调用工具，不能只靠模型闲聊回答。
        agentic_tokens = [
            "岗位",
            "职位",
            "实习",
            "投递",
            "找工作",
            "招聘",
            "校招",
            "社招",
            "搜索",
            "搜一下",
            "查一下",
            "推荐",
            "开发岗",
            "工程师",
            "大厂",
            "保存",
            "简历",
            "评分",
            "面试",
            "结合",
            "根据我的",
            "北京",
            "上海",
            "腾讯",
            "阿里",
            "字节",
            "jvm",
            "mysql",
            "redis",
            "spring",
            "并发",
            "线程",
            "java",
            "后端",
        ]
        if any(token in lowered for token in agentic_tokens):
            return AGENTIC_TASK

        # 职业助手里的短问候、身份/功能说明、使用帮助类问题，直接走 simple_answer。
        simple_patterns = ["你好", "你是谁", "你能做什么", "怎么用", "如何使用", "使用说明", "帮我做什么", "介绍一下你自己", "有什么功能", "帮我解释一下"]
        if len(text) <= 40 and any(pattern in lowered for pattern in simple_patterns):
            return SIMPLE_ANSWER
        if len(text) <= 20:
            return SIMPLE_ANSWER
        return AGENTIC_TASK


@dataclass(frozen=True)
class ChatComplexityDecision:
    complexity: str
    confidence: float
    source: str
    reason: str = ""
    fallback_reason: str | None = None


class ChatComplexityService:
    """Model-first classifier for deciding whether a chat turn needs the agent pipeline."""

    def __init__(
        self,
        *,
        provider: LLMProvider,
        enabled: bool = True,
        rule_classifier: ChatComplexityClassifier | None = None,
        confidence_threshold: float = 0.6,
    ) -> None:
        self.provider = provider
        self.enabled = enabled
        self.rule_classifier = rule_classifier or ChatComplexityClassifier()
        self.confidence_threshold = confidence_threshold

    async def classify(self, message: str, *, history: list[dict] | None = None, request_id: str | None = None) -> ChatComplexityDecision:
        if not self.enabled or self.provider.name.lower() == "mock":
            return self._fallback(message, reason="disabled_or_mock")

        try:
            rendered = PromptRegistry().render(
                "chat/complexity",
                {
                    "message": message,
                    "history_text": self._history_to_text(history or []),
                },
            )
            payload = extract_json_object(
                await AgentRunner().complete_text(
                    agent_name="chat_complexity_classifier",
                    context=AgentContext(provider=self.provider, request_id=request_id or "chat-complexity", assistant_type="ai_assistant"),
                    prompt=rendered.user,
                    system_prompt=rendered.system,
                    temperature=0.0,
                    max_tokens=300,
                )
            )
        except (LLMJsonError, Exception) as exc:
            return self._fallback(message, reason=f"llm_unavailable:{exc.__class__.__name__}")

        complexity = str(payload.get("complexity") or "").strip()
        confidence = self._float(payload.get("confidence"), default=0.0)
        if complexity not in {SIMPLE_ANSWER, AGENTIC_TASK}:
            return self._fallback(message, reason="invalid_complexity")
        if confidence < self.confidence_threshold:
            return self._fallback(message, reason="low_confidence")

        return ChatComplexityDecision(
            complexity=complexity,
            confidence=round(confidence, 4),
            source="llm",
            reason=str(payload.get("reason") or ""),
        )

    def _fallback(self, message: str, *, reason: str) -> ChatComplexityDecision:
        return ChatComplexityDecision(
            complexity=self.rule_classifier.classify(message),
            confidence=1.0,
            source="rule_fallback" if reason != "disabled_or_mock" else "rule",
            fallback_reason=reason,
        )

    @staticmethod
    def _join_prompt(system: str, user: str) -> str:
        if system and user:
            return f"{system}\n\n{user}"
        return system or user

    @staticmethod
    def _float(value: object, *, default: float) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _history_to_text(history: list[dict]) -> str:
        if not history:
            return "none"
        lines: list[str] = []
        for item in history[-6:]:
            role = str(item.get("role") or "unknown")
            content = str(item.get("content") or "").replace("\n", " ").strip()
            if content:
                lines.append(f"{role}: {content[:300]}")
        return "\n".join(lines) or "none"

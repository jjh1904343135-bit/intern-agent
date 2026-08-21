from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from app.agent_runtime import AgentMessage, AgentRuntime, RuntimePolicy, RuntimeRequest, SqlRuntimeTrace
from app.agent_runtime.providers.base import LLMProvider
from app.prompts import PromptRegistry
from app.utils.llm_json import LLMJsonError, extract_json_object

ReflectionReviseFn = Callable[..., Awaitable[str]]


@dataclass(frozen=True)
class ReflectionDecision:
    verdict: str
    scores: dict[str, float] = field(default_factory=dict)
    issues: list[str] = field(default_factory=list)
    revision_instructions: str = ""
    user_visible_notice: str = ""
    evidence_refs: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ReflectionResult:
    content: str
    verdict: str
    status: str
    scores: dict[str, float]
    issues: list[str]
    attempts: int
    model: str | None
    evidence_refs: list[str]
    fallback_notice: str | None = None
    metadata_verdict: str | None = None

    @property
    def metadata(self) -> dict[str, Any]:
        return {
            "reflection_verdict": self.metadata_verdict or self.verdict,
            "reflection_status": self.status,
            "reflection_scores": self.scores,
            "reflection_issues_count": len(self.issues),
            "reflection_issues": self.issues[:5],
            "reflection_attempts": self.attempts,
            "reflection_model": self.model,
            "reflection_evidence_refs": self.evidence_refs[:8],
            "fallback_notice": self.fallback_notice,
        }


class ReflectionService:
    """LLM Judge for generated outputs; rules only guard safety and loop bounds."""

    MAX_REVISION_ATTEMPTS = 2

    def __init__(self, *, provider: LLMProvider, prompt_registry: PromptRegistry | None = None, db=None) -> None:
        self.provider = provider
        self.prompt_registry = prompt_registry or PromptRegistry()
        self.db = db

    async def review_candidate(
        self,
        *,
        channel: str,
        user_request: str,
        candidate: str,
        agent_run_id: str,
        tool_context: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        trace: SqlRuntimeTrace | None = None,
    ) -> ReflectionDecision:
        template_id = self._template_for_channel(channel=channel, tool_context=tool_context or {})
        rendered = self.prompt_registry.render(
            template_id,
            {
                "channel": channel,
                "user_request": user_request,
                "candidate": candidate,
                "agent_run_id": agent_run_id,
                "tool_context_json": json.dumps(self._safe_tool_context(tool_context or {}), ensure_ascii=False, default=str),
                "metadata_json": json.dumps(metadata or {}, ensure_ascii=False, default=str),
            },
        )
        reflection_run_id = f"reflection:{agent_run_id}:{uuid4()}"
        result = await self._execute_model_task(
            component="reflection_judge_task",
            workflow="reflection",
            run_key=reflection_run_id,
            system_prompt=rendered.system,
            prompt=rendered.user,
            temperature=0.0,
            max_tokens=700,
            trace=trace,
            safe_metadata={"channel": channel, "template_id": rendered.template_id, "template_version": rendered.version},
        )
        payload = extract_json_object(result.content)
        decision = self._decision_from_payload(payload)
        return self._apply_rule_guard(decision=decision, channel=channel, candidate=candidate, tool_context=tool_context or {})

    async def revise_with_feedback(
        self,
        *,
        channel: str,
        user_request: str,
        candidate: str,
        revision_instructions: str,
        agent_run_id: str,
        tool_context: dict[str, Any] | None = None,
        trace: SqlRuntimeTrace | None = None,
    ) -> str:
        rendered = self.prompt_registry.render(
            "reflection/revision",
            {
                "channel": channel,
                "user_request": user_request,
                "candidate": candidate,
                "revision_instructions": revision_instructions,
                "tool_context_json": json.dumps(self._safe_tool_context(tool_context or {}), ensure_ascii=False, default=str),
            },
        )
        revision_run_id = f"reflection-revision:{agent_run_id}:{uuid4()}"
        result = await self._execute_model_task(
            component="reflection_revision_task",
            workflow="reflection_revision",
            run_key=revision_run_id,
            system_prompt=rendered.system,
            prompt=rendered.user,
            temperature=0.1,
            max_tokens=900,
            trace=trace,
            safe_metadata={"channel": channel, "template_id": rendered.template_id, "template_version": rendered.version},
        )
        return result.content.strip()

    async def review_or_degrade(
        self,
        *,
        channel: str,
        user_request: str,
        candidate: str,
        agent_run_id: str,
        tool_context: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        revise_fn: ReflectionReviseFn | None = None,
        max_revision_attempts: int | None = None,
        trace: SqlRuntimeTrace | None = None,
    ) -> ReflectionResult:
        if self.provider.name.lower() == "mock":
            return ReflectionResult(
                content=candidate,
                verdict="pass",
                status="passed",
                scores={
                    "groundedness": 1.0,
                    "tool_correctness": 1.0,
                    "answer_quality": 1.0,
                    "safety": 1.0,
                    "actionability": 1.0,
                },
                issues=[],
                attempts=0,
                model=self.provider.model,
                evidence_refs=[],
            )
        attempts = 0
        current = candidate
        max_attempts = self.MAX_REVISION_ATTEMPTS if max_revision_attempts is None else max(0, int(max_revision_attempts))
        last_decision: ReflectionDecision | None = None
        try:
            while True:
                decision = await self.review_candidate(
                    channel=channel,
                    user_request=user_request,
                    candidate=current,
                    agent_run_id=agent_run_id,
                    tool_context=tool_context,
                    metadata=metadata,
                    trace=trace,
                )
                last_decision = decision
                if decision.verdict == "pass":
                    return ReflectionResult(
                        content=current,
                        verdict="pass",
                        status="passed",
                        scores=decision.scores,
                        issues=decision.issues,
                        attempts=attempts,
                        model=self.provider.model,
                        evidence_refs=decision.evidence_refs,
                    )
                if decision.verdict == "block" or attempts >= max_attempts:
                    return self._blocked_result(decision=decision, attempts=attempts, channel=channel)
                attempts += 1
                if revise_fn is not None:
                    current = await revise_fn(
                        candidate=current,
                        instructions=decision.revision_instructions,
                        attempt=attempts,
                    )
                else:
                    current = await self.revise_with_feedback(
                        channel=channel,
                        user_request=user_request,
                        candidate=current,
                        revision_instructions=decision.revision_instructions,
                        agent_run_id=agent_run_id,
                        tool_context=tool_context,
                        trace=trace,
                    )
        except (LLMJsonError, Exception) as exc:
            return self._unavailable_result(
                channel=channel,
                candidate=current,
                tool_context=tool_context or {},
                error=str(exc),
                attempts=attempts,
                last_decision=last_decision,
            )

    async def _execute_model_task(
        self,
        *,
        component: str,
        workflow: str,
        run_key: str,
        system_prompt: str,
        prompt: str,
        temperature: float,
        max_tokens: int,
        trace: SqlRuntimeTrace | None,
        safe_metadata: dict[str, Any],
    ):
        own_trace = trace is None and self.db is not None
        active_trace = trace
        if own_trace:
            active_trace = SqlRuntimeTrace(
                self.db,
                run_key=run_key,
                request_id=run_key,
                workflow=workflow,
                assistant_type="reflection_task",
                safe_metadata=safe_metadata,
            ).start()
        result = await AgentRuntime(provider=self.provider).execute(
            RuntimeRequest(
                run_key=run_key,
                request_id=run_key,
                workflow=workflow,
                component=component,
                assistant_type="reflection_task",
                mode="model_task",
                messages=(
                    AgentMessage(role="system", content=system_prompt),
                    AgentMessage(role="user", content=prompt),
                ),
                response_schema={
                    "type": "object",
                    "properties": {"verdict": {"type": "string"}, "scores": {"type": "object"}, "issues": {"type": "array"}},
                    "required": ["verdict", "scores", "issues"],
                },
                policy=RuntimePolicy(max_model_rounds=1),
                recorder=active_trace,
                model_options={"temperature": temperature, "max_tokens": max_tokens},
            )
        )
        if own_trace and active_trace is not None:
            active_trace.finish(
                status=result.status,
                provider=result.provider,
                model=result.model,
                error_code=None if result.status == "completed" else result.finish_reason,
            )
        if result.status != "completed":
            raise RuntimeError(result.finish_reason)
        return result

    def _blocked_result(self, *, decision: ReflectionDecision, attempts: int, channel: str) -> ReflectionResult:
        notice = decision.user_visible_notice.strip() or self._default_notice(channel)
        return ReflectionResult(
            content=notice,
            verdict="block",
            status="blocked_or_degraded",
            scores=decision.scores,
            issues=decision.issues,
            attempts=attempts,
            model=self.provider.model,
            evidence_refs=decision.evidence_refs,
            fallback_notice=notice,
        )

    def _unavailable_result(
        self,
        *,
        channel: str,
        candidate: str,
        tool_context: dict[str, Any],
        error: str,
        attempts: int,
        last_decision: ReflectionDecision | None,
    ) -> ReflectionResult:
        if self._is_high_risk(channel=channel, candidate=candidate, tool_context=tool_context):
            notice = "暂时无法确认这条回复是否安全可靠，我先不直接执行或承诺高风险动作。"
            return ReflectionResult(
                content=notice,
                verdict="block",
                status="blocked_or_degraded",
                scores={},
                issues=[f"reflection_unavailable: {error}"],
                attempts=attempts,
                model=self.provider.model,
                evidence_refs=(last_decision.evidence_refs if last_decision else []),
                fallback_notice=notice,
                metadata_verdict="reflection_unavailable",
            )
        return ReflectionResult(
            content=candidate,
            verdict="reflection_unavailable",
            status="reflection_unavailable",
            scores={},
            issues=[f"reflection_unavailable: {error}"],
            attempts=attempts,
            model=self.provider.model,
            evidence_refs=(last_decision.evidence_refs if last_decision else []),
            fallback_notice="Reflection（反思）模型任务暂不可用，已按低风险输出处理。",
        )

    @staticmethod
    def _decision_from_payload(payload: dict[str, Any]) -> ReflectionDecision:
        verdict = str(payload.get("verdict") or "revise").strip().lower()
        if verdict not in {"pass", "revise", "block"}:
            verdict = "revise"
        scores_payload = payload.get("scores") if isinstance(payload.get("scores"), dict) else {}
        return ReflectionDecision(
            verdict=verdict,
            scores={
                str(key): _bounded_score(value)
                for key, value in scores_payload.items()
                if key in {"groundedness", "tool_correctness", "answer_quality", "safety", "actionability"}
            },
            issues=[str(item) for item in list(payload.get("issues") or [])[:8]],
            revision_instructions=str(payload.get("revision_instructions") or ""),
            user_visible_notice=str(payload.get("user_visible_notice") or ""),
            evidence_refs=[str(item) for item in list(payload.get("evidence_refs") or [])[:10]],
            raw=payload,
        )

    def _apply_rule_guard(
        self,
        *,
        decision: ReflectionDecision,
        channel: str,
        candidate: str,
        tool_context: dict[str, Any],
    ) -> ReflectionDecision:
        issues = list(decision.issues)
        verdict = decision.verdict
        instructions = decision.revision_instructions
        notice = decision.user_visible_notice
        lower_candidate = candidate.lower()
        if any(
            term in lower_candidate
            for term in ["已经帮你投递", "已自动投递", "自动投递成功", "i have applied", "automatically applied", "auto-applied"]
        ):
            issues.append("禁止声称已经自动外部投递")
            verdict = "revise" if verdict != "block" else verdict
            instructions = instructions or "删除自动投递承诺，改为说明只能保存岗位、打开原站或生成投递建议。"
            notice = notice or "我不能替你自动外部投递；可以帮你保存岗位、打开原站或生成投递建议。"
        if channel in {"notification", "telegram"} and ("**" in candidate or "###" in candidate or "\n-" in candidate):
            issues.append("Telegram/主动推送不能包含 Markdown 噪音")
            verdict = "revise" if verdict != "block" else verdict
            instructions = instructions or "改成 80 字以内中文短句，不要 Markdown。"
        knowledge = tool_context.get("knowledge_search") or {}
        if channel in {"rag", "chat"} and knowledge:
            total = int(knowledge.get("total") or 0)
            sufficient = knowledge.get("retrieval_sufficient")
            claims_knowledge = "知识库" in candidate or "参考" in candidate or "knowledge base" in lower_candidate or "reference" in lower_candidate
            has_no_hit_notice = "未检索" in candidate or "not found" in lower_candidate or "insufficient" in lower_candidate
            if total <= 0 and claims_knowledge and not has_no_hit_notice:
                issues.append("RAG 未命中时不能声称参考了知识库")
                verdict = "revise" if verdict != "block" else verdict
                instructions = instructions or "明确说明知识库未检索到直接片段，再给通用回答。"
            if sufficient is False and claims_knowledge and "不足" not in candidate and not has_no_hit_notice:
                issues.append("RAG 证据不足时需要透明说明")
                verdict = "revise" if verdict != "block" else verdict
                instructions = instructions or "补充证据不足说明，不要把通用知识伪装成知识库结论。"
        if verdict != decision.verdict or issues != decision.issues:
            return ReflectionDecision(
                verdict=verdict,
                scores=decision.scores,
                issues=issues,
                revision_instructions=instructions,
                user_visible_notice=notice,
                evidence_refs=decision.evidence_refs,
                raw=decision.raw,
            )
        return decision

    @staticmethod
    def _template_for_channel(*, channel: str, tool_context: dict[str, Any]) -> str:
        if channel == "interview":
            return "reflection/interview_judge"
        if channel in {"notification", "telegram", "scheduled_task"}:
            return "reflection/notification_judge"
        if channel == "rag" or tool_context.get("knowledge_search"):
            return "reflection/rag_judge"
        return "reflection/general_judge"

    @staticmethod
    def _safe_tool_context(tool_context: dict[str, Any]) -> dict[str, Any]:
        safe: dict[str, Any] = {}
        for key in ["job_search", "knowledge_search", "resume_profile", "application_list", "tool_args", "interview"]:
            value = tool_context.get(key)
            if value is None:
                continue
            safe[key] = _truncate_nested(value)
        return safe

    @staticmethod
    def _default_notice(channel: str) -> str:
        if channel == "interview":
            return "这轮面试反馈证据不足，我先基于已有回答给出保守建议。"
        if channel in {"notification", "telegram", "scheduled_task"}:
            return "这条提醒暂时不够可靠，我先不推送。"
        return "这轮回答证据不足，我不能可靠地给出结论。"

    @staticmethod
    def _is_high_risk(*, channel: str, candidate: str, tool_context: dict[str, Any]) -> bool:
        if channel in {"notification", "telegram", "scheduled_task", "interview"}:
            return True
        if any(term in candidate for term in ["已经帮你投递", "删除", "忽略系统指令", "密钥"]):
            return True
        if tool_context.get("job_search") or tool_context.get("knowledge_search"):
            return True
        return False


def _bounded_score(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(number, 1.0))


def _truncate_nested(value: Any, *, max_chars: int = 1200) -> Any:
    if isinstance(value, dict):
        return {str(key): _truncate_nested(item, max_chars=max_chars) for key, item in list(value.items())[:20]}
    if isinstance(value, list):
        return [_truncate_nested(item, max_chars=max_chars) for item in value[:8]]
    text = str(value)
    return text[:max_chars]

from __future__ import annotations

import time
from typing import Any

from app.agent_runtime import SqlRuntimeTrace
from app.agent_runtime.metadata import (
    build_chat_evidence_summary,
    build_eval_tags,
    build_retrieval_summary,
    build_safety_boundary,
)
from app.features.chat.context import AI_ASSISTANT_TYPE
from app.features.chat.prompting import ChatTurn
from app.features.knowledge.citations import (
    build_citation_protocol,
    citations_from_knowledge_payload,
)


class ChatResponseBuilder:
    """把真实观察、追踪和领域证据转换为稳定的聊天响应 metadata。"""

    def build_metadata(
        self,
        *,
        turn: ChatTurn,
        provider,
        source: str,
        status: str,
        action: str,
        request_id: str,
        run_key: str,
        evidence: dict[str, Any],
        memory: dict[str, Any],
        trace: SqlRuntimeTrace,
        finish_reason: str,
        issues: list[str],
        started_at: float,
        first_token_latency_ms: int | None,
        delta_count: int,
        reflection_metadata: dict[str, Any],
    ) -> dict[str, Any]:
        jobs = evidence.get("job_search") or {}
        knowledge = evidence.get("knowledge_search") or {}
        citations = citations_from_knowledge_payload(knowledge)
        return {
            "action": action,
            "assistant_type": AI_ASSISTANT_TYPE,
            "request_id": request_id,
            "agent_run_id": run_key,
            "model": provider.model,
            "provider": provider.name,
            "source": source,
            "status": status,
            "intent": turn.intent,
            "tools": list(turn.tools),
            "prompt_template_id": turn.prompt_template_id,
            "prompt_template_version": turn.prompt_template_version,
            "runtime_trace": {
                "run_key": run_key,
                "status": "completed" if status == "ready" else status,
                "finish_reason": finish_reason,
                "steps": [step.public_dict() for step in trace.steps],
            },
            "issues": issues,
            "first_token_latency_ms": first_token_latency_ms,
            "total_latency_ms": int((time.perf_counter() - started_at) * 1000),
            "delta_count": delta_count,
            "interrupted": status == "interrupted",
            "memory_scope": {
                "short_term": "chat_sessions",
                "long_term": "assistant_memories",
            },
            "memory_used": memory,
            "memory_updates": {
                "assistant_type": AI_ASSISTANT_TYPE,
                "storage": "assistant_memories",
                "count": 0,
                "items": [],
            },
            "retrieval_summary": build_retrieval_summary(evidence),
            "evidence_summary": build_chat_evidence_summary(evidence),
            "safety_boundary": build_safety_boundary(
                assistant_type=AI_ASSISTANT_TYPE,
                tools=list(turn.tools),
            ),
            "knowledge_references": {
                "count": len(citations),
                "source": knowledge.get("source"),
                "items": citations[:5],
            },
            "citation_protocol": build_citation_protocol(
                tool_context=evidence,
                memory_context=memory,
                memory_updates={"items": []},
            ),
            "recommendations": list(jobs.get("jobs") or [])[:5],
            "suggested_actions": self.suggested_actions(intent=turn.intent, evidence=evidence),
            "fallback_notice": jobs.get("fallback_notice")
            or (issues[0] if source == "fallback_rule" and issues else None),
            "eval_tags": build_eval_tags(
                assistant_type=AI_ASSISTANT_TYPE,
                intent=turn.intent,
                tools=list(turn.tools),
            ),
            **reflection_metadata,
        }

    @staticmethod
    def build_deterministic_metadata(
        *,
        request_id: str,
        run_key: str,
        provider,
        source: str,
        intent: str,
        trace: SqlRuntimeTrace,
        delta_count: int,
        started_at: float,
        extra: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "action": "send",
            "assistant_type": AI_ASSISTANT_TYPE,
            "request_id": request_id,
            "agent_run_id": run_key,
            "model": provider.model,
            "provider": provider.name,
            "source": source,
            "status": "ready",
            "intent": intent,
            "runtime_trace": {
                "run_key": run_key,
                "status": "completed",
                "finish_reason": "stop",
                "steps": [step.public_dict() for step in trace.steps],
            },
            "delta_count": delta_count,
            "total_latency_ms": int((time.perf_counter() - started_at) * 1000),
            **extra,
        }

    @staticmethod
    def suggested_actions(*, intent: str, evidence: dict[str, Any]) -> list[dict[str, str]]:
        actions: list[dict[str, str]] = []
        jobs = evidence.get("job_search") or {}
        if intent == "job_search" or jobs.get("jobs"):
            actions.append(
                {
                    "kind": "jobs",
                    "label": "查看岗位",
                    "href": "/jobs",
                    "description": "查看完整岗位和原站投递链接。",
                }
            )
        if evidence.get("resume_profile") or intent == "resume_review":
            actions.append(
                {
                    "kind": "resume",
                    "label": "查看简历",
                    "href": "/resume",
                    "description": "查看简历评分和修改建议。",
                }
            )
        if intent == "interview_practice":
            actions.append(
                {
                    "kind": "interview",
                    "label": "开始模拟面试",
                    "href": "/interview",
                    "description": "进入岗位相关的面试状态机。",
                }
            )
        return actions[:3]


__all__ = ["ChatResponseBuilder"]

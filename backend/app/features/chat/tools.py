from __future__ import annotations

import re
from typing import Any

import anyio

from app.core.errors import AppError
from app.agent_runtime.tools import RUNTIME_TOOL_DEFINITIONS, ToolRegistry, ToolRunContext
from app.agent_runtime.providers.base import LLMProvider
from app.features.applications.repository import ApplicationRepository
from app.features.jobs.repository import JobRepository
from app.features.resumes.optimization_repository import ResumeOptimizationRepository
from app.features.resumes.repository import ResumeRepository
from app.features.applications.service import ApplicationService
from app.features.jobs.service import JobService, JobServiceError
from app.features.knowledge.rag import KnowledgeQueryRewriteTask, KnowledgeRagService
from app.features.knowledge.news_search import NewsSearchService
from app.features.resumes.optimization import ResumeOptimizationWorkflow


class ChatToolSet:
    """Adapter that registers chat business services into the runtime tool registry."""

    def __init__(self, *, db) -> None:
        self.db = db
        self.registry = ToolRegistry(RUNTIME_TOOL_DEFINITIONS)
        for definition in RUNTIME_TOOL_DEFINITIONS:
            if not definition.enabled:
                continue
            handler_name = "_knowledge_search_tool_async" if definition.name == "knowledge_search" else f"_{definition.handler_name}_tool"
            handler = getattr(self, handler_name, None)
            if handler is not None:
                self.registry.register(definition.name, handler)

    async def run_async(
        self,
        *,
        user_id: str,
        intent: str,
        message: str,
        tools: list[str],
        tool_args: dict[str, Any] | None = None,
        provider: LLMProvider | None = None,
        request_id: str | None = None,
        trace=None,
        session_id: str | None = None,
        channel: str = "web",
        telegram_chat_id: str | None = None,
        allow_write: bool = False,
    ) -> dict[str, Any]:
        """执行一个或多个工具。匹配解释不再在工具内部隐式调用 LLM（之前每次搜索串行 3 次），
        由 Agent 结合 job_search 与 resume_profile 的观察自行生成，延迟与成本都可控。"""
        context = ToolRunContext(
            user_id=user_id,
            intent=intent,
            message=message,
            tool_args=tool_args or {},
            provider=provider,
            request_id=request_id,
            trace=trace,
            session_id=session_id,
            channel=channel,
            telegram_chat_id=telegram_chat_id,
            allow_write=allow_write,
        )
        return await self.registry.run_many(context=context, tools=tools)

    def _resume_profile_tool(self, context: ToolRunContext) -> dict[str, Any]:
        args = context.tool_args.get("resume_profile") or {}
        return self.resume_profile(user_id=context.user_id, latest=bool(args.get("latest")))

    def _resume_optimization_report_tool(self, context: ToolRunContext) -> dict[str, Any]:
        args = context.tool_args.get("resume_optimization_report") or {}
        repository = ResumeRepository(self.db)
        resume_id = clean_optional_string(args.get("resume_id"))
        resume = repository.get_by_id(resume_id=resume_id, user_id=context.user_id) if resume_id else repository.get_default_by_user_id(user_id=context.user_id)
        if resume is None:
            return {"available": False, "reason": "resume_not_found"}
        latest = ResumeOptimizationRepository(self.db).get_latest(
            user_id=context.user_id,
            resume_id=str(resume.id),
            job_id=clean_optional_string(args.get("job_id")),
            target_role=clean_optional_string(args.get("target_role")),
        )
        if latest is None:
            return {"available": False, "reason": "optimization_not_found", "resume_id": str(resume.id)}
        return {"available": True, **ResumeOptimizationWorkflow._public_payload(latest)}

    def _job_search_tool(self, context: ToolRunContext) -> dict[str, Any]:
        return self.job_search(user_id=context.user_id, message=context.message, args=context.tool_args.get("job_search") or {})

    def _application_list_tool(self, context: ToolRunContext) -> dict[str, Any]:
        args = context.tool_args.get("application_list") or {}
        return self.application_list(user_id=context.user_id, limit=normalize_limit(args.get("limit"), default=10, maximum=30))

    def _knowledge_search_tool(self, context: ToolRunContext) -> dict[str, Any]:
        args = context.tool_args.get("knowledge_search") or {}
        query = str(args.get("query") or context.message)
        return self.knowledge_search(
            message=query,
            limit=normalize_limit(args.get("limit"), default=5, maximum=10),
            min_score=normalize_min_score(args.get("min_score"), default=0.2),
        )

    async def _knowledge_search_tool_async(self, context: ToolRunContext) -> dict[str, Any]:
        args = context.tool_args.get("knowledge_search") or {}
        query = str(args.get("query") or context.message)
        return await self.knowledge_search_async(
            message=query,
            provider=context.provider,
            request_id=context.request_id,
            trace=context.trace,
            limit=normalize_limit(args.get("limit"), default=5, maximum=10),
            min_score=normalize_min_score(args.get("min_score"), default=0.2),
        )

    def _news_search_tool(self, context: ToolRunContext) -> dict[str, Any]:
        return self.news_search(message=context.message, args=context.tool_args.get("news_search") or {})

    def _memory_search_tool(self, context: ToolRunContext) -> dict[str, Any]:
        args = context.tool_args.get("memory_search") or {}
        from app.features.chat.context import ChatContextAssembler

        memory = ChatContextAssembler(self.db).load_memory(user_id=context.user_id, query=str(args.get("query") or context.message))
        items = [
            {"content": item.get("content") or item.get("summary"), "source": item.get("source") or "memory"}
            for item in [*(memory.get("rag_items") or []), *(memory.get("delta_items") or [])]
        ][: normalize_limit(args.get("limit"), default=5, maximum=10)]
        return {"available": bool(items), "count": len(items), "items": items}

    def _remember_fact_tool(self, context: ToolRunContext) -> dict[str, Any]:
        args = context.tool_args.get("remember_fact") or {}
        from app.features.memory.repository import AssistantMemoryRepository

        key = re.sub(r"[^a-z0-9_]+", "_", str(args.get("key") or "").lower()).strip("_")[:60] or "fact"
        fact = str(args.get("fact") or "").strip()[:300]
        if not fact:
            return {"ok": False, "error": "empty_fact"}
        saved = AssistantMemoryRepository(self.db).upsert(
            user_id=context.user_id,
            scope_type="global",
            key=key,
            memory_kind=str(args.get("category") or "profile"),
            value={"fact": fact},
            summary=fact,
            confidence=0.8,
            source="chat_agent",
            source_ref={"session_id": context.session_id, "request_id": context.request_id},
        )
        return {"ok": True, "key": key, "memory_id": str(saved.get("id")), "summary": fact}

    def _save_job_tool(self, context: ToolRunContext) -> dict[str, Any]:
        args = context.tool_args.get("save_job") or {}
        job_id = clean_optional_string(args.get("job_id"))
        if not job_id:
            return {"ok": False, "error": "job_id_required"}
        service = ApplicationService(ApplicationRepository(self.db), JobRepository(self.db), ResumeRepository(self.db))
        try:
            item = service.create_application(user_id=context.user_id, job_id=job_id, cover_letter=clean_optional_string(args.get("note")))
        except AppError as exc:
            return {"ok": False, "error": "save_job_failed", "code": exc.code, "message": exc.message}
        return {"ok": True, "application_id": item.get("application_id"), "status": item.get("status"), "job": item.get("job")}

    def _update_application_status_tool(self, context: ToolRunContext) -> dict[str, Any]:
        args = context.tool_args.get("update_application_status") or {}
        service = ApplicationService(ApplicationRepository(self.db), JobRepository(self.db), ResumeRepository(self.db))
        transitions = {
            "opened": service.mark_opened,
            "applied_manual": service.mark_applied,
            "waiting_feedback": service.mark_waiting_feedback,
            "interviewing": service.mark_interviewing,
            "closed": service.mark_closed,
        }
        handler = transitions.get(str(args.get("status")))
        if handler is None:
            return {"ok": False, "error": "unsupported_status"}
        try:
            item = handler(user_id=context.user_id, application_id=str(args.get("application_id")))
        except AppError as exc:
            return {"ok": False, "error": "status_update_failed", "code": exc.code, "message": exc.message}
        return {"ok": True, "application_id": item.get("application_id"), "status": item.get("status"), "timeline": item.get("timeline")}

    async def _manage_scheduled_task_tool(self, context: ToolRunContext) -> dict[str, Any]:
        args = context.tool_args.get("manage_scheduled_task") or {}
        from app.features.scheduling.repository import ScheduledTaskRepository
        from app.features.scheduling.service import ScheduledTaskService

        action = str(args.get("action") or "create")
        request = str(args.get("request") or context.message).strip()
        # 结构化动作 + 自然语言参数：时间解析仍走确定性解析器（失败再用 LLM 抽取），模型只决定“做不做、做什么”。
        phrased = {
            "list": "列出我的定时任务",
            "pause": f"暂停任务 {request}",
            "resume": f"恢复任务 {request}",
            "cancel": f"取消任务 {request}",
        }.get(action, request)
        service = ScheduledTaskService(repository=ScheduledTaskRepository(self.db))
        result = await service.handle_chat_message_async(
            user_id=context.user_id,
            message=phrased,
            session_id=context.session_id,
            channel=context.channel,
            telegram_chat_id=context.telegram_chat_id,
            provider=context.provider,
            request_id=context.request_id,
            trace=context.trace,
            assume_create=action == "create",
        )
        if not result.handled:
            return {"ok": False, "error": "schedule_not_understood", "hint": "请向用户确认具体时间（如 每天9点 / 明天下午3点）和要执行的内容。"}
        return {"ok": result.action != "clarify", "action": result.action, "reply": result.reply, "metadata": result.metadata or {}}

    def _assistant_memory_tool(self, context: ToolRunContext) -> dict[str, Any]:
        return {"available": True, "source": "chat_service_context", "automatic_context": True, "intent": context.intent}

    def knowledge_search(self, *, message: str, limit: int = 5, min_score: float = 0.2) -> dict[str, Any]:
        return KnowledgeRagService(self.db).search(message, limit=limit, min_score=min_score)

    async def knowledge_search_async(
        self,
        *,
        message: str,
        provider: LLMProvider | None = None,
        request_id: str | None = None,
        trace=None,
        limit: int = 5,
        min_score: float = 0.2,
    ) -> dict[str, Any]:
        query_plan = None
        if provider is not None:
            query_plan = await KnowledgeQueryRewriteTask(provider=provider).rewrite(message, request_id=request_id, trace=trace)
        service = KnowledgeRagService(self.db)
        # 检索包含 embedding + Qdrant + 查库，均为同步 IO，放线程池执行。
        return await anyio.to_thread.run_sync(
            lambda: service.search(message, limit=limit, min_score=min_score, query_plan=query_plan)
        )

    def news_search(self, *, message: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        args = args or {}
        query = clean_optional_string(args.get("query")) or news_query_from_message(message)
        limit = normalize_limit(args.get("limit"), default=5, maximum=8)
        try:
            return NewsSearchService().search(query=query, limit=limit)
        except (TimeoutError, RuntimeError, ValueError) as exc:
            return {
                "available": False,
                "source": "tavily",
                "query": query,
                "total": 0,
                "items": [],
                "fallback_notice": f"新闻搜索暂时不可用：{exc}",
                "error_type": type(exc).__name__,
            }

    def resume_profile(self, *, user_id: str, latest: bool = False) -> dict[str, Any]:
        repository = ResumeRepository(self.db)
        resume = repository.get_latest_by_user_id(user_id=user_id) if latest else repository.get_default_by_user_id(user_id=user_id)
        if resume is None:
            return {"available": False, "score": None, "risks": []}
        score = resume.score_report or {}
        return {
            "available": True,
            "file_name": resume.file_name,
            "parse_status": resume.parse_status,
            "score": score.get("overall_score"),
            "risks": list(score.get("risks") or [])[:3],
            "skills": list((resume.parsed_content or {}).get("skills") or [])[:8],
        }

    def job_search(self, *, user_id: str, message: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        args = args or {}
        # 参数完全由模型决定、schema 约束；不再用关键词表从原句里“猜”参数覆盖模型。
        keyword = clean_optional_string(args.get("keyword"))
        city = clean_optional_string(args.get("city"))
        experience = normalize_experience(args.get("experience"))
        skills = tuple(clean_skills(args.get("skills")))
        service = JobService(JobRepository(self.db), ResumeRepository(self.db))
        try:
            payload = service.search_jobs(user_id=user_id, keyword=keyword, city=city, limit=30)
        except JobServiceError as exc:
            if exc.code != 3002:
                return _job_search_error_payload(
                    keyword=keyword,
                    city=city,
                    experience=experience,
                    skills=skills,
                    fallback_notice=exc.message,
                    error_type="job_service_error",
                )
            payload = service.search_jobs(user_id=None, keyword=keyword, city=city, limit=30)
            payload["fallback_notice"] = payload.get("fallback_notice") or "当前未读取到默认简历，先展示岗位列表；上传简历后可生成匹配解释。"
        except (TimeoutError, RuntimeError, ValueError) as exc:
            return _job_search_error_payload(
                keyword=keyword,
                city=city,
                experience=experience,
                skills=skills,
                fallback_notice=f"岗位搜索暂时不可用：{exc}",
                error_type=type(exc).__name__,
            )
        jobs = payload.get("jobs", [])[:8]
        return {
            "total": payload.get("total", 0),
            "keyword": keyword,
            "city": city,
            "experience": experience,
            "skills": list(skills),
            "source_kind": payload.get("source_kind"),
            "fallback_notice": payload.get("fallback_notice"),
            "query_expansions": payload.get("query_expansions", []),
            "top_titles": [
                f"{job.get('company')} {job.get('raw_title')} -> {job.get('canonical_title')} popularity={job.get('popularity_score')}"
                for job in jobs
            ],
            "jobs": [
                {
                    "job_id": job.get("job_id") or job.get("id"),
                    "raw_title": job.get("raw_title"),
                    "canonical_title": job.get("canonical_title"),
                    "function": job.get("function"),
                    "specialization": job.get("specialization"),
                    "city": job.get("city"),
                    "experience": job.get("experience"),
                    "skills": job.get("skills", []),
                    "company": job.get("company"),
                    "source": job.get("source"),
                    "source_reliability": job.get("source_reliability"),
                    "source_notice": job.get("source_notice"),
                    "url": job.get("url") or job.get("apply_url"),
                    "summary": job.get("summary"),
                    "popularity_score": job.get("popularity_score"),
                    "recommendation_score": job.get("recommendation_score"),
                    "score_dimensions": job.get("score_dimensions", []),
                    "evidence_summary": job.get("evidence_summary", {}),
                    "explanation": job.get("explanation"),
                    "matched_skills": job.get("matched_skills", []),
                    "missing_skills": job.get("missing_skills", []),
                    "application_priority": job.get("application_priority"),
                }
                for job in jobs
            ],
            "apply_urls": [job.get("url") or job.get("apply_url") for job in jobs if job.get("url") or job.get("apply_url")],

        }

    def application_list(self, *, user_id: str, limit: int = 10) -> dict[str, Any]:
        service = ApplicationService(
            ApplicationRepository(self.db),
            JobRepository(self.db),
            ResumeRepository(self.db),
        )
        payload = service.list_applications(user_id=user_id)
        statuses: dict[str, int] = {}
        items: list[dict[str, Any]] = []
        for item in list(payload.get("items") or []):
            status = item.get("status", "unknown")
            statuses[status] = statuses.get(status, 0) + 1
            if len(items) < limit:
                items.append(
                    {
                        "application_id": item.get("application_id"),
                        "status": status,
                        "job": item.get("job") or {},
                        "tracking_notes": item.get("tracking_notes") or {},
                    }
                )
        return {"total": payload.get("total", 0), "statuses": statuses, "items": items}


def _job_search_error_payload(
    *,
    keyword: str | None,
    city: str | None,
    experience: str | None,
    skills: tuple[str, ...],
    fallback_notice: str,
    error_type: str,
) -> dict[str, Any]:
    return {
        "total": 0,
        "keyword": keyword,
        "city": city,
        "experience": experience,
        "skills": list(skills),
        "source_kind": "error",
        "fallback_notice": fallback_notice,
        "error_type": error_type,
        "query_expansions": [],
        "top_titles": [],
        "jobs": [],
        "apply_urls": [],
    }


def clean_optional_string(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in {"null", "none", "unknown", "未指定", "无"}:
        return None
    return text[:120]


def normalize_experience(value: Any) -> str | None:
    text = clean_optional_string(value)
    if not text:
        return None
    lowered = text.lower()
    mapping = {
        "实习": "intern",
        "internship": "intern",
        "intern": "intern",
        "校招": "junior",
        "应届": "junior",
        "junior": "junior",
        "mid": "mid",
        "senior": "senior",
    }
    return mapping.get(lowered, lowered if lowered in {"intern", "junior", "mid", "senior"} else None)


def clean_skills(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    skills: list[str] = []
    for item in value:
        text = clean_optional_string(item)
        if text and text not in skills:
            skills.append(text[:40])
    return skills[:12]


def news_query_from_message(message: str) -> str:
    text = (message or "").strip()
    if not text:
        return "AI Agent 大模型 互联网 技术 新闻"
    return text[:160]


def normalize_limit(value: Any, *, default: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(1, min(parsed, maximum))


def normalize_min_score(value: Any, *, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        parsed = default
    return max(0.0, min(parsed, 1.0))

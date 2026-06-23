from __future__ import annotations

from typing import Any

from app.agents.skills_registry import RUNTIME_TOOL_DEFINITIONS, ToolRegistry, ToolRunContext
from app.core.providers.base import LLMProvider
from app.prompts import PromptRegistry
from app.repositories.application_repository import ApplicationRepository
from app.repositories.job_repository import JobRepository
from app.repositories.resume_repository import ResumeRepository
from app.services.application_service import ApplicationService
from app.services.job_service import JobService, JobServiceError
from app.services.job_match_explainer import JobMatchExplanationService
from app.services.knowledge_rag_service import KnowledgeQueryPlannerService, KnowledgeRagService
from app.services.news_search_service import NewsSearchService
from app.tools.job_discovery import extract_skills
from app.utils.llm_json import LLMJsonError, extract_json_object


class ChatToolArgumentExtractor:
    """Extract tool arguments with an LLM first, then fall back to deterministic parsing."""

    def __init__(self, *, provider: LLMProvider, enabled: bool = True) -> None:
        self.provider = provider
        self.enabled = enabled

    async def extract(self, *, message: str, intent: str, tools: list[str], request_id: str | None = None) -> dict[str, Any]:
        fallback = rule_tool_args_from_message(message=message, tools=tools)
        if not self.enabled or self.provider.name.lower() == "mock":
            return fallback
        try:
            rendered = PromptRegistry().render(
                "chat/tool_args",
                {
                    "message": message,
                    "intent": intent,
                    "tools": ", ".join(tools) or "none",
                },
            )
            payload = extract_json_object(
                await self.provider.generate(
                    f"{rendered.system}\n\n{rendered.user}",
                    temperature=0.0,
                    max_tokens=600,
                    request_id=request_id,
                )
            )
        except (LLMJsonError, Exception):
            return fallback
        return merge_tool_args(fallback=fallback, payload=payload, tools=tools)


class ChatToolExecutor:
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
        self.sync_registry = ToolRegistry(RUNTIME_TOOL_DEFINITIONS)
        for definition in RUNTIME_TOOL_DEFINITIONS:
            if not definition.enabled:
                continue
            handler = getattr(self, f"_{definition.handler_name}_tool", None)
            if handler is not None:
                self.sync_registry.register(definition.name, handler)

    def run(self, *, user_id: str, intent: str, message: str, tools: list[str], tool_args: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.sync_registry.run_many_sync(
            context=ToolRunContext(user_id=user_id, intent=intent, message=message, tool_args=tool_args or {}),
            tools=tools,
        )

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
    ) -> dict[str, Any]:
        context = ToolRunContext(
            user_id=user_id,
            intent=intent,
            message=message,
            tool_args=tool_args or {},
            provider=provider,
            request_id=request_id,
        )
        result = await self.registry.run_many(context=context, tools=tools)
        if "job_search" in result and provider is not None:
            result["job_search"] = await self._enrich_job_explanations(
                payload=result["job_search"],
                resume_profile=result.get("resume_profile") or self.resume_profile(user_id=user_id),
                provider=provider,
                request_id=request_id,
            )
        return result

    def _resume_profile_tool(self, context: ToolRunContext) -> dict[str, Any]:
        args = context.tool_args.get("resume_profile") or {}
        return self.resume_profile(user_id=context.user_id, latest=bool(args.get("latest")))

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
            limit=normalize_limit(args.get("limit"), default=5, maximum=10),
            min_score=normalize_min_score(args.get("min_score"), default=0.2),
        )

    def _news_search_tool(self, context: ToolRunContext) -> dict[str, Any]:
        return self.news_search(message=context.message, args=context.tool_args.get("news_search") or {})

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
        limit: int = 5,
        min_score: float = 0.2,
    ) -> dict[str, Any]:
        query_plan = None
        if provider is not None:
            query_plan = await KnowledgeQueryPlannerService(provider=provider).rewrite(message, request_id=request_id)
        service = KnowledgeRagService(self.db)
        try:
            return service.search(message, limit=limit, min_score=min_score, query_plan=query_plan)
        except TypeError:
            return service.search(message, limit=limit, min_score=min_score)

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
        keyword = clean_optional_string(args.get("keyword")) or keyword_from_message(message)
        city = clean_optional_string(args.get("city")) or city_from_message(message)
        experience = normalize_experience(args.get("experience")) or ("intern" if any(token in message.lower() for token in ["实习", "intern"]) else None)
        skills = tuple(clean_skills(args.get("skills")) or extract_skills(message))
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

    async def _enrich_job_explanations(
        self,
        *,
        payload: dict[str, Any],
        resume_profile: dict[str, Any],
        provider: LLMProvider,
        request_id: str | None,
    ) -> dict[str, Any]:
        if provider.name.lower() == "mock":
            return payload
        jobs = list(payload.get("jobs") or [])
        if not jobs:
            return payload
        explainer = JobMatchExplanationService(provider=provider)
        enriched: list[dict[str, Any]] = []
        for index, job in enumerate(jobs):
            if index >= 3:
                enriched.append(job)
                continue
            explanation = await explainer.explain(
                job=job,
                resume_profile=resume_profile,
                score_dimensions=list(job.get("score_dimensions") or []),
                request_id=request_id,
            )
            enriched_job = dict(job)
            enriched_job["llm_match_explanation"] = explanation
            enriched_job["explanation"] = explanation.get("explanation") or enriched_job.get("explanation")
            enriched_job["matched_skills"] = explanation.get("matched_skills") or enriched_job.get("matched_skills") or []
            enriched_job["missing_skills"] = explanation.get("missing_skills") or enriched_job.get("missing_skills") or []
            enriched_job["application_priority"] = explanation.get("application_priority") or enriched_job.get("application_priority")
            enriched.append(enriched_job)
        payload = dict(payload)
        payload["jobs"] = enriched
        payload["explanation_source"] = "llm_top3"
        return payload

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


def keyword_from_message(message: str) -> str | None:
    lowered = message.lower()
    terms: list[str] = []
    keyword_rules = [
        ("腾讯", ("腾讯", "tencent")),
        ("阿里", ("阿里", "alibaba")),
        ("字节", ("字节", "bytedance", "抖音")),
        ("美团", ("美团", "meituan")),
        ("百度", ("百度", "baidu")),
        ("京东", ("京东", "jd")),
        ("网易", ("网易", "netease")),
        ("小米", ("小米", "xiaomi")),
        ("快手", ("快手", "kuaishou")),
        ("华为", ("华为", "huawei")),
        ("小红书", ("小红书", "xiaohongshu")),
        ("Java", ("java",)),
        ("后端", ("后端", "backend", "服务端", "开发岗")),
        ("开发", ("开发", "工程师")),
        ("前端", ("前端", "frontend", "react", "next.js")),
        ("算法", ("算法", "机器学习", "推荐", "搜索", "llm", "ai")),
        ("产品", ("产品", "product", "pm")),
        ("数据", ("数据", "data", "sql")),
        ("测试", ("测试", "qa", "test")),
        ("咨询", ("咨询", "consult")),
    ]
    for label, tokens in keyword_rules:
        if any(token in lowered for token in tokens):
            terms.append(label)
    return " ".join(dict.fromkeys(terms)) or None


def city_from_message(message: str) -> str | None:
    for city in ["北京", "上海", "深圳", "杭州", "广州", "成都", "南京", "武汉", "西安", "Remote", "San Francisco", "Singapore"]:
        if city.lower() in message.lower():
            return city
    return None


def rule_tool_args_from_message(*, message: str, tools: list[str]) -> dict[str, Any]:
    args: dict[str, Any] = {}
    if "job_search" in tools:
        args["job_search"] = {
            "keyword": keyword_from_message(message),
            "city": city_from_message(message),
            "experience": "intern" if any(token in message.lower() for token in ["实习", "intern"]) else None,
            "skills": list(extract_skills(message)),
        }
    if "knowledge_search" in tools:
        args["knowledge_search"] = {"query": message}
    if "news_search" in tools:
        args["news_search"] = {"query": news_query_from_message(message), "limit": 5}
    return args


def merge_tool_args(*, fallback: dict[str, Any], payload: dict[str, Any], tools: list[str]) -> dict[str, Any]:
    merged = dict(fallback)
    allowed = set(tools)
    if "job_search" in allowed and isinstance(payload.get("job_search"), dict):
        job_payload = payload["job_search"]
        merged["job_search"] = {
            "keyword": clean_optional_string(job_payload.get("keyword")) or (fallback.get("job_search") or {}).get("keyword"),
            "city": clean_optional_string(job_payload.get("city")) or (fallback.get("job_search") or {}).get("city"),
            "experience": normalize_experience(job_payload.get("experience")) or (fallback.get("job_search") or {}).get("experience"),
            "skills": clean_skills(job_payload.get("skills")) or (fallback.get("job_search") or {}).get("skills") or [],
        }
    if "knowledge_search" in allowed and isinstance(payload.get("knowledge_search"), dict):
        query = clean_optional_string(payload["knowledge_search"].get("query"))
        merged["knowledge_search"] = {"query": query or (fallback.get("knowledge_search") or {}).get("query")}
    if "news_search" in allowed and isinstance(payload.get("news_search"), dict):
        query = clean_optional_string(payload["news_search"].get("query"))
        limit = normalize_limit(payload["news_search"].get("limit"), default=5, maximum=8)
        merged["news_search"] = {
            "query": query or (fallback.get("news_search") or {}).get("query"),
            "limit": limit,
        }
    return merged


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

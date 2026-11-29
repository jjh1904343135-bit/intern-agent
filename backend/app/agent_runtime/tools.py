from __future__ import annotations

import inspect
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import anyio

from app.agent_runtime.contracts import ToolSpec


@dataclass(frozen=True)
class SkillMetadata:
    slug: str
    name: str
    description: str
    runtime_tool: str
    runtime_kind: str
    agent_scopes: tuple[str, ...]
    tool_contract: str
    output_contract: str
    answer_synthesis: str


ToolSummarizer = Callable[[dict[str, Any]], dict[str, Any]]


def summarize_tool_result(payload: dict[str, Any]) -> dict[str, Any]:
    summary: dict[str, Any] = {"available": bool(payload.get("available", payload.get("ok", True)))}
    for key in ("jobs", "items", "hits", "citations"):
        if isinstance(payload.get(key), list):
            summary[f"{key}_count"] = len(payload[key])
    for key in ("source", "source_kind", "fallback_notice", "reason"):
        if payload.get(key) is not None:
            summary[key] = str(payload[key])[:240]
    return summary


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    skill_slug: str
    runtime_kind: str
    allowed_intents: tuple[str, ...]
    handler_name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}, "additionalProperties": False})
    access_level: str = "read"
    # 写工具的风险分级：True = 改变外部可见状态，需要用户审批后才执行；
    # False = 只影响用户自己的、可撤销的数据（提醒、收藏、记忆），可直接执行。
    requires_approval: bool = False
    enabled: bool = True
    selectable: bool = True
    automatic_context: bool = False
    summarizer: ToolSummarizer = summarize_tool_result


@dataclass(frozen=True)
class ToolRunContext:
    user_id: str
    intent: str
    message: str
    tool_args: dict[str, Any] = field(default_factory=dict)
    provider: Any | None = None
    request_id: str | None = None
    trace: Any | None = None
    session_id: str | None = None
    channel: str = "web"
    telegram_chat_id: str | None = None
    allow_write: bool = False


ToolHandler = Callable[[ToolRunContext], dict[str, Any] | Awaitable[dict[str, Any]]]


class ToolRegistry:
    def __init__(self, definitions: tuple[ToolDefinition, ...] = ()) -> None:
        self._definitions = {definition.name: definition for definition in definitions}
        self._handlers: dict[str, ToolHandler] = {}

    def register(self, tool_name: str, handler: ToolHandler) -> None:
        if tool_name not in self._definitions:
            raise KeyError(f"unknown tool definition: {tool_name}")
        self._handlers[tool_name] = handler

    def definition(self, tool_name: str) -> ToolDefinition | None:
        return self._definitions.get(tool_name)

    def has_handler(self, tool_name: str) -> bool:
        return tool_name in self._handlers

    def enabled_tools(self, *, selectable_only: bool = True) -> list[str]:
        return [
            definition.name
            for definition in self._definitions.values()
            if definition.enabled and (definition.selectable or not selectable_only)
        ]

    async def run_many(self, *, context: ToolRunContext, tools: list[str]) -> dict[str, Any]:
        requested = set(tools)
        result: dict[str, Any] = {}
        for definition in self._definitions.values():
            if definition.name not in requested or not definition.enabled:
                continue
            if definition.access_level != "read" and not context.allow_write:
                # 纵深防御：Runtime 已经按审批策略放行，这里再校验一次调用方是否授权写操作。
                result[definition.name] = {"ok": False, "error": "write_tool_forbidden"}
                continue
            handler = self._handlers.get(definition.name)
            if handler is None:
                result[definition.name] = {"ok": False, "error": "tool_handler_unavailable"}
                continue
            result[definition.name] = await call_tool_handler(handler, context)
        return result

async def call_tool_handler(handler, context):
    """协程处理器直接 await；同步处理器（查库、embedding、Qdrant）放线程池，
    避免一次工具调用阻塞整个事件循环、拖慢所有并发请求。"""
    if inspect.iscoroutinefunction(handler):
        return await handler(context)
    payload = await anyio.to_thread.run_sync(handler, context)
    return await payload if inspect.isawaitable(payload) else payload


class SkillRegistry:
    def __init__(self, *, root: Path | None = None) -> None:
        self.root = root or (_project_root() / "skills")

    def catalog(self) -> dict[str, SkillMetadata]:
        catalog: dict[str, SkillMetadata] = {}
        for path in sorted(self.root.glob("*/SKILL.md")):
            slug = path.parent.name
            markdown = path.read_text(encoding="utf-8")
            frontmatter = _frontmatter(markdown)
            runtime_kind = frontmatter.get("runtime_kind") or ("diagnostic" if slug in DIAGNOSTIC_SKILL_SLUGS else "runtime")
            catalog[slug] = SkillMetadata(
                slug=slug,
                name=frontmatter.get("name", slug),
                description=frontmatter.get("description", ""),
                runtime_tool=frontmatter.get("runtime_tool", ""),
                runtime_kind=runtime_kind,
                agent_scopes=_split_csv(frontmatter.get("agent_scopes", "")),
                tool_contract=_section(markdown, "Tool Contract"),
                output_contract=_section(markdown, "Output Contract"),
                answer_synthesis=_section(markdown, "Answer Synthesis"),
            )
        return catalog


RUNTIME_TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="resume_profile",
        skill_slug="resume-profile-tool",
        runtime_kind="runtime",
        allowed_intents=("job_search", "resume_review", "career_coaching", "interview_practice"),
        handler_name="resume_profile",
        description="读取用户已经解析的默认简历画像与评分摘要。",
        input_schema={
            "type": "object",
            "properties": {"latest": {"type": "boolean", "description": "是否读取最近上传的简历"}},
            "additionalProperties": False,
        },
    ),
    ToolDefinition(
        name="resume_optimization_report",
        skill_slug="resume-optimization-tool",
        runtime_kind="runtime",
        allowed_intents=("resume_review", "career_coaching", "interview_practice"),
        handler_name="resume_optimization_report",
        description="读取已经由用户显式生成的最新简历优化报告，不创建新报告。",
        input_schema={
            "type": "object",
            "properties": {
                "resume_id": {"type": ["string", "null"]},
                "job_id": {"type": ["string", "null"]},
                "target_role": {"type": ["string", "null"]},
            },
            "additionalProperties": False,
        },
    ),
    ToolDefinition(
        name="job_search",
        skill_slug="job-search-tool",
        runtime_kind="runtime",
        allowed_intents=("job_search", "interview_practice"),
        handler_name="job_search",
        description="根据岗位关键词、城市、经验和技能检索公开岗位。",
        input_schema={
            "type": "object",
            "properties": {
                "keyword": {"type": ["string", "null"]},
                "city": {"type": ["string", "null"]},
                "experience": {"type": ["string", "null"]},
                "skills": {"type": "array", "items": {"type": "string"}},
            },
            "additionalProperties": False,
        },
    ),
    ToolDefinition(
        name="application_list",
        skill_slug="application-list-tool",
        runtime_kind="runtime",
        allowed_intents=("application_tracking",),
        handler_name="application_list",
        description="读取用户本地保存的投递记录。",
        input_schema={
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 30}},
            "additionalProperties": False,
        },
    ),
    ToolDefinition(
        name="knowledge_search",
        skill_slug="knowledge-search-tool",
        runtime_kind="runtime",
        allowed_intents=("career_coaching", "resume_review", "interview_practice"),
        handler_name="knowledge_search",
        description="检索项目知识库并返回带来源的技术证据。",
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 10},
                "min_score": {"type": "number", "minimum": 0, "maximum": 1},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    ),
    ToolDefinition(
        name="news_search",
        skill_slug="news-search-tool",
        runtime_kind="runtime",
        allowed_intents=("career_coaching",),
        handler_name="news_search",
        description="检索公开的近期 AI、技术或求职新闻。",
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 8},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    ),
    ToolDefinition(
        name="memory_search",
        skill_slug="memory-search-tool",
        runtime_kind="runtime",
        allowed_intents=(),
        handler_name="memory_search",
        description="检索用户的长期记忆（偏好、目标、经历、约束）。当回答依赖用户个人背景且上下文中没有时调用。",
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "要回忆的内容，如 期望城市、目标岗位"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 10},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    ),
    ToolDefinition(
        name="remember_fact",
        skill_slug="remember-fact-tool",
        runtime_kind="runtime",
        allowed_intents=(),
        handler_name="remember_fact",
        description="把用户明确表达的、长期有效的个人信息写入长期记忆（如 期望城市、目标岗位、技术栈、毕业时间）。不要记录一次性问题或推测。",
        input_schema={
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "稳定的英文键，如 target_city、target_role、graduation_year"},
                "fact": {"type": "string", "description": "一句话事实，如 期望在上海工作"},
                "category": {"type": "string", "enum": ["preference", "goal", "experience", "constraint", "profile"]},
            },
            "required": ["key", "fact", "category"],
            "additionalProperties": False,
        },
        access_level="write",
    ),
    ToolDefinition(
        name="save_job",
        skill_slug="save-job-tool",
        runtime_kind="runtime",
        allowed_intents=(),
        handler_name="save_job",
        description="把一个岗位加入用户的投递清单（状态为已收藏 saved），不会对外投递。job_id 必须来自 job_search 的结果。",
        input_schema={
            "type": "object",
            "properties": {"job_id": {"type": "string"}, "note": {"type": "string"}},
            "required": ["job_id"],
            "additionalProperties": False,
        },
        access_level="write",
    ),
    ToolDefinition(
        name="update_application_status",
        skill_slug="update-application-status-tool",
        runtime_kind="runtime",
        allowed_intents=(),
        handler_name="update_application_status",
        description="更新用户某条投递记录的状态（需要用户审批）。application_id 必须来自 application_list 的结果。",
        input_schema={
            "type": "object",
            "properties": {
                "application_id": {"type": "string"},
                "status": {"type": "string", "enum": ["opened", "applied_manual", "waiting_feedback", "interviewing", "closed"]},
            },
            "required": ["application_id", "status"],
            "additionalProperties": False,
        },
        access_level="write",
        requires_approval=True,
    ),
    ToolDefinition(
        name="manage_scheduled_task",
        skill_slug="manage-scheduled-task-tool",
        runtime_kind="runtime",
        allowed_intents=(),
        handler_name="manage_scheduled_task",
        description="创建、列出、暂停、恢复或取消用户的定时任务/提醒。request 用用户原话描述时间与要做的事，例如 每天早上9点推送3个Java岗位。",
        input_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["create", "list", "pause", "resume", "cancel"]},
                "request": {"type": "string", "description": "自然语言描述；创建时需包含时间与任务内容，暂停/取消时包含任务名或 ID"},
            },
            "required": ["action", "request"],
            "additionalProperties": False,
        },
        access_level="write",
    ),
    ToolDefinition(
        name="assistant_memory",
        skill_slug="assistant-memory-tool",
        runtime_kind="runtime",
        allowed_intents=("job_search", "resume_review", "career_coaching", "interview_practice", "application_tracking"),
        handler_name="assistant_memory",
        selectable=False,
        automatic_context=True,
    ),
)

DIAGNOSTIC_SKILL_SLUGS = {
    "agent-evaluation-tool",
    "backend-service-tool",
    "agent-runtime-tool",
    "frontend-ui-tool",
    "llm-provider-tool",
    "runtime-ops-tool",
}

# 聊天 Agent 的完整工具集：不再按关键词意图裁剪，由模型自主选择（权限由 access/approval 约束）。
CHAT_AGENT_TOOLS: tuple[str, ...] = (
    "resume_profile",
    "resume_optimization_report",
    "job_search",
    "application_list",
    "knowledge_search",
    "news_search",
    "memory_search",
    "remember_fact",
    "save_job",
    "update_application_status",
    "manage_scheduled_task",
)

AGENT_SKILL_SCOPES: dict[str, tuple[str, ...]] = {
    "chat": (*CHAT_AGENT_TOOLS, "assistant_memory"),
    "chat_prompt_builder": ("resume_profile", "resume_optimization_report", "job_search", "application_list", "knowledge_search", "news_search", "assistant_memory"),
    "resume_parser": (),
    "resume_scorer": ("resume_profile", "resume_optimization_report"),
    "interview": ("resume_profile", "resume_optimization_report", "job_search", "knowledge_search"),
    "notification": ("application_list",),
}

INTENT_TOOL_SCOPES: dict[str, tuple[str, ...]] = {
    "job_search": ("resume_profile", "job_search"),
    "resume_review": ("resume_profile", "resume_optimization_report"),
    "interview_practice": ("resume_profile", "resume_optimization_report", "job_search", "knowledge_search"),
    "application_tracking": ("application_list",),
    "career_coaching": ("resume_profile", "resume_optimization_report", "knowledge_search", "news_search"),
}

INTENT_SKILL_SCOPES: dict[str, tuple[str, ...]] = {
    intent: (*tools, "assistant_memory")
    for intent, tools in INTENT_TOOL_SCOPES.items()
}


@lru_cache(maxsize=1)
def runtime_tool_registry() -> ToolRegistry:
    return ToolRegistry(RUNTIME_TOOL_DEFINITIONS)


def allowed_chat_tools() -> set[str]:
    return {definition.name for definition in RUNTIME_TOOL_DEFINITIONS if definition.enabled and definition.selectable}


def all_runtime_tool_names() -> set[str]:
    return {definition.name for definition in RUNTIME_TOOL_DEFINITIONS if definition.enabled}


def all_runtime_skill_slugs() -> set[str]:
    return {definition.skill_slug for definition in RUNTIME_TOOL_DEFINITIONS if definition.enabled}


def skill_slug_for_tool(tool_name: str) -> str | None:
    definition = tool_definition(tool_name)
    return definition.skill_slug if definition is not None else None


def tool_definition(tool_name: str) -> ToolDefinition | None:
    for definition in RUNTIME_TOOL_DEFINITIONS:
        if definition.name == tool_name:
            return definition
    return None


def tools_for_intent(intent: str, *, agent_name: str = "chat") -> list[str]:
    scoped = _scoped_tool_names(intent=intent, agent_name=agent_name, include_automatic=False)
    allowed = allowed_chat_tools()
    return [tool for tool in scoped if tool in allowed]


def chat_agent_tool_specs() -> list[ToolSpec]:
    return tool_specs_for_names([name for name in CHAT_AGENT_TOOLS if (d := tool_definition(name)) and d.enabled])


def tool_specs_for_intent(intent: str, *, agent_name: str = "chat") -> list[ToolSpec]:
    return tool_specs_for_names(tools_for_intent(intent, agent_name=agent_name))


def tool_specs_for_names(names: list[str]) -> list[ToolSpec]:
    specs: list[ToolSpec] = []
    for name in names:
        definition = tool_definition(name)
        if definition is None:
            continue
        specs.append(
            ToolSpec(
                name=definition.name,
                description=definition.description or definition.name,
                parameters=definition.input_schema,
                access="write" if definition.access_level == "write" else "read",
                requires_approval=definition.requires_approval,
                summarizer=definition.summarizer,
            )
        )
    return specs


def skills_for_scope(*, agent_name: str, intent: str | None = None, include_diagnostic: bool = False) -> list[str]:
    if intent and intent in INTENT_SKILL_SCOPES:
        names = INTENT_SKILL_SCOPES[intent]
    else:
        names = AGENT_SKILL_SCOPES.get(agent_name, ())
    catalog = skill_catalog()
    slugs: list[str] = []
    seen: set[str] = set()
    for tool_name in names:
        definition = tool_definition(tool_name)
        if definition is None or not definition.enabled:
            continue
        slug = definition.skill_slug
        if slug in seen:
            continue
        metadata = catalog.get(slug)
        if metadata is None:
            continue
        if metadata.runtime_kind == "diagnostic" and not include_diagnostic:
            continue
        seen.add(slug)
        slugs.append(slug)
    return slugs


def filter_tools_for_scope(*, tools: list[str], intent: str, agent_name: str = "chat") -> list[str]:
    scoped = set(tools_for_intent(intent, agent_name=agent_name))
    filtered: list[str] = []
    seen: set[str] = set()
    for tool in tools:
        if tool not in scoped or tool in seen:
            continue
        seen.add(tool)
        filtered.append(tool)
    return filtered


def tool_manifest_for_tools(tools: list[str]) -> str:
    return _manifest_for_tool_names(tools)


def tool_manifest_for_scope(*, agent_name: str, intent: str | None = None, tools: list[str] | None = None) -> str:
    scoped_tools = list(tools or [])
    if not scoped_tools:
        scoped_tools = _scoped_tool_names(intent=intent, agent_name=agent_name, include_automatic=True)
    else:
        scoped_tools = [*scoped_tools, *[tool for tool in _automatic_context_tools(agent_name=agent_name, intent=intent) if tool not in scoped_tools]]
    return _manifest_for_tool_names(scoped_tools)


@lru_cache(maxsize=1)
def skill_catalog() -> dict[str, SkillMetadata]:
    return SkillRegistry().catalog()


def _scoped_tool_names(*, intent: str | None, agent_name: str, include_automatic: bool) -> list[str]:
    if intent and intent in INTENT_TOOL_SCOPES:
        names = list(INTENT_TOOL_SCOPES[intent])
    else:
        names = list(AGENT_SKILL_SCOPES.get(agent_name, ()))
    if include_automatic:
        for tool in _automatic_context_tools(agent_name=agent_name, intent=intent):
            if tool not in names:
                names.append(tool)
    return names


def _automatic_context_tools(*, agent_name: str, intent: str | None) -> list[str]:
    allowed_scope = AGENT_SKILL_SCOPES.get(agent_name, ())
    names = INTENT_SKILL_SCOPES.get(intent or "", allowed_scope)
    return [
        definition.name
        for definition in RUNTIME_TOOL_DEFINITIONS
        if definition.enabled and definition.automatic_context and definition.name in names and definition.name in allowed_scope
    ]


def _manifest_for_tool_names(tools: list[str]) -> str:
    metadata = skill_catalog()
    lines: list[str] = []
    seen: set[str] = set()
    for tool in tools:
        definition = tool_definition(tool)
        if definition is None or definition.skill_slug in seen:
            continue
        skill = metadata.get(definition.skill_slug)
        if skill is None:
            continue
        seen.add(definition.skill_slug)
        contract = _compact_text(skill.tool_contract or skill.description, limit=260)
        synthesis = _compact_text(skill.answer_synthesis, limit=220)
        marker = "automatic context" if definition.automatic_context else "selectable tool"
        parts = [f"- {tool} ({skill.slug}, {marker}): {contract}"]
        if synthesis:
            parts.append(f"  Answer synthesis: {synthesis}")
        lines.extend(parts)
    return "\n".join(lines)


def _project_root() -> Path:
    current = Path(__file__).resolve()
    for parent in current.parents:
        # Source checkout: <root>/backend/app; container image: /app/app.
        source_checkout = (parent / "skills").is_dir() and (parent / "backend").is_dir()
        container_root = (
            parent.name.lower() == "app"
            and (parent / "skills").is_dir()
            and (parent / "app").is_dir()
        )
        if source_checkout or container_root:
            return parent
    return current.parents[3]


def _frontmatter(markdown: str) -> dict[str, str]:
    match = re.match(r"^---\n(.*?)\n---\n", markdown, re.DOTALL)
    if not match:
        return {}
    values: dict[str, str] = {}
    for line in match.group(1).splitlines():
        key, _, value = line.partition(":")
        if key.strip():
            values[key.strip()] = value.strip()
    return values


def _section(markdown: str, name: str) -> str:
    pattern = rf"^## {re.escape(name)}\s*\n(.*?)(?=\n## |\Z)"
    match = re.search(pattern, markdown, re.DOTALL | re.MULTILINE)
    return match.group(1).strip() if match else ""


def _split_csv(value: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in value.split(",") if item.strip())


def _compact_text(value: str, *, limit: int) -> str:
    text = re.sub(r"\s+", " ", value or "").strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"

from __future__ import annotations

import json
import random
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.agents.notification import NotificationDeciderAgent
from app.agents.runtime import AgentContext, AgentRunner
from app.core.providers.base import LLMProvider
from app.prompts import PromptRegistry
from app.repositories.application_repository import ApplicationRepository
from app.repositories.job_repository import JobRepository
from app.repositories.notification_repository import NotificationEventRepository, TelegramAccountRepository
from app.repositories.resume_repository import ResumeRepository
from app.services.news_search_service import NewsSearchService
from app.services.reflection_service import ReflectionService
from app.services.telegram_client import TelegramBotClient

REMINDER_WORD = "\u63d0\u9192"


@dataclass(frozen=True)
class ProactiveCandidate:
    user_id: str
    event_key: str
    event_type: str
    event_time: datetime
    title: str
    severity: str
    evidence: dict[str, Any]
    message_hint: str


@dataclass(frozen=True)
class RuleGateResult:
    allowed: bool
    reason: str


@dataclass(frozen=True)
class ProactivePipelineResult:
    allowed: bool
    reason: str
    energy: float
    candidates: list[ProactiveCandidate] = field(default_factory=list)


@dataclass(frozen=True)
class ProactiveDecision:
    decision: str
    reason: str
    priority: float = 0.0
    message: str = ""
    cooldown_hours: int = 12
    raw: dict[str, Any] = field(default_factory=dict)


class ProactiveRuleGate:
    def __init__(
        self,
        *,
        quiet_start_hour: int,
        quiet_end_hour: int,
        daily_limit: int,
        same_type_cooldown_hours: int,
    ):
        self.quiet_start_hour = quiet_start_hour
        self.quiet_end_hour = quiet_end_hour
        self.daily_limit = daily_limit
        self.same_type_cooldown_hours = same_type_cooldown_hours

    def evaluate(
        self,
        *,
        candidate: ProactiveCandidate,
        now: datetime,
        sent_today_count: int,
        last_same_type_sent_at: datetime | None,
        last_event_sent_at: datetime | None,
        effective_same_type_cooldown_hours: int | None = None,
    ) -> RuleGateResult:
        if _is_quiet_hour(now.hour, self.quiet_start_hour, self.quiet_end_hour):
            return RuleGateResult(False, "quiet_hours")
        if sent_today_count >= self.daily_limit:
            return RuleGateResult(False, "daily_limit")
        if last_event_sent_at is not None:
            return RuleGateResult(False, "event_already_sent")
        cooldown_hours = effective_same_type_cooldown_hours or self.same_type_cooldown_hours
        if last_same_type_sent_at and now - last_same_type_sent_at < timedelta(hours=cooldown_hours):
            return RuleGateResult(False, "same_type_cooldown")
        return RuleGateResult(True, "allowed")


class ProactiveTurnPipeline:
    """Account-level low-noise gate before candidate-level LLM decisions."""

    def __init__(
        self,
        *,
        daily_max: int,
        tick_prob: float,
        min_energy: float,
        random_value=random.random,
    ) -> None:
        self.daily_max = max(0, int(daily_max))
        self.tick_prob = max(0.0, min(float(tick_prob), 1.0))
        self.min_energy = max(0.0, min(float(min_energy), 1.0))
        self.random_value = random_value

    def run(self, *, energy: float, sent_today_count: int, candidates: list[ProactiveCandidate]) -> ProactivePipelineResult:
        bounded_energy = max(0.0, min(float(energy), 1.0))
        if bounded_energy < self.min_energy:
            return ProactivePipelineResult(False, "low_energy", bounded_energy, [])
        if sent_today_count >= self.daily_max:
            return ProactivePipelineResult(False, "daily_limit", bounded_energy, [])
        threshold = self.tick_prob * (0.5 + 0.5 * bounded_energy)
        if self.tick_prob < 1.0 and self.random_value() >= threshold:
            return ProactivePipelineResult(False, "probability_miss", bounded_energy, [])
        return ProactivePipelineResult(True, "allowed", bounded_energy, rank_candidates(candidates))


class ProactiveNotificationDecider:
    def __init__(self, *, provider: LLMProvider, timezone_name: str):
        self.provider = provider
        self.timezone_name = timezone_name
        self.timezone = _resolve_timezone(timezone_name)

    async def decide(
        self,
        *,
        candidate: ProactiveCandidate,
        now: datetime,
        recent_pushes: list[dict[str, Any]],
        user_context: dict[str, Any],
    ) -> ProactiveDecision:
        prompt = self._build_prompt(
            candidate=candidate,
            now=now,
            recent_pushes=recent_pushes,
            user_context=user_context,
        )
        agent = NotificationDeciderAgent()
        context = AgentContext(provider=self.provider, request_id=f"notification:{candidate.event_key}", assistant_type=agent.assistant_type)
        result = await AgentRunner().run(agent, prompt=prompt, context=context)
        try:
            payload = json.loads(_extract_json_object(result.content))
        except Exception:
            return ProactiveDecision(decision="skip", reason="llm_invalid_response", raw={"text": result.content[:500]})
        decision = str(payload.get("decision") or "skip").strip().lower()
        if decision != "send":
            return ProactiveDecision(
                decision="skip",
                reason=str(payload.get("reason") or "llm_skip"),
                priority=float(payload.get("priority") or 0.0),
                raw=payload,
            )
        message = _ensure_timestamp_prefix(str(payload.get("message") or ""), now=now)
        if not message.strip():
            return ProactiveDecision(decision="skip", reason="llm_empty_message", raw=payload)
        return ProactiveDecision(
            decision="send",
            reason=str(payload.get("reason") or "llm_send"),
            priority=float(payload.get("priority") or 0.0),
            message=message,
            cooldown_hours=_parse_cooldown_hours(payload.get("cooldown_hours"), default=12),
            raw=payload,
        )

    def _build_prompt(
        self,
        *,
        candidate: ProactiveCandidate,
        now: datetime,
        recent_pushes: list[dict[str, Any]],
        user_context: dict[str, Any],
    ) -> str:
        local_now = _localize(now, self.timezone)
        local_event_time = _localize(candidate.event_time, self.timezone)
        return PromptRegistry().render(
            "notification/proactive_decision",
            {
                "local_now": f"{local_now:%Y-%m-%d %H:%M}",
                "timezone_name": self.timezone_name,
                "event_type": candidate.event_type,
                "event_key": candidate.event_key,
                "event_time": f"{local_event_time:%Y-%m-%d %H:%M}",
                "title": candidate.title,
                "severity": candidate.severity,
                "evidence_json": json.dumps(candidate.evidence, ensure_ascii=False, default=str),
                "message_hint": candidate.message_hint,
                "user_context_json": json.dumps(user_context, ensure_ascii=False, default=str),
                "recent_pushes_json": json.dumps(recent_pushes, ensure_ascii=False, default=str),
            },
        ).user


class ProactiveNotificationService:
    def __init__(
        self,
        *,
        db: Session,
        bot_client: TelegramBotClient,
        provider: LLMProvider,
        timezone_name: str,
        quiet_start_hour: int,
        quiet_end_hour: int,
        daily_limit: int,
        same_type_cooldown_hours: int,
        allowed_chat_ids: set[str] | None = None,
        tick_prob: float = 1.0,
        min_energy: float = 0.3,
        enable_job_discovery: bool = False,
        enable_news_discovery: bool = False,
    ):
        self.db = db
        self.bot_client = bot_client
        self.provider = provider
        self.decider = ProactiveNotificationDecider(provider=provider, timezone_name=timezone_name)
        self.gate = ProactiveRuleGate(
            quiet_start_hour=quiet_start_hour,
            quiet_end_hour=quiet_end_hour,
            daily_limit=daily_limit,
            same_type_cooldown_hours=same_type_cooldown_hours,
        )
        self.timezone = _resolve_timezone(timezone_name)
        self.allowed_chat_ids = allowed_chat_ids or set()
        self.pipeline = ProactiveTurnPipeline(daily_max=daily_limit, tick_prob=tick_prob, min_energy=min_energy)
        self.enable_job_discovery = enable_job_discovery
        self.enable_news_discovery = enable_news_discovery

    async def tick_once(self, *, now: datetime | None = None, limit: int = 10) -> int:
        now = now or datetime.now(self.timezone).replace(tzinfo=None)
        event_repository = NotificationEventRepository(self.db)
        sent_count = 0
        for account in TelegramAccountRepository(self.db).list_enabled(limit=limit):
            if self.allowed_chat_ids and not _account_allowed(account, self.allowed_chat_ids):
                continue
            candidates = self._build_candidates(user_id=str(account.user_id), now=now)
            sent_today_count = event_repository.count_sent_today(user_id=str(account.user_id), channel="telegram", now=now)
            pipeline_result = self.pipeline.run(
                energy=estimate_energy(candidates=candidates, account=account, now=now),
                sent_today_count=sent_today_count,
                candidates=candidates,
            )
            if not pipeline_result.allowed:
                continue
            for candidate in pipeline_result.candidates:
                candidate = with_candidate_evidence(
                    candidate,
                    {
                        "energy": pipeline_result.energy,
                        "gate_reason": pipeline_result.reason,
                        "candidate_score": candidate_score(candidate),
                    },
                )
                last_same_type_event = event_repository.last_sent_event(
                    user_id=str(account.user_id),
                    channel="telegram",
                    event_type=candidate.event_type,
                )
                gate_result = self.gate.evaluate(
                    candidate=candidate,
                    now=now,
                    sent_today_count=sent_today_count + sent_count,
                    last_same_type_sent_at=last_same_type_event.sent_at if last_same_type_event is not None else None,
                    last_event_sent_at=event_repository.last_sent_at(
                        user_id=str(account.user_id),
                        channel="telegram",
                        event_key=candidate.event_key,
                    ),
                    effective_same_type_cooldown_hours=_decision_cooldown_hours(last_same_type_event),
                )
                if not gate_result.allowed:
                    if event_repository.should_record_skip(candidate=candidate, channel="telegram", reason=gate_result.reason, now=now):
                        event_repository.record_skip(candidate=candidate, channel="telegram", reason=gate_result.reason, now=now)
                    continue
                decision = await self.decider.decide(
                    candidate=candidate,
                    now=now,
                    recent_pushes=event_repository.recent_sent(user_id=str(account.user_id), channel="telegram", limit=5),
                    user_context={},
                )
                if decision.decision != "send":
                    if event_repository.should_record_skip(candidate=candidate, channel="telegram", reason=decision.reason, now=now):
                        event_repository.record_skip(candidate=candidate, channel="telegram", reason=decision.reason, now=now, decision=decision.raw)
                    continue
                reflection = await ReflectionService(provider=self.provider).review_or_degrade(
                    channel="notification",
                    user_request=candidate.title,
                    candidate=decision.message,
                    agent_run_id=f"notification:{candidate.event_key}",
                    tool_context={
                        "tool_args": {
                            "event_key": candidate.event_key,
                            "event_type": candidate.event_type,
                            "severity": candidate.severity,
                            "evidence": candidate.evidence,
                            "message_hint": candidate.message_hint,
                        }
                    },
                    metadata={
                        "channel": "telegram",
                        "decision_reason": decision.reason,
                        "priority": decision.priority,
                    },
                )
                if reflection.status == "blocked_or_degraded":
                    payload = {**decision.raw, "reflection": reflection.metadata}
                    if event_repository.should_record_skip(candidate=candidate, channel="telegram", reason="reflection_blocked", now=now):
                        event_repository.record_skip(candidate=candidate, channel="telegram", reason="reflection_blocked", now=now, decision=payload)
                    continue
                decision = replace(
                    decision,
                    message=reflection.content,
                    raw={**decision.raw, "reflection": reflection.metadata},
                )
                result = self.bot_client.send_message(chat_id=str(account.chat_id), text=decision.message)
                if result.ok:
                    event_repository.record_sent(candidate=candidate, channel="telegram", decision=decision, now=now)
                    sent_count += 1
                else:
                    event_repository.record_failed(
                        candidate=candidate,
                        channel="telegram",
                        reason=result.error or "telegram_send_failed",
                        now=now,
                        decision=decision.raw,
                    )
        return sent_count

    def _build_candidates(self, *, user_id: str, now: datetime) -> list[ProactiveCandidate]:
        application_repository = ApplicationRepository(self.db)
        applications = application_repository.list_by_statuses(
            statuses=["saved", "opened", "applied_manual", "waiting_feedback"],
            user_id=user_id,
            limit=50,
        )
        job_ids = [str(item.job_id) for item in applications]
        jobs = JobRepository(self.db).get_by_ids(job_ids)
        candidates = build_application_followup_candidates(
            applications=applications,
            jobs_by_id={str(job.id): job for job in jobs},
            now=now,
        )
        latest_resume = ResumeRepository(self.db).get_latest_by_user_id(user_id=user_id)
        if latest_resume is not None:
            resume_candidate = build_resume_status_candidate(resume=latest_resume)
            if resume_candidate is not None:
                candidates.append(resume_candidate)
        if self.enable_job_discovery:
            job_repository = JobRepository(self.db)
            if hasattr(job_repository, "list_active_jobs"):
                for job in job_repository.list_active_jobs(keyword=None)[:8]:
                    candidate = build_new_job_candidate(user_id=user_id, job=job, now=now)
                    if candidate is not None:
                        candidates.append(candidate)
        if self.enable_news_discovery:
            try:
                news_payload = NewsSearchService().search(query="AI Agent 大模型 互联网 技术 新闻", limit=5)
            except Exception:
                news_payload = {"items": []}
            for item in news_payload.get("items") or []:
                candidate = build_news_candidate(user_id=user_id, item=item, now=now)
                if candidate is not None:
                    candidates.append(candidate)
        return candidates


def build_application_followup_candidates(
    *,
    applications: list[Any],
    jobs_by_id: dict[str, Any],
    now: datetime,
) -> list[ProactiveCandidate]:
    candidates: list[ProactiveCandidate] = []
    thresholds = {"saved": 24, "opened": 12, "applied_manual": 48, "waiting_feedback": 48}
    status_labels = {
        "saved": "saved but not applied",
        "opened": "opened original site but not confirmed",
        "applied_manual": "applied and awaiting follow-up notes",
        "waiting_feedback": "waiting for feedback",
    }
    for application in applications:
        status = str(application.status)
        threshold = thresholds.get(status)
        if threshold is None:
            continue
        event_time = application.status_updated_at or application.created_at
        elapsed_hours = int(max(0, (now - event_time).total_seconds()) // 3600)
        if elapsed_hours < threshold:
            continue
        job = jobs_by_id.get(str(application.job_id))
        company = str(getattr(job, "company", "target company") or "target company")
        title = str(getattr(job, "title", "target role") or "target role")
        label = status_labels.get(status, status)
        candidates.append(
            ProactiveCandidate(
                user_id=str(application.user_id),
                event_key=f"application_followup:{application.id}:{status}",
                event_type="application_followup",
                event_time=event_time,
                title=f"{company} {title}: {label} for {elapsed_hours} hours",
                severity="medium" if status in {"applied_manual", "waiting_feedback"} else "low",
                evidence={
                    "application_id": str(application.id),
                    "job_id": str(application.job_id),
                    "status": status,
                    "company": company,
                    "job_title": title,
                    "elapsed_hours": elapsed_hours,
                },
                message_hint="Nudge the user to update application follow-up notes or take the next action.",
            )
        )
    return candidates


def build_resume_status_candidate(*, resume: Any) -> ProactiveCandidate | None:
    status = str(getattr(resume, "parse_status", "") or "")
    if status not in {"done", "failed"}:
        return None
    event_time = getattr(resume, "updated_at", None) or getattr(resume, "created_at", None)
    if event_time is None:
        return None
    score_report = getattr(resume, "score_report", None) or {}
    risks = [str(item) for item in list(score_report.get("risks") or [])[:2]]
    overall_score = score_report.get("overall_score")
    file_name = str(getattr(resume, "file_name", "resume") or "resume")
    if status == "done":
        title = f"{file_name} resume parsing completed"
        hint = "Tell the user the resume is ready, and suggest checking score and risks."
        if risks:
            hint += f" Mention these risks first: {'; '.join(risks)}."
        severity = "medium" if risks else "low"
    else:
        parse_error = getattr(resume, "parse_error", "") or "unknown error"
        title = f"{file_name} resume parsing failed"
        hint = f"Tell the user parsing failed and suggest uploading a cleaner file. Error: {parse_error}"
        severity = "high"
    return ProactiveCandidate(
        user_id=str(resume.user_id),
        event_key=f"resume_status:{resume.id}:{status}",
        event_type="resume_status",
        event_time=event_time,
        title=title,
        severity=severity,
        evidence={
            "resume_id": str(resume.id),
            "file_name": file_name,
            "parse_status": status,
            "overall_score": overall_score,
            "risks": risks,
        },
        message_hint=hint,
    )


def build_new_job_candidate(*, user_id: str, job: Any, now: datetime) -> ProactiveCandidate | None:
    parsed = getattr(job, "jd_parsed", None) if isinstance(getattr(job, "jd_parsed", None), dict) else {}
    source_reliability = str(parsed.get("source_reliability") or ("live_verified" if parsed.get("live_posting") else "local_reference"))
    if source_reliability not in {"live_verified", "web_search_candidate"} and parsed.get("live_posting") is not True:
        return None
    event_time = getattr(job, "crawled_at", None) or now
    source = str(getattr(job, "source", "") or "unknown")
    job_id = str(getattr(job, "id", "") or getattr(job, "external_id", "") or "")
    if not job_id:
        return None
    company = str(getattr(job, "company", "") or "未知公司")
    title = str(getattr(job, "title", "") or "新岗位")
    city = str(getattr(job, "city", "") or "未标注")
    url = str(getattr(job, "apply_url", "") or "")
    return ProactiveCandidate(
        user_id=user_id,
        event_key=f"new_job:{source}:{job_id}",
        event_type="new_job",
        event_time=event_time,
        title=f"{company} {title} · {city}",
        severity="medium",
        evidence={
            "job_id": job_id,
            "company": company,
            "job_title": title,
            "city": city,
            "source": source,
            "source_url": url,
            "source_kind": source_reliability,
        },
        message_hint="If this role clearly matches the user's job-search direction, send one short Chinese nudge with the role and action.",
    )


def build_news_candidate(*, user_id: str, item: dict[str, Any], now: datetime) -> ProactiveCandidate | None:
    event_key = str(item.get("event_key") or "").strip()
    title = str(item.get("title") or "").strip()
    url = str(item.get("url") or "").strip()
    if not event_key or not title or not url:
        return None
    return ProactiveCandidate(
        user_id=user_id,
        event_key=event_key,
        event_type="news_discovery",
        event_time=now,
        title=title[:160],
        severity="low",
        evidence={
            "title": title,
            "summary": str(item.get("summary") or "")[:500],
            "source": item.get("source"),
            "source_url": url,
            "source_kind": item.get("source_kind") or "web_news_candidate",
            "published_at": item.get("published_at"),
        },
        message_hint="Only send if this is highly useful for AI/job-search learning. Use short Chinese, no Markdown, and one action question.",
    )


def rank_candidates(candidates: list[ProactiveCandidate]) -> list[ProactiveCandidate]:
    return sorted(candidates, key=candidate_score, reverse=True)


def candidate_score(candidate: ProactiveCandidate) -> float:
    severity_score = {"high": 0.9, "medium": 0.65, "low": 0.35}.get(candidate.severity, 0.3)
    type_bonus = {"application_followup": 0.2, "resume_status": 0.15, "new_job": 0.12, "news_discovery": 0.05}.get(
        candidate.event_type,
        0.0,
    )
    source_kind = str(candidate.evidence.get("source_kind") or "")
    source_bonus = 0.15 if source_kind == "live_verified" else 0.08 if source_kind == "web_news_candidate" else 0.0
    return round(min(1.0, severity_score + type_bonus + source_bonus), 3)


def estimate_energy(*, candidates: list[ProactiveCandidate], account: Any, now: datetime) -> float:
    if not candidates:
        return 0.0
    last_seen_at = getattr(account, "last_seen_at", None)
    idle_bonus = 0.15
    if isinstance(last_seen_at, datetime):
        idle_hours = max(0.0, (now - last_seen_at).total_seconds() / 3600)
        idle_bonus = min(0.35, idle_hours / 24)
    best_candidate = max(candidate_score(candidate) for candidate in candidates)
    return round(min(1.0, 0.25 + best_candidate * 0.55 + idle_bonus), 3)


def with_candidate_evidence(candidate: ProactiveCandidate, evidence: dict[str, Any]) -> ProactiveCandidate:
    merged = dict(candidate.evidence)
    merged.update(evidence)
    return ProactiveCandidate(
        user_id=candidate.user_id,
        event_key=candidate.event_key,
        event_type=candidate.event_type,
        event_time=candidate.event_time,
        title=candidate.title,
        severity=candidate.severity,
        evidence=merged,
        message_hint=candidate.message_hint,
    )


def _account_allowed(account: Any, allowed_values: set[str]) -> bool:
    chat_id = str(getattr(account, "chat_id", "") or "").strip()
    username = str(getattr(account, "username", "") or "").strip().lstrip("@")
    normalized = {str(item).strip().lstrip("@") for item in allowed_values if str(item).strip()}
    return chat_id in normalized or bool(username and username in normalized)


def _decision_cooldown_hours(event: Any | None) -> int | None:
    if event is None or not isinstance(getattr(event, "decision", None), dict):
        return None
    return _parse_cooldown_hours(event.decision.get("cooldown_hours"), default=None)


def _parse_cooldown_hours(value: Any, *, default: int | None) -> int | None:
    try:
        parsed = int(value or 0)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _is_quiet_hour(hour: int, quiet_start: int, quiet_end: int) -> bool:
    if quiet_start == quiet_end:
        return False
    if quiet_start < quiet_end:
        return quiet_start <= hour < quiet_end
    return hour >= quiet_start or hour < quiet_end


def _extract_json_object(text: str) -> str:
    stripped = (text or "").strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        return stripped
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start >= 0 and end > start:
        return stripped[start : end + 1]
    raise ValueError("no json object")


def _ensure_timestamp_prefix(message: str, *, now: datetime) -> str:
    stripped = (message or "").strip()
    prefix = f"{now:%H:%M} {REMINDER_WORD}: "
    if len(stripped) >= 6 and stripped[0:2].isdigit() and stripped[2] == ":" and stripped[3:5].isdigit():
        return stripped
    return f"{prefix}{stripped}"


def _resolve_timezone(timezone_name: str):
    try:
        return ZoneInfo(timezone_name)
    except Exception:
        if timezone_name == "Asia/Shanghai":
            return timezone(timedelta(hours=8))
        return timezone.utc


def _localize(value: datetime, timezone_value) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(timezone_value)
    return value.replace(tzinfo=timezone_value)

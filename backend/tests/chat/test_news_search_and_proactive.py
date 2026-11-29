from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

from app.agent_runtime.tools import tool_specs_for_names
from app.agent_runtime.tools import chat_agent_tool_specs
from app.features.notifications.proactive import (
    ProactiveTurnPipeline,
    ProactiveNotificationService,
    build_new_job_candidate,
    build_news_candidate,
)
from app.features.notifications import proactive as notification_module
from app.features.scheduling.service import ScheduledTaskService


def test_chat_agent_sees_full_toolset_without_keyword_routing() -> None:
    # 不再按关键词裁剪工具：模型看到全部工具，自主选择；写工具带风险分级。
    specs = {item.name: item for item in chat_agent_tool_specs()}

    assert {"news_search", "job_search", "knowledge_search", "manage_scheduled_task"} <= set(specs)
    assert specs["update_application_status"].requires_approval is True
    assert specs["save_job"].access == "write" and specs["save_job"].requires_approval is False


def test_news_search_is_exposed_with_machine_readable_schema() -> None:
    specs = {item.name: item for item in tool_specs_for_names(["news_search"])}

    assert specs["news_search"].access == "read"
    assert specs["news_search"].parameters["required"] == ["query"]
    assert specs["news_search"].parameters["properties"]["limit"]["maximum"] == 8


def test_scheduled_task_allowlist_contains_news_search_but_not_shell() -> None:
    assert "news_search" in ScheduledTaskService.ALLOWED_TASK_TOOLS
    assert "shell" not in ScheduledTaskService.ALLOWED_TASK_TOOLS


def test_proactive_pipeline_blocks_low_energy_daily_limit_and_probability_miss() -> None:
    pipeline = ProactiveTurnPipeline(daily_max=1, tick_prob=0.05, min_energy=0.3, random_value=lambda: 0.99)

    low = pipeline.run(energy=0.2, sent_today_count=0, candidates=[])
    limited = pipeline.run(energy=0.8, sent_today_count=1, candidates=[])
    missed = pipeline.run(energy=0.8, sent_today_count=0, candidates=[])

    assert low.allowed is False
    assert low.reason == "low_energy"
    assert limited.allowed is False
    assert limited.reason == "daily_limit"
    assert missed.allowed is False
    assert missed.reason == "probability_miss"


def test_proactive_candidate_builders_include_event_keys_and_source_metadata() -> None:
    now = datetime(2026, 6, 17, 9, 0)
    news = build_news_candidate(
        user_id="user-1",
        item={
            "event_key": "news:abc",
            "title": "AI Agent 新趋势",
            "url": "https://news.example.com/a",
            "source": "news.example.com",
            "summary": "一条值得看的 AI Agent 新闻。",
            "published_at": "2026-06-16",
            "source_kind": "web_news_candidate",
        },
        now=now,
    )
    job = build_new_job_candidate(
        user_id="user-1",
        job=SimpleNamespace(
            id="job-1",
            source="liepin_mcp",
            title="Java 后端实习生",
            company="腾讯",
            city="深圳",
            apply_url="https://example.com/job/1",
            jd_parsed={"source_reliability": "live_verified", "live_posting": True},
            crawled_at=now,
        ),
        now=now,
    )

    assert news is not None
    assert news.event_key == "news:abc"
    assert news.event_type == "news_discovery"
    assert news.evidence["source_url"] == "https://news.example.com/a"
    assert news.evidence["source_kind"] == "web_news_candidate"
    assert job is not None
    assert job.event_key == "new_job:liepin_mcp:job-1"
    assert job.event_type == "new_job"
    assert job.evidence["source_url"] == "https://example.com/job/1"
    assert job.evidence["source_kind"] == "live_verified"


def test_proactive_news_discovery_uses_clean_chinese_query(monkeypatch) -> None:
    captured: dict[str, str] = {}
    now = datetime(2026, 6, 17, 9, 0)

    class EmptyApplicationRepository:
        def __init__(self, db):
            pass

        def list_by_statuses(self, **kwargs):
            return []

    class EmptyJobRepository:
        def __init__(self, db):
            pass

        def get_by_ids(self, job_ids):
            return []

    class EmptyResumeRepository:
        def __init__(self, db):
            pass

        def get_latest_by_user_id(self, *, user_id: str):
            return None

    class FakeNewsSearchService:
        def search(self, *, query: str, limit: int):
            captured["query"] = query
            return {"items": []}

    monkeypatch.setattr(notification_module, "ApplicationRepository", EmptyApplicationRepository)
    monkeypatch.setattr(notification_module, "JobRepository", EmptyJobRepository)
    monkeypatch.setattr(notification_module, "ResumeRepository", EmptyResumeRepository)
    monkeypatch.setattr(notification_module, "NewsSearchService", FakeNewsSearchService)
    service = ProactiveNotificationService(
        db=object(),
        bot_client=object(),
        provider=object(),
        timezone_name="Asia/Shanghai",
        quiet_start_hour=23,
        quiet_end_hour=8,
        daily_limit=3,
        same_type_cooldown_hours=12,
        enable_news_discovery=True,
    )

    service._build_candidates(user_id="user-1", now=now, user_context={})

    assert captured["query"] == "AI Agent 大模型 RAG 工程化 最新动态"


def test_proactive_job_discovery_requires_user_context(monkeypatch) -> None:
    now = datetime(2026, 6, 17, 9, 0)

    class EmptyApplicationRepository:
        def __init__(self, db):
            pass

        def list_by_statuses(self, **kwargs):
            return []

    class FakeJobRepository:
        def __init__(self, db):
            pass

        def get_by_ids(self, job_ids):
            return []

        def list_active_jobs(self, keyword=None):
            return [
                SimpleNamespace(
                    id="job-1",
                    source="official",
                    title="Java 后端实习生",
                    company="腾讯",
                    city="深圳",
                    apply_url="https://example.com/job/1",
                    jd_parsed={"source_reliability": "live_verified", "live_posting": True},
                    crawled_at=now,
                )
            ]

    class EmptyResumeRepository:
        def __init__(self, db):
            pass

        def get_latest_by_user_id(self, *, user_id: str):
            return None

    monkeypatch.setattr(notification_module, "ApplicationRepository", EmptyApplicationRepository)
    monkeypatch.setattr(notification_module, "JobRepository", FakeJobRepository)
    monkeypatch.setattr(notification_module, "ResumeRepository", EmptyResumeRepository)
    service = ProactiveNotificationService(
        db=object(),
        bot_client=object(),
        provider=object(),
        timezone_name="Asia/Shanghai",
        quiet_start_hour=23,
        quiet_end_hour=8,
        daily_limit=3,
        same_type_cooldown_hours=12,
        enable_job_discovery=True,
    )

    candidates = service._build_candidates(user_id="user-1", now=now, user_context={})

    assert [candidate.event_type for candidate in candidates] == []

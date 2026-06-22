from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

from app.agents.supervisor import SupervisorAgent
from app.services.chat_tool_service import merge_tool_args, rule_tool_args_from_message
from app.services.proactive_notification_service import (
    ProactiveTurnPipeline,
    build_new_job_candidate,
    build_news_candidate,
)
from app.services.scheduled_task_service import ScheduledTaskService


def test_supervisor_routes_news_request_to_news_search_tool() -> None:
    turn = SupervisorAgent().plan_turn(message="帮我搜 AI Agent 最新动态")

    assert "news_search" in turn.tools
    assert "job_search" not in turn.tools


def test_rule_and_llm_tool_args_support_news_search() -> None:
    fallback = rule_tool_args_from_message(message="帮我搜 AI Agent 最新动态", tools=["news_search"])
    merged = merge_tool_args(
        fallback=fallback,
        payload={"news_search": {"query": "AI Agent 趋势", "limit": 3}},
        tools=["news_search"],
    )

    assert fallback["news_search"]["query"] == "帮我搜 AI Agent 最新动态"
    assert merged["news_search"]["query"] == "AI Agent 趋势"
    assert merged["news_search"]["limit"] == 3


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

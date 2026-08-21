from __future__ import annotations

from datetime import date, datetime
from typing import get_type_hints

from sqlalchemy import text

from app.core.database import session_local
from app.features.jobs.model import Job
from app.commands.sync_real_jobs import sync_real_jobs
from app.integrations.job_sources.discovery import JobDiscoveryFilters, JobSearchCandidate, aggregate_discovered_jobs
from app.integrations.job_sources.sources import JobSourceRecord, fetch_tavily_web_jobs


def _reset_jobs() -> None:
    with session_local() as session:
        session.execute(text("DELETE FROM chat_sessions"))
        session.execute(text("DELETE FROM interview_sessions"))
        session.execute(text("DELETE FROM applications"))
        session.execute(text("DELETE FROM resume_optimization_reports"))
        session.execute(text("DELETE FROM resumes"))
        session.execute(text("DELETE FROM jobs"))
        session.execute(text("DELETE FROM users"))
        session.commit()


def test_tavily_web_search_maps_results_to_job_source_records(monkeypatch) -> None:
    import app.integrations.job_sources.sources as job_sources

    monkeypatch.setattr(job_sources.settings, "enable_tavily_job_search", True, raising=False)
    monkeypatch.setattr(job_sources.settings, "tavily_api_key", "test-tavily-key", raising=False)
    monkeypatch.setattr(job_sources.settings, "tavily_max_results", 5, raising=False)

    captured: dict = {}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {
                "results": [
                    {
                        "title": "腾讯招聘 - Java 后端开发工程师",
                        "url": "https://careers.tencent.com/jobdesc.html?postId=java-live-1&utm_source=tavily",
                        "content": "腾讯 Java 后端岗位，负责 Redis、Spring Cloud 和分布式服务。",
                        "score": 0.91,
                    }
                ]
            }

    def fake_post(url: str, *, headers: dict, json: dict, timeout: int):
        captured["url"] = url
        captured["headers"] = headers
        captured["json"] = json
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr(job_sources.httpx, "post", fake_post)

    records = fetch_tavily_web_jobs(queries="腾讯 Java", limit_per_query=5)

    assert captured["url"] == "https://api.tavily.com/search"
    assert captured["headers"]["Authorization"] == "Bearer test-tavily-key"
    assert captured["json"]["query"] == "腾讯 Java"
    assert captured["json"]["country"] == "china"
    assert len(records) == 1
    record = records[0]
    assert record.source == "tavily_web_search"
    assert record.company == "腾讯"
    assert record.title == "Java 后端开发工程师"
    assert record.apply_url == "https://careers.tencent.com/jobdesc.html?postId=java-live-1"
    assert record.metadata["provider"] == "tavily"
    assert record.metadata["source_type"] == "web_search"
    assert record.metadata["live_posting"] == "unknown"
    assert record.metadata["source_reliability"] == "web_search_candidate"


def test_tavily_web_search_filters_results_by_requested_company(monkeypatch) -> None:
    import app.integrations.job_sources.sources as job_sources

    monkeypatch.setattr(job_sources.settings, "enable_tavily_job_search", True, raising=False)
    monkeypatch.setattr(job_sources.settings, "tavily_api_key", "test-tavily-key", raising=False)

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {
                "results": [
                    {
                        "title": "腾讯招聘 - Java 后端开发工程师",
                        "url": "https://careers.tencent.com/jobdesc.html?postId=java-live-1",
                        "content": "腾讯 Java 后端岗位，负责 Redis 和分布式服务。",
                    },
                    {
                        "title": "字节跳动招聘 - Java 开发工程师",
                        "url": "https://jobs.bytedance.com/experienced/position/6817761819298564359/detail",
                        "content": "字节跳动 Java 后端岗位。",
                    },
                ]
            }

    monkeypatch.setattr(job_sources.httpx, "post", lambda *args, **kwargs: FakeResponse())

    records = fetch_tavily_web_jobs(queries="腾讯 Java", limit_per_query=5, company="腾讯")

    assert len(records) == 1
    assert records[0].company == "腾讯"
    assert "腾讯" in records[0].metadata["company_filter"]


def test_sync_real_jobs_does_not_deactivate_when_fetcher_returns_no_records() -> None:
    _reset_jobs()
    sync_real_jobs(
        fetchers=[
            lambda: [
                JobSourceRecord(
                    external_id="official:tencent:java-live",
                    source="official_company",
                    title="Java 后端开发工程师",
                    company="腾讯",
                    city="深圳",
                    salary_range="25-40k",
                    duration=None,
                    jd_text="负责 Java 后端服务。",
                    apply_url="https://careers.tencent.com/jobdesc.html?postId=java-live",
                    metadata={"source_adapter": "tencent_official", "live_posting": True},
                )
            ]
        ]
    )

    result = sync_real_jobs(fetchers=[lambda: []])

    assert result["synced_jobs"] == 0
    assert result["disabled_jobs"] == 0
    with session_local() as session:
        is_active = session.execute(text("SELECT is_active FROM jobs WHERE external_id='official:tencent:java-live'")).scalar_one()
    assert is_active is True


def test_source_kind_distinguishes_live_catalog_web_candidate_and_baseline() -> None:
    now = datetime.utcnow()
    result = aggregate_discovered_jobs(
        [
            JobSearchCandidate(
                id="live-1",
                raw_title="Java 后端开发工程师",
                company="腾讯",
                city="深圳",
                source="liepin_mcp",
                url="https://www.liepin.com/job/live-1.shtml",
                summary="负责 Java 后端服务。",
                salary="25-40k",
                duration=None,
                deadline=date(2026, 7, 1),
                last_seen_at=now,
                is_active=True,
                metadata={"live_posting": True},
            )
        ],
        filters=JobDiscoveryFilters(),
    )
    assert result["source_kind"] == "live_verified"
    assert result["fallback_notice"] is None
    assert result["jobs"][0]["source_reliability"] == "live_verified"

    catalog = aggregate_discovered_jobs(
        [
            JobSearchCandidate(
                id="catalog-1",
                raw_title="产品经理",
                company="腾讯",
                city="深圳",
                source="official_company",
                url="https://careers.tencent.com/",
                summary="企业招聘入口目录。",
                salary=None,
                duration=None,
                deadline=None,
                metadata={"live_posting": False, "source_adapter": "official_company_catalog"},
            )
        ],
        filters=JobDiscoveryFilters(),
    )
    assert catalog["source_kind"] == "official_catalog"
    assert "不是具体开放岗位" in (catalog["fallback_notice"] or "")
    assert catalog["jobs"][0]["source_reliability"] == "official_catalog"

    baseline = aggregate_discovered_jobs(
        [
            JobSearchCandidate(
                id="baseline-1",
                raw_title="产品经理",
                company="互联网主流岗位",
                city="北京",
                source="market_baseline",
                url="https://jobs.bytedance.com/zh/position?keywords=product",
                summary="职业覆盖样例。",
                salary=None,
                duration=None,
                deadline=None,
            )
        ],
        filters=JobDiscoveryFilters(),
    )
    assert baseline["source_kind"] == "market_baseline"
    assert "职业样例" in (baseline["fallback_notice"] or "")
    assert baseline["jobs"][0]["source_reliability"] == "market_baseline"


def test_job_model_annotations_use_date_and_datetime() -> None:
    hints = get_type_hints(Job)

    assert "date" in str(hints["deadline"])
    assert "datetime" in str(hints["crawled_at"])
    assert "str | None" not in str(hints["deadline"])

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from app.core.settings import settings


@dataclass(frozen=True)
class NewsSearchService:
    """Search AI/internet news through Tavily and normalize results for tools."""

    api_key: str | None = None
    http_client: Any | None = None
    base_url: str = "https://api.tavily.com/search"
    max_results: int | None = None
    search_depth: str | None = None

    def search(self, *, query: str, limit: int = 5) -> dict[str, Any]:
        api_key = self.api_key if self.api_key is not None else settings.tavily_api_key
        if not api_key:
            return {
                "available": False,
                "source": "tavily",
                "query": query,
                "total": 0,
                "items": [],
                "fallback_notice": "TAVILY_API_KEY is not configured; news_search is disabled.",
            }

        safe_limit = max(1, min(int(limit or 5), int(self.max_results or settings.tavily_max_results or 10), 10))
        payload = {
            "query": query,
            "search_depth": self.search_depth or settings.tavily_search_depth or "basic",
            "max_results": safe_limit,
            "include_answer": False,
            "include_domains": news_include_domains(),
        }
        client = self.http_client or httpx.Client(timeout=20)
        response = client.post(
            self.base_url,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=payload,
        )
        response.raise_for_status()
        data = response.json()
        items = _normalize_tavily_results(data.get("results") or [], limit=safe_limit)
        return {
            "available": True,
            "source": "tavily",
            "query": query,
            "total": len(items),
            "items": items,
            "fallback_notice": None,
        }


def _normalize_tavily_results(results: list[Any], *, limit: int) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for item in results:
        if not isinstance(item, dict):
            continue
        url = normalize_news_url(str(item.get("url") or ""))
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        host = urlsplit(url).netloc.lower()
        normalized.append(
            {
                "title": str(item.get("title") or "未命名新闻").strip()[:160],
                "source": host,
                "url": url,
                "summary": str(item.get("content") or item.get("snippet") or "").strip()[:600],
                "published_at": item.get("published_date") or item.get("published_at"),
                "source_kind": "web_news_candidate",
                "event_key": f"news:{hashlib.sha256(url.encode('utf-8')).hexdigest()[:20]}",
            }
        )
        if len(normalized) >= limit:
            break
    return normalized


def normalize_news_url(url: str) -> str:
    parsed = urlsplit((url or "").strip())
    if not parsed.scheme or not parsed.netloc:
        return ""
    tracking_prefixes = ("utm_",)
    tracking_keys = {"spm", "from", "source", "ref", "share", "campaign"}
    query_pairs = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=False)
        if not key.lower().startswith(tracking_prefixes) and key.lower() not in tracking_keys
    ]
    query = urlencode(sorted(query_pairs))
    return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path.rstrip("/"), query, ""))


def news_include_domains() -> list[str]:
    domains: list[str] = []
    for raw in (settings.tavily_news_include_domains or "").split(","):
        domain = raw.strip().lower()
        if domain and domain not in domains:
            domains.append(domain)
    return domains

from __future__ import annotations

from types import SimpleNamespace

from app.features.knowledge.news_search import NewsSearchService


class FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code
        self.text = str(payload)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(self.text)

    def json(self) -> dict:
        return self._payload


class FakeHttpClient:
    def __init__(self) -> None:
        self.requests: list[dict] = []

    def post(self, url: str, **kwargs):
        self.requests.append({"url": url, **kwargs})
        return FakeResponse(
            {
                "results": [
                    {
                        "title": "AI Agent 工程化新趋势",
                        "url": "https://example.com/news/agent?utm_source=x&id=1",
                        "content": "多 Agent、RAG、评测正在成为 AI 应用工程重点。",
                        "published_date": "2026-06-16",
                    },
                    {
                        "title": "重复链接",
                        "url": "https://example.com/news/agent?id=1&utm_campaign=y",
                        "content": "重复项应该被 URL 指纹去重。",
                    },
                ]
            }
        )


def test_news_search_uses_tavily_and_dedupes_urls() -> None:
    http_client = FakeHttpClient()
    service = NewsSearchService(api_key="test-key", http_client=http_client, max_results=5)

    payload = service.search(query="AI Agent 最新动态", limit=5)

    assert payload["available"] is True
    assert payload["source"] == "tavily"
    assert payload["total"] == 1
    item = payload["items"][0]
    assert item["title"] == "AI Agent 工程化新趋势"
    assert item["source"] == "example.com"
    assert item["source_kind"] == "web_news_candidate"
    assert item["url"] == "https://example.com/news/agent?id=1"
    assert item["event_key"].startswith("news:")
    assert http_client.requests[0]["json"]["query"] == "AI Agent 最新动态"


def test_news_search_without_key_is_explicitly_unavailable() -> None:
    payload = NewsSearchService(api_key="", http_client=SimpleNamespace()).search(query="AI", limit=3)

    assert payload["available"] is False
    assert payload["total"] == 0
    assert payload["items"] == []
    assert "TAVILY_API_KEY" in payload["fallback_notice"]


def test_news_search_uses_ai_news_include_domains() -> None:
    http_client = FakeHttpClient()
    service = NewsSearchService(api_key="test-key", http_client=http_client, max_results=5)

    service.search(query="AI Agent 最新动态", limit=5)

    include_domains = set(http_client.requests[0]["json"]["include_domains"])
    assert {"qbitai.com", "jiqizhixin.com", "infoq.cn", "huggingface.co"}.issubset(include_domains)
    assert "boss直聘.com" not in include_domains

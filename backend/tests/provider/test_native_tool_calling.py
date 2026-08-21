from __future__ import annotations

import pytest

from app.agent_runtime.contracts import AgentMessage, ToolSpec
from app.agent_runtime.providers.openai_compatible_provider import OpenAICompatibleProvider


@pytest.mark.asyncio
async def test_openai_compatible_provider_normalizes_native_tool_calls(monkeypatch) -> None:
    provider = OpenAICompatibleProvider(
        provider_name="test",
        base_url="https://example.test/v1",
        api_key="key",
        model="model",
    )

    async def fake_post_json(*, payload):
        assert payload["tool_choice"] == "auto"
        assert payload["tools"][0]["function"]["name"] == "knowledge_search"
        return {
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call-1",
                                "type": "function",
                                "function": {"name": "knowledge_search", "arguments": '{"query":"JVM"}'},
                            }
                        ],
                    },
                }
            ]
        }

    monkeypatch.setattr(provider, "_post_json", fake_post_json)
    turn = await provider.complete(
        [AgentMessage(role="user", content="JVM")],
        tools=[ToolSpec(name="knowledge_search", description="检索", parameters={"type": "object", "properties": {}})],
    )

    assert turn.finish_reason == "tool_calls"
    assert turn.tool_calls[0].name == "knowledge_search"
    assert turn.tool_calls[0].arguments == {"query": "JVM"}

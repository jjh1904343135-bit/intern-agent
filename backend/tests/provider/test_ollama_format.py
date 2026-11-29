"""Ollama 约束解码：只有显式声明完整字段（additionalProperties=false）的 schema 才透传。"""

from app.agent_runtime.providers.ollama_provider import ollama_format


def test_partial_schema_falls_back_to_plain_json_so_undeclared_fields_are_not_dropped():
    # 回归：只声明 explanation 时，约束解码会让下游需要的 matched_skills 等字段永远不生成
    partial = {"type": "object", "properties": {"explanation": {"type": "string"}}, "required": ["explanation"]}
    assert ollama_format(partial) == "json"


def test_closed_schema_is_passed_through_for_strict_decoding():
    closed = {"type": "object", "additionalProperties": False, "properties": {"a": {"type": "string"}}, "required": ["a"]}
    assert ollama_format(closed) is closed


def test_open_schema_contract_is_injected_into_system_prompt():
    # 回归：format="json" 时模型不知道哪些字段必填，简历优化漏字段导致 invalid_structured_response
    from app.agent_runtime.contracts import AgentMessage
    from app.agent_runtime.providers.ollama_provider import OllamaProvider

    provider = OllamaProvider(base_url="http://x", model="m")
    schema = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a", "b"]}
    payload = provider._payload([AgentMessage(role="system", content="sys"), AgentMessage(role="user", content="u")], tools=None, response_schema=schema, stream=False, kwargs={})
    assert payload["format"] == "json"
    assert "必须包含字段：a, b" in payload["messages"][0]["content"]

    closed = {**schema, "additionalProperties": False}
    payload = provider._payload([AgentMessage(role="system", content="sys")], tools=None, response_schema=closed, stream=False, kwargs={})
    assert payload["format"] is closed and payload["messages"][0]["content"] == "sys"

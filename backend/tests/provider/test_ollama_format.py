"""Ollama 约束解码：只有显式声明完整字段（additionalProperties=false）的 schema 才透传。"""

from app.agent_runtime.providers.ollama_provider import ollama_format


def test_partial_schema_falls_back_to_plain_json_so_undeclared_fields_are_not_dropped():
    # 回归：只声明 explanation 时，约束解码会让下游需要的 matched_skills 等字段永远不生成
    partial = {"type": "object", "properties": {"explanation": {"type": "string"}}, "required": ["explanation"]}
    assert ollama_format(partial) == "json"


def test_closed_schema_is_passed_through_for_strict_decoding():
    closed = {"type": "object", "additionalProperties": False, "properties": {"a": {"type": "string"}}, "required": ["a"]}
    assert ollama_format(closed) is closed

"""MCP Server 协议级测试：用官方 MCP 客户端以 stdio 子进程方式连接，走完整握手。"""

from __future__ import annotations

import json
import os
import sys
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from app.main import app
from app.mcp_server import exposed_definitions, to_mcp_tool

BACKEND = Path(__file__).resolve().parents[2]


def test_high_risk_tools_are_not_exposed_and_annotations_are_set():
    names = {definition.name for definition in exposed_definitions()}
    assert "update_application_status" not in names  # 需要审批的写工具不能绕过应用内审批
    assert {"job_search", "knowledge_search", "remember_fact", "save_job"} <= names

    tools = {definition.name: to_mcp_tool(definition) for definition in exposed_definitions()}
    assert tools["job_search"].annotations.readOnlyHint is True
    assert tools["save_job"].annotations.readOnlyHint is False
    assert tools["remember_fact"].annotations.idempotentHint is True
    assert tools["knowledge_search"].inputSchema["required"] == ["query"]


@pytest.fixture()
def mcp_user_email():
    email = f"mcp-{uuid.uuid4().hex[:8]}@example.com"
    resp = TestClient(app).post("/api/v1/auth/register", json={"email": email, "password": "Test1234!", "name": "MCP"})
    assert resp.status_code == 201
    return email


@pytest.mark.asyncio
async def test_stdio_handshake_list_and_call_tools(mcp_user_email):
    env = {**os.environ, "QINGCHENG_MCP_USER_EMAIL": mcp_user_email, "PYTHONPATH": str(BACKEND), "LOG_JSON": "false"}
    params = StdioServerParameters(command=sys.executable, args=["-m", "app.mcp_server"], env=env, cwd=str(BACKEND))

    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            assert init.serverInfo.name == "qingcheng-ai"

            listed = await session.list_tools()
            names = {tool.name for tool in listed.tools}
            assert "job_search" in names and "update_application_status" not in names

            # 写工具：记住一条事实，再用读工具确认（同一套 ChatToolSet 实现）
            saved = await session.call_tool("remember_fact", {"key": "target_city", "fact": "期望在上海工作", "category": "preference"})
            assert json.loads(saved.content[0].text)["ok"] is True

            # MCP SDK 先按 inputSchema 做协议层校验（additionalProperties=false / required），
            # 非法参数不会进入工具实现；协议层漏掉的约束再由 Runtime 同款校验兜底。
            bad = await session.call_tool("knowledge_search", {"q": "jvm"})
            assert bad.isError is True
            assert "query" in bad.content[0].text

            hidden = await session.call_tool("update_application_status", {"application_id": "x", "status": "closed"})
            assert json.loads(hidden.content[0].text)["error"] == "tool_not_exposed_via_mcp"

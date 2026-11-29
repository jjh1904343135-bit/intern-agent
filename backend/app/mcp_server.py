"""青程 AI 的 MCP Server：把 Agent 工具注册表以 Model Context Protocol 暴露给外部客户端。

Claude Desktop / Cursor / 任意 MCP 客户端接入后，可以直接使用“青程”的岗位检索、简历画像、
投递清单、知识库、长期记忆、定时任务等能力。

设计要点：
- **单一事实来源**：工具名、描述、JSON Schema 直接来自 ``RUNTIME_TOOL_DEFINITIONS``，执行走同一个
  ``ChatToolSet``——聊天 Agent 与 MCP 客户端调用的是完全相同的工具实现，没有第二套定义。
- **权限分级**：只读工具 + 低风险写工具对外暴露，并带上 MCP ToolAnnotations（readOnlyHint /
  destructiveHint / idempotentHint），客户端据此决定是否弹确认；``requires_approval`` 的高风险写工具
  **不通过 MCP 暴露**，避免绕过本应用内的人工审批流程。
- **用户身份**：stdio 模式代表一个本地用户（``QINGCHENG_MCP_USER_EMAIL``）；
  HTTP 模式（挂载在 FastAPI ``/mcp``）用请求头里的 JWT 解析用户。

运行：
    python -m app.mcp_server                    # stdio，供 Claude Desktop 配置
    mcp dev backend/app/mcp_server.py           # MCP Inspector 调试
"""

from __future__ import annotations

import contextvars
import json
import os
from typing import Any

import anyio
import mcp.types as types
from mcp.server.lowlevel import Server

from app.agent_runtime.contracts import ToolCall
from app.agent_runtime.runtime import AgentRuntime
from app.agent_runtime.tools import CHAT_AGENT_TOOLS, ToolDefinition, tool_definition, tool_specs_for_names
from app.core.database import session_local

# 工具实现依赖 numpy/fastembed 等 C 扩展。必须在事件循环与 stdio 启动前导入：
# 在 Windows 上首个请求时于事件循环内懒加载 numpy 会与 stdio 读写线程死锁（实测）。
from app.features.chat.tools import ChatToolSet  # noqa: E402

SERVER_NAME = "qingcheng-ai"
current_user_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("mcp_user_id", default=None)


def exposed_definitions() -> list[ToolDefinition]:
    """MCP 暴露的工具：聊天 Agent 工具集中，排除需要人工审批的高风险写工具。"""
    result = []
    for name in CHAT_AGENT_TOOLS:
        definition = tool_definition(name)
        if definition is None or not definition.enabled or definition.requires_approval:
            continue
        result.append(definition)
    return result


def to_mcp_tool(definition: ToolDefinition) -> types.Tool:
    read_only = definition.access_level == "read"
    return types.Tool(
        name=definition.name,
        title=definition.description.split("。")[0][:40] if definition.description else definition.name,
        description=definition.description or definition.name,
        inputSchema=definition.input_schema,
        annotations=types.ToolAnnotations(
            readOnlyHint=read_only,
            destructiveHint=False,
            # remember_fact 按 key upsert，重复调用结果一致
            idempotentHint=read_only or definition.name == "remember_fact",
            openWorldHint=definition.name in {"news_search", "job_search"},
        ),
    )


def build_server() -> Server:
    server: Server = Server(
        SERVER_NAME,
        version="0.2.0",
        instructions="青程 AI 求职助手的工具集：岗位检索、简历画像、投递清单、技术知识库、长期记忆与定时提醒。",
    )

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [to_mcp_tool(definition) for definition in exposed_definitions()]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any]) -> list[types.TextContent]:
        payload = await execute_tool(name, arguments or {})
        return [types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, default=str))]

    return server


async def execute_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    allowed = {definition.name: definition for definition in exposed_definitions()}
    definition = allowed.get(name)
    if definition is None:
        return {"ok": False, "error": "tool_not_exposed_via_mcp"}
    user_id = current_user_id.get()
    if not user_id:
        return {"ok": False, "error": "unauthenticated"}

    # 与 Agent Runtime 使用同一套参数校验，MCP 客户端传错参数会拿到同样的可操作错误。
    spec = tool_specs_for_names([name])[0]
    error = AgentRuntime._validate_tool_call(tool=spec, call=ToolCall(id="mcp", name=name, arguments=arguments), allow_write=True)
    if error:
        return AgentRuntime._describe_validation_error(spec, ToolCall(id="mcp", name=name, arguments=arguments), error)

    def _session():
        return session_local()

    db = await anyio.to_thread.run_sync(_session)
    try:
        result = await ChatToolSet(db=db).run_async(
            user_id=user_id,
            intent="mcp",
            message=json.dumps(arguments, ensure_ascii=False),
            tools=[name],
            tool_args={name: arguments},
            channel="mcp",
            allow_write=definition.access_level == "write",
        )
    finally:
        db.close()
    return result.get(name) or {"ok": False, "error": "tool_returned_no_result"}


def resolve_user_id_by_email(email: str) -> str | None:
    from app.features.auth.repository import UserRepository

    with session_local() as db:
        user = UserRepository(db).get_by_email(email.strip().lower())
        return str(user.id) if user else None


async def run_stdio() -> None:
    from mcp.server.stdio import stdio_server

    email = os.environ.get("QINGCHENG_MCP_USER_EMAIL", "")
    user_id = await anyio.to_thread.run_sync(resolve_user_id_by_email, email) if email else None
    if not user_id:
        raise SystemExit("Set QINGCHENG_MCP_USER_EMAIL to an existing user's email before starting the MCP server.")
    current_user_id.set(user_id)
    server = build_server()
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    anyio.run(run_stdio)

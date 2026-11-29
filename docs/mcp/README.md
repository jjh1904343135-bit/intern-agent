# 青程 AI · MCP Server

把青程 AI 的工具（岗位检索、简历画像、投递清单、知识库、长期记忆、定时提醒）以
[Model Context Protocol](https://modelcontextprotocol.io) 暴露给 Claude Desktop、Cursor 等 MCP 客户端。

## 设计

- **单一事实来源**：工具名、描述和 JSON Schema 都来自 `RUNTIME_TOOL_DEFINITIONS`。执行走同一个
  `ChatToolSet`，所以聊天 Agent 和 MCP 客户端调用的是同一份实现。
- **权限分级**：MCP 只暴露只读工具和低风险写工具，并附带 `readOnlyHint` / `idempotentHint` 等
  ToolAnnotations。需要审批的高风险写工具（如 `update_application_status`）不通过 MCP 暴露，
  这样外部客户端无法绕过应用内的人工审批。
- **双层校验**：MCP SDK 先按 inputSchema 做协议层校验，工具实现里再复用 Agent Runtime 的参数校验。

## 在 Claude Desktop 中使用

`claude_desktop_config.json`：

```json
{
  "mcpServers": {
    "qingcheng-ai": {
      "command": "D:/codex/intern-agent/.venv/Scripts/python.exe",
      "args": ["-m", "app.mcp_server"],
      "cwd": "D:/codex/intern-agent/backend",
      "env": {
        "QINGCHENG_MCP_USER_EMAIL": "you@example.com",
        "DATABASE_URL": "postgresql+psycopg2://intern:intern123@localhost:5432/internagent",
        "QDRANT_URL": "http://localhost:6333",
        "REDIS_URL": "redis://localhost:6379/0"
      }
    }
  }
}
```

调试：`npx @modelcontextprotocol/inspector python -m app.mcp_server`

## 踩坑记录

Windows 下，如果首个 `tools/call` 在事件循环里懒加载 numpy/fastembed，会和 stdio 读写线程死锁，
请求一直挂起。解决办法是在模块顶层、事件循环启动前完成重型导入（见 `app/mcp_server.py`）。

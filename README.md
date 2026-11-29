# 青程 AI（InternAgent）

青程 AI 是一个面向求职场景的全栈项目，包含聊天助手、简历解析与优化、岗位搜索、投递管理、模拟面试、知识库 RAG（检索增强生成）、长期记忆、定时任务和 Telegram 通知。

后端重点不是堆叠“Agent”名称，而是实现一套可约束、可追踪、可评测的统一 Agent Runtime（Agent 运行时）。聊天模型能够自主调用只读工具；所有写数据库和外部发送操作仍由显式 API 或确定性服务控制。

> **架构与设计决策**：见 [docs/architecture/README.md](docs/architecture/README.md)（问题 → 方案 → 实测证据）。

## 主要功能

- AI 求职聊天：岗位、简历、投递、技术知识和职业建议。
- 简历：PDF/DOCX 解析、评分、岗位定向优化和面试交接数据。
- 岗位与投递：公开岗位检索、匹配解释、收藏与状态跟踪。
- 模拟面试：岗位 × 简历题目计划、动态追问、难度调整和证据化报告。
- RAG：技术知识检索、查询改写、重排、引用和反思审核。
- 记忆：PostgreSQL 会话与长期事实、数据库派生 Markdown 快照和 Dream（记忆整理）历史。
- 主动能力：自然语言定时任务、任务收件箱和 Telegram 通知。
- Agent 审计：`agent_runs` 与 `agent_steps` 保存安全运行摘要。

## 技术栈

- 后端：FastAPI、SQLAlchemy、PostgreSQL、Alembic、Qdrant。
- 前端：Next.js、React、TypeScript、Tailwind CSS。
- 模型：OpenAI 兼容接口、Qwen、Claude/Ollama 兼容接口和 Mock Provider（模拟模型供应器）。
- 测试：pytest、Vitest、Agent/RAG 离线评测。

## 快速启动

复制环境变量：

```powershell
Copy-Item .env.example .env
```

按需填写模型和外部服务密钥，然后启动：

```powershell
docker compose up -d --build
```

常用地址：

- 前端：`http://localhost:3000`
- 后端健康检查：`http://localhost:8000/health`
- API 文档：`http://localhost:8000/docs`

停止服务：

```powershell
docker compose down
```

## 数据库迁移

```powershell
docker compose exec api alembic upgrade head
```

运行记录迁移为 `20260712_01_add_agent_runtime_trace`；结构和记忆澄清迁移为 `20260821_01_clarify_runtime_and_memory`。

## 验证命令

后端：

```powershell
cd backend
python -m compileall -q app
pytest -q
```

前端：

```powershell
cd frontend
npm test
npm run build
```

Agent 与 RAG 评测：

```powershell
# 模型在环 Agent 评测（真实模型跑完整链路，按轨迹判分）
docker compose exec api python -m evals.agent.run_live_agent_eval --provider ollama
# 离线契约评测（不调用模型）
docker compose exec api python -m evals.agent.run_agent_eval
# RAG 检索消融
docker compose exec api python -m evals.rag.eval_knowledge_rag --ablation
```

当前结果：qwen3.8:27b 在 18 条 Agent 用例上 100% 通过（v1 为 78%），见 [docs/evaluation/live-agent-eval-qwen3.8-27b.md](docs/evaluation/live-agent-eval-qwen3.8-27b.md)。

RAG 评测前必须配置 Embedding Provider（向量模型供应器）并导入知识库；否则只能验证 PostgreSQL 关键词检索，不能代表完整混合检索效果。

## 项目目录

```text
backend/app/
  core/            配置、数据库、鉴权、错误/日志/限流中间件
  jobs/            arq 异步任务与 cron
  agent_runtime/   唯一模型执行、工具循环、Provider 和 Trace
  features/        按 chat/resumes/interviews/... 组织的业务纵向切片
  integrations/    Embedding、Qdrant、岗位源和文档解析适配器
  prompts/         YAML Prompt 模板
  commands/        导入、索引和初始化命令
frontend/         Next.js 前端
skills/           Runtime 工具契约与诊断脚本
docs/             架构说明、评测报告、MCP 接入、学习文档
```

## 学习文档

1. [后端 Agent 学习入口](docs/backend-agent-system/README.md)
2. [统一运行时与工具调用](docs/backend-agent-system/01-runtime-and-tool-calling.md)
3. [按功能理解 Agent 工作流](docs/backend-agent-system/02-functional-agent-workflows.md)
4. [记忆、RAG、安全与评测](docs/backend-agent-system/03-memory-rag-safety-and-evaluation.md)
5. [记忆系统实现详解](docs/backend-agent-system/04-memory-system-deep-dive.md)

保留的生成型报告：

- [Agent / RAG 评测报告](docs/evaluation/agent-rag-eval-report.md)
- [面试 Agent 场景报告](docs/evaluation/interview-agent-story.md)

## 本地模型与 MCP

- 主力模型：本地 Ollama（`LLM_PROVIDER=ollama`，`OLLAMA_BASE_URL`，`OLLAMA_MODEL=qwen3.8:27b`），原生 function calling + 流式。
- Worker：`arq app.jobs.worker.WorkerSettings`（compose 中的 `worker` 服务）。
- MCP：`python -m app.mcp_server`，接入 Claude Desktop 见 [docs/mcp/README.md](docs/mcp/README.md)。
- 可观测：`docker compose -f docker-compose.yml -f docker-compose.observability.yml up -d` 启动 Langfuse。

## 安全边界

- 写操作分级：低风险（提醒、收藏、记忆）直接执行；高风险（修改投递状态）必须用户审批后从断点恢复执行。
- 输出护栏拦截“声称完成了实际没做的操作”与“无数据时编造岗位”。
- 不自动向外部招聘平台投递。
- 不绕过登录、验证码或反爬机制。
- 检索内容按不可信参考材料处理。
- 运行记录不保存完整 Prompt、简历、JD、密钥或隐藏推理。

开发约定见 [CONTRIBUTING.md](CONTRIBUTING.md)。

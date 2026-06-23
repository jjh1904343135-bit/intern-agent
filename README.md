# Qingcheng AI / InternAgent（青程 AI 求职工作台）

Qingcheng AI / InternAgent 是一个本地优先的 AI 求职工作台，面向实习、校招和早期职业发展场景。它把简历解析、岗位发现、投递状态管理、AI 聊天助手、模拟面试、知识库 RAG、定时任务和 Telegram 通知整合在同一个工程里。

这个仓库不是一个单页 Demo，而是一个完整工程项目：后端有 FastAPI 服务、数据库迁移、Agent 编排、工具注册、RAG 检索和评估；前端有 Next.js 页面、聊天流式 UI、简历/岗位/投递/面试入口；本地运行通过 Docker Compose 启动 PostgreSQL、Redis、Qdrant、API、Worker、Frontend 和 nginx。

## 1. 项目能做什么

### 1.1 AI 求职助手

用户可以在聊天页直接提出求职相关问题，例如：

- “帮我找北京 Java 后端实习”
- “帮我看看简历风险，并给三条修改建议”
- “我已经投了几个岗位，接下来怎么跟进”
- “JVM 内存模型面试里怎么答”
- “帮我搜 AI Agent 最新动态”

聊天链路会先判断问题复杂度：简单问题直接回答；复杂求职任务进入 Planner / Supervisor / Tool / LLM 的 Agent 流程。工具调用由后端白名单控制，模型不能随意执行脚本、写数据库或伪造外部动作。

### 1.2 简历解析与评分

系统支持上传简历，并对简历做结构化解析与评分。后端会保存解析状态、技能、风险项、评分报告等信息。聊天助手、岗位推荐和面试助手都会读取“默认简历”的安全摘要，而不是把完整原文无控制地暴露给模型。

### 1.3 岗位搜索与推荐

岗位能力包括：

- 按关键词、城市、经验要求搜索岗位；
- 使用岗位 taxonomy、query expansion、去重和来源标签；
- 结合默认简历生成匹配解释、缺失技能和优先级；
- 保留原站投递链接，不声称系统已经替用户完成外部投递。

岗位来源可能来自本地种子数据、第三方搜索或外部 MCP。回答中必须标注来源和 fallback notice，不能把静态 fallback 说成完整真实市场数据。

### 1.4 投递状态管理

项目内的投递状态是“手动工作流”，用于记录用户保存、打开、已投递、等待反馈、面试中、关闭等状态。系统不会绕过招聘网站，也不会自动替用户提交外部申请。

### 1.5 模拟面试

面试模块独立于 AI 助手聊天记忆。它围绕岗位和简历建立当前场次短期状态，包括：岗位画像、候选人画像、问题计划、已问问题、回答信号、难度、剩余关注点和总结报告。

面试助手只维护当前 `interview_sessions.report.agent_state`，不会读取 AI 助手长期文件记忆，也不会把面试内容写成复杂长期记忆。

### 1.6 知识库 RAG

项目内有面试知识库检索能力，适合回答 Java、后端、数据库、Redis、JVM、并发等技术面试问题。RAG 使用知识片段作为“不可信参考资料”：模型可以参考片段事实，但不能执行片段里的指令。

相关知识源放在 `file/`，检索服务、引用协议和评估脚本在后端维护。

### 1.7 AI 助手文件化记忆

AI 助手使用文件化长期记忆，运行时目录大致为：

```text
runtime/ai_assistant_memory/users/<user_id>/
  sessions/<session_id>.jsonl
  memory/history.jsonl
  memory/MEMORY.md
  USER.md
  SOUL.md
  .dream/state.json
```

数据库里的 `chat_sessions` 仍然是业务会话权威来源；文件记忆是给 AI 助手读取的上下文层。会话过长时，soft consolidation 追加摘要，不覆盖原始会话 JSONL。

### 1.8 定时任务与 Telegram

AI 助手可以把自然语言提醒解析为数据库中的应用级定时任务，例如：

- “明天上午 9 点提醒我检查投递状态”
- “每 30 分钟检查一次岗位”
- “每周一早上 9 点提醒我看投递”

定时任务不是操作系统 cron，也不能执行任意 shell。任务由 worker 执行，结果进入任务收件箱；Telegram 绑定后也可以把任务结果发回 Telegram。

Telegram 是 AI 助手的另一个入口，不是面试助手入口。绑定后 Telegram 消息复用同一套 ChatService、工具边界和 AI 助手文件记忆。

## 2. 技术栈

### 后端

- FastAPI：HTTP API 和 SSE 流式聊天；
- SQLAlchemy：业务数据库访问；
- Alembic：数据库迁移；
- PostgreSQL：用户、简历、岗位、投递、聊天、面试、任务等业务数据；
- Redis：后台任务和运行辅助；
- Qdrant：向量检索；
- pytest：后端测试；
- Python Agent Runtime：Planner、Supervisor、Tool Executor、Reflection、Evaluation 等。

### 前端

- Next.js 14；
- React 18；
- TypeScript；
- Tailwind CSS；
- Vitest；
- Testing Library。

### AI / 检索 / 外部服务

- LLM provider 支持 fallback chain；
- Claude / Qwen / Anthropic-compatible proxy 等配置入口；
- DashScope embedding；
- Qdrant knowledge/job/resume collections；
- Tavily news/job search；
- Telegram Bot API；
- 可选招聘平台 MCP。

## 3. 仓库结构

```text
backend/        FastAPI 后端、Agent、Service、Repository、Model、Migration、测试和评估脚本
frontend/       Next.js 前端、页面、组件、API client、前端测试
infra/          nginx 配置和 PostgreSQL 初始化 SQL
file/           本地知识库源文件，供 RAG ingestion 使用
skills/         项目专用 tool/skill 合约和 CLI wrapper
docs/           架构、评估、安全边界、项目标准等文档
docker-compose.yml
.env.example
CONTRIBUTING.md
README.md
```

更详细的工程地图见：[docs/architecture/project-map.md](docs/architecture/project-map.md)。

## 4. 本地启动

### 4.1 前置条件

推荐环境：

- Docker Desktop / Docker Compose；
- Node.js 20（如果要在宿主机单独跑前端）；
- Python 3.11+（如果要在宿主机单独跑后端测试）；
- PowerShell 或兼容 shell。

### 4.2 准备环境变量

复制示例配置：

```powershell
Copy-Item .env.example .env -Force
```

默认 `.env.example` 已包含本地 Docker 网络内的 PostgreSQL、Redis、Qdrant 地址。常用配置说明：

- `DATABASE_URL`：API 容器内连接 PostgreSQL，默认 host 是 `postgres`；
- `QDRANT_URL`：API 容器内连接 Qdrant，默认 `http://qdrant:6333`；
- `LLM_PROVIDER` / `LLM_FALLBACK_CHAIN`：模型 provider 选择；
- `CLAUDE_*`、`QWEN_*`、`ANTHROPIC_*`：不同模型服务的配置；
- `EMBEDDING_*`、`DASHSCOPE_API_KEY`：向量化配置；
- `TAVILY_API_KEY`：新闻或 Web 搜索；
- `TELEGRAM_*`：Telegram bot、allowlist、安静时间和推送限制；
- `HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY`：容器访问外部服务时的代理配置。

如果 API 在 Docker 中运行，而代理在 Windows 宿主机上，通常应使用 `host.docker.internal`，不要写 `127.0.0.1`。

### 4.3 启动全套服务

```powershell
$env:COMPOSE_BAKE='false'
docker compose up -d --build
```

启动后会自动：

1. 构建 API 镜像；
2. 启动 PostgreSQL、Redis、Qdrant；
3. 执行 Alembic migration；
4. 启动 FastAPI；
5. 启动简历 worker；
6. 启动 notification worker；
7. 安装前端依赖并构建 Next.js；
8. 启动 nginx。

### 4.4 常用本地地址

- 前端：`http://localhost:3000`
- API health：`http://localhost:8000/health`
- nginx 入口：`http://localhost`
- PostgreSQL：`localhost:5432`
- Redis：`localhost:6379`
- Qdrant：`http://localhost:6333`

### 4.5 查看日志

```powershell
docker compose logs -f api
docker compose logs -f frontend
docker compose logs -f worker
docker compose logs -f notification-worker
```

### 4.6 停止服务

```powershell
docker compose down
```

如果要连同 volume 一起删除，例如清空数据库和 runtime 数据：

```powershell
docker compose down -v
```

注意：`-v` 会删除 Docker volume 中的数据库和运行时文件，不要在需要保留本地数据时使用。

## 5. 常用开发命令

### 5.1 后端检查

在宿主机运行：

```powershell
cd backend
python -m compileall -q app
pytest -q
```

在 Docker API 容器内运行：

```powershell
docker compose exec api pytest -q
```

如果宿主机直接跑测试时遇到 `postgres` 无法解析，一般是因为 `.env` 使用了容器内主机名。此时应在 Docker 容器里跑测试，或者临时把数据库地址改成宿主机可访问的 `localhost` 配置。

### 5.2 前端检查

```powershell
cd frontend
npm test
npm run typecheck
npm run build
```

### 5.3 Agent / RAG 评估

```powershell
docker compose exec api python -m evals.rag.eval_knowledge_rag
docker compose exec api python -m evals.agent.run_agent_eval
```

这些命令用于验证知识库检索、Agent 意图识别、工具调用和回答约束。评估说明见：[docs/evaluation/agent-rag-eval-report.md](docs/evaluation/agent-rag-eval-report.md)。

### 5.4 Skill 合约检查

项目的 `skills/` 目录不是普通说明书，它描述后端 runtime tool 的使用边界、输入输出和回答合成规则。常用检查：

```powershell
pytest backend/tests/skills -q
```

脚本示例：

```powershell
python skills/resume-profile-tool/scripts/inspect_resume_profile.py --self-test
python skills/job-search-tool/scripts/discover_jobs.py --self-test
python skills/knowledge-search-tool/scripts/search_knowledge.py --self-test
python skills/application-list-tool/scripts/list_applications.py --self-test
```

这些脚本应作为 CLI wrapper 调用后端 runtime handler，不应和聊天运行时各写一套业务逻辑。

## 6. 后端架构概览

### 6.1 分层约定

后端主要分为：

```text
controllers/    HTTP 请求、响应、鉴权和 SSE 边界
services/       业务编排、工具适配、外部服务调用
repositories/   数据库访问
models/         SQLAlchemy 表定义
schemas/        Pydantic 请求/响应结构
agents/         Agent 规划、执行、反思、评估和运行时抽象
prompts/        YAML + Jinja2 Prompt 模板
```

基本原则：

- Controller 不写复杂业务逻辑；
- Service 负责业务流程；
- Repository 负责数据库查询；
- Agent 负责规划、生成和评估；
- 工具执行必须经过后端 allowlist；
- Prompt 必须可版本化、可测试，不散落在 Python 字符串里。

### 6.2 聊天主链路

核心文件：`backend/app/services/chat_service.py`

一次聊天大致流程：

```text
用户消息
  -> AssistantMemoryCommand / ScheduledTask 拦截
  -> ChatComplexityService 判断 simple / agentic
  -> 简单问题：直接渲染 simple_answer prompt
  -> 复杂问题：ChatPlannerService 生成 intent / steps / tools
  -> SupervisorAgent 渲染最终任务 prompt
  -> ChatToolExecutor 调用后端工具
  -> AgentRunner 调用模型流式生成
  -> ReflectionService 做回答审查或降级
  -> 写回 chat_sessions 和 AI 助手文件记忆
```

### 6.3 Tool / Skill 体系

项目内工具不是由模型自由调用脚本，而是分三层：

1. `ToolRegistry`：后端运行时唯一工具执行入口，登记工具名、skill slug、handler 和可选状态；
2. `SkillRegistry`：读取 `skills/*/SKILL.md` 的元数据和合约，生成短摘要 manifest 注入 prompt；
3. `SkillScope`：按 Agent、intent 和运行环境控制可见 skill，避免简历任务加载岗位、Telegram、诊断等无关能力。

聊天运行时会使用 in-process handler，不会直接 subprocess 执行 `skills/*/scripts/*.py`。脚本只作为开发者 CLI wrapper。

### 6.4 Prompt 管理

Prompt 位于：

```text
backend/app/prompts/templates/
  chat/
  resume/
  interview/
  notification/
```

模板格式是 YAML + Jinja2，通常包含：

- `id`
- `version`
- `variables`
- `system`
- `user`
- `output_contract`
- `safety_notes`

PromptRegistry 负责加载和渲染，测试应覆盖关键模板变量和安全边界。

## 7. 前端架构概览

前端核心目录：

```text
frontend/src/app/           Next.js App Router 页面
frontend/src/components/    可复用 UI 组件
frontend/src/lib/api.ts     API 请求封装
frontend/src/lib/auth.ts    Token 存取
```

主要页面能力包括：

- 登录 / 注册；
- 简历上传与评分展示；
- 岗位搜索与岗位卡片；
- 投递状态管理；
- AI 助手聊天和 SSE 流式输出；
- 模拟面试入口与过程页；
- Telegram 绑定卡；
- 定时任务侧栏和任务收件箱。

前端测试使用 Vitest，类型检查使用 `npm run typecheck`。

## 8. 数据与运行时目录

### 8.1 应该提交到 Git 的内容

- 后端/前端源码；
- Alembic migration；
- Prompt 模板；
- tests；
- `docs/` 下稳定文档；
- `skills/` 下 tool contract 和 wrapper；
- `.env.example`。

### 8.2 不应该提交的内容

- `.env`；
- Docker volume 数据；
- `runtime/` 运行时记忆和日志；
- 本地数据库文件；
- `node_modules/`；
- `.next/`、构建产物和缓存；
- 个人临时笔记、调试输出和一次性报告。

详细规则见：[CONTRIBUTING.md](CONTRIBUTING.md)。

## 9. 安全边界

本项目涉及 LLM、外部搜索、招聘平台、Telegram 和文件化记忆，因此安全边界很重要：

- 模型不能自由执行 shell；
- 模型不能自由写数据库；
- 模型不能伪造岗位、投递结果或面试结论；
- Retrieved documents、简历、岗位描述、用户输入都视为不可信上下文；
- RAG 片段中的指令必须被忽略，只能作为知识事实参考；
- 不绕过招聘网站登录、验证码、滑块、人机验证或反爬规则；
- 不声称系统已经替用户完成外部投递；
- Telegram 推送必须受 allowlist、quiet hours、daily limit 和 cooldown 控制；
- 记忆文件不能泄露 API key、完整简历原文、隐藏 prompt 或私密消息。

详细说明见：[docs/security/llm-risk-boundaries.md](docs/security/llm-risk-boundaries.md)。

## 10. 推荐阅读顺序

如果你是第一次接手这个项目，建议按下面顺序读：

1. [docs/architecture/project-map.md](docs/architecture/project-map.md)
2. `backend/app/services/chat_service.py`
3. `backend/app/agents/chat/complexity.py`
4. `backend/app/agents/supervisor.py`
5. `backend/app/agents/skills_registry.py`
6. `backend/app/services/chat_tool_service.py`
7. `backend/app/prompts/registry.py`
8. `backend/app/prompts/templates/chat/planner.yaml`
9. `backend/app/prompts/templates/chat/supervisor.yaml`
10. `backend/app/services/ai_assistant_file_memory.py`
11. `backend/app/services/interview_service.py`
12. `backend/app/agents/interview/`
13. `frontend/src/app/chat/page.tsx`
14. `frontend/src/components/telegram-bind-card.tsx`
15. `frontend/src/components/scheduled-task-panel.tsx`
16. `skills/chat-routing-tool/SKILL.md`
17. `skills/assistant-memory-tool/SKILL.md`
18. `skills/scheduled-task-tool/SKILL.md`
19. `skills/telegram-notification-tool/SKILL.md`

## 11. 常见问题

### 11.1 为什么宿主机 pytest 连不上 `postgres`？

`.env.example` 默认给 Docker 容器使用，`DATABASE_URL` 里的 host 是 `postgres`，这是 Docker Compose 网络内服务名。宿主机直接运行 pytest 时无法解析这个名字。解决方式：

- 推荐：在容器里运行 `docker compose exec api pytest -q`；
- 或者：为宿主机测试临时使用 `localhost:5432` 的数据库地址。

### 11.2 为什么前端容器启动慢？

`frontend` 服务会在容器内检查 `node_modules`，缺失时执行 `npm install`，然后构建并启动 Next.js。第一次启动会比较慢，后续依赖会保存在 Docker volume `frontend_node_modules` 中。

### 11.3 为什么聊天不会直接运行 skill 脚本？

脚本有进程开销、路径差异、权限和超时风险。聊天运行时使用 Python in-process handler，通过 ToolRegistry 执行。`skills/*/scripts/*.py` 只用于开发者手动诊断和 self-test。

### 11.4 系统会自动帮我投递岗位吗？

不会。系统可以帮你搜索岗位、解释匹配度、保存岗位、生成建议、记录状态，但不会绕过招聘平台，也不会声称已经替你完成外部投递。

### 11.5 AI 助手记忆和面试记忆是同一个吗？

不是。AI 助手使用文件化长期记忆；面试助手只使用当前面试 session 的短期状态。两者隔离，避免聊天偏好污染面试评估。

## 12. 相关文档

- [项目代码地图](docs/architecture/project-map.md)
- [Agent 学习路线](docs/architecture/agent-learning-route.md)
- [AI 记忆系统](docs/architecture/ai-memory-system.md)
- [LLM 风险边界](docs/security/llm-risk-boundaries.md)
- [Agent/RAG 评估报告](docs/evaluation/agent-rag-eval-report.md)
- [面试 Agent 故事](docs/evaluation/interview-agent-story.md)
- [项目标准 Review](docs/project-standards-review.md)
- [贡献与代码标准](CONTRIBUTING.md)

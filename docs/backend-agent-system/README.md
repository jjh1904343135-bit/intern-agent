# InternAgent 后端与 Agent 学习总览

这篇文档先回答项目“为什么存在”，再给出可验证的学习路线。InternAgent 不是为了堆叠多个名字带 `Agent` 的类，而是把求职过程中的信息整理、岗位检索、简历分析、模拟面试、提醒与通知组织成一个可审计的后端系统。

配套文档：

1. [统一 Runtime（运行时）与工具调用](01-runtime-and-tool-calling.md)
2. [按功能理解工作流](02-functional-agent-workflows.md)
3. [记忆、RAG（检索增强生成）、安全与评测](03-memory-rag-safety-and-evaluation.md)
4. [记忆系统实现详解](04-memory-system-deep-dive.md)

## 1. 项目到底解决什么问题

普通聊天模型只能根据当前文本生成回答。求职助手还必须处理真实数据和长期流程：

- 读取用户已经上传的简历，而不是编造经历；
- 搜索真实岗位并保留来源；
- 查询投递记录并给出下一步；
- 从知识库取回技术证据；
- 维持一场面试的轮次、题目账本、难度和终止条件；
- 按规则创建定时任务，由 Worker（后台执行器）触发通知；
- 把每次模型、工具和规则步骤记录为真实 Trace（运行轨迹）。

所以项目的核心不是“聊天页面”，而是下面这个闭环：

```mermaid
flowchart LR
  U[用户目标] --> I[读取可信数据]
  I --> D[模型或规则决策]
  D --> A[只读查询或显式业务动作]
  A --> O[观察结果与状态更新]
  O --> E[可解释输出]
  E --> M[(会话 / 记忆 / Trace)]
  M --> U
```

## 2. 当前真实性结论

当前只有 `ChatAgent` 是 Autonomous Agent（自主智能体）。它具备完整的“决策—行动—观察—继续决策”循环：

```text
模型决策 -> ToolCall（工具调用） -> 后端校验与执行
         -> ToolObservation（工具观察） -> 回灌模型 -> 最终答案或继续调用
```

其他模型能力不再伪装成 Agent：

| 功能 | 正确分类 | 模型能做什么 | 模型不能做什么 |
| --- | --- | --- | --- |
| 聊天 | ChatAgent（聊天智能体） | 在授权集合中选择只读工具、参数和调用次数 | 写数据库业务数据、创建任务、发 Telegram、投递 |
| 面试 | Interview State Machine（面试状态机） | 输出受 Schema（结构约束）限制的回答评估 | 越过规则终止面试、直接改会话状态 |
| 简历解析/评分/优化 | Model Task（模型任务） | 单次输出结构化结果 | 自主循环、由聊天偷偷生成新报告 |
| 通知判断 | Model Task（模型任务） | 返回 `send/skip` 建议 | 绕过规则门禁或直接发送 |
| Reflection（反思） | Model Task（模型任务） | 返回 `pass/revise/block` 质量判断 | 执行业务副作用 |
| Telegram、Worker、Repository | Service / Executor（服务/执行器） | 确定性执行、重试、幂等、持久化 | 不属于 Agent |

判断一个组件是不是 Agent（智能体），不要看类名，要检查四件事：

1. 模型是否能决定下一动作；
2. 动作结果是否作为 Observation（观察）回到下一轮；
3. 是否存在明确权限、轮数、超时和终止条件；
4. 决策过程是否可以测试和审计。

`ChatPromptBuilder` 只渲染 Prompt（提示词），`NotificationDecisionTask` 只调用一次模型，`TelegramClient` 只发消息；它们都不是 Agent。

## 3. 后端目录为什么这样拆

```text
backend/app/
├── core/                 # 配置、数据库、鉴权、SSE 等全局基础能力
├── agent_runtime/        # 唯一模型执行协议、工具循环、Provider 和 Trace
├── features/             # chat/resumes/jobs/interviews/... 业务纵向切片
├── integrations/         # Embedding、Qdrant、岗位源、文档解析适配器
├── prompts/              # 按功能维护 Prompt 模板
└── commands/             # 导入、索引、初始化命令
```

旧结构按技术层横向分成 `controllers/services/repositories/models/agents/tools`。理解一次聊天需要在多个目录来回跳，而且“业务功能”和“基础设施”混在一起。新结构按业务纵向组织：例如聊天入口、请求模型、工作流、路由、工具、会话仓库都位于 `features/chat`，模型循环则只位于 `agent_runtime`。

固定依赖方向：

```mermaid
flowchart LR
  ROUTER[Router（接口）] --> WF[Workflow（工作流）]
  WF --> DOMAIN[Domain Service / Repository（领域服务 / 仓库）]
  WF --> RT[Agent Runtime（智能体运行时）]
  RT --> P[Provider（模型供应器）]
  RT --> X[Tool Executor（工具执行器）]
  X --> DOMAIN
  DOMAIN --> DB[(PostgreSQL)]
  DOMAIN --> INT[Integrations（外部适配器）]
```

`agent_runtime` 不导入 `features`。Runtime（运行时）只认识 `ToolSpec` 和异步执行函数，业务启动时才把工具处理器注入。这使 Runtime 可以单测，也避免基础设施反向依赖业务。

## 4. 一次聊天请求的真实路径

以“根据我的简历找北京 Python 实习”为例：

```mermaid
sequenceDiagram
  participant U as 用户
  participant R as ChatRouter（聊天接口）
  participant W as ChatWorkflow（聊天工作流）
  participant P as ChatRoutePolicy（确定性路由）
  participant A as ChatAgent（聊天智能体）
  participant M as Provider（模型供应器）
  participant T as ChatToolSet（聊天工具集）
  participant D as PostgreSQL / Qdrant

  U->>R: POST /api/v1/chat/stream
  R->>W: user_id + message + action
  W->>P: 判断意图与可见工具
  P-->>W: job_search + [resume_profile, job_search]
  W->>A: RuntimeRequest
  A->>M: messages + tools
  M-->>A: ToolCall(resume_profile, call-1)
  A->>T: 校验后顺序执行
  T->>D: 读取默认简历
  D-->>T: 简历摘要
  T-->>A: ToolObservation(call-1)
  A->>M: assistant tool_calls + tool message
  M-->>A: ToolCall(job_search, call-2)
  A->>T: 执行岗位搜索
  T-->>A: ToolObservation(call-2)
  A->>M: 工具观察
  M-->>A: final answer
  A-->>W: RuntimeResult
  W->>W: Reflection（反思）与响应构造
  W->>D: 保存会话并结束 Trace
  W-->>R: start / delta / end
```

这里没有 Complexity Model（复杂度模型）和 Planner Model（规划模型）。`ChatRoutePolicy` 是确定性代码，只缩小权限范围；具体工具和参数由 `ChatAgent` 的模型回合决定。

## 5. Payload（载荷）为什么容易混淆

`payload` 不是某个固定类，它只表示“跨当前边界传输的数据体”。本项目常见五种 Payload（载荷）：

| 边界 | Payload（载荷） | 校验位置 |
| --- | --- | --- |
| 前端 → Router | `message/session_id/action` | Pydantic API Model（接口模型） |
| Workflow → Runtime | `RuntimeRequest` | 数据类与 Runtime 模式检查 |
| Runtime → Provider | `messages/tools/response_schema` | Provider 协议转换 |
| Model → Runtime | `ModelTurn/ToolCall` | Provider 解析 + Runtime 二次校验 |
| 后端 → 前端 | SSE（服务器发送事件）中的 `start/delta/end` | `stream_event` 与前端类型 |

理解代码时，遇到 `payload/context/metadata/result` 应先问：发送方是谁、接收方是谁、结构由谁约束、是否包含敏感原文、失败由哪层负责。

## 6. 学习路线

### 阶段一：先懂普通后端

先阅读：

- [main.py](../../backend/app/main.py)：Router（接口）如何注册；
- [chat/router.py](../../backend/app/features/chat/router.py)：认证、请求校验和 SSE 返回；
- [chat/repository.py](../../backend/app/features/chat/repository.py)：会话如何持久化；
- [database.py](../../backend/app/core/database.py)：数据库 Session（会话）生命周期。

完成标准：能从 HTTP 请求追踪到 PostgreSQL，不借助任何 Agent 术语。

### 阶段二：理解统一 Model Task（模型任务）

阅读 [contracts.py](../../backend/app/agent_runtime/contracts.py) 与 [runtime.py](../../backend/app/agent_runtime/runtime.py) 的 `model_task` 模式，再跟踪简历评分或通知判断。

完成标准：能解释为什么单次模型调用也要通过 Runtime——统一 Provider、Schema、错误码与 Trace，而不是为了把它叫 Agent。

### 阶段三：理解真正的 Agent Loop（智能体循环）

按以下断点顺序调试：

```text
ChatWorkflow.stream_events
-> ChatRoutePolicy.route
-> ChatAgent.execute
-> AgentRuntime.execute
-> provider.complete
-> ChatToolSet.run_async
-> ToolObservation
-> provider.complete
```

完成标准：能解释 `call_id` 为什么比工具名更适合作为一次调用身份，以及 Observation（观察）如何进入第二轮 messages。

### 阶段四：对比状态机与自主循环

阅读 [interviews/engine.py](../../backend/app/features/interviews/engine.py) 与 [interviews/workflow.py](../../backend/app/features/interviews/workflow.py)。

完成标准：能说明“模型评估回答”和“代码决定合法状态迁移”的边界，理解统一 Runtime 不代表所有功能都使用自由 ReAct（推理与行动循环）。

### 阶段五：理解记忆与 RAG（检索增强生成）

阅读 `assistant_memories`、`chat_sessions`、`MemorySnapshotExporter`、`KnowledgeRagService` 和引用协议。

完成标准：能区分数据库事实、Markdown 派生快照、向量索引、检索命中、引用和最终答案。

### 阶段六：用测试验证理解

```powershell
cd backend
pytest tests/agents/test_unified_agent_runtime.py -q
pytest tests/provider -q
pytest tests/chat/test_chat_stream.py -q
pytest tests/quality -q
```

不要只运行真实模型。测试里的可回放 Provider（供应器）能精确展示每一轮 ToolCall（工具调用）和 Observation（观察），更适合学习协议。

## 7. 当前仍存在的问题

- SSE（服务器发送事件）仍是完整结果生成后的字符分块，不是 Token Streaming（词元级流式生成）。
- Runtime（运行时）顺序执行工具，尚未支持安全的并行扇出；这是为了避免共享 SQLAlchemy Session（数据库会话）并发。
- JSON Schema（JSON 结构约束）的本地校验覆盖常用类型，不是完整标准实现。
- Trace（运行轨迹）保存安全摘要，不保存完整 Prompt、简历、职位描述或隐藏推理，因此适合审计，不等于可重放全部模型思考。
- RAG（检索增强生成）质量取决于知识库覆盖与 Embedding（向量嵌入）索引；代码可用不代表每个问题都有足够证据。
- `datetime.utcnow()` 与 Qdrant `search()` 仍有弃用警告，后续应迁移到时区感知时间和 `query_points()`。
- 项目是单体应用内的 Agent Runtime（智能体运行时），不是分布式多智能体消息系统；当前功能没有需要 Agent 间自由通信的场景。

## 8. 最重要的设计原则

1. 模型负责不确定判断，代码负责权限、状态与副作用。
2. 只有真实发生的模型、工具和必要规则步骤才能进入 Runtime Trace（运行轨迹）。
3. Agent（智能体）之间目前没有隐式通信；功能间通过数据库状态或显式 Handoff（交接数据）通信。
4. PostgreSQL 是长期记忆的事实来源；Markdown 是可检索的派生语义视图，Git 记录其版本。
5. 保留产品能力不等于保留所有旧抽象。删除重复 Planner（规划器）、复杂度判断和虚构 Agent 链，反而让每个功能的责任更清楚。

# 02. 功能工作流：聊天、面试、简历、任务与通知

统一 Runtime（运行时）不等于所有功能都变成自由 Agent（智能体）。这一篇按产品功能解释：入口是什么、模型节点在哪里、确定性节点在哪里、数据如何落库、功能之间如何交接。

## 1. 总体功能地图

```mermaid
flowchart TB
  UI[Web 前端] --> API[FastAPI Router（接口）]
  TG[Telegram] --> TGB[TelegramBridge（桥接服务）]
  TGB --> CHAT
  API --> CHAT[ChatWorkflow（聊天工作流）]
  API --> RESUME[ResumeWorkflow（简历工作流）]
  API --> JOBS[JobService（岗位服务）]
  API --> APP[ApplicationService（投递服务）]
  API --> INTERVIEW[InterviewWorkflow（面试工作流）]
  API --> TASK[ScheduledTaskService（定时任务服务）]

  CHAT --> AGENT[ChatAgent（唯一自主智能体）]
  AGENT --> RT[AgentRuntime（智能体运行时）]
  RESUME --> RT
  INTERVIEW --> RT
  TASK --> WORKER[ScheduledTaskWorker（任务执行器）]
  WORKER --> NOTIFY[NotificationDecisionTask（通知判断任务）]
  NOTIFY --> SEND[TelegramClient（发送器）]

  CHAT --> DB[(PostgreSQL)]
  RESUME --> DB
  JOBS --> DB
  APP --> DB
  INTERVIEW --> DB
  TASK --> DB
  AGENT --> Q[(Qdrant)]
```

模块之间没有隐式“Agent 对 Agent 对话”。交接方式只有三种：

1. 同一 Workflow（工作流）中的函数返回值；
2. 数据库状态；
3. 明确的 Handoff Payload（交接载荷），如简历优化报告中的 `interview_handoff`。

## 2. Chat（聊天）工作流

主要源码：

- [router.py](../../backend/app/features/chat/router.py)
- [workflow.py](../../backend/app/features/chat/workflow.py)
- [context.py](../../backend/app/features/chat/context.py)
- [session_service.py](../../backend/app/features/chat/session_service.py)
- [response.py](../../backend/app/features/chat/response.py)
- [routing.py](../../backend/app/features/chat/routing.py)
- [prompting.py](../../backend/app/features/chat/prompting.py)
- [agent.py](../../backend/app/features/chat/agent.py)
- [tools.py](../../backend/app/features/chat/tools.py)
- [repository.py](../../backend/app/features/chat/repository.py)

聊天代码按“编排、读取、持久化、输出”进一步分开，避免重新出现一个 1300 多行的万能 `ChatService`：

| 组件 | 负责 | 不负责 |
| --- | --- | --- |
| `ChatWorkflow`（聊天工作流） | 规定一轮请求的先后顺序和异常收尾 | 拼装数据库查询、构造全部 metadata |
| `ChatContextAssembler`（聊天上下文装配器） | 从 `assistant_memories` 读取安全摘要并计算 Prompt 文本 | 写记忆、调用模型 |
| `ChatSessionService`（聊天会话服务） | `send/continue/regenerate` 语义、历史兼容、会话落库 | 决定工具、生成回答 |
| `ChatResponseBuilder`（聊天响应构建器） | 引用、建议动作、证据摘要和 Runtime Trace（运行轨迹） | 执行业务工具 |
| `ChatToolSet`（聊天工具集合） | 把只读工具定义连接到领域查询 | 创建任务、投递或发送通知 |

这种拆法的理由不是追求更多文件，而是让每类变化只有一个修改位置：数据库会话协议变化改 `session_service.py`，前端 metadata 变化改 `response.py`，记忆读取变化改 `context.py`，主流程顺序变化才改 `workflow.py`。

### 2.1 Router（接口）只负责 HTTP 边界

`POST /api/v1/chat/stream` 接收：

```json
{
  "message": "根据我的简历找北京后端实习",
  "session_id": null,
  "action": "send"
}
```

`action` 有三种语义：

| Action（动作） | 有效输入 | 持久化行为 |
| --- | --- | --- |
| `send` | 当前新消息 | 追加 user + assistant |
| `regenerate` | 会话中最后一条用户消息 | 替换最后一条 assistant |
| `continue` | 最后一条用户问题和助手回答 | 把新增部分拼到最后一条 assistant |

认证 `user_id` 来自 Token（令牌），不来自请求 Payload（载荷）。Repository（仓库）查询同时带 `user_id`，避免越权读取其他会话。

### 2.2 主流程

```mermaid
flowchart TD
  START[创建或加载 chat_session] --> TRACE[创建 agent_runs]
  TRACE --> CMD{显式记忆命令?}
  CMD -->|是| MC[Memory Command Service]
  CMD -->|否| SCHED{定时任务命令?}
  SCHED -->|是| SC[ScheduledTaskService]
  SCHED -->|否| CTX[装配历史与 assistant_memories]
  CTX --> ROUTE[ChatRoutePolicy 确定意图和工具权限]
  ROUTE --> PROMPT[ChatPromptBuilder]
  PROMPT --> AGENT[ChatAgent Runtime Loop]
  AGENT --> OBS[ObservationCollection]
  OBS --> REF[ReflectionJudgeTask 风险审核]
  REF --> META[证据 / 引用 / runtime_trace]
  META --> SAVE[(保存 chat_sessions)]
  SAVE --> SSE[start / delta / end]
  MC --> SAVE2[直接保存确定性结果]
  SC --> SAVE2
  SAVE2 --> SSE
```

记忆和定时任务命令不会再经过 Reflection（反思）改写。原因是它们已由确定性 Service（服务）完成校验和执行，模型不能把“任务创建成功”重写为拒绝，也不能改变真实业务结果。

### 2.3 为什么删除复杂度模型和 Planner（规划器）

旧链路可能出现“复杂度模型判断一次、Planner 再判断一次、回答模型又判断一次”。它带来三个问题：

- 同一意图被重复推断，结论可能互相冲突；
- 工具可能在回答模型之前被后端预执行，不是真正模型自主调用；
- 延迟、费用和 Trace 都变复杂，却没有增加权限安全。

现在 `ChatRoutePolicy` 用确定性规则做两件事：

```python
route = ChatRoutePolicy().route(message)
# route.intent: job_search / resume_review / interview_practice / ...
# route.visible_tools: 当前意图允许暴露给模型的只读工具
```

它不生成具体参数，也不执行工具。例如 `job_search` 意图只暴露 `resume_profile` 和 `job_search`；模型可以只调用一个、依次调用两个，或直接回答无法处理。

### 2.4 Prompt（提示词）装配

`ChatPromptBuilder` 把以下内容渲染成 `ChatTurn`：

- 当前消息；
- 最近 6 条历史，每条最多 600 字符；
- `assistant_memories` 的安全摘要；
- 确定性意图；
- 回答契约；
- 当前工具对应的 Skill（技能）说明。

它不调用模型，所以不是 SupervisorAgent（监督智能体）。它的输出只是 `system_prompt` 与 `prompt`。

### 2.5 工具结果怎样进入回答

`ChatToolSet` 把 Runtime 的 `ToolCall` 转成可信业务上下文：

```python
async def execute_tool(call):
    result = await tool_set.run_async(
        user_id=user_id,
        intent=route.intent,
        message=effective_message,
        tools=[call.name],
        tool_args={call.name: call.arguments},
    )
    return result.get(call.name)
```

返回值先形成 `ToolObservation`，再作为下一轮 `role=tool` 消息进入模型。最终 `ObservationCollection.latest_payloads()` 只在响应层构造 Evidence Bundle（证据集合）、引用、岗位卡片和建议动作；它不会回到 Planner，因为 Planner 已不存在。

### 2.6 Reflection（反思）与落库顺序

聊天最终文本生成后，风险策略决定是否审核。Reflection 是 `model_task`，输出 `pass/revise/block`。顺序必须是：

```text
候选答案 -> Reflection -> 最终答案 -> chat_sessions 落库 -> SSE end
```

如果先落库再修订，用户看到的文本与历史记录会不一致。工具、模型与 Reflection 共用一条 `agent_runs`，步骤按同一序号追加。

## 3. Interview（面试）状态机

主要源码：

- [workflow.py](../../backend/app/features/interviews/workflow.py)
- [engine.py](../../backend/app/features/interviews/engine.py)
- [evaluation_task.py](../../backend/app/features/interviews/evaluation_task.py)
- [question_planner.py](../../backend/app/features/interviews/question_planner.py)
- [rule_engine.py](../../backend/app/features/interviews/rule_engine.py)

### 3.1 为什么面试不是自由 Agent

面试要保证题目覆盖、轮次上限、追问层级、难度范围、恢复和终止。把这些全交给自由模型会出现重复提问、提前总结或永不终止。因此代码维护 State（状态），模型只评估当前回答。

```mermaid
stateDiagram-v2
  [*] --> waiting_user: 创建会话并给首题
  waiting_user --> evaluating: 提交回答
  evaluating --> waiting_user: 追问或下一主问题
  evaluating --> summary_ready: 达到规则终止条件
  waiting_user --> user_stopped: 用户主动结束
  summary_ready --> [*]
  user_stopped --> [*]
```

### 3.2 面试 State（状态）包含什么

- `job_profile`：岗位与能力要求；
- `candidate_profile`：简历中可验证的技能和项目；
- `question_plan`：主问题规划；
- `asked_questions`：题目账本和父子关系；
- `current_question`：当前等待回答的问题；
- `evaluation_state`：技术深度、实践、沟通、解决问题、Ownership（责任意识）、岗位匹配；
- `difficulty`：合法范围内的难度；
- `last_followup_strategy`：追问、下钻、挑战或迁移；
- `session_summary`：状态压缩摘要。

这些保存在 `interview_sessions.report`，恢复会话时从数据库重建，不依赖聊天文件。

### 3.3 一轮回答如何处理

```mermaid
sequenceDiagram
  participant U as 用户
  participant W as InterviewWorkflow
  participant E as InterviewEngine（面试引擎）
  participant T as EvaluationTask（评估任务）
  participant R as AgentRuntime
  participant D as PostgreSQL

  U->>W: answer
  W->>D: 加载 session 与 report
  W->>E: 检查当前问题和终止条件
  E->>T: 回答 + 当前状态
  T->>R: mode=model_task + response_schema
  R-->>T: 结构化评估
  T-->>E: signals / evaluation / next_action
  E->>E: 归一化枚举、分数和难度
  E->>E: 决定追问、主问题或总结
  E-->>W: 新 State 与反馈
  W->>D: 原子保存消息和 report
  W-->>U: start / delta / end
```

模型返回非法 JSON、越界分数或非法动作时，规则 Fallback（降级）从回答长度、技术词、证据和个人贡献计算保守结果。模型不能直接执行数据库更新。

### 3.4 简历优化到面试的 Handoff（交接）

简历优化报告包含：

```json
{
  "interview_handoff": {
    "likely_followups": ["你如何评估 RAG 召回质量？"],
    "risk_talk_tracks": ["区分本地评测和生产指标"],
    "bullet_deep_dive": [
      {"bullet":"构建求职 Agent 闭环","skill_tag":"RAG","evidence":"简历项目"}
    ]
  }
}
```

`InterviewWorkflow` 在启动会话时读取已存在报告，将这份结构化证据加入题目规划。它不是两个 Agent 私聊，而是数据库中的显式 Handoff Payload（交接载荷）。

## 4. Resume（简历）工作流

主要源码：

- [router.py](../../backend/app/features/resumes/router.py)
- [workflow.py](../../backend/app/features/resumes/workflow.py)
- [optimization.py](../../backend/app/features/resumes/optimization.py)
- [worker.py](../../backend/app/features/resumes/worker.py)

### 4.1 上传和后台解析

```mermaid
flowchart LR
  UP[显式上传 API] --> FILE[(文件存储)]
  UP --> ROW[(resumes: processing)]
  ROW --> WORKER[Resume Worker（简历执行器）]
  WORKER --> EXTRACT[确定性文档解析]
  EXTRACT --> PARSE[ResumeParserTask model_task]
  PARSE --> SCORE[ResumeScoringTask model_task]
  SCORE --> GATE[规则质量门禁]
  GATE --> SAVE[(parsed_content / score_report)]
```

文件扩展名、大小和文本提取由确定性代码校验。模型只把可提取文本转成结构化内容并评分。

### 4.2 结构化失败怎样降级

解析前先计算规则 Fallback（降级）结果。模型空响应、Provider 错误、非法 JSON 或 Schema 不满足时，Workflow 返回规则解析；评分也返回规则 Rubric（评分量表）。这保证简历任务不会因为模型暂时不可用而丢失文件或永久停在 `processing`。

### 4.3 优化为什么必须显式启动

```text
POST resume optimization API
-> 读取指定 resume / job
-> ResumeOptimizationTask（模型任务）
-> Quality Gate（质量门禁）
-> 保存 resume_optimization_reports
```

优化会生成新业务数据，属于写操作。ChatAgent 只拥有 `resume_optimization_report` 读取工具，不能调用生成流程。命名刻意区分“读取报告”和“生成报告”，避免原先同名 `resume_optimization` 的读写歧义。

## 5. Scheduling（定时任务）工作流

主要源码：

- [service.py](../../backend/app/features/scheduling/service.py)
- [parser.py](../../backend/app/features/scheduling/parser.py)
- [worker.py](../../backend/app/features/telegram/worker.py)

### 5.1 创建任务

聊天中的“每天 9 点提醒我看投递”先由 `ScheduledTaskService` 识别。这是后端控制的命令路径，不是 ChatAgent 写工具：

```mermaid
flowchart LR
  MSG[用户明确命令] --> RULE[规则识别]
  RULE --> PARSE[规则解析 + 可选 Model Task]
  PARSE --> VALIDATE[时区 / cron / 动作白名单校验]
  VALIDATE --> DB[(scheduled_tasks)]
  DB --> ACK[确定性成功响应]
```

只有用户显式消息能触发创建。模型只能帮助抽取结构，不能扩展允许的任务类型。

### 5.2 Worker（后台执行器）

Worker 扫描到期任务，使用锁、状态和执行键保证幂等。它调用确定性业务 Service，再决定是否通知。失败由 Worker 重试，不让聊天模型控制重试次数。

## 6. Notification（通知）与 Telegram

主要源码：

- [notifications/proactive.py](../../backend/app/features/notifications/proactive.py)
- [telegram/bridge.py](../../backend/app/features/telegram/bridge.py)
- [telegram/client.py](../../backend/app/features/telegram/client.py)
- [telegram/worker.py](../../backend/app/features/telegram/worker.py)

```mermaid
flowchart LR
  EVENT[候选事件] --> RULE{确定性门禁}
  RULE -->|静默期 / 重复 / 不合格| SKIP[跳过]
  RULE -->|允许| TASK[NotificationDecisionTask]
  TASK -->|skip| SKIP
  TASK -->|send + message| EXEC[Notification Executor]
  EXEC --> TG[TelegramClient]
  TG --> AUDIT[(通知与 Runtime Trace)]
```

NotificationDecisionTask 是一次 `model_task`，输出 Schema 约束的 `decision/reason/message/priority`。真正发送由任务服务调用 TelegramClient，模型拿不到 Bot Token（机器人令牌）和发送函数。

Telegram 入站普通消息复用 `ChatWorkflow`，账户记录保存当前 `chat_session_id`，所以 Web 和 Telegram 使用同一后端聊天能力。`/new`、`/current`、`/sessions`、`/use`、`/tasks`、`/dream` 等命令由桥接服务确定性处理。

## 7. Runtime Trace（运行轨迹）与前端

旧 `agent_chain/agent_pipeline/agent_name` 是人工拼装展示，不能证明实际发生了哪些模型或工具步骤。现在前端只读取：

```json
{
  "runtime_trace": {
    "run_key": "chat-...",
    "status": "completed",
    "finish_reason": "stop",
    "steps": [
      {"sequence":1,"component":"chat_route_policy","kind":"routing","status":"completed"},
      {"sequence":2,"component":"chat_agent","kind":"model","status":"completed"},
      {"sequence":3,"component":"chat_agent","kind":"tool_call","tool_name":"job_search","status":"completed"}
    ]
  }
}
```

历史消息若带旧 metadata（元数据），后端读取适配器会删除虚构链路并返回 `legacy_unavailable`，不会让前端长期维护两套协议，也不会伪造旧记录中不存在的真实步骤。

## 8. 工作流边界检查表

新增或修改功能时逐项检查：

1. Router 是否只处理 HTTP、认证和接口模型？
2. Workflow 是否拥有业务步骤和事务边界？
3. 不确定判断是否通过 Runtime，而不是直接 `provider.complete`？
4. 有副作用的动作是否必须由显式 API 或确定性 Service 触发？
5. 工具是否只读，并在 Runtime 与 Registry 两次校验？
6. 状态机状态是否由代码保存和迁移？
7. 功能间是否通过明确返回值、数据库或 Handoff（交接）通信？
8. Trace 是否是一条工作流 run、连续 step，且不含敏感原文？
9. SSE 的最终文本是否与数据库中保存的文本一致？
10. 模型失败时是否有明确错误或规则 Fallback（降级）？

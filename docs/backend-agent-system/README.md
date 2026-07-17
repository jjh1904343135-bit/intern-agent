# InternAgent 后端 Agent 学习总览

本文是整个后端 Agent 系统的学习入口。它不只告诉你“有哪些模块”，还会回答三个更重要的问题：项目里的 Agent 到底是什么、一次请求如何穿过这些模块、为什么不能把所有业务都做成自由工具循环。

配套教程：

1. [统一运行时与工具调用](01-runtime-and-tool-calling.md)
2. [按功能理解 Agent 工作流](02-functional-agent-workflows.md)
3. [记忆、RAG、安全与评测](03-memory-rag-safety-and-evaluation.md)

## 0. 常用术语对照

| 英文术语 | 中文解释 | 在项目中的含义 |
| --- | --- | --- |
| Agent | 智能体 | 能根据状态或观察决定下一步的模型执行单元 |
| Runtime | 运行时 | 控制模型回合、工具、限制、错误和审计的执行层 |
| Provider | 模型供应器 | 屏蔽不同模型接口差异的适配层 |
| Tool Call | 工具调用 | 模型提出的结构化工具动作 |
| Observation | 观察结果 | 工具执行后回灌给模型的数据 |
| Policy | 运行策略 | 模型轮数、工具次数、超时和结果长度限制 |
| State Machine | 状态机 | 只允许在预定义合法状态之间迁移的流程 |
| Structured Output | 结构化输出 | 满足固定字段和类型约束的模型结果 |
| Reflection | 反思审核 | 对候选答案做证据、安全和质量检查的模型节点 |
| Handoff | 交接数据 | 功能之间传递的结构化证据，而不是自由聊天消息 |
| RAG | 检索增强生成 | 先检索项目知识证据，再让模型生成答案 |
| Embedding | 向量表示 | 将文本转换为可做相似度检索的数字向量 |
| Rerank | 重排 | 对初步召回结果重新计算顺序 |
| Fallback | 降级 | 模型或依赖不可用时使用的受控替代路径 |
| Trace | 运行追踪 | 对 run 和 step 的安全摘要记录 |

## 1. 先给出真实性结论

当前聊天模型能够自主调用工具，但只允许调用后端暴露的只读工具。一次真实的自主调用包含以下步骤：

1. 后端把当前消息、历史上下文和可见工具的 JSON Schema（JSON 结构约束）交给模型。
2. 模型自己决定是否返回 `tool_calls（工具调用）`。
3. `AgentRunner（Agent 运行时）` 校验工具名、参数类型、访问级别和次数。
4. 后端执行通过校验的工具，把结果作为 `observation（观察结果）` 回灌给模型。
5. 模型根据观察结果继续调用工具，或者返回最终答案。

模型不能自主执行以下动作：

- 写入或删除数据库业务数据；
- 创建定时任务；
- 生成一份新的简历优化报告；
- 发送 Telegram；
- 向招聘网站投递；
- 绕过登录、验证码和反爬机制。

这些动作不是“还没做完的工具”，而是刻意保留给显式 API（应用程序接口）和确定性 Service（业务服务）的安全边界。

## 2. 判断一个模块是不是 Agent

学习这个项目时，不要根据类名判断 Agent，而要检查它是否具备下面四项能力：

| 判断维度 | 真正 Agent 应具备的内容 | 本项目示例 |
| --- | --- | --- |
| 模型决策 | 模型参与选择下一步，而不是只润色文本 | 聊天模型决定是否调用 `knowledge_search` |
| 状态或观察 | 下一步能看到前一步的结果 | 工具结果以 `tool` 消息回灌 |
| 约束与终止 | 有权限、次数、超时和结束条件 | 最多 4 轮模型决策、6 次工具调用 |
| 可评测输出 | 能判断决策是否正确 | 工具选择、参数、引用和终止原因均可测试 |

据此，项目中的模块应这样分类：

| 分类 | 项目实现 | 为什么这样分类 |
| --- | --- | --- |
| Autonomous Agent（自主 Agent） | 聊天助手 | 模型可在有限循环内选择只读工具，并根据结果继续决策 |
| State-machine Agent（状态机 Agent） | 模拟面试 | 模型决定追问、换主问题或总结，但状态迁移由代码约束 |
| Structured Model Node（结构化模型节点） | 简历解析、评分、优化、通知判断、Reflection | 模型输出固定结构，不拥有自由工具循环 |
| Prompt Builder（提示词构建器） | `ChatPromptBuilder` | 只组装 Prompt，不调用模型，不应称为 Supervisor Agent |
| Service / Executor（服务/执行器） | Repository、Worker、Telegram Client、规则门禁 | 行为由确定性代码执行，不能因为链路复杂就称为 Agent |

## 3. 总体分层框架

```mermaid
flowchart TB
  subgraph Entry["请求入口"]
    UI["Web / Telegram / Worker"]
    API["Controller（接口层）"]
  end

  subgraph Orchestration["业务编排层"]
    S["Service（业务服务）"]
    PB["Prompt Builder（提示词构建器）"]
    SM["State Machine（状态机）"]
  end

  subgraph Runtime["统一 Agent Runtime（运行时）"]
    R["AgentRunner"]
    POL["AgentPolicy（运行策略）"]
    TRACE["Run / Step 审计"]
  end

  subgraph Intelligence["模型与工具"]
    P["LLMProvider（模型供应器）"]
    REG["Tool Registry（工具注册表）"]
    TOOL["只读业务工具"]
    REF["Reflection（反思审核）"]
  end

  subgraph Data["数据与外部系统"]
    DB[("PostgreSQL")]
    Q[("Qdrant")]
    FS[("文件记忆")]
    TG["Telegram / 外部数据源"]
  end

  UI --> API --> S
  S --> PB
  S --> SM
  PB --> R
  SM --> R
  R --> POL
  R <--> P
  P -->|tool_calls| R
  R --> REG --> TOOL
  TOOL --> DB
  TOOL --> Q
  TOOL -->|observation| R
  R --> REF
  R --> TRACE --> DB
  S --> DB
  S --> FS
  S --> TG
```

这张图里最重要的边界是：`AgentRunner` 拥有模型回合控制权，但不直接拥有业务数据库写权限；Service 拥有业务事务和外部副作用，但不会把这些能力作为自主工具交给模型。

## 4. 一次聊天请求如何运行

下面以“帮我找北京 Python 实习，并结合我的简历说明匹配原因”为例。

```mermaid
sequenceDiagram
  participant U as 用户
  participant C as ChatController
  participant S as ChatService
  participant P as Planner（规划器）
  participant R as AgentRunner
  participant M as 模型
  participant T as ChatToolExecutor
  participant F as Reflection
  participant D as 数据与记忆

  U->>C: POST /chat/stream
  C->>S: 用户、会话、消息
  S->>P: 判断 intent（意图）和步骤
  P-->>S: job_search + 候选工具范围
  S->>R: 消息 + resume_profile/job_search 规格
  R->>M: 第 1 轮模型决策
  M-->>R: 调用 resume_profile
  R->>T: 校验后执行
  T-->>R: 简历画像 observation
  R->>M: 第 2 轮模型决策
  M-->>R: 调用 job_search 参数
  R->>T: 顺序执行岗位搜索
  T-->>R: 岗位与匹配解释 observation
  R->>M: 第 3 轮模型决策
  M-->>R: final 最终答案
  R-->>S: AgentRunResult
  S->>F: 审核答案与工具证据
  F-->>S: pass / revise / block
  S->>D: 审核后写会话与记忆
  S-->>C: start / delta / end
```

这里 Planner（规划器）只判断意图和业务步骤。它不会生成最终工具参数，也不会提前执行全部工具。具体调用哪个工具、传什么参数，由回答模型在 Runtime（运行时）中决定。

## 5. 三种运行模式为什么共存

统一 Runtime 不等于统一成一种 Agent 行为。

### 5.1 autonomous（自主模式）

适合聊天查询。模型可以多轮选择只读工具。关键问题是“现在还需要什么信息”。

### 5.2 state_machine（状态机模式）

适合面试。模型可以提出下一动作，但题目账本、轮次上限、状态恢复和总结条件必须由代码掌握。关键问题是“在合法状态中下一步是什么”。

### 5.3 structured（结构化模式）

适合简历、通知和 Reflection。模型只完成一次结构化判断，业务代码解析、归一化、校验并决定是否落库或执行。关键问题是“输出是否满足固定契约”。

如果把简历优化做成自主循环，模型可能自行触发写报告；如果把通知做成自由 ReAct（推理与行动循环），模型可能获得发送副作用；如果把面试完全交给自由对话，题目覆盖和终止条件会失控。因此三种模式共存是业务约束的结果。

## 6. 关键代码地图

| 学习目标 | 主要文件 | 先看什么 |
| --- | --- | --- |
| 内部消息和结果类型 | [models.py](../../backend/app/core/providers/models.py) | `AgentMessage`、`ToolSpec`、`ToolCall`、`ModelTurn` |
| 运行策略和上下文 | [base.py](../../backend/app/agents/runtime/base.py) | `AgentContext`、`AgentPolicy`、`AgentRunResult` |
| Agent 循环 | [runner.py](../../backend/app/agents/runtime/runner.py) | `execute`、`_validate_tool_call`、`_finish` |
| Provider 兼容 | [provider base.py](../../backend/app/core/providers/base.py) | JSON action（JSON 动作）降级协议 |
| 原生工具调用 | [openai_compatible_provider.py](../../backend/app/core/providers/openai_compatible_provider.py) | `tools` 请求和 `tool_calls` 解析 |
| 工具白名单 | [skills_registry.py](../../backend/app/agents/skills_registry.py) | `ToolDefinition`、意图工具范围 |
| 聊天编排 | [chat_service.py](../../backend/app/services/chat_service.py) | Runtime 调用、Reflection、记忆落库顺序 |
| 面试状态 | [interview runtime.py](../../backend/app/agents/interview/runtime.py) | 题目账本、下一动作、终止条件 |
| 运行审计 | [agent_run_repository.py](../../backend/app/repositories/agent_run_repository.py) | run/step 的安全摘要持久化 |

## 7. 推荐学习路线

第一阶段：先读 [统一运行时与工具调用](01-runtime-and-tool-calling.md)，手工跟踪一次 `knowledge_search` 从模型输出到 observation 回灌的全过程。

第二阶段：读 [按功能理解 Agent 工作流](02-functional-agent-workflows.md)，分别回答：聊天为什么能自主，面试为什么要状态机，简历和通知为什么只能结构化。

第三阶段：读 [记忆、RAG、安全与评测](03-memory-rag-safety-and-evaluation.md)，理解 Agent 的答案为什么必须有上下文预算、证据、审核和可观测记录。

第四阶段：运行测试并改一个小功能，例如新增只读工具。新增时必须同时补齐：`ToolDefinition`、意图范围、Handler（处理器）、JSON Schema、测试和文档。

## 8. 当前不足与后续方向

- Runtime 仍是单体进程内编排，不是消息队列驱动的分布式多 Agent。
- 工具按顺序执行，尚未实现安全的 `fan-out/fan-in（扇出/汇聚）`。
- `response_schema（响应结构约束）` 已进入 Provider 接口，但部分业务仍使用 Prompt + JSON 提取 + 归一化，结构约束还可继续下沉到 Provider。
- 运行记录保存安全摘要，不保存完整 Prompt 和隐藏推理，适合审计，不适合复现思维链。
- 前端尚未展示实时 Agent Step（Agent 步骤），主要审计入口仍是数据库。
- 岗位源在 API 就绪后后台刷新，数据是 eventual consistency（最终一致）。
- RAG 必须配置 Embedding Provider（向量模型供应器）并完成知识库导入；否则只走 PostgreSQL 关键词检索降级。
- 仍存在 `datetime.utcnow()` 和 Qdrant `search()` 的弃用警告，需要后续升级。

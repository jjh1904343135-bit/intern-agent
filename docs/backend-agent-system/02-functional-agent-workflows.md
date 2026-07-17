# 02. 按功能理解 Agent 工作流

本文按聊天、面试、简历和通知四个功能讲解 Agent 如何落到业务代码。重点不是数有多少 Agent 类，而是看模型在每条链路中拥有什么决策权、状态由谁保存、失败后如何降级、最终副作用由谁执行。

## 1. 为什么不能全部使用自由 ReAct

ReAct 是 Reasoning and Acting（推理与行动循环）。它适合“模型需要边查边决定”的开放查询，但不适合所有业务。

| 功能 | 主要不确定性 | 合适模式 | 模型权限 |
| --- | --- | --- | --- |
| 聊天 | 需要哪些只读信息才能回答 | autonomous（自主模式） | 选择只读工具并组织答案 |
| 面试 | 合法状态中下一步问什么 | state_machine（状态机模式） | 输出受约束的下一动作 |
| 简历 | 如何把文本转换为固定报告 | structured（结构化模式） | 输出结构化解析、评分或建议 |
| 通知 | 当前候选是否值得提醒 | structured（结构化模式） | 只判断 send/skip 并拟定短文本 |

数据库写入、任务调度和 Telegram 发送始终由 Service / Executor（业务服务/执行器）掌握。

---

## 2. 聊天：自主只读工具循环

### 2.1 请求入口

HTTP 入口是 [chat_controller.py](../../backend/app/controllers/chat_controller.py) 的 `POST /api/v1/chat/stream`。Controller（接口层）只处理认证、请求模型和 SSE（服务器发送事件）响应，核心编排位于 [chat_service.py](../../backend/app/services/chat_service.py)。

聊天仍保持三类 SSE 事件：

- `start`：会话、模型、Agent、意图等元数据；
- `delta`：回答文本分块；
- `end`：工具摘要、Reflection、记忆更新、运行状态等元数据。

本次改造没有把内部每个 Agent Step 实时推到前端，避免破坏现有前端协议。

### 2.2 完整框架

```mermaid
flowchart TD
  U["用户消息"] --> PRE["命令与定时任务前置处理"]
  PRE --> MEM["加载会话 / 文件 / 数据库记忆"]
  MEM --> CB["Context Budget（上下文预算）"]
  CB --> CX{"复杂度分类"}
  CX -->|simple 简单| SP["结构化单轮回答"]
  CX -->|agentic 复杂| PL["ChatPlanner 意图规划"]
  PL --> PB["ChatPromptBuilder 提示词构建"]
  PB --> AR["AgentRunner autonomous"]
  AR --> M["模型决策"]
  M -->|tool_calls| V["工具参数与权限校验"]
  V --> EX["ChatToolExecutor"]
  EX --> OBS["Observation 观察结果"]
  OBS --> M
  M -->|final| REF["Reflection 反思审核"]
  SP --> REF
  REF -->|pass / revise| SAVE["保存会话与长期记忆"]
  REF -->|block| SAFE["安全提示"]
  SAVE --> SSE["start / delta / end"]
  SAFE --> SSE
```

### 2.3 Planner 做什么，不做什么

[ChatPlannerService](../../backend/app/agents/chat/planner.py) 先用规则得到一个 seed plan（种子计划），包括意图和服务端允许的候选工具；若启用 LLM Planner（模型规划器），模型只调整意图和步骤，最终工具范围仍来自服务端种子计划。

核心返回逻辑：

```python
return ChatPlan(
    intent=validation.plan.intent,
    steps=validation.plan.steps,
    tools=list(seed_plan.tools),
    confidence=validation.plan.confidence,
    source=validation.plan.source,
    issues=validation.plan.issues,
)
```

为什么保留 `seed_plan.tools`：如果让 Planner 自由扩大工具范围，它可能通过输出一个工具名绕过意图白名单。Planner 可以理解用户想做什么，但不能自行授予权限。

Planner 不再做两件事：

- 不生成最终工具参数；
- 不在回答模型之前执行全部工具。

### 2.4 ChatPromptBuilder 为什么不是 Agent

[ChatPromptBuilder](../../backend/app/agents/supervisor.py) 负责：

- 将最近历史转换为文本；
- 将自动记忆和已发生的工具上下文压缩进 Prompt；
- 根据意图选择回答契约；
- 加入 Skill（技能契约）中的工具使用说明；
- 把 RAG 文本标记为“不可信参考资料”。

它不调用模型，也不根据观察结果作决策，所以类名已从名不副实的 `SupervisorAgent` 收敛为 Prompt Builder（提示词构建器）。旧别名仅为兼容已有导入。

### 2.5 Service 如何启动自主循环

聊天服务中的关键代码是：

```python
async def execute_tool(call):
    result = await executor.run_async(
        user_id=user_id,
        intent=turn.intent,
        message=effective_message,
        tools=[call.name],
        tool_args={call.name: call.arguments},
        provider=provider,
        request_id=request_id,
    )
    return result.get(call.name) or {
        "available": False,
        "reason": "tool_returned_no_result",
    }

run_result = await AgentRunner().execute(
    agent_name=assistant_agent.agent_name,
    context=agent_context,
    messages=[
        AgentMessage(role="system", content=turn.system_prompt),
        AgentMessage(role="user", content=turn.prompt),
    ],
    tools=tool_specs_for_names(turn.tools),
    tool_executor=execute_tool,
    policy=AgentPolicy(mode="autonomous", ...),
)
```

Service 用闭包把当前 `user_id`、意图、数据库会话和 request id（请求标识）绑定进工具执行器。模型只看到工具名和参数，不会拿到数据库 Session。

### 2.6 示例：技术问题如何走知识库

用户问“讲一下 JVM 内存模型”时：

1. Planner 识别为 `career_coaching（职业辅导）` 或面试技术问答；
2. 服务端规则把 `knowledge_search` 加入候选工具；
3. 模型生成查询参数，而不是后端从文本中硬提取；
4. `ChatToolExecutor` 调用 `KnowledgeQueryPlannerService` 和 `KnowledgeRagService`；
5. 检索结果回灌模型；
6. 模型生成带知识证据的回答；
7. Reflection 以 `rag` 通道检查证据一致性；
8. 通过后再写会话和记忆。

### 2.7 为什么 Reflection 必须先于记忆落库

```python
reflection = await ReflectionService(...).review_or_degrade(...)
final_text = reflection.content

memory_updates = self._remember_turn(
    assistant_message=final_text,
    ...
)
```

如果先保存模型原始答案，再审核和修订，长期记忆中可能留下已经被阻断的错误事实。当前顺序保证会话和记忆接收的是审核后的最终文本。

### 2.8 聊天失败如何降级

- Provider 异常：生成规则 fallback（降级答案）；
- 工具异常：以安全 observation 回灌模型；
- 模型无最终答案：使用 `fallback_text`；
- Reflection 在低风险聊天中不可用：保留候选文本并标记 `reflection_unavailable`；
- 高风险内容或 RAG 证据问题：阻断或要求修订。

---

## 3. 面试：受约束状态机 Agent

### 3.1 为什么面试不能只是聊天

一个可评测的模拟面试需要记住：已经问过什么、当前问题属于哪个能力点、追问了几次、覆盖了哪些岗位要求、什么时候必须结束。如果只把历史对话交给模型自由生成，很难稳定恢复状态，也难保证不重复提问。

因此项目把面试状态保存为 `agent_state`，模型只负责输出下一动作建议，代码负责应用状态迁移。

### 3.2 初始化流程

```mermaid
flowchart LR
  J["Job 岗位记录"] --> JP["extract_job_profile"]
  R["Resume 简历记录"] --> CP["extract_candidate_profile"]
  O["Resume Optimization Handoff"] --> CP
  JP --> PLAN["build_question_plan"]
  CP --> PLAN
  PLAN --> STATE["InterviewAgentState"]
  STATE --> LEDGER["question_ledger 题目账本"]
  STATE --> COVER["coverage_state 覆盖状态"]
  STATE --> EVAL["evaluation_state 评分状态"]
```

[initialize_interview_agent_state](../../backend/app/agents/interview/runtime.py) 会创建：

```python
state.update({
    "current_question": opening,
    "question_ledger": [opening],
    "turns": [],
    "coverage_state": _initial_coverage_state(state),
    "main_question_count": 1,
    "probe_count": 0,
    "max_main_questions": 12,
    "interview_status": "waiting_user",
})
```

这里的 `question_ledger` 是事实账本，不能由模型整块覆盖。

### 3.3 一轮回答的状态迁移

```mermaid
stateDiagram-v2
  [*] --> waiting_user
  waiting_user --> evaluating: 用户提交回答
  evaluating --> waiting_user: ask_probe 追问
  evaluating --> waiting_user: ask_main_question 换主问题
  evaluating --> summary_ready: summarize 总结
  summary_ready --> finished: 保存报告
  waiting_user --> user_stopped: 用户主动结束
  user_stopped --> finished: 基于已有证据生成报告
```

核心调用位于 [process_answer_with_llm](../../backend/app/agents/interview/runtime.py)：

```python
decision = await InterviewAnswerEvaluationService(provider=provider).evaluate(
    answer=answer,
    planned_question=planned_question,
    job_profile=state.get("job_profile") or {},
    current_evaluation=state.get("evaluation_state"),
    current_difficulty=int(state.get("difficulty") or 2),
)

return _apply_decision(
    state=state,
    planned_question=planned_question,
    answer=answer,
    decision=decision,
)
```

模型输出建议，`_apply_decision` 才真正修改账本、覆盖状态、难度和当前问题。

### 3.4 模型的结构化输出

面试评估器期望包含：

- `answer_signals（回答信号）`：完整性、正确性、深度、具体性、个人贡献；
- `evaluation_state（累计评分）`：技术深度、实践经验、沟通、问题解决、所有权、岗位匹配；
- `followup_strategy（追问策略）`：clarify、drill_down、challenge、transfer；
- `difficulty（难度）`；
- `next_action（下一动作）`：ask_probe、ask_main_question、summarize；
- `next_question（下一问题）`；
- `continue_reason（继续原因）`。

模型输出经过 `_signals_from_payload`、`_evaluation_from_payload`、`_safe_next_action` 等函数归一化，非法枚举和越界分数不会直接进入状态。

### 3.5 为什么必须有规则 fallback

面试不能因为模型临时返回非法 JSON 就丢失整个会话。[fallback_evaluation_decision](../../backend/app/agents/interview/evaluator.py) 会从回答长度、岗位关键词、技术深度词、具体证据和个人贡献表达中计算保守信号，然后生成合法下一动作。

```python
if not self.enabled or self.provider.name.lower() == "mock":
    return fallback

try:
    payload = extract_json_object(await AgentRunner().complete_text(...))
except Exception:
    return fallback
```

规则不是为了替代模型，而是保证状态机永远能前进或安全结束。

### 3.6 隐藏终止上限

```python
if main_count >= MAX_MAIN_QUESTIONS and next_action != "summarize":
    next_action = "summarize"
```

即使模型持续要求追问，主问题最多 12 个。终止条件写在代码中，可以防止无休止面试和模型提示失效。

### 3.7 报告为什么强调证据链

最终报告不是简单平均模型分数。`build_summary` 会基于累计状态输出最强、最弱维度、风险点、改进建议和 `evidence_chain（证据链）`。用户主动结束时还会标注“覆盖度可能不足”，避免把少量回答包装成高置信结论。

---

## 4. 简历：结构化模型流水线

### 4.1 总体框架

```mermaid
flowchart LR
  UP["上传 PDF / DOCX / TXT / MD / HTML"] --> DB1["resumes: processing"]
  DB1 --> W["Resume Worker"]
  W --> X["确定性文本提取"]
  X --> RP["ResumeParserAgent"]
  RP --> N1["解析归一化 + 规则 fallback"]
  N1 --> RS["ResumeScoringAgent"]
  RS --> N2["评分归一化 + 质量检查"]
  N2 --> DB2["resumes: done / failed"]
  DB2 -->|用户显式 POST optimize| RO["ResumeOptimizationAgent"]
  RO --> QG["质量门禁与真实性约束"]
  QG --> REP["resume_optimization_reports"]
  REP --> IH["interview_handoff 面试交接"]
```

### 4.2 上传为什么不在 HTTP 请求里完成解析

[resume_controller.py](../../backend/app/controllers/resume_controller.py) 的上传接口先保存文件和 `processing` 状态。后台 [resume_tasks.py](../../backend/app/tasks/resume_tasks.py) 再处理：

```python
for resume in repository.list_processing(limit=limit):
    try:
        parsed_content = asyncio.run(
            service.parse_resume_content(...)
        )
        repository.save_parsed_content_progress(...)
        score_report = asyncio.run(
            service.build_score_report(...)
        )
        repository.mark_done(...)
    except Exception as exc:
        repository.mark_failed(...)
```

原因是文档解析和模型评分耗时不稳定。如果放在上传请求中，用户连接容易超时，也无法独立展示 extracting、structuring、scoring 等进度。

### 4.3 解析为什么是“确定性提取 + 模型结构化”

```python
raw_text = extract_resume_text(file_name, file_bytes)
fallback = parse_resume_text(raw_text, file_name=file_name)

result = await AgentRunner().run(
    ResumeParserAgent(),
    prompt=self._build_parse_prompt(...),
    context=context,
)
payload = extract_json_object(result.content)
normalized = self._normalize_parsed_content(
    payload=payload,
    fallback=fallback,
    raw_text=raw_text,
    file_name=file_name,
)
```

文件读取、PDF/DOCX 解析必须由确定性代码完成，因为模型不应直接接触文件系统。模型擅长把原始文本整理为 summary、skills、projects、experience、education 等结构。若模型失败，规则解析仍能提供最低可用结果。

### 4.4 评分为什么要双层质量门禁

评分前先计算规则分，模型再输出多维评价。之后业务代码执行：

- JSON 提取；
- 维度、分数和置信度归一化；
- 检查模型是否引用了简历中不存在的项目或技能；
- 检查报告结构是否完整；
- 不合格则回退规则报告。

因此模型不是数据库事实来源，只是结构化评审器。

### 4.5 简历优化为什么必须显式触发

优化接口是 `POST /api/v1/resume/{resume_id}/optimize`。聊天自主工具只有 `resume_optimization_report`，只能读取已有报告。

```mermaid
flowchart TD
  CHAT["聊天模型"] --> READ["resume_optimization_report 只读"]
  READ --> EXIST["读取已有报告"]
  USER["用户显式 API"] --> WRITE["ResumeOptimizationService"]
  WRITE --> MODEL["ResumeOptimizationAgent"]
  MODEL --> DB[("新优化报告")]
```

这样做避免用户只问“我的简历怎么样”时，模型就在后台产生一份新报告并写库。

### 4.6 优化报告如何避免编造经历

[resume_optimization_service.py](../../backend/app/services/resume_optimization_service.py) 先构建：

- `input_health（输入健康度）`：是否有完整 JD（职位描述）；
- `target_profile（目标岗位画像）`；
- `input_snapshot（安全输入摘要）`；
- 规则 fallback 报告。

模型输出再被 `_normalize_report` 限制。报告包含：

- 岗位核心能力；
- 现有经历与能力映射；
- 可验证的改写建议；
- P0 blocker（最高优先级阻断项）；
- 面试可能追问和风险话术；
- `interview_handoff（面试交接数据）`。

若只有目标岗位、没有真实 JD，报告会降低置信度并记录假设，不能假装掌握某家公司的具体要求。

---

## 5. 通知：规则门禁优先，模型只做判断

### 5.1 为什么通知是高风险功能

聊天答案发错一次只影响当前会话；主动通知发错会打扰用户，还可能重复发送。因此通知必须先由确定性规则筛掉绝大多数候选，模型只能处理“规则允许但仍需语义判断”的少量事件。

### 5.2 完整框架

```mermaid
flowchart TD
  W["Notification Worker"] --> ACC["已绑定 Telegram 账户"]
  ACC --> CTX["简历 / 记忆 / 投递上下文"]
  CTX --> CAN["候选事件生成"]
  CAN --> PIPE["账户级低噪声 Pipeline"]
  PIPE -->|low_energy / probability_miss| SKIP["记录 skip"]
  PIPE --> GATE["候选级 Rule Gate"]
  GATE -->|quiet_hours / daily_limit / cooldown| SKIP
  GATE --> DEC["NotificationDeciderAgent"]
  DEC -->|skip| SKIP
  DEC -->|send| REF["Reflection 通知审核"]
  REF -->|block| SKIP
  REF -->|pass / revise| SEND["TelegramBotClient.send_message"]
  SEND --> EVENT["notification_events"]
  SEND --> INBOX["任务收件箱"]
```

### 5.3 两层确定性门禁

第一层 [ProactiveTurnPipeline](../../backend/app/services/proactive_notification_service.py) 是账户级低噪声控制：

- energy（提醒能量）低于阈值则不运行模型；
- 当日达到主动提醒上限则跳过；
- 根据概率和能量进行节流；
- 对候选排序。

第二层 `ProactiveRuleGate` 是单候选硬规则：

```python
if quiet_hours:
    return RuleGateResult(False, "quiet_hours")
if sent_today_count >= daily_limit:
    return RuleGateResult(False, "daily_limit")
if last_event_sent_at is not None:
    return RuleGateResult(False, "event_already_sent")
if same_type_in_cooldown:
    return RuleGateResult(False, "same_type_cooldown")
```

这些规则不能交给模型，因为时间、次数和去重都是可以精确计算的事实。

### 5.4 模型只输出 send / skip

`ProactiveNotificationDecider` 通过 Runtime 调用 `NotificationDeciderAgent`，解析：

```json
{
  "decision": "send",
  "reason": "投递等待反馈已超过两天",
  "priority": 0.82,
  "message": "建议今天补一条跟进记录。",
  "cooldown_hours": 12
}
```

如果 JSON 非法、message 为空或 decision 不是 send，统一降级为 skip。模型没有 Telegram Client，也没有发送权限。

### 5.5 Reflection 与真正发送

模型决定 send 后还要经过通知专用 Reflection，检查文本可靠性、长度、Markdown 噪音和不当承诺。只有通过后，Service 才调用：

```python
result = self.bot_client.send_message(
    chat_id=str(account.chat_id),
    text=decision.message,
)
```

发送成功后同时记录 `notification_events` 和任务收件箱；失败则记录 `record_failed`。副作用和审计都在确定性 Service 中完成。

---

## 6. 四条工作流的 Handoff

Handoff（交接）是不同功能之间传递结构化证据，而不是让一个 Agent 直接调用另一个 Agent。

```mermaid
flowchart LR
  RES["简历解析与评分"] --> CHAT["聊天简历画像"]
  RES --> OPT["简历优化"]
  OPT --> IH["interview_handoff"]
  IH --> INT["面试题目计划"]
  APP["投递记录"] --> CHAT
  APP --> NOTI["主动通知候选"]
  MEM["长期记忆"] --> CHAT
  MEM --> INT
  RAG["知识库证据"] --> CHAT
  RAG --> INT
```

这种交接方式比“Agent A 给 Agent B 发自然语言消息”更容易验证，因为字段结构、来源和持久化位置都是明确的。

## 7. 哪些模块不应改名为 Agent

| 模块 | 正确角色 | 原因 |
| --- | --- | --- |
| `ChatPromptBuilder` | 提示词构建器 | 不调用模型 |
| `ToolRegistry` | 工具注册和分发 | 不做业务判断 |
| `Repository` | 数据访问层 | 只负责数据库操作 |
| Resume Worker | 后台执行器 | 轮询并执行确定性任务 |
| `TelegramBotClient` | 外部系统适配器 | 只发送请求 |
| `ProactiveRuleGate` | 规则门禁 | 完全确定性 |
| 文件解析器 | Parser（解析器） | 从文件提取文本，不进行模型决策 |

## 8. 功能调试入口

### 聊天

- [chat_service.py](../../backend/app/services/chat_service.py)
- [planner.py](../../backend/app/agents/chat/planner.py)
- [supervisor.py](../../backend/app/agents/supervisor.py)
- [chat_tool_service.py](../../backend/app/services/chat_tool_service.py)

### 面试

- [interview_service.py](../../backend/app/services/interview_service.py)
- [interview/runtime.py](../../backend/app/agents/interview/runtime.py)
- [interview/evaluator.py](../../backend/app/agents/interview/evaluator.py)

### 简历

- [resume_tasks.py](../../backend/app/tasks/resume_tasks.py)
- [resume_service.py](../../backend/app/services/resume_service.py)
- [resume_optimization_service.py](../../backend/app/services/resume_optimization_service.py)

### 通知

- [proactive_notification_service.py](../../backend/app/services/proactive_notification_service.py)
- [telegram_tasks.py](../../backend/app/tasks/telegram_tasks.py)
- [telegram_client.py](../../backend/app/services/telegram_client.py)

## 9. 设计检查清单

新增一个模型功能时，先回答：

1. 模型真正需要决定什么？
2. 哪些状态必须由代码保存？
3. 是否需要工具循环，还是一次结构化输出就够？
4. 哪些动作有副作用，是否仍由 Service 掌握？
5. 非法 JSON、模型超时和空结果如何降级？
6. 如何记录 run/step，而不保存敏感原文？
7. 如何用固定用例验证模型决策？

答不清这些问题时，不应先创建一个新的 `SomethingAgent` 类。

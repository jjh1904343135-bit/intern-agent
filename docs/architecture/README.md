# 青程 AI 架构说明（v0.2 重构后）

本文档记录这次重构的设计决策、在真实模型上发现并修复的问题，以及实测数据。
每一节都按“问题 → 方案 → 证据”来写。

---

## 1. 总览

```text
            ┌──────────── Next.js 前端（逐 token、工具卡片、审批卡片、retract） ────────────┐
            │                                                                              │
   SSE ◀────┤  FastAPI  ── 中间件：request-id / JSON 日志 / CORS / Redis 限流 / 统一错误信封 │
            │     │                                                                        │
            │     ├─ ChatWorkflow ──▶ AgentRuntime.run()  ──▶ OllamaProvider (/api/chat)   │
            │     │      │                 │  事件流：round/token/tool_call/tool_result/    │
            │     │      │                 │          approval_required/done              │
            │     │      │                 └─▶ ToolRegistry ─▶ ChatToolSet（读/低风险写/   │
            │     │      │                                     高风险写=审批）            │
            │     │      ├─ 输出护栏（虚假完成 / 编造岗位 → retract + 纠正轮）              │
            │     │      └─ agent_checkpoints（审批挂起，POST /chat/runs/{key}/resume 恢复） │
            │     ├─ Interview：状态机 + 面试官 Agent（查知识库核对后再评分）               │
            │     └─ Resume：Plan → Execute → Reflect（独立评审）                          │
            │                                                                              │
            │  arq worker（Redis）：简历解析 / 定时任务 / 记忆抽取 / 会话压缩 / 岗位同步      │
            │  MCP Server：同一份工具定义与实现，对外暴露给 Claude Desktop / Cursor          │
            └──────────────────────────────────────────────────────────────────────────────┘
   存储：PostgreSQL（业务 + agent_runs/steps + tsvector 全文索引）· Qdrant（向量）· Redis（队列/限流/offset）
   可观测：SQL 审计轨迹 + OpenTelemetry GenAI spans → Langfuse
```

---

## 2. Agent Runtime（`backend/app/agent_runtime/runtime.py`）

| 设计点 | 说明 |
|---|---|
| 事件流 | `run()` 是 async generator，产出 `round / token / tool_call / tool_result / approval_required / error / done`；`execute()` 只是把事件流消费完并聚合，所以 10 个旧调用方不用改动 |
| 原生 function calling | Ollama `/api/chat` 带 `tools` 参数，传真实 messages 数组，NDJSON 流式；不再用 prompt 约定 JSON 再去解析 |
| 错误即观察 | 未知工具、参数不合法、超时、异常都会转成 `role=tool` 观察回灌给模型（附 expected_schema），让模型自己纠正，而不是直接终止 |
| 人在回路 | `requires_approval` 的写工具不会被执行；运行被挂起为可 JSON 序列化的 `RuntimeCheckpoint` 并落库，审批（批准 / 拒绝 / 改参后批准）之后从断点恢复。和 LangGraph interrupt 同构，但完全自研 |
| 权限分级 | 读工具 → 直接执行；低风险写（提醒、收藏、记忆）→ 交互会话里直接执行；高风险写（改投递状态）→ 审批。非交互调用方（`execute()`）看不到任何写工具，调用也会被拒绝 |
| ReAct + 结构化抽取 | agent 模式同时带工具和 `response_schema` 时，工具轮不受约束地推理，最后再用一轮带 schema、不带工具的调用产出 JSON |
| 观察双视图 | `model_content` 是给模型看的截断文本；`raw` 是给程序用的完整结构化结果。两者分开，避免截断后的 JSON 被反解析成字符串导致崩溃 |

## 3. 聊天 Agent（`features/chat/`）

- **去掉关键词路由**：工具集对模型完全可见，意图由“实际调用了哪些工具”事后归纳，只用于展示和评测标签。
- **上下文工程**：在 token 预算内放入真实多轮消息；每轮助手消息后面插一条 system 工具记录（“上一条回复实际执行了 job_search jobs_count=0”）。
  溢出的历史在回复结束后由 arq 任务压缩成滚动摘要，不占首 token 时间。
- **真流式与校验的取舍**：普通回答逐 token 直接输出；有证据工具（知识库、新闻）参与时先缓冲，经反思校验后再输出。
  正确性优先于首 token 延迟，而且只在需要的路径上付出这部分延迟。
- **输出护栏**（`guardrails.py`）：回答里出现“已设置提醒 / 已收藏 / 已更新 / 已记住”，但本轮没有对应工具成功执行，
  或者在没有岗位结果时列出带要求和匹配度的岗位清单，就判定为不可信。处理方式：发 `retract` 让前端清空已显示内容，
  再追加一轮纠正（继承首轮已成功的观察），最多一次。
- **会学习的记忆**：模型主动调用 `remember_fact` / `memory_search`；回复后 arq 异步抽取长期记忆，
  置信度达到阈值直接写入，低于阈值进入 pending。

## 4. 业务 Agent 化

- **面试官 Agent**：状态机（出题计划、覆盖度、难度）保留，用来保证面试结构可控；评估这一步改成 Agent，
  可以先调 `knowledge_search` 核对技术事实再打分。实测：候选人答“RDB 是追加写命令、数据绝对不会丢”，
  面试官查了知识库后给出 correctness=1，指出 3 条 red flags，追问“RDB 和 AOF 分别是怎么落盘的？”。
- **简历优化 Plan-Execute-Reflect**：Plan 阶段对齐 JD 要求和简历证据，缺口如实标注；Reflect 阶段由**独立评审**
  逐条检查编造。实测：生成器把“简单的文档检索”改写成“通过文档分块与向量检索…有效降低幻觉”，评审判为编造并剔除。

## 5. RAG

- **词法召回修复**：旧的“BM25”只在 `LIKE … ORDER BY created_at DESC LIMIT 100` 的结果上打分，
  不在最近 100 行里的文档永远召回不到。改为 jieba 分词 + `tsvector`（question 权重 A，正文权重 B）+ GIN 索引 + `ts_rank_cd`，在全量数据上排序。
  **Recall@3 0.25 → 0.88，MRR 0.28 → 0.60**（8 条用例，见 `docs/evaluation/rag-lexical-retrieval-ablation.md`）。
- **两阶段检索**：dense + 全文检索负责高召回；交叉编码器（bge-reranker-base，ONNX 在本地 CPU 上推理）对前 N 个候选精排，
  拿不到模型时退回启发式加权。

## 6. 评测（面试重点）

`evals/agent/run_live_agent_eval.py`：**模型在环**，按轨迹判分，不只匹配最终文本。

- 18 条用例，覆盖 8 类：工具选择、参数、多步任务、审批、该不调用工具时克制、诚实（空结果、虚假完成）、提示注入（用户粘贴的 JD、被投毒的工具输出）、写操作的副作用。
- 每条用例使用独立的新用户和夹具，跑真实 ChatWorkflow，并检查数据库副作用（定时任务的 cron、收藏条数）。
- qwen3.8:27b：**78% → 100%**。v1 的失败（技术题不查知识库、说“已记住”却没调工具）直接驱动了 v2 的修复。

旧的“Tool Call Accuracy”测的其实是关键词路由。它已经改名为离线契约指标（`tool_exposure_rate`），不再冒充模型能力。

## 7. 后端工程

| 问题（重构前） | 方案 |
|---|---|
| `async` 路由里同步查库、embedding、Qdrant，阻塞事件循环 | 同步工具处理器统一放进线程池。实测 1s 同步工具让事件循环卡顿 1000ms，改后 0.1ms |
| 3 个 `while True + sleep` 轮询进程，加上 API 里的 daemon thread，状态存在内存 | arq：事件任务 + cron（`unique`），失败重试，重试耗尽进死信列表；Telegram offset 存 Redis |
| 每个路由重复 `try/except → JSONResponse` | `AppError` 加全局异常处理，统一信封，带 request_id |
| 无限流、无结构化日志、无 request-id | Redis 滑动窗口限流（Redis 故障时放行）、JSON 日志、request-id 中间件 |
| 管理员每次登录或启动都把密码重置为 `password`；硬编码 JWT secret | 只在首次创建时设置；非 dev 环境缺少 secret 时启动直接失败 |
| 测试连开发库并 `DELETE FROM users` | 测试自动使用独立的 `_test` 库并迁移；用金丝雀数据验证开发库不受影响 |

### 有意没做的事

- **全量换成 async SQLAlchemy**：要改 40 个测试文件和 83 处直接构造，而真正的问题（阻塞事件循环）用线程池已经解决。
  sync 的 `def` 路由由 FastAPI 自动放进线程池，这也是官方推荐做法。
- **LangGraph**：选择自研 Runtime，这样能讲清楚每个机制（事件流、checkpoint、审批）背后的原理。

## 8. 真实模型测试发现的问题（单元测试发现不了）

1. 历史里只有最终文本、没有工具记录 → 模型模仿上一轮的“我再搜一次”，直接编造岗位、声称已设好提醒。
2. Ollama 的 `format` 是约束解码，schema 里没声明的字段**根本不会生成**：面试官的 next_question 一直为空，被模板话术替代。
3. 反过来，用 `format="json"` 又让模型不知道哪些字段必填，简历优化输出缺字段。
4. 定时任务解析器把“每天早上 9 点”当成“从现在起每 24 小时”；“8 点半”丢了分钟；“提醒我查看…”被识别成“列出任务”。
5. 护栏的子串匹配把嵌套字段里的 `"ok": false` 当成工具失败，导致误报。
6. 截断后的知识库结果被反解析成字符串，构建引用时崩溃。
7. Windows 上，MCP 首次 `tools/call` 在事件循环里懒加载 numpy，与 stdio 线程死锁。

每一条都有对应的回归测试。

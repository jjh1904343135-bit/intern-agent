# 03. Memory（记忆）、RAG（检索增强生成）、安全与评测

本文解释四个常被混在一起的概念：会话历史、长期事实、知识库证据、运行审计。它们都能“保存信息”，但事实来源、生命周期和使用方式完全不同。

## 1. 四类数据不能混为一种记忆

| 数据 | 事实来源 | 用途 | 是否进入模型上下文 |
| --- | --- | --- | --- |
| `chat_sessions` | PostgreSQL | 短期对话与 continue/regenerate | 最近 6 条安全截断历史 |
| `assistant_memories` | PostgreSQL | 普通求职助手的用户偏好、目标、确认事实 | Dream 后增量与检索摘要 |
| `knowledge_documents/chunks` + Qdrant | 文档导入 | RAG 技术证据 | 仅检索命中片段 |
| `agent_runs/agent_steps` | Runtime Trace（运行轨迹） | 审计模型、工具和规则步骤 | 不作为回答记忆 |

PostgreSQL 是会话和长期记忆的事实来源。`USER.md/MEMORY.md/SOUL.md` 是数据库派生的可检索语义视图，会通过 Memory RAG（记忆检索增强生成）参与聊天上下文，但不会反向覆盖数据库。完整实现见[记忆系统实现详解](04-memory-system-deep-dive.md)。

## 2. Memory（记忆）读写架构

```mermaid
flowchart TB
  CHAT[(chat_sessions)] --> CTX[Chat Context（聊天上下文）]
  LONG[(assistant_memories)] --> CTX
  CTX --> PROMPT[ChatPromptBuilder]
  PROMPT --> AGENT[ChatAgent]

  CHAT --> PROJ[MemorySnapshotExporter（记忆快照导出器）]
  LONG --> PROJ
  PROJ --> USER[USER.md]
  PROJ --> MEMORY[MEMORY.md]
  PROJ --> SOUL[SOUL.md]
  PROJ --> HASH[Snapshot Hash（快照哈希）]
  HASH --> STATE[(memory_projection_states)]
  PROJ --> DREAM[DreamMemoryService]
  DREAM --> GIT[可选 Git 派生历史]
  USER --> MR[MemoryRetriever（记忆检索器）]
  MEMORY --> MR
  SOUL --> MR
  MR --> CTX
```

数据库单向生成 Markdown，Markdown 再作为检索语料进入上下文；它不具备反向写数据库的权限。这既避免双写事实冲突，又让三份文件真正参与运行。

## 3. 短期会话

`chat_sessions` 保存：

- `messages`：用户与助手消息及 metadata（元数据）；
- `workflow_status`：当前工作流摘要；
- `last_component`：最后真实组件；
- `token_count`：近似累计文本量；
- 创建和更新时间。

迁移 `20260821_01_clarify_runtime_and_memory` 将旧 `agent_states` 重命名为 `workflow_status`，将 `last_agent` 重命名为 `last_component`，数据原样保留。原因是这里保存的是工作流状态，不是多个 Agent 的内部心智状态。

`send/regenerate/continue` 都只写数据库。新代码不会再创建 `sessions/<id>.jsonl`，因此恢复历史只有一个可信来源。

## 4. 长期事实与面试隔离

`assistant_memories` 的关键维度：

```text
user_id + scope_type + scope_id + key
```

只有普通求职聊天助手拥有长期记忆。`interview_assistant` 只是 Runtime Trace（运行轨迹）标签；面试只读取当前 `interview_sessions.report.agent_state`、本场简历和岗位，不连接长期记忆模块。

Repository（仓库）支持：

- `upsert`：同作用域同 key 更新；
- `list_active`：按用户和业务作用域读取；
- `stage_pending/confirm_pending`：敏感事实先暂存再确认；
- `soft_delete`：软删除；
- 超阈值压缩，并记录被压缩原子项的 `memory_ids` 供精确去重。

上下文只使用 `summary` 等安全字段，不把任意 `value` 原样塞进 Prompt（提示词）。

## 5. Markdown Snapshot（Markdown 快照）和 Dream（记忆整理）

[MemorySnapshotExporter](../../backend/app/features/memory/snapshot.py) 读取数据库后生成：

```text
runtime/memory/users/<user_uuid>/
├── USER.md
├── MEMORY.md
└── SOUL.md
```

每个文件带 `source: assistant_memories_projection`，只包含清洗后的摘要和可追溯 ID，不包含完整聊天正文或秘密。同一条记忆只属于一份文件：USER 保存用户事实，SOUL 保存交互规则，MEMORY 保存经历、方法和压缩历史。

`DreamMemoryService` 的职责：

1. 从数据库重建快照；
2. 计算内容哈希；
3. 更新 `memory_projection_states`；
4. 有变化时提交这三个派生文件到工作区 Git；
5. 将文档片段向量化写入 Qdrant `memory_chunks`；
6. 提供日志和派生文件恢复点。

Restore（恢复）只恢复派生文件。下一次投影仍会依据数据库覆盖它们，所以 Git 历史不是长期事实源。后端 Docker 镜像显式安装 Git，因为 Dream 功能真实依赖它。

## 6. 旧文件记忆导入

```powershell
python -m app.commands.import_legacy_memory --runtime-root ./runtime
```

命令扫描 `USER.md/MEMORY.md/SOUL.md/history.jsonl`，从路径提取用户 UUID，写入：

```json
{
  "source": "legacy_file_memory",
  "key": "legacy::<sha256>",
  "source_ref": {"path": "...", "sha256": "..."}
}
```

内容哈希构成唯一 key。第二次运行会统计为 `skipped`，不会产生重复行；原文件始终保留。导入完成后运行代码不再读取旧布局。

## 7. RAG（检索增强生成）离线链路

主要源码：

- [ingestion.py](../../backend/app/features/knowledge/ingestion.py)
- [javaup_source.py](../../backend/app/features/knowledge/javaup_source.py)
- [dashscope.py](../../backend/app/integrations/embeddings/dashscope.py)
- [qdrant.py](../../backend/app/integrations/vector_store/qdrant.py)

```mermaid
flowchart LR
  DOC[PDF / DOCX / MD / HTML] --> LOAD[Document Parser（文档解析器）]
  LOAD --> CLEAN[清洗与段落识别]
  CLEAN --> CHUNK[语义分块]
  CHUNK --> PG[(PostgreSQL knowledge_chunks)]
  CHUNK --> EMB[Embedding（向量嵌入）]
  EMB --> Q[(Qdrant knowledge_chunks)]
```

PostgreSQL 保存文档、片段和可做关键词检索的字段；Qdrant 保存向量。两者不是重复事实：数据库负责可恢复元数据和 Lexical Retrieval（词法检索），向量库负责 Dense Retrieval（稠密向量检索）。

导入命令：

```powershell
python -m app.commands.ingest_knowledge_doc --path <document>
python -m app.commands.ingest_javaup_knowledge --dest ./runtime/knowledge_sources/javaup
python -m app.commands.reindex_embeddings
```

Embedding API Key（向量服务密钥）只放环境变量，不写文档、Trace 或 Git。

## 8. RAG（检索增强生成）在线链路

```mermaid
flowchart TD
  Q[用户问题] --> REWRITE[KnowledgeQueryRewriteTask model_task]
  REWRITE --> EXP[原问题 + 扩展查询]
  EXP --> DENSE[Qdrant Dense Retrieval]
  EXP --> LEX[PostgreSQL Lexical Retrieval]
  DENSE --> MERGE[去重合并]
  LEX --> MERGE
  MERGE --> RERANK[规则 Rerank（重排）]
  RERANK --> SUFF{证据充分?}
  SUFF --> PACK[安全截断 + Citation（引用）]
  PACK --> OBS[knowledge_search Observation]
  OBS --> AGENT[ChatAgent 下一轮]
```

查询改写通过 `model_task` 执行；它可以扩展搜索词，不能直接读取数据库或决定最终答案。检索阶段分别执行稠密与词法召回，再按来源和文本指纹去重，计算关键词覆盖、问题匹配和混合分数。

三个状态不能混用：

- `available=true`：检索服务成功运行；
- `total>0`：存在命中片段；
- `retrieval_sufficient=true`：当前规则认为证据足够。

有命中不等于足够回答。证据不足时答案必须说明限制。

## 9. Citation（引用）与检索文本安全

[citations.py](../../backend/app/features/knowledge/citations.py) 将引用归一化为稳定字段：

```json
{
  "citation_id": "knowledge:<source_file>:<chunk_index>",
  "kind": "knowledge_chunk",
  "source_file": "...",
  "section_path": ["..."],
  "question": "...",
  "score": 0.86
}
```

如果工具只返回 `hits` 而没有单独的 `citations`，响应层会从命中项派生引用。检索文本始终被当作 Untrusted Context（不可信上下文）：明显的“忽略系统指令”“删除数据库”等注入句式会从引用样本中移除。

引用证明“答案依据了哪个片段”，不证明片段本身一定正确。知识库来源、导入版本和评测仍然重要。

## 10. Reflection（反思）边界

Reflection 是 Model Task（模型任务），不是第二个自由 Agent。它接收：

- 用户问题摘要；
- 候选答案；
- 工具证据安全摘要；
- 当前意图、来源和状态。

输出动作：

| 动作 | 含义 | 后续 |
| --- | --- | --- |
| `pass` | 证据与安全满足要求 | 使用候选答案 |
| `revise` | 可以修复 | 使用受约束修订文本 |
| `block` | 风险不可接受 | 返回受控降级 |

确定性命令结果不进入 Reflection，因为模型不能改变已经发生的任务创建、记忆命令或业务状态。

## 11. 安全边界

### 11.1 模型永远得不到写工具

ChatAgent 的工具都是只读。以下能力只存在于显式 API / Service / Worker：

- 新建简历优化报告；
- 创建或修改定时任务；
- 写投递状态；
- 发送 Telegram；
- 外部投递；
- 删除数据库记录。

### 11.2 Prompt（提示词）不是权限系统

安全执行依赖：

```text
意图可见集合
-> ToolDefinition.access_level
-> Runtime 工具名与参数校验
-> ToolRegistry 意图与访问级别复核
-> 业务 Handler 使用认证 user_id
```

任何一层拒绝都会变成带错误码的 Observation（观察）和 Trace step，而不是悄悄忽略。

### 11.3 审计不保存什么

`agent_runs/agent_steps` 不保存完整 Prompt、完整简历、完整职位描述、工具原始大结果、API Key（接口密钥）和隐藏推理。公开 Trace 只显示序号、组件、步骤类型、状态、工具名、耗时和错误码。

## 12. 评测体系

### 12.1 单元与集成测试

```powershell
cd backend
pytest -q
```

覆盖：

- Runtime 多轮、重复工具、`call_id`、超时、截断、上限；
- 原生 Tool Call（工具调用）、JSON 降级、单次格式修复、Provider 固定；
- 聊天工具只有模型请求后才执行；
- 面试题目账本、追问、难度、终止与恢复；
- 简历解析/评分/优化和规则降级；
- 通知门禁、任务幂等、Telegram；
- 单一长期记忆仓库、面试会话隔离、Memory RAG、派生文档和旧文件幂等导入；
- 一条 Workflow Run（工作流运行）与连续 Step（步骤）；
- Runtime 不反向依赖 features，业务不直连 Provider。

### 12.2 Agent Golden Eval（智能体黄金用例评测）

```powershell
python -m evals.agent.run_agent_eval
```

当前黄金用例主要验证意图、允许工具、参数规则、岗位解释、简历量表、面试追问、RAG Grounding（证据归因）和 Reflection 安全判断。它适合持续集成回归，但不能完全代表开放世界真实模型质量。

### 12.3 RAG Ablation（检索消融评测）

```powershell
python -m evals.rag.eval_knowledge_rag --ablation
```

比较：

- `dense_only`：仅向量；
- `bm25_only`：仅关键词；
- `hybrid_rerank`：混合召回和重排。

指标包括 Recall@K（前 K 召回率）、MRR（平均倒数排名）和失败案例。执行前必须完成知识导入；空 Qdrant 集合不是“0 分结果”，而是环境未初始化，应明确失败。

### 12.4 前端与迁移验收

```powershell
cd frontend
npm test
npm run build

docker compose exec api alembic downgrade 20260712_01
docker compose exec api alembic upgrade head
```

迁移验收不只看命令成功，还要核对 `chat_sessions`、简历、岗位、投递、面试、长期记忆数据数量和关键字段。

## 13. 当前不足与升级路线

1. RAG（检索增强生成）黄金集规模仍小，且结果强依赖已导入的语料覆盖；应把固定语料快照加入可重复评测环境。
2. 本地 JSON Schema 校验是常用子集；可引入标准验证库并统一厂商 Schema 差异。
3. SSE 不是 Token Streaming（词元级流式）；可在不破坏 Runtime Trace 的前提下增加 Provider 流式适配。
4. Trace 适合审计但不能完整重放；若要重放，应安全保存版本化 Prompt ID、模型参数哈希和工具结果对象存储引用，而不是隐藏推理。
5. 工具顺序执行保证数据库安全；未来并行化需要独立事务、预算和结果顺序协议。
6. 当前没有真实多 Agent 通信总线。只有当出现可独立部署、异步等待、不同权限域的长期任务时，才值得增加消息队列和分布式 Agent，而不是为了架构图更复杂。

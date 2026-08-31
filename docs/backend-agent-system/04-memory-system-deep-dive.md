# 04. Memory System（记忆系统）实现详解

本文只讲 InternAgent 的记忆系统，而且以当前代码为准。目标不是把所有历史文本塞给模型，而是在有限 Context Window（上下文窗口）内，稳定取回“当前问题真正需要的用户事实、交互规则和历史经验”。

主要代码：

- [repository.py](../../backend/app/features/memory/repository.py)：数据库原子记忆读写、软删除和压缩；
- [snapshot.py](../../backend/app/features/memory/snapshot.py)：把原子记忆编译为 `USER.md/SOUL.md/MEMORY.md`；
- [retrieval.py](../../backend/app/features/memory/retrieval.py)：文件解析、BM25（词法相关性）、Dense Retrieval（稠密向量召回）、MMR（最大边际相关性）和增量去重；
- [dream.py](../../backend/app/features/memory/dream.py)：投影、向量索引和 Git 版本编排；
- [chat/context.py](../../backend/app/features/chat/context.py)：把召回结果装配进聊天 Prompt（提示词）；
- [interviews/workflow.py](../../backend/app/features/interviews/workflow.py)：面试只使用当前会话状态，不连接长期记忆。

## 1. 先明确要解决的问题

如果每轮聊天都直接读取全部历史，会出现四个问题：

1. 上下文越来越长，成本和延迟持续上升；
2. 旧事实与新事实同时出现，模型不知道信哪个；
3. `USER.md`、`MEMORY.md` 和数据库保存同一内容时会重复注入；
4. 面试中的临时表现如果写成长久画像，会污染普通求职助手。

因此当前设计把信息分成四层：

| 层 | 存储 | 生命周期 | 用途 |
| --- | --- | --- | --- |
| 短期对话 | `chat_sessions.messages` | 一个聊天会话 | 保留最近对话、支持 continue/regenerate |
| 原子长期记忆 | `assistant_memories` | 跨聊天会话 | 保存可更新、可删除、可追溯的用户事实 |
| 记忆文档 | `USER.md/SOUL.md/MEMORY.md` | Dream 生成的版本化投影 | 组织语义边界，并作为 Memory RAG（记忆检索增强生成）语料 |
| 面试会话记忆 | `interview_sessions.report.agent_state` | 仅当前面试会话 | 题目账本、评分累计、难度和会话摘要 |

`agent_runs/agent_steps` 是 Trace（运行轨迹），用于审计，不属于回答记忆。

## 2. 总体数据流

```mermaid
flowchart TB
  subgraph Write[写入与整理]
    C[明确记忆写入/已确认事实] --> DB[(assistant_memories 原子记忆)]
    DB --> D[Dream Memory Compiler<br/>记忆编译器]
    D --> U[USER.md 用户事实]
    D --> S[SOUL.md 交互规则]
    D --> M[MEMORY.md 经历与方法]
    U --> E[Embedding 向量化]
    S --> E
    M --> E
    E --> Q[(Qdrant memory_chunks)]
    D --> G[Git 版本历史]
    D --> P[(memory_projection_states 游标)]
  end

  subgraph Read[聊天上下文读取]
    MSG[当前问题] --> R[MemoryRetriever]
    HIST[(chat_sessions 最近消息)] --> R
    Q --> R
    U --> R
    S --> R
    M --> R
    P --> R
    DB -->|Dream 后新增 Delta| R
    R --> DD[精确去重 + MMR]
    DD --> CTX[受长度限制的记忆上下文]
    CTX --> A[ChatAgent]
  end

  subgraph Interview[严格隔离]
    IS[(interview_sessions)] --> IW[InterviewWorkflow]
  end
```

关键点是：Markdown（标记文档）既不是独立事实源，也不是摆设。它由数据库生成，但会真实参与运行时检索。数据库负责“哪条事实有效”，Markdown 负责“怎样组织和检索这些事实”。

## 3. `assistant_type` 到底是什么

旧设计把长期记忆按 `ai_assistant/interview_assistant` 分区。这个设计看似隔离，实际暗示面试助手也应拥有跨会话记忆，容易把某次面试的薄弱项永久带入下一场面试。

现在的边界是：

- `assistant_type` 仍保留在 Runtime Trace（运行轨迹）中，用来说明本次模型调用属于聊天、面试、简历还是通知；
- `assistant_memories` 不再有 `assistant_type` 列，因为只有普通求职聊天助手拥有长期记忆；
- 面试状态只存在于当前 `interview_sessions`，结束后不会成为长期用户判断。

长期记忆仍保留 `scope_type/scope_id`。它们不是助手命名空间，而是业务作用域，例如全局偏好、某份简历或某个岗位相关事实。

迁移 [20260824_01_strengthen_memory_rag.py](../../backend/alembic/versions/20260824_01_strengthen_memory_rag.py) 会把意外存在的历史面试记忆标记为 `legacy_interview_memory` 并软删除，再移除长期记忆表的助手类型列，因此旧数据不会悄悄进入新上下文。

## 4. 原子记忆的数据结构

一条长期记忆不是一段完整聊天，而是一条可以独立更新的事实：

```json
{
  "id": "9c...",
  "user_id": "7a...",
  "scope_type": "global",
  "scope_id": null,
  "memory_kind": "preference",
  "key": "target_city",
  "value": {"city": "上海"},
  "summary": "目标城市为上海",
  "confidence": 0.9,
  "source": "chat_turn",
  "source_ref": {"message_id": "user-123", "request_id": "req-456"}
}
```

各字段的作用：

- `key` 是 Canonical Key（规范键）。同一作用域的 `target_city` 再次写入会更新，不会新增冲突行；
- `value` 保存结构化值，供业务代码使用；
- `summary` 是允许进入模型上下文的短文本，避免把完整简历或原始对话注入 Prompt；
- `confidence` 表示事实可信度，不代表模型输出概率；
- `source/source_ref` 保存来源类型与消息 ID，用于审计和去重；
- `deleted_at/expires_at` 支持软删除和过期，不破坏审计历史。

仓库唯一身份近似为：

```text
user_id + scope_type + coalesce(scope_id) + key
```

主要写入代码的形状如下：

```python
repository.upsert(
    user_id=user_id,
    scope_type="global",
    key="target_city",
    memory_kind="preference",
    value={"city": "上海"},
    summary="目标城市为上海",
    source="chat_turn",
    source_ref={"message_id": message_id},
)
```

敏感或不确定事实可以先使用 `stage_pending`，确认后再调用 `confirm_pending`。`pending` 类型不会被 `list_active`、Dream 或聊天上下文读取。

## 5. 三份 Markdown 分别保存什么

三份文档必须 Exclusive Ownership（排他归属），同一条原子记忆只能进入其中一份：

| 文档 | `memory_kind` | 例子 |
| --- | --- | --- |
| `USER.md` | `profile_fact/preference/goal/constraint/job_preference` | 目标岗位、城市、技能、稳定约束 |
| `SOUL.md` | `interaction_style/assistant_preference` | 先给结论、不要宽泛、代码解释深度 |
| `MEMORY.md` | 其余非 pending 类型，如 `episode/procedure/compressed_summary` | 项目经历、处理过的问题、可复用方法 |

`MEMORY.md` 不再复制 USER 和 SOUL 的全部内容，也不保存最近会话索引。否则检索时一定会重复。

每条文档片段包含机器可读元数据：

```markdown
## preference:target_city
<!-- memory-meta: {"canonical_keys":["global:target_city"],"memory_ids":["9c..."],"source_message_ids":["user-123"]} -->
目标城市为上海
```

这些 HTML Comment（HTML 注释）不会影响人阅读，却让程序能用稳定 ID 去重，而不是比较易变化的自然语言。

## 6. Dream（记忆整理）到底做什么

Dream 现在是 Memory Compiler（记忆编译器），不是一个暗中思考的 Agent（智能体）。执行 `/dream` 或后台周期任务时，它按固定步骤运行：

```mermaid
sequenceDiagram
  participant W as DreamMemoryService
  participant DB as PostgreSQL
  participant X as MemorySnapshotExporter
  participant F as USER/SOUL/MEMORY
  participant I as MemoryProjectionIndex
  participant Q as Qdrant
  participant G as Git

  W->>DB: list_active + latest_updated_at
  DB-->>W: 原子记忆 + 新游标
  W->>X: export_projection
  X->>F: 按 memory_kind 排他写入
  X-->>W: snapshot_hash + memory_ids
  W->>G: 内容变化时 commit
  W->>I: index(workspace, snapshot_hash)
  I->>Q: 删除该 user_id 的旧片段
  I->>Q: 写入新向量与 Payload
  W->>DB: 更新 projection state 与游标
```

Qdrant Payload（向量库载荷）包含：

```json
{
  "user_id": "7a...",
  "document_type": "USER",
  "heading": "preference:target_city",
  "content": "目标城市为上海",
  "memory_ids": ["9c..."],
  "canonical_keys": ["global:target_city"],
  "source_message_ids": ["user-123"],
  "snapshot_hash": "sha256...",
  "chunk_id": "uuid5..."
}
```

所有向量查询都用 `user_id` 做强制 Filter（过滤），防止跨用户召回。若 Qdrant 或 Embedding（向量嵌入）暂时失败，Markdown 和 Git 仍会生成，`vector_indexed=false` 会写入投影状态，在线读取自动退化到本地 BM25，而不是让聊天失败。

Git 记录的是派生文档版本。`/dream-restore` 恢复文件并重建索引，但不会反向修改数据库原子事实；下一次正常 Dream 仍可能依据数据库重新生成文件。

## 7. 一次聊天如何构建记忆上下文

`ChatWorkflow` 先取得当前消息和会话历史，然后调用：

```python
memory = self.context.load_memory(
    user_id=user_id,
    query=effective_message,
    recent_messages=history,
)
```

`MemoryRetriever.recall` 的顺序如下：

1. 读取并解析三份 Markdown；
2. 固定取最多 3 条 SOUL Core（核心交互规则）；
3. 对剩余片段计算 BM25 分数；
4. 如果 Dream 已成功建立向量索引，再查询 Qdrant Dense Score（稠密分数）；
5. 按 `0.55 * lexical + 0.45 * dense` 合并相关性；
6. 用 MMR 选择最多 5 个不重复片段；
7. 读取 Dream 游标之后更新的数据库 Delta（增量记忆）；
8. 按 ID、来源消息和压缩包含关系去重；
9. 最终文本截断到 `memory_context_char_limit`，默认 2400 字符。

送给 PromptBuilder（提示词构建器）的结构是：

```text
[SOUL 核心交互规则]
- 先给结论，再解释原因

[Memory RAG 召回]
- 用户目标城市为上海
- 用户做过 Kafka 可靠性项目

[Dream 后新增记忆]
- 用户本周新增目标：准备 Java 实习面试
```

SOUL Core 不再参加后续候选排序，避免它既作为固定规则又作为 RAG 结果出现两次。

## 8. BM25、Dense Retrieval 和 MMR 算法

### 8.1 BM25（最佳匹配 25）

BM25 根据词频、词的稀有程度和文档长度计算 Lexical Relevance（词法相关性）：

```text
score(D,Q) = Σ IDF(q) * f(q,D)*(k1+1)
             / (f(q,D) + k1*(1-b+b*|D|/avgdl))
```

当前实现使用 `k1=1.5`、`b=0.75`，并为中文补充相邻双字词。它适合识别“Kafka”“上海”“Java”这类明确词语。

### 8.2 Dense Retrieval（稠密向量召回）

Embedding（向量嵌入）把问题和记忆片段映射为向量，Qdrant 使用 Cosine Similarity（余弦相似度）召回语义接近内容。它能匹配“想去上海工作”和“目标城市为上海”这种不完全同词的表达。

BM25 和 Dense Retrieval 是互补关系：前者精确，后者能处理同义表达。当前实现做加权融合：

```text
relevance = 0.55 * bm25_normalized + 0.45 * dense_score
```

### 8.3 MMR（最大边际相关性）

仅按相关性取 Top-K（前 K 项），经常会选出五条意思相同的内容。MMR 每次选择：

```text
MMR(d) = lambda * relevance(d, query)
       - (1 - lambda) * max_similarity(d, selected)
```

当前 `lambda=0.75`：75% 重视与问题相关，25% 惩罚与已选片段重复。值越接近 1 越偏向相关性，越接近 0 越偏向多样性。

## 9. Delta（增量记忆）为什么必须存在

Dream 不是每条记忆写入后立即执行。如果只查 Markdown，新写入但尚未投影的事实会暂时消失。

`memory_projection_states.last_memory_updated_at` 保存最近一次成功投影包含到什么时间。在线读取额外执行：

```text
assistant_memories.updated_at > last_memory_updated_at
```

得到的就是 Delta（增量记忆）。下一次 Dream 完成后游标前移，这些事实进入 Markdown 和 Qdrant，不再属于 Delta。

如果用户从未执行过 Dream，游标为空，此时所有有效原子记忆都会被当作 Delta 读取。因此系统不会因为快照尚不存在而“失忆”。

## 10. 上下文重复如何处理

去重优先用身份，再用语义：

```text
当前用户消息
  > 当前工具观察
  > 最近会话消息
  > Markdown RAG 片段
  > Delta 压缩摘要
```

具体规则：

1. Markdown 片段的 `memory_ids` 已包含某条数据库记忆，Delta 删除同 ID 项；
2. 记忆的 `source_message_ids` 已存在于最近会话，删除该记忆，避免刚说完的话被“长期记忆”再说一遍；
3. `compressed_summary.source_ref.memory_ids` 记录它压缩了哪些原子项；如果详细项已经入选，压缩摘要不再入选；
4. 身份去重后，MMR 再抑制语义近似片段；
5. 最后执行统一长度限制，不能让记忆挤占用户问题和工具证据空间。

这比 `set(summary_text)` 更可靠，因为摘要文案修改后 ID 仍稳定，两条措辞相似但含义不同的事实也不会被误删。

## 11. 面试为何不使用长期记忆

面试的目标是模拟“面试官在这一场会话里根据简历、JD 和当前回答进行判断”。如果读取普通助手长期记忆，会产生污染：

- 模型可能提前知道用户某个薄弱项，不再根据本场回答公平判断；
- 上一场面试的错误会被下一场继承；
- 用户画像中的表达偏好可能改变面试官行为。

因此面试只使用：

```text
interview_sessions.messages
+ interview_sessions.report.agent_state
+ 本场开始时显式选定的 resume/job
```

`agent_state` 内部包含题目账本、覆盖度、累计评分、难度、追问策略和软压缩后的 `session_summary`。`InterviewWorkflow` 不导入 `features.memory`，也不读写 `assistant_memories`、`USER.md`、`SOUL.md`、`MEMORY.md`。

这里的 `interview_assistant` 只是一条 Runtime Trace 标签，不能据此获得长期记忆权限。

## 12. 失败与安全策略

| 故障 | 行为 |
| --- | --- |
| Markdown 不存在 | 使用全部有效数据库记忆作为 Delta |
| Qdrant 不可用 | 退化到本地 BM25，不中断聊天 |
| Embedding 失败 | Dream 保留 Markdown/Git，标记 `vector_indexed=false` |
| 一条文档元数据损坏 | 忽略该片段，不把不明文本直接注入模型 |
| 投影内容重复 | `memory_id/source_message_id` 精确去重后执行 MMR |
| 记忆过多 | 仓库压缩 + RAG Top-K + 最终字符限制 |
| 面试尝试接入长期记忆 | 架构测试检查源码依赖，数据库也不存在面试记忆命名空间 |

原始 Prompt、完整简历、完整对话和 API Key（接口密钥）不会写入 Markdown 或 Qdrant Payload。投影只使用 `summary` 和安全元数据。

## 13. 如何调试一条记忆

建议按下面顺序，而不是直接看模型答案：

1. 查 `assistant_memories`：事实是否有效，`key/summary/source_ref` 是否正确；
2. 执行 `/dream`：返回状态是否 `completed/no_changes`；
3. 看 `runtime/memory/users/<user_id>/`：该事实是否只出现在一份文档；
4. 查 `memory_projection_states`：游标、哈希、`vector_indexed` 是否更新；
5. 查 Qdrant `memory_chunks`：Payload 的 `user_id/memory_ids/snapshot_hash` 是否匹配；
6. 在 `ChatContextAssembler.load_memory` 断点查看 `soul_core/rag_items/delta_items`；
7. 最后才检查 Prompt 和回答。

常用测试：

```powershell
cd backend
pytest tests/memory/test_assistant_memory_repository.py -q
pytest tests/memory/test_memory_snapshot_exporter.py -q
pytest tests/memory/test_memory_retrieval.py -q
pytest tests/interview/test_interview_short_memory.py -q
pytest tests/chat/test_chat_stream.py -q
```

## 14. 当前仍可继续增强的地方

当前实现已经解决事实源、文件参与运行、增量可见和面试污染问题，但还有明确升级空间：

- 自动记忆提取仍应坚持“模型提出候选、规则过滤、敏感事实需确认”，不能让 ChatAgent 直接拥有数据库写工具；
- BM25 的中文分词目前是轻量字符与双字词，可替换为更稳定的中文 Tokenizer（分词器）；
- 加权融合可以升级为 RRF（倒数排名融合），降低不同评分尺度带来的影响；
- 可为记忆增加重要度、最后使用时间和衰减分数，避免长期保留低价值事实；
- Git Restore（恢复）目前恢复派生文件，不回滚数据库事实；如果要做真正事实回滚，应提供显式、可审计的数据库恢复命令。

最重要的判断标准不是“存了多少”，而是：当前问题需要时能召回，不需要时不污染，来源可追溯，用户可以更新或删除。

# RAG 词法召回消融：LIKE+内存BM25 → Postgres 全文检索

数据：`backend/evals/rag/rag_eval_cases.jsonl`（8 条，样本量小，结论只看方向），知识库共 2448 个 chunk。

| 词法召回 | Recall@3 | Recall@5 | MRR |
|---|---|---|---|
| 旧：LIKE 取最近创建的 100 行，再在内存里算 BM25 | 0.25 | 0.38 | 0.28 |
| **新：Postgres tsvector（jieba 分词）+ GIN + ts_rank_cd，全量排序** | **0.88** | **0.88** | **0.60** |

逐条变化：mysql-index None→3、jvm-memory 5→1、spring-transaction None→2、
javaup-spring-transaction-failure None→2、javaup-netty-zero-copy None→1、thread-pool 1→2。

**根因**：旧实现的候选集是 `ORDER BY created_at DESC LIMIT limit*5`。相关文档只要不在最近创建的
那 100 行里，就永远进不了 BM25 打分。名字叫 BM25，实际只是在一个按时间截断的小样本上排序。

**方案**：
- 应用侧用 jieba 搜索模式分词，写入 `to_tsvector('simple', …)`。question 字段权重 A，正文权重 B。
  这样不需要安装 zhparser，任何标准 Postgres 都能用。
- 查询分词后用 OR 构造 tsquery（召回阶段宁可多召回），在数据库侧用 `ts_rank_cd`
  （cover density，考虑词频和词项邻近度）对全量排序。
- 后面接交叉编码器精排（`BAAI/bge-reranker-base`，fastembed ONNX，在本地 CPU 上运行），
  拿不到模型时退回启发式加权。

复现：`python /d/tmp/refactor-scripts/lexical_ablation.py`（脚本逻辑同 `evals/rag` 的 BM25-only 模式）

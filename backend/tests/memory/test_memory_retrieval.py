from pathlib import Path

from app.features.memory.retrieval import MemoryChunk, bm25_scores, mmr_select, parse_memory_documents
from app.features.memory.snapshot import MemorySnapshotExporter

USER_ID = "22222222-2222-2222-2222-222222222222"


def test_bm25_prefers_query_relevant_memory_and_mmr_avoids_near_duplicates(tmp_path: Path) -> None:
    exporter = MemorySnapshotExporter(runtime_root=tmp_path)
    result = exporter.write_projection(
        user_id=USER_ID,
        memories=[
            {"id": "1", "memory_kind": "episode", "scope_type": "global", "key": "kafka-a",
             "summary": "Kafka 消息可靠性使用幂等生产者与事务"},
            {"id": "2", "memory_kind": "episode", "scope_type": "global", "key": "kafka-b",
             "summary": "Kafka 消息可靠性依靠幂等生产与事务机制"},
            {"id": "3", "memory_kind": "episode", "scope_type": "global", "key": "redis",
             "summary": "Redis 缓存穿透使用布隆过滤器"},
        ],
    )
    chunks = parse_memory_documents(Path(result["workspace"]))
    scores = bm25_scores("Kafka 可靠性", chunks)
    ranked = sorted((chunk.with_relevance(scores[chunk.chunk_id]) for chunk in chunks), key=lambda x: x.relevance, reverse=True)
    selected = mmr_select(ranked, limit=2, lambda_value=0.55)
    assert "Kafka" in selected[0].content
    assert len({item.chunk_id for item in selected}) == 2


def test_mmr_formula_balances_relevance_and_redundancy() -> None:
    chunks = [
        MemoryChunk("a", "MEMORY", "a", "Java Spring 后端项目", (), (), (), 1.0),
        MemoryChunk("b", "MEMORY", "b", "Java Spring 后端项目实践", (), (), (), 0.95),
        MemoryChunk("c", "USER", "c", "目标城市上海", (), (), (), 0.75),
    ]
    selected = mmr_select(chunks, limit=2, lambda_value=0.5)
    assert selected[0].chunk_id == "a"
    assert selected[1].chunk_id == "c"

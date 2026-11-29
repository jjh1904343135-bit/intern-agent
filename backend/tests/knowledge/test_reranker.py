"""两阶段检索：交叉编码器分数与启发式分数加权；模型不可用时退回启发式。"""

from __future__ import annotations

from app.core.settings import settings
from app.features.knowledge import rag
from app.features.knowledge.rag import KnowledgeSearchHit, merge_and_rerank_hits


def _hit(chunk: int, text: str, lexical: float) -> KnowledgeSearchHit:
    return KnowledgeSearchHit(
        chunk_id=f"c{chunk}", score=lexical, text=text, question=None, section_path=[], source_file="kb.md",
        metadata={"document_id": "d", "chunk_index": chunk, "lexical_score": lexical, "retrieval_channel": "lexical"},
    )


def test_cross_encoder_overrides_heuristic_order(monkeypatch):
    monkeypatch.setattr(settings, "rerank_weight", 0.8)
    # 启发式更偏向 c1（词面重合高），交叉编码器判断 c2 才真正回答问题
    monkeypatch.setattr(rag, "cross_encoder_scores", lambda query, docs: [0.05 if "缓存" in d else 0.95 for d in docs])
    hits = merge_and_rerank_hits(
        query="JVM 内存区域",
        query_keywords=["JVM", "内存"],
        dense_hits=[],
        lexical_hits=[_hit(1, "JVM 内存 缓存 JVM 内存 相关术语堆砌", 1.0), _hit(2, "运行时数据区包括堆、虚拟机栈、方法区", 0.3)],
        limit=2,
    )
    assert [h.chunk_id for h in hits] == ["c2", "c1"]
    assert hits[0].metadata["cross_encoder_score"] == 0.95
    assert "heuristic_score" in hits[0].metadata


def test_falls_back_to_heuristic_when_model_unavailable(monkeypatch):
    monkeypatch.setattr(rag, "cross_encoder_scores", lambda query, docs: None)
    hits = merge_and_rerank_hits(query="JVM", query_keywords=["JVM"], dense_hits=[], lexical_hits=[_hit(1, "JVM 堆", 0.9)], limit=1)
    assert "cross_encoder_score" not in hits[0].metadata
    assert hits[0].metadata["rerank_score"] > 0

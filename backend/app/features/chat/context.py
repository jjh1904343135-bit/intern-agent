from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.core.settings import settings
from app.features.memory.retrieval import MemoryRetriever


AI_ASSISTANT_TYPE = "ai_assistant"  # Runtime trace label, not a long-term-memory namespace.


class ChatContextAssembler:
    """Assemble bounded memory context from documents and fresh database deltas."""

    def __init__(self, db: Session) -> None:
        self.db = db
        self.retriever = MemoryRetriever(db, runtime_root=settings.memory_runtime_root)

    def load_memory(
        self, *, user_id: str, query: str, recent_messages: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        try:
            return self.retriever.recall(
                user_id=user_id, query=query, recent_messages=recent_messages or []
            )
        except Exception:
            self.db.rollback()
            return {
                "count": 0, "soul_core": [], "rag_items": [], "delta_items": [],
                "memory_snapshot": {"available": False, "item_count": 0, "char_count": 0},
                "retrieval": {"strategy": "hybrid_bm25_dense_mmr", "error": "memory_load_failed"},
            }

    @staticmethod
    def memory_text(memory: dict[str, Any]) -> str:
        blocks: list[str] = []
        soul = [str(item.get("content") or "").strip() for item in memory.get("soul_core") or []]
        if soul:
            blocks.append("[SOUL 核心交互规则]\n" + "\n".join(f"- {value}" for value in soul if value))
        recalled = [str(item.get("content") or "").strip() for item in memory.get("rag_items") or []]
        if recalled:
            blocks.append("[Memory RAG 召回]\n" + "\n".join(f"- {value}" for value in recalled if value))
        delta = [str(item.get("summary") or "").strip() for item in memory.get("delta_items") or []]
        if delta:
            blocks.append("[Dream 后新增记忆]\n" + "\n".join(f"- {value}" for value in delta if value))
        return "\n\n".join(blocks)[: settings.memory_context_char_limit]


__all__ = ["AI_ASSISTANT_TYPE", "ChatContextAssembler"]

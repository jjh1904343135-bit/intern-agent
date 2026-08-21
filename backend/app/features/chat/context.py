from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.features.memory.repository import AssistantMemoryRepository
from app.features.memory.snapshot import MemorySnapshotExporter


AI_ASSISTANT_TYPE = "ai_assistant"


class ChatContextAssembler:
    """从数据库装配聊天需要的长期记忆；Markdown 只作为派生快照元数据。"""

    def __init__(self, db: Session) -> None:
        self.db = db

    def load_memory(self, *, user_id: str) -> dict[str, Any]:
        try:
            items = AssistantMemoryRepository(self.db).list_active(
                user_id=user_id,
                assistant_type=AI_ASSISTANT_TYPE,
                limit=12,
            )
        except Exception:
            self.db.rollback()
            return {
                "assistant_type": AI_ASSISTANT_TYPE,
                "count": 0,
                "items": [],
                "error": "memory_load_failed",
            }

        safe_items = [
            {
                key: item.get(key)
                for key in (
                    "key",
                    "memory_kind",
                    "scope_type",
                    "summary",
                    "confidence",
                    "source",
                    "source_ref",
                )
            }
            for item in items
        ]
        return {
            "assistant_type": AI_ASSISTANT_TYPE,
            "count": len(safe_items),
            "items": safe_items,
            "memory_snapshot": self._snapshot_metadata(user_id=user_id),
        }

    @staticmethod
    def memory_text(memory: dict[str, Any]) -> str:
        summaries = (
            str(item.get("summary") or "")[:300]
            for item in memory.get("items") or []
            if item.get("summary")
        )
        return "\n".join(summaries)[:1800]

    @staticmethod
    def _snapshot_metadata(*, user_id: str) -> dict[str, Any]:
        try:
            exporter = MemorySnapshotExporter()
            snapshot = exporter.read_snapshot(
                user_id=user_id,
                assistant_type=AI_ASSISTANT_TYPE,
            )
            return exporter.public_metadata(snapshot)
        except Exception:
            return {"available": False, "item_count": 0, "char_count": 0}


__all__ = ["AI_ASSISTANT_TYPE", "ChatContextAssembler"]

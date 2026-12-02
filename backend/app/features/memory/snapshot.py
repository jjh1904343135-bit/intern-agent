"""Compile atomic database memories into three searchable Markdown documents."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

SNAPSHOT_VERSION = "memory_projection_v3"
DEFAULT_RUNTIME_ROOT = Path("/app/runtime")

USER_KINDS = {"profile_fact", "preference", "goal", "constraint", "job_preference"}
SOUL_KINDS = {"interaction_style", "assistant_preference"}


class MemorySnapshotExporter:
    """Project each memory into exactly one of USER, SOUL or MEMORY."""

    def __init__(self, *, runtime_root: str | Path | None = None, item_limit: int = 200):
        from app.core.settings import settings

        self.runtime_root = Path(runtime_root or settings.memory_runtime_root or DEFAULT_RUNTIME_ROOT)
        self.item_limit = max(1, item_limit)

    def workspace_path(self, *, user_id: str) -> Path:
        safe_user_id = self._validate_user_id(user_id)
        base = (self.runtime_root / "memory" / "users").resolve()
        path = (base / safe_user_id).resolve()
        if not path.is_relative_to(base):
            raise ValueError("memory projection path escaped runtime root")
        return path

    def snapshot_path(self, *, user_id: str) -> Path:
        return self.workspace_path(user_id=user_id) / "MEMORY.md"

    def export_projection(self, *, db: "Session", user_id: str) -> dict[str, Any]:
        from app.features.memory.repository import AssistantMemoryRepository

        repository = AssistantMemoryRepository(db)
        memories = repository.list_active(user_id=user_id, limit=self.item_limit)
        return self.write_projection(
            user_id=user_id,
            memories=memories,
            last_memory_updated_at=repository.latest_updated_at(user_id=user_id),
        )

    def write_projection(
        self, *, user_id: str, memories: list[dict[str, Any]],
        last_memory_updated_at: datetime | None = None,
    ) -> dict[str, Any]:
        files = self._render_files(
            user_id=user_id, memories=memories, generated_at=last_memory_updated_at
        )
        workspace = self.workspace_path(user_id=user_id)
        workspace.mkdir(parents=True, exist_ok=True)
        for name, content in files.items():
            (workspace / name).write_text(content, encoding="utf-8")
        canonical = json.dumps(memories, ensure_ascii=False, sort_keys=True, default=str)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        memory_ids = sorted(str(item.get("id")) for item in memories if item.get("id"))
        return {
            "available": True,
            "path": (workspace / "MEMORY.md").as_posix(),
            "workspace": workspace.as_posix(),
            "item_count": len(memories),
            "char_count": sum(len(value) for value in files.values()),
            "snapshot_hash": digest,
            "last_memory_updated_at": last_memory_updated_at,
            "memory_ids": memory_ids,
            "files": sorted(files),
        }

    def export_snapshot(self, *, db: "Session", user_id: str, include_pending: bool = False) -> dict[str, Any]:
        return self.export_projection(db=db, user_id=user_id)

    def read_snapshot(self, *, user_id: str) -> dict[str, Any]:
        path = self.snapshot_path(user_id=user_id)
        if not path.exists():
            return {"available": False, "path": path.as_posix(), "item_count": 0, "char_count": 0}
        content = path.read_text(encoding="utf-8")
        return {
            "available": True,
            "path": path.as_posix(),
            "item_count": content.count("<!-- memory-meta:"),
            "char_count": len(content),
            "content": content,
        }

    @staticmethod
    def public_metadata(snapshot: dict[str, Any] | None) -> dict[str, Any]:
        if not snapshot:
            return {"available": False, "item_count": 0, "char_count": 0}
        return {
            "available": bool(snapshot.get("available")),
            "path": str(snapshot.get("path") or "").replace("\\", "/") or None,
            "item_count": int(snapshot.get("item_count") or 0),
            "char_count": int(snapshot.get("char_count") or 0),
            "snapshot_hash": snapshot.get("snapshot_hash"),
            "error": snapshot.get("error"),
        }

    def _render_files(
        self, *, user_id: str, memories: list[dict[str, Any]], generated_at: datetime | None
    ) -> dict[str, str]:
        timestamp = generated_at or datetime(1970, 1, 1, tzinfo=timezone.utc)
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        generated = timestamp.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        header = (
            f"---\nversion: {SNAPSHOT_VERSION}\nuser_id: \"{user_id}\"\n"
            f"generated_at: \"{generated}\"\nsource: \"assistant_memories_projection\"\n---\n\n"
        )
        user_rows, soul_rows, history_rows = [], [], []
        for memory in memories[: self.item_limit]:
            kind = str(memory.get("memory_kind") or "memory")
            if kind in USER_KINDS:
                user_rows.append(memory)
            elif kind in SOUL_KINDS:
                soul_rows.append(memory)
            else:
                history_rows.append(memory)
        return {
            "USER.md": header + "# 用户画像（USER）\n\n" + self._format_memories(user_rows),
            "SOUL.md": header + "# 交互规则（SOUL）\n\n" + self._format_memories(soul_rows),
            "MEMORY.md": header + "# 经历与方法（MEMORY）\n\n" + self._format_memories(history_rows),
        }

    def _format_memories(self, memories: list[dict[str, Any]]) -> str:
        if not memories:
            return "暂无记录。\n"
        sections: list[str] = []
        for item in memories:
            kind = self._clean_token(item.get("memory_kind") or "memory")
            key = self._clean_token(item.get("key") or "memory")
            summary = self._clean_summary(item.get("summary") or "") or "暂无摘要。"
            source_ref = item.get("source_ref") if isinstance(item.get("source_ref"), dict) else {}
            source_ids = self._source_message_ids(source_ref)
            meta = {
                "memory_ids": [str(item["id"])] if item.get("id") else [],
                "canonical_keys": [f"{item.get('scope_type') or 'global'}:{key}"],
                "source_message_ids": source_ids,
            }
            sections.extend([
                f"## {kind}:{key}",
                f"<!-- memory-meta: {json.dumps(meta, ensure_ascii=False, sort_keys=True)} -->",
                summary,
                "",
            ])
        return "\n".join(sections)

    @staticmethod
    def _source_message_ids(source_ref: dict[str, Any]) -> list[str]:
        values: list[str] = []
        for key in ("message_id", "source_message_id"):
            if source_ref.get(key):
                values.append(str(source_ref[key]))
        for value in source_ref.get("message_ids") or []:
            values.append(str(value))
        return sorted(set(values))

    @staticmethod
    def _validate_user_id(user_id: str) -> str:
        try:
            return str(UUID(str(user_id)))
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid user_id for memory projection") from exc

    @staticmethod
    def _clean_token(value: Any) -> str:
        token = re.sub(r"[^A-Za-z0-9_.:-]+", "_", str(value or "unknown").strip())
        return token.strip("_") or "unknown"

    @staticmethod
    def _clean_summary(value: Any) -> str:
        return re.sub(r"\s+", " ", str(value or "").replace("\r", " ").replace("\n", " ")).strip()

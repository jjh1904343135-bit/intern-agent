"""Database-derived Markdown views. These files are never read as memory truth."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import text

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

ALLOWED_ASSISTANT_TYPES = {"ai_assistant", "interview_assistant"}
SNAPSHOT_VERSION = "memory_projection_v2"
DEFAULT_RUNTIME_ROOT = Path("/app/runtime")


class MemorySnapshotExporter:
    """Export USER.md/MEMORY.md/SOUL.md from database rows only."""

    def __init__(self, *, runtime_root: str | Path = DEFAULT_RUNTIME_ROOT, item_limit: int = 100):
        self.runtime_root = Path(runtime_root)
        self.item_limit = max(1, item_limit)

    def workspace_path(self, *, user_id: str, assistant_type: str) -> Path:
        safe_user_id = self._validate_user_id(user_id)
        safe_type = self._validate_assistant_type(assistant_type)
        base = (self.runtime_root / "memory" / "users").resolve()
        path = (base / safe_user_id / safe_type).resolve()
        if not path.is_relative_to(base):
            raise ValueError("memory projection path escaped runtime root")
        return path

    def snapshot_path(self, *, user_id: str, assistant_type: str) -> Path:
        return self.workspace_path(user_id=user_id, assistant_type=assistant_type) / "MEMORY.md"

    def export_projection(self, *, db: "Session", user_id: str, assistant_type: str) -> dict[str, Any]:
        from app.features.memory.repository import AssistantMemoryRepository

        assistant_type = self._validate_assistant_type(assistant_type)
        memories = AssistantMemoryRepository(db).list_active(
            user_id=user_id, assistant_type=assistant_type, limit=self.item_limit
        )
        sessions, last_session_updated_at = self._session_projection(
            db=db, user_id=user_id, assistant_type=assistant_type
        )
        return self.write_projection(
            user_id=user_id,
            assistant_type=assistant_type,
            memories=memories,
            sessions=sessions,
            last_session_updated_at=last_session_updated_at,
        )

    def write_projection(
        self,
        *,
        user_id: str,
        assistant_type: str,
        memories: list[dict[str, Any]],
        sessions: list[dict[str, Any]] | None = None,
        last_session_updated_at: datetime | None = None,
    ) -> dict[str, Any]:
        sessions = sessions or []
        files = self._render_files(user_id=user_id, assistant_type=assistant_type, memories=memories, sessions=sessions)
        workspace = self.workspace_path(user_id=user_id, assistant_type=assistant_type)
        workspace.mkdir(parents=True, exist_ok=True)
        for name, content in files.items():
            (workspace / name).write_text(content, encoding="utf-8")
        canonical = json.dumps({"memories": memories, "sessions": sessions}, ensure_ascii=False, sort_keys=True, default=str)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return {
            "available": True,
            "assistant_type": assistant_type,
            "path": (workspace / "MEMORY.md").as_posix(),
            "workspace": workspace.as_posix(),
            "item_count": len(memories),
            "char_count": sum(len(value) for value in files.values()),
            "snapshot_hash": digest,
            "last_session_updated_at": last_session_updated_at,
            "files": sorted(files),
        }

    def export_snapshot(self, *, db: "Session", user_id: str, assistant_type: str, include_pending: bool = False) -> dict[str, Any]:
        return self.export_projection(db=db, user_id=user_id, assistant_type=assistant_type)

    def read_snapshot(self, *, user_id: str, assistant_type: str) -> dict[str, Any]:
        path = self.snapshot_path(user_id=user_id, assistant_type=assistant_type)
        if not path.exists():
            return {"available": False, "assistant_type": assistant_type, "path": path.as_posix(), "item_count": 0, "char_count": 0}
        content = path.read_text(encoding="utf-8")
        return {
            "available": True,
            "assistant_type": assistant_type,
            "path": path.as_posix(),
            "item_count": sum(1 for line in content.splitlines() if line.startswith("- `")),
            "char_count": len(content),
            "content": content,
        }

    @staticmethod
    def public_metadata(snapshot: dict[str, Any] | None) -> dict[str, Any]:
        if not snapshot:
            return {"available": False, "item_count": 0, "char_count": 0}
        return {
            "available": bool(snapshot.get("available")),
            "assistant_type": snapshot.get("assistant_type"),
            "path": str(snapshot.get("path") or "").replace("\\", "/") or None,
            "item_count": int(snapshot.get("item_count") or 0),
            "char_count": int(snapshot.get("char_count") or 0),
            "snapshot_hash": snapshot.get("snapshot_hash"),
            "error": snapshot.get("error"),
        }

    def _render_files(self, *, user_id: str, assistant_type: str, memories: list[dict[str, Any]], sessions: list[dict[str, Any]]) -> dict[str, str]:
        generated = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        header = (
            f"---\nversion: {SNAPSHOT_VERSION}\nuser_id: \"{user_id}\"\n"
            f"assistant_type: \"{assistant_type}\"\ngenerated_at: \"{generated}\"\n"
            "source: \"database_projection\"\n---\n\n"
        )
        user_rows = [m for m in memories if m.get("memory_kind") in {"profile_fact", "preference", "goal"}]
        soul_rows = [m for m in memories if m.get("memory_kind") in {"interaction_style", "assistant_preference"}]
        return {
            "USER.md": header + "# User Profile\n\n" + self._format_memories(user_rows),
            "SOUL.md": header + "# Interaction Preferences\n\n" + self._format_memories(soul_rows),
            "MEMORY.md": header + "# Long-Term Memory\n\n" + self._format_memories(memories) + self._format_sessions(sessions),
        }

    def _format_memories(self, memories: list[dict[str, Any]]) -> str:
        if not memories:
            return "No active records.\n"
        lines: list[str] = []
        for item in memories[: self.item_limit]:
            kind = self._clean_token(item.get("memory_kind") or "memory")
            key = self._clean_token(item.get("key") or "memory")
            summary = self._clean_summary(item.get("summary") or "") or "No summary available."
            lines.extend([f"- `{kind}:{key}`", f"  {summary}", ""])
        return "\n".join(lines)

    @staticmethod
    def _format_sessions(sessions: list[dict[str, Any]]) -> str:
        if not sessions:
            return ""
        lines = ["", "## Recent Session Index", ""]
        for item in sessions:
            lines.append(f"- `{item['id']}` updated={item['updated_at']} turns={item['turn_count']}")
        return "\n".join(lines) + "\n"

    @staticmethod
    def _session_projection(*, db: "Session", user_id: str, assistant_type: str) -> tuple[list[dict[str, Any]], datetime | None]:
        if assistant_type != "ai_assistant":
            return [], None
        rows = list(db.execute(
            text("""
                SELECT id::text, updated_at, jsonb_array_length(COALESCE(messages, '[]'::jsonb)) AS turn_count
                FROM chat_sessions WHERE user_id = CAST(:user_id AS uuid)
                ORDER BY updated_at DESC LIMIT 10
            """), {"user_id": user_id}
        ).mappings())
        items = [{"id": row["id"], "updated_at": row["updated_at"].isoformat(), "turn_count": int(row["turn_count"] or 0)} for row in rows]
        return items, rows[0]["updated_at"] if rows else None

    @staticmethod
    def _validate_user_id(user_id: str) -> str:
        try:
            return str(UUID(str(user_id)))
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid user_id for memory projection") from exc

    @staticmethod
    def _validate_assistant_type(assistant_type: str) -> str:
        if assistant_type not in ALLOWED_ASSISTANT_TYPES:
            raise ValueError("invalid assistant_type for memory projection")
        return assistant_type

    @staticmethod
    def _clean_token(value: Any) -> str:
        token = re.sub(r"[^A-Za-z0-9_.:-]+", "_", str(value or "unknown").strip())
        return token.strip("_") or "unknown"

    @staticmethod
    def _clean_summary(value: Any) -> str:
        return re.sub(r"\s+", " ", str(value or "").replace("\r", " ").replace("\n", " ")).strip()

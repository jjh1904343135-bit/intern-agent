from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session


class MemoryProjectionRepository:
    """Persistence for derived-file cursors; memory facts remain in assistant_memories."""

    def __init__(self, db: Session):
        self.db = db

    def get(self, *, user_id: str, assistant_type: str) -> dict[str, Any] | None:
        row = self.db.execute(
            text(
                """
                SELECT user_id, assistant_type, last_session_updated_at, last_run_at,
                       snapshot_hash, last_commit, projection_metadata
                FROM memory_projection_states
                WHERE user_id = CAST(:user_id AS uuid) AND assistant_type = :assistant_type
                """
            ),
            {"user_id": user_id, "assistant_type": assistant_type},
        ).mappings().one_or_none()
        return dict(row) if row else None

    def upsert(
        self,
        *,
        user_id: str,
        assistant_type: str,
        snapshot_hash: str,
        last_commit: str | None,
        last_session_updated_at: datetime | None,
        metadata: dict[str, Any],
    ) -> None:
        self.db.execute(
            text(
                """
                INSERT INTO memory_projection_states (
                    user_id, assistant_type, last_session_updated_at, last_run_at,
                    snapshot_hash, last_commit, projection_metadata, updated_at
                ) VALUES (
                    CAST(:user_id AS uuid), :assistant_type, :last_session_updated_at, now(),
                    :snapshot_hash, :last_commit, CAST(:metadata AS jsonb), now()
                )
                ON CONFLICT (user_id, assistant_type) DO UPDATE SET
                    last_session_updated_at = EXCLUDED.last_session_updated_at,
                    last_run_at = now(),
                    snapshot_hash = EXCLUDED.snapshot_hash,
                    last_commit = EXCLUDED.last_commit,
                    projection_metadata = EXCLUDED.projection_metadata,
                    updated_at = now()
                """
            ),
            {
                "user_id": user_id,
                "assistant_type": assistant_type,
                "last_session_updated_at": last_session_updated_at,
                "snapshot_hash": snapshot_hash,
                "last_commit": last_commit,
                "metadata": __import__("json").dumps(metadata, ensure_ascii=False),
            },
        )
        self.db.commit()

    def active_pairs(self, *, limit: int | None = None) -> list[tuple[str, str]]:
        sql = """
            SELECT DISTINCT user_id::text, assistant_type
            FROM assistant_memories
            WHERE deleted_at IS NULL AND (expires_at IS NULL OR expires_at > now())
            ORDER BY user_id::text, assistant_type
        """
        params: dict[str, Any] = {}
        if limit is not None:
            sql += " LIMIT :limit"
            params["limit"] = max(1, limit)
        rows = self.db.execute(text(sql), params).all()
        return [(str(row[0]), str(row[1])) for row in rows]

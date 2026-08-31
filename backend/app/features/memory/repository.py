"""Repository for the career assistant's durable, atomic memories.

Interview state is intentionally not represented here. It belongs to
``interview_sessions.report.agent_state`` and expires with that session.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session


class AssistantMemoryRepository:
    def __init__(self, db: Session, *, compaction_threshold: int = 20, compaction_batch_size: int = 8):
        self.db = db
        self.compaction_threshold = compaction_threshold
        self.compaction_batch_size = max(1, compaction_batch_size)

    def exists(self, *, user_id: str, scope_type: str, key: str, scope_id: str | None = None) -> bool:
        return bool(self.db.execute(
            text("""
                SELECT EXISTS (
                    SELECT 1 FROM assistant_memories
                    WHERE user_id = CAST(:user_id AS uuid) AND scope_type = :scope_type
                      AND ((scope_id IS NULL AND CAST(:scope_id AS uuid) IS NULL) OR scope_id = CAST(:scope_id AS uuid))
                      AND key = :key AND deleted_at IS NULL
                )
            """),
            {"user_id": user_id, "scope_type": scope_type, "scope_id": scope_id, "key": key},
        ).scalar_one())

    def upsert(
        self, *, user_id: str, scope_type: str, key: str, memory_kind: str,
        value: dict[str, Any], summary: str | None, confidence: float = 0.5,
        source: str | None = None, source_ref: dict[str, Any] | None = None,
        scope_id: str | None = None, expires_at: datetime | None = None,
    ) -> dict[str, Any]:
        identity = {"user_id": user_id, "scope_type": scope_type, "scope_id": scope_id, "key": key}
        existing_id = self.db.execute(text("""
            SELECT id FROM assistant_memories
            WHERE user_id = CAST(:user_id AS uuid) AND scope_type = :scope_type
              AND ((scope_id IS NULL AND CAST(:scope_id AS uuid) IS NULL) OR scope_id = CAST(:scope_id AS uuid))
              AND key = :key LIMIT 1
        """), identity).scalar_one_or_none()
        params = {
            **identity, "memory_kind": memory_kind, "value": json.dumps(value, ensure_ascii=False),
            "summary": summary, "confidence": confidence, "source": source,
            "source_ref": json.dumps(source_ref or {}, ensure_ascii=False), "expires_at": expires_at,
        }
        if existing_id is None:
            row = self.db.execute(text("""
                INSERT INTO assistant_memories (
                    user_id, scope_type, scope_id, memory_kind, key, value, summary,
                    confidence, source, source_ref, expires_at, updated_at, deleted_at
                ) VALUES (
                    CAST(:user_id AS uuid), :scope_type, CAST(:scope_id AS uuid), :memory_kind, :key,
                    CAST(:value AS jsonb), :summary, :confidence, :source, CAST(:source_ref AS jsonb),
                    :expires_at, now(), NULL
                ) RETURNING id, scope_type, scope_id, memory_kind, key, value, summary,
                            confidence, source, source_ref, updated_at
            """), params).mappings().one()
        else:
            row = self.db.execute(text("""
                UPDATE assistant_memories SET memory_kind = :memory_kind,
                    value = CAST(:value AS jsonb), summary = :summary, confidence = :confidence,
                    source = :source, source_ref = CAST(:source_ref AS jsonb), expires_at = :expires_at,
                    updated_at = now(), deleted_at = NULL
                WHERE id = CAST(:id AS uuid)
                RETURNING id, scope_type, scope_id, memory_kind, key, value, summary,
                          confidence, source, source_ref, updated_at
            """), {**params, "id": str(existing_id)}).mappings().one()
        memory = self._row_to_dict(row)
        self.db.commit()
        memory["compaction"] = self._compact_if_needed(user_id=user_id, scope_type=scope_type, scope_id=scope_id)
        return memory

    def list_active(
        self, *, user_id: str, scope_type: str | None = None, scope_id: str | None = None,
        limit: int = 20, include_pending: bool = False,
    ) -> list[dict[str, Any]]:
        filters = [
            "user_id = CAST(:user_id AS uuid)", "deleted_at IS NULL",
            "(expires_at IS NULL OR expires_at > now())",
        ]
        if not include_pending:
            filters.append("memory_kind <> 'pending'")
        params: dict[str, Any] = {"user_id": user_id, "limit": max(1, limit)}
        if scope_type is not None:
            filters.append("scope_type = :scope_type")
            params["scope_type"] = scope_type
        if scope_id is not None:
            filters.append("scope_id = CAST(:scope_id AS uuid)")
            params["scope_id"] = scope_id
        rows = self.db.execute(text(f"""
            SELECT id, scope_type, scope_id, memory_kind, key, value, summary,
                   confidence, source, source_ref, updated_at
            FROM assistant_memories WHERE {' AND '.join(filters)}
            ORDER BY updated_at DESC, id DESC LIMIT :limit
        """), params).mappings()
        return [self._row_to_dict(row) for row in rows]

    def list_updated_after(
        self, *, user_id: str, updated_after: datetime | None, limit: int = 30
    ) -> list[dict[str, Any]]:
        filters = [
            "user_id = CAST(:user_id AS uuid)", "deleted_at IS NULL", "memory_kind <> 'pending'",
            "(expires_at IS NULL OR expires_at > now())",
        ]
        params: dict[str, Any] = {"user_id": user_id, "limit": max(1, limit)}
        if updated_after is not None:
            filters.append("updated_at > :updated_after")
            params["updated_after"] = updated_after
        rows = self.db.execute(text(f"""
            SELECT id, scope_type, scope_id, memory_kind, key, value, summary,
                   confidence, source, source_ref, updated_at
            FROM assistant_memories WHERE {' AND '.join(filters)}
            ORDER BY updated_at DESC, id DESC LIMIT :limit
        """), params).mappings()
        return [self._row_to_dict(row) for row in rows]

    def latest_updated_at(self, *, user_id: str) -> datetime | None:
        return self.db.execute(text("""
            SELECT max(updated_at) FROM assistant_memories
            WHERE user_id = CAST(:user_id AS uuid) AND deleted_at IS NULL
              AND memory_kind <> 'pending' AND (expires_at IS NULL OR expires_at > now())
        """), {"user_id": user_id}).scalar_one_or_none()

    def stage_pending(
        self, *, user_id: str, scope_type: str, key: str, memory_kind: str,
        value: dict[str, Any], summary: str | None, confidence: float = 0.5,
        source: str | None = None, source_ref: dict[str, Any] | None = None,
        scope_id: str | None = None, expires_at: datetime | None = None,
    ) -> dict[str, Any]:
        row = self.db.execute(text("""
            INSERT INTO assistant_memories (
                user_id, scope_type, scope_id, memory_kind, key, value, summary,
                confidence, source, source_ref, expires_at, updated_at, deleted_at
            ) VALUES (
                CAST(:user_id AS uuid), :scope_type, CAST(:scope_id AS uuid), 'pending', :key,
                CAST(:value AS jsonb), :summary, :confidence, :source, CAST(:source_ref AS jsonb),
                :expires_at, now(), NULL
            ) RETURNING id, scope_type, scope_id, memory_kind, key, value, summary,
                        confidence, source, source_ref, updated_at
        """), {
            "user_id": user_id, "scope_type": scope_type, "scope_id": scope_id,
            "key": f"pending::{key}::{uuid4()}",
            "value": json.dumps({"candidate_key": key, "candidate_memory_kind": memory_kind,
                                 "candidate_value": value}, ensure_ascii=False),
            "summary": summary, "confidence": confidence, "source": source,
            "source_ref": json.dumps(source_ref or {}, ensure_ascii=False), "expires_at": expires_at,
        }).mappings().one()
        self.db.commit()
        return self._row_to_dict(row)

    def confirm_pending(self, *, user_id: str, pending_id: str) -> dict[str, Any]:
        row = self.db.execute(text("""
            SELECT id, scope_type, scope_id, value, summary, confidence, source, source_ref
            FROM assistant_memories WHERE id = CAST(:pending_id AS uuid)
              AND user_id = CAST(:user_id AS uuid) AND memory_kind = 'pending'
              AND deleted_at IS NULL LIMIT 1
        """), {"pending_id": pending_id, "user_id": user_id}).mappings().one_or_none()
        if row is None:
            raise ValueError("pending memory not found")
        candidate = row.get("value") if isinstance(row.get("value"), dict) else {}
        confirmed = self.upsert(
            user_id=user_id, scope_type=row["scope_type"],
            scope_id=str(row["scope_id"]) if row["scope_id"] else None,
            key=str(candidate.get("candidate_key") or "memory"),
            memory_kind=str(candidate.get("candidate_memory_kind") or "profile_fact"),
            value=dict(candidate.get("candidate_value") or {}), summary=row.get("summary"),
            confidence=float(row.get("confidence") or 0.5), source=row.get("source"),
            source_ref=dict(row.get("source_ref") or {}),
        )
        self.db.execute(text("""
            UPDATE assistant_memories SET deleted_at = now(), updated_at = now()
            WHERE id = CAST(:pending_id AS uuid)
        """), {"pending_id": pending_id})
        self.db.commit()
        confirmed["pending_id"] = pending_id
        return confirmed

    def soft_delete(
        self, *, user_id: str, key: str, deleted_at: datetime | None = None,
        scope_type: str | None = None, scope_id: str | None = None,
    ) -> int:
        filters = ["user_id = CAST(:user_id AS uuid)", "key = :key", "deleted_at IS NULL"]
        params: dict[str, Any] = {"user_id": user_id, "key": key, "deleted_at": deleted_at or datetime.utcnow()}
        if scope_type is not None:
            filters.append("scope_type = :scope_type")
            params["scope_type"] = scope_type
        if scope_id is not None:
            filters.append("scope_id = CAST(:scope_id AS uuid)")
            params["scope_id"] = scope_id
        result = self.db.execute(text(f"""
            UPDATE assistant_memories SET deleted_at = :deleted_at, updated_at = now()
            WHERE {' AND '.join(filters)}
        """), params)
        self.db.commit()
        return int(result.rowcount or 0)

    def _compact_if_needed(self, *, user_id: str, scope_type: str, scope_id: str | None) -> dict[str, Any]:
        if self.compaction_threshold <= 0:
            return {"compacted": False, "count": 0, "reason": "disabled"}
        params = {"user_id": user_id, "scope_type": scope_type, "scope_id": scope_id}
        rows = list(self.db.execute(text("""
            SELECT id, key, memory_kind, summary, confidence, source, source_ref, updated_at
            FROM assistant_memories WHERE user_id = CAST(:user_id AS uuid) AND scope_type = :scope_type
              AND ((scope_id IS NULL AND CAST(:scope_id AS uuid) IS NULL) OR scope_id = CAST(:scope_id AS uuid))
              AND deleted_at IS NULL AND (expires_at IS NULL OR expires_at > now())
              AND memory_kind NOT IN ('compressed_summary', 'pending')
            ORDER BY updated_at ASC, id ASC
        """), params).mappings())
        if len(rows) <= self.compaction_threshold:
            return {"compacted": False, "count": 0, "ordinary_active_count": len(rows)}
        selected = rows[: min(self.compaction_batch_size, len(rows))]
        existing = self.db.execute(text("""
            SELECT id, value FROM assistant_memories WHERE user_id = CAST(:user_id AS uuid)
              AND scope_type = :scope_type
              AND ((scope_id IS NULL AND CAST(:scope_id AS uuid) IS NULL) OR scope_id = CAST(:scope_id AS uuid))
              AND key = '__compressed_summary__' AND deleted_at IS NULL LIMIT 1
        """), params).mappings().one_or_none()
        old_value = existing["value"] if existing and isinstance(existing["value"], dict) else {}
        previous_items = list(old_value.get("items") or [])
        new_items = [{
            "id": str(row["id"]), "key": row.get("key"), "memory_kind": row.get("memory_kind"),
            "summary": row.get("summary"), "source": row.get("source"),
            "source_ref": row.get("source_ref") if isinstance(row.get("source_ref"), dict) else {},
            "confidence": float(row.get("confidence") or 0.0),
            "updated_at": row.get("updated_at").isoformat() if row.get("updated_at") else None,
        } for row in selected]
        item_count = int(old_value.get("item_count") or len(previous_items)) + len(new_items)
        retained_items = (previous_items + new_items)[-50:]
        value = {"item_count": item_count, "items": retained_items, "summary_version": 2}
        source_ref = {"kind": "memory_compaction", "item_count": item_count,
                      "memory_ids": [item["id"] for item in retained_items if item.get("id")]}
        write = {**params, "value": json.dumps(value, ensure_ascii=False),
                 "summary": self._compact_summary_text(items=retained_items, item_count=item_count),
                 "source_ref": json.dumps(source_ref, ensure_ascii=False)}
        if existing is None:
            self.db.execute(text("""
                INSERT INTO assistant_memories (
                    user_id, scope_type, scope_id, memory_kind, key, value, summary,
                    confidence, source, source_ref, updated_at, deleted_at
                ) VALUES (
                    CAST(:user_id AS uuid), :scope_type, CAST(:scope_id AS uuid), 'compressed_summary',
                    '__compressed_summary__', CAST(:value AS jsonb), :summary, 0.7,
                    'memory_compactor', CAST(:source_ref AS jsonb), now(), NULL
                )
            """), write)
        else:
            self.db.execute(text("""
                UPDATE assistant_memories SET value = CAST(:value AS jsonb), summary = :summary,
                    confidence = 0.7, source = 'memory_compactor', source_ref = CAST(:source_ref AS jsonb),
                    updated_at = now(), deleted_at = NULL WHERE id = CAST(:id AS uuid)
            """), {**write, "id": str(existing["id"])})
        for row in selected:
            self.db.execute(text("""
                UPDATE assistant_memories SET deleted_at = now(), updated_at = now()
                WHERE id = CAST(:id AS uuid)
            """), {"id": str(row["id"])})
        self.db.commit()
        return {"compacted": True, "count": len(selected), "summary_key": "__compressed_summary__",
                "ordinary_active_count": len(rows) - len(selected)}

    @staticmethod
    def _compact_summary_text(*, items: list[dict[str, Any]], item_count: int) -> str:
        summaries = [str(item.get("summary") or item.get("key") or "").strip()
                     for item in items if item.get("summary") or item.get("key")]
        return f"已压缩 {item_count} 条较早记忆：{'；'.join(summaries[-5:])}"

    @staticmethod
    def _row_to_dict(row: Any) -> dict[str, Any]:
        value, source_ref, updated_at = row.get("value"), row.get("source_ref"), row.get("updated_at")
        return {
            "id": str(row.get("id")), "scope_type": row.get("scope_type"),
            "scope_id": str(row.get("scope_id")) if row.get("scope_id") else None,
            "memory_kind": row.get("memory_kind"), "key": row.get("key"),
            "value": value if isinstance(value, dict) else {}, "summary": row.get("summary"),
            "confidence": float(row.get("confidence") or 0.0), "source": row.get("source"),
            "source_ref": source_ref if isinstance(source_ref, dict) else {}, "updated_at": updated_at,
        }

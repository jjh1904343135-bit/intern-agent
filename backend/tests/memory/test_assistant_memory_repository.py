from __future__ import annotations

from sqlalchemy import text

from app.core.database import session_local
from app.features.memory.repository import AssistantMemoryRepository


def _reset_memory_data() -> None:
    with session_local() as session:
        for table in (
            "memory_projection_states", "assistant_memories", "chat_sessions", "interview_sessions",
            "applications", "resume_optimization_reports", "resumes", "jobs", "users",
        ):
            session.execute(text(f"DELETE FROM {table}"))
        session.commit()


def _create_user() -> str:
    with session_local() as session:
        user_id = session.execute(text("""
            INSERT INTO users (email, password_hash, name, quota_reset_at, created_at)
            VALUES ('memory@example.com', 'hash', 'Memory User', now(), now()) RETURNING id
        """)).scalar_one()
        session.commit()
        return str(user_id)


def test_memory_upsert_has_one_career_assistant_namespace_and_keeps_business_scope() -> None:
    _reset_memory_data()
    user_id = _create_user()
    with session_local() as session:
        repository = AssistantMemoryRepository(session)
        repository.upsert(
            user_id=user_id, scope_type="global", key="target_city", memory_kind="preference",
            value={"city": "北京"}, summary="目标城市北京", confidence=0.6, source="chat",
        )
        repository.upsert(
            user_id=user_id, scope_type="global", key="target_city", memory_kind="preference",
            value={"city": "上海"}, summary="目标城市上海", confidence=0.8, source="chat",
        )
        rows = repository.list_active(user_id=user_id)
        columns = {row[0] for row in session.execute(text("""
            SELECT column_name FROM information_schema.columns WHERE table_name = 'assistant_memories'
        """))}
    assert len(rows) == 1
    assert rows[0]["value"] == {"city": "上海"}
    assert "assistant_type" not in columns


def test_memory_compaction_records_source_memory_ids_for_exact_deduplication() -> None:
    _reset_memory_data()
    user_id = _create_user()
    with session_local() as session:
        repository = AssistantMemoryRepository(session, compaction_threshold=2, compaction_batch_size=2)
        for index in range(3):
            result = repository.upsert(
                user_id=user_id, scope_type="global", key=f"fact_{index}", memory_kind="episode",
                value={"index": index}, summary=f"经历 {index}", confidence=0.7, source="chat",
            )
        active = repository.list_active(user_id=user_id, limit=20)
    compressed = next(item for item in active if item["memory_kind"] == "compressed_summary")
    assert result["compaction"]["compacted"] is True
    assert len(compressed["source_ref"]["memory_ids"]) == 2
    assert all(item.get("id") for item in compressed["value"]["items"])


def test_pending_memory_is_hidden_until_confirmed() -> None:
    _reset_memory_data()
    user_id = _create_user()
    with session_local() as session:
        repository = AssistantMemoryRepository(session)
        pending = repository.stage_pending(
            user_id=user_id, scope_type="global", key="target_role", memory_kind="preference",
            value={"role": "Java 后端实习"}, summary="目标 Java 后端实习", source="chat_turn",
            source_ref={"message_id": "user-1"},
        )
        assert repository.list_active(user_id=user_id) == []
        confirmed = repository.confirm_pending(user_id=user_id, pending_id=pending["id"])
        active = repository.list_active(user_id=user_id)
    assert confirmed["key"] == "target_role"
    assert confirmed["source_ref"]["message_id"] == "user-1"
    assert [item["key"] for item in active] == ["target_role"]

from __future__ import annotations

from pathlib import Path

from sqlalchemy import text

from app.commands.import_legacy_memory import import_legacy_memory
from app.core.database import session_local


def test_legacy_file_memory_import_is_idempotent_and_preserves_source(tmp_path: Path) -> None:
    with session_local() as db:
        db.execute(text("DELETE FROM assistant_memories"))
        db.execute(text("DELETE FROM chat_sessions"))
        db.execute(text("DELETE FROM interview_sessions"))
        db.execute(text("DELETE FROM applications"))
        db.execute(text("DELETE FROM resume_optimization_reports"))
        db.execute(text("DELETE FROM resumes"))
        db.execute(text("DELETE FROM jobs"))
        db.execute(text("DELETE FROM users"))
        user_id = db.execute(
            text(
                "INSERT INTO users (email, password_hash, name, quota_reset_at, created_at) "
                "VALUES ('legacy-memory@example.com', 'hash', 'Legacy Memory', now(), now()) RETURNING id"
            )
        ).scalar_one()
        db.commit()

    workspace = tmp_path / "users" / str(user_id)
    workspace.mkdir(parents=True)
    source = workspace / "MEMORY.md"
    source.write_text("目标岗位是 Java 后端实习。", encoding="utf-8")

    first = import_legacy_memory(runtime_root=tmp_path)
    second = import_legacy_memory(runtime_root=tmp_path)

    assert first == {"scanned": 1, "imported": 1, "skipped": 0}
    assert second == {"scanned": 1, "imported": 0, "skipped": 1}
    assert source.exists()
    with session_local() as db:
        row = db.execute(
            text(
                "SELECT source, source_ref, value FROM assistant_memories "
                "WHERE user_id = :user_id AND source = 'legacy_file_memory'"
            ),
            {"user_id": str(user_id)},
        ).mappings().one()
    assert row["source"] == "legacy_file_memory"
    assert row["source_ref"]["sha256"]
    assert "Java 后端" in row["value"]["content"]

from pathlib import Path

import pytest

from app.features.memory.snapshot import MemorySnapshotExporter

USER_ID = "11111111-1111-1111-1111-111111111111"


def test_projection_writes_three_database_derived_views_without_raw_values(tmp_path: Path) -> None:
    exporter = MemorySnapshotExporter(runtime_root=tmp_path)
    result = exporter.write_projection(
        user_id=USER_ID,
        assistant_type="ai_assistant",
        memories=[{
            "memory_kind": "profile_fact",
            "key": "target_role",
            "summary": "目标 Java 后端实习",
            "value": {"resume_text": "sensitive raw resume"},
            "source_ref": {"raw_prompt": "secret"},
        }],
    )

    workspace = Path(result["workspace"])
    assert result["files"] == ["MEMORY.md", "SOUL.md", "USER.md"]
    assert "目标 Java 后端实习" in (workspace / "USER.md").read_text(encoding="utf-8")
    assert "sensitive raw resume" not in (workspace / "MEMORY.md").read_text(encoding="utf-8")
    assert "source: \"database_projection\"" in (workspace / "SOUL.md").read_text(encoding="utf-8")


def test_projection_path_rejects_invalid_identity(tmp_path: Path) -> None:
    exporter = MemorySnapshotExporter(runtime_root=tmp_path)
    with pytest.raises(ValueError):
        exporter.snapshot_path(user_id="../escape", assistant_type="ai_assistant")
    with pytest.raises(ValueError):
        exporter.snapshot_path(user_id=USER_ID, assistant_type="../bad")


def test_read_projection_uses_memory_md(tmp_path: Path) -> None:
    exporter = MemorySnapshotExporter(runtime_root=tmp_path)
    exporter.write_projection(
        user_id=USER_ID,
        assistant_type="interview_assistant",
        memories=[{"memory_kind": "interview_pattern", "key": "summary", "summary": "系统设计表达需加强"}],
    )
    loaded = exporter.read_snapshot(user_id=USER_ID, assistant_type="interview_assistant")
    assert loaded["available"] is True
    assert loaded["path"].endswith("/interview_assistant/MEMORY.md")
    assert "系统设计表达需加强" in loaded["content"]

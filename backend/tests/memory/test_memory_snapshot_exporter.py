from pathlib import Path

import pytest

from app.features.memory.retrieval import parse_memory_documents
from app.features.memory.snapshot import MemorySnapshotExporter

USER_ID = "11111111-1111-1111-1111-111111111111"


def test_projection_assigns_each_memory_to_exactly_one_document(tmp_path: Path) -> None:
    exporter = MemorySnapshotExporter(runtime_root=tmp_path)
    result = exporter.write_projection(
        user_id=USER_ID,
        memories=[
            {"id": "m-user", "memory_kind": "profile_fact", "scope_type": "global",
             "key": "target_role", "summary": "目标 Java 后端实习", "value": {"raw": "secret"}},
            {"id": "m-soul", "memory_kind": "interaction_style", "scope_type": "global",
             "key": "concise", "summary": "先讲结论，再给原因"},
            {"id": "m-history", "memory_kind": "episode", "scope_type": "global",
             "key": "project", "summary": "做过 RAG 项目"},
        ],
    )
    workspace = Path(result["workspace"])
    texts = {name: (workspace / name).read_text(encoding="utf-8") for name in result["files"]}
    assert "目标 Java 后端实习" in texts["USER.md"]
    assert "先讲结论" in texts["SOUL.md"]
    assert "做过 RAG 项目" in texts["MEMORY.md"]
    assert sum(text.count("目标 Java 后端实习") for text in texts.values()) == 1
    assert "secret" not in "".join(texts.values())
    chunks = parse_memory_documents(workspace)
    assert {chunk.memory_ids[0] for chunk in chunks} == {"m-user", "m-soul", "m-history"}


def test_projection_path_has_no_assistant_namespace_and_rejects_invalid_user(tmp_path: Path) -> None:
    exporter = MemorySnapshotExporter(runtime_root=tmp_path)
    assert exporter.snapshot_path(user_id=USER_ID) == tmp_path / "memory" / "users" / USER_ID / "MEMORY.md"
    with pytest.raises(ValueError):
        exporter.snapshot_path(user_id="../escape")


def test_read_projection_uses_memory_md(tmp_path: Path) -> None:
    exporter = MemorySnapshotExporter(runtime_root=tmp_path)
    exporter.write_projection(
        user_id=USER_ID,
        memories=[{"id": "m1", "memory_kind": "episode", "scope_type": "global",
                   "key": "summary", "summary": "完成过高并发项目"}],
    )
    loaded = exporter.read_snapshot(user_id=USER_ID)
    assert loaded["available"] is True
    assert loaded["path"].endswith(f"/{USER_ID}/MEMORY.md")
    assert "完成过高并发项目" in loaded["content"]

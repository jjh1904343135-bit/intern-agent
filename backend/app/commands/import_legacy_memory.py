"""Idempotently import the retired file-memory layout into assistant_memories."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any, Iterable
from uuid import UUID

from app.core.database import session_local
from app.features.memory.repository import AssistantMemoryRepository

LEGACY_NAMES = {"USER.md", "MEMORY.md", "SOUL.md", "history.jsonl"}


def import_legacy_memory(*, runtime_root: str | Path) -> dict[str, int]:
    root = Path(runtime_root).resolve()
    if not root.exists():
        return {"scanned": 0, "imported": 0, "skipped": 0}
    scanned = imported = skipped = 0
    with session_local() as db:
        repository = AssistantMemoryRepository(db, compaction_threshold=0)
        for path in sorted(p for p in root.rglob("*") if p.is_file() and p.name in LEGACY_NAMES):
            user_id = _user_id_from_path(path)
            if user_id is None:
                skipped += 1
                continue
            for record in _records(path):
                scanned += 1
                digest = hashlib.sha256(record["raw"].encode("utf-8")).hexdigest()
                key = f"legacy::{digest}"
                if repository.exists(
                    user_id=user_id,
                    scope_type="global",
                    key=key,
                ):
                    skipped += 1
                    continue
                repository.upsert(
                    user_id=user_id,
                    scope_type="global",
                    key=key,
                    memory_kind=record["kind"],
                    value={"content": record["content"]},
                    summary=record["summary"],
                    confidence=0.5,
                    source="legacy_file_memory",
                    source_ref={"path": str(path.relative_to(root)).replace("\\", "/"), "sha256": digest},
                )
                imported += 1
    return {"scanned": scanned, "imported": imported, "skipped": skipped}


def _records(path: Path) -> Iterable[dict[str, Any]]:
    if path.name != "history.jsonl":
        content = path.read_text(encoding="utf-8", errors="replace").strip()
        if "version: memory_projection_v3" in content or 'source: "assistant_memories_projection"' in content:
            return
        if content:
            yield {
                "raw": f"{path.name}\n{content}",
                "content": content,
                "summary": _summary(content),
                "kind": {"USER.md": "profile_fact", "SOUL.md": "interaction_style"}.get(path.name, "legacy_memory"),
            }
        return
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value: Any = json.loads(line)
        except json.JSONDecodeError:
            value = {"text": line}
        yield {"raw": line, "content": value, "summary": _summary(json.dumps(value, ensure_ascii=False)), "kind": "legacy_history"}


def _user_id_from_path(path: Path) -> str | None:
    for part in reversed(path.parts):
        try:
            return str(UUID(part))
        except ValueError:
            continue
    return None


def _summary(content: str, limit: int = 500) -> str:
    compact = " ".join(content.split())
    return compact[:limit]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-root", default="./runtime")
    args = parser.parse_args()
    print(json.dumps(import_legacy_memory(runtime_root=args.runtime_root), ensure_ascii=False))


if __name__ == "__main__":
    main()

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.core.settings import settings
from app.features.memory.projection_repository import MemoryProjectionRepository
from app.features.memory.retrieval import MemoryProjectionIndex
from app.features.memory.snapshot import MemorySnapshotExporter

MEMORY_TRACKED_PATHS = ["USER.md", "SOUL.md", "MEMORY.md"]


@dataclass
class DreamMemoryService:
    """Rebuild and version database-derived memory files.

    Dream compiles database facts into searchable Markdown, refreshes the vector
    index, and versions the derived documents with Git.
    """

    db: Session
    # 默认跟随 settings.memory_runtime_root：与 MemoryRetriever 读同一目录（之前写死 /app/runtime，配置后读写会分离）
    root: Path | str | None = None

    def __post_init__(self) -> None:
        self.root = Path(self.root or settings.memory_runtime_root)
        self.exporter = MemorySnapshotExporter(runtime_root=self.root)
        self.states = MemoryProjectionRepository(self.db)
        self.index = MemoryProjectionIndex()

    def run(
        self,
        *,
        user_id: str,
        max_batch_size: int | None = None,
        max_iterations: int | None = None,
        model_override: str | None = None,
        provider: Any | None = None,
    ) -> dict[str, Any]:
        previous = self.states.get(user_id=user_id)
        projection = self.exporter.export_projection(db=self.db, user_id=user_id)
        workspace = Path(projection["workspace"])
        self._ensure_git_repo(workspace)

        unchanged = bool(previous and previous.get("snapshot_hash") == projection["snapshot_hash"])
        commit_sha = previous.get("last_commit") if unchanged and previous else None
        if not unchanged:
            commit_sha = self._commit_if_changed(
                workspace,
                message="Dream memory compile",
                body="Compiled USER/SOUL/MEMORY from assistant_memories.",
            )
        index_error = None
        try:
            index_result = self.index.index(
                user_id=user_id,
                workspace=projection["workspace"],
                snapshot_hash=projection["snapshot_hash"],
            )
        except Exception as exc:
            index_result = {"indexed": False, "chunk_count": 0}
            index_error = type(exc).__name__
        self.states.upsert(
            user_id=user_id,
            snapshot_hash=projection["snapshot_hash"],
            last_commit=commit_sha,
            last_session_updated_at=projection.get("last_session_updated_at"),
            last_memory_updated_at=projection.get("last_memory_updated_at"),
            metadata={
                "files": projection["files"], "item_count": projection["item_count"],
                "memory_ids": projection["memory_ids"],
                "vector_indexed": bool(index_result.get("indexed")),
                "vector_chunk_count": int(index_result.get("chunk_count") or 0),
                "vector_index_error": index_error,
            },
        )
        return {
            "status": "no_changes" if unchanged else "completed",
            "changed_files": [] if unchanged else projection["files"],
            "history_items_read": projection["item_count"],
            "analysis": "数据库原子记忆已编译为 Markdown，并刷新 Memory RAG 索引。",
            "commit_sha": commit_sha,
            "model_override": model_override,
            "max_iterations": max_iterations,
            "provider_used": getattr(provider, "name", None),
        }

    def format_log(self, *, user_id: str, sha: str | None = None) -> str:
        workspace = self.exporter.workspace_path(user_id=user_id)
        self._ensure_git_repo(workspace)
        target = sha or self._latest_commit(workspace)
        if not target:
            return "Dream log: no Dream commits yet."
        result = self._git(
            workspace,
            "show",
            "--stat",
            "--patch",
            "--format=Commit: %H%nTime: %cI%nSubject: %s%nBody:%n%b",
            target,
            "--",
            *MEMORY_TRACKED_PATHS,
            check=False,
        )
        return result.stdout.strip() if result.returncode == 0 else f"Dream log not found: {target}"

    def list_restore_points(self, *, user_id: str, limit: int = 10) -> list[dict[str, str]]:
        workspace = self.exporter.workspace_path(user_id=user_id)
        self._ensure_git_repo(workspace)
        result = self._git(workspace, "log", f"--max-count={limit}", "--format=%H%x09%cI%x09%s", check=False)
        points: list[dict[str, str]] = []
        for line in result.stdout.splitlines():
            parts = line.split("\t", 2)
            if len(parts) == 3:
                points.append({"sha": parts[0], "time": parts[1], "subject": parts[2]})
        return points

    def format_restore_points(self, *, user_id: str, limit: int = 10) -> str:
        points = self.list_restore_points(user_id=user_id, limit=limit)
        if not points:
            return "Dream restore: no Dream commits yet."
        return "Dream restore points:\n" + "\n".join(
            f"- {point['sha'][:8]} {point['time']} {point['subject']}" for point in points
        )

    def restore(self, *, user_id: str, sha: str) -> dict[str, Any]:
        """Restore derived files only; the next projection may replace them from the DB."""
        workspace = self.exporter.workspace_path(user_id=user_id)
        self._ensure_git_repo(workspace)
        result = self._git(workspace, "checkout", sha, "--", *MEMORY_TRACKED_PATHS, check=False)
        if result.returncode != 0:
            return {"status": "failed", "error": result.stderr.strip() or result.stdout.strip(), "commit_sha": None}
        commit_sha = self._commit_if_changed(
            workspace,
            message=f"Dream restore {sha[:8]}",
            body="Restored derived files only; database memory facts were not changed.",
        )
        try:
            state = self.states.get(user_id=user_id) or {}
            self.index.index(
                user_id=user_id, workspace=workspace,
                snapshot_hash=str(state.get("snapshot_hash") or sha),
            )
        except Exception:
            pass
        return {"status": "restored", "commit_sha": commit_sha}

    def run_due_users(self, *, provider: Any | None = None, max_users: int | None = None) -> int:
        if not settings.dream_enabled:
            return 0
        processed = 0
        for user_id in self.states.active_users(limit=max_users):
            result = self.run(user_id=user_id, provider=provider)
            if result["status"] in {"completed", "no_changes"}:
                processed += 1
        return processed

    def _ensure_git_repo(self, workspace: Path) -> None:
        workspace.mkdir(parents=True, exist_ok=True)
        if not (workspace / ".git").exists():
            self._git(workspace, "init")
            self._git(workspace, "config", "user.name", "InternAgent Dream")
            self._git(workspace, "config", "user.email", "dream@intern-agent.local")

    def _commit_if_changed(self, workspace: Path, *, message: str, body: str) -> str | None:
        self._git(workspace, "add", *MEMORY_TRACKED_PATHS)
        if not self._git(workspace, "status", "--porcelain").stdout.strip():
            return self._latest_commit(workspace)
        self._git(workspace, "commit", "-m", message, "-m", body)
        return self._latest_commit(workspace)

    def _latest_commit(self, workspace: Path) -> str | None:
        result = self._git(workspace, "rev-parse", "HEAD", check=False)
        return result.stdout.strip() if result.returncode == 0 else None

    @staticmethod
    def _git(workspace: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args], cwd=workspace, text=True, encoding="utf-8", capture_output=True, check=check
        )

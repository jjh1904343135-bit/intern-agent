from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.models.agent_runtime import AgentRun, AgentStepRecord


class AgentRunRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def create(
        self,
        *,
        run_key: str,
        request_id: str,
        workflow: str,
        assistant_type: str,
        user_id: str | None,
        safe_metadata: dict[str, Any] | None = None,
    ) -> AgentRun:
        run = AgentRun(
            run_key=run_key,
            request_id=request_id,
            workflow=workflow,
            assistant_type=assistant_type,
            user_id=user_id,
            safe_metadata=safe_metadata or {},
        )
        self.db.add(run)
        self.db.commit()
        self.db.refresh(run)
        return run

    def add_step(self, *, run: AgentRun, step) -> AgentStepRecord:
        record = AgentStepRecord(
            run_id=run.id,
            sequence=step.sequence,
            component=step.component,
            kind=step.kind,
            status=step.status,
            tool_name=step.tool_name,
            duration_ms=step.duration_ms,
            input_summary=step.input_summary,
            output_summary=step.output_summary,
            error_code=step.error_code,
        )
        self.db.add(record)
        self.db.commit()
        return record

    def finish(self, *, run: AgentRun, status: str, provider: str | None, model: str | None, error_code: str | None) -> AgentRun:
        run.status = status
        run.provider = provider
        run.model = model
        run.error_code = error_code
        run.finished_at = datetime.utcnow()
        self.db.add(run)
        self.db.commit()
        self.db.refresh(run)
        return run


class SqlAgentRunRecorder:
    """把运行摘要写入 PostgreSQL；不接收 Prompt 或用户原文。"""

    def __init__(self, db: Session, *, safe_metadata: dict[str, Any] | None = None) -> None:
        self.repository = AgentRunRepository(db)
        self.safe_metadata = safe_metadata or {}
        self.run: AgentRun | None = None
        self.disabled = False

    def _rollback_if_supported(self) -> None:
        rollback = getattr(self.repository.db, "rollback", None)
        if callable(rollback):
            rollback()

    def start(self, *, run_key: str, request_id: str, workflow: str, assistant_type: str, user_id: str | None) -> None:
        if self.disabled:
            return
        try:
            self.run = self.repository.create(
                run_key=run_key,
                request_id=request_id,
                workflow=workflow,
                assistant_type=assistant_type,
                user_id=user_id,
                safe_metadata=self.safe_metadata,
            )
        except Exception:
            self._rollback_if_supported()
            self.disabled = True

    def record_step(self, step) -> None:
        if self.run is not None and not self.disabled:
            try:
                self.repository.add_step(run=self.run, step=step)
            except Exception:
                self._rollback_if_supported()
                self.disabled = True

    def finish(self, *, status: str, provider: str | None, model: str | None, error_code: str | None) -> None:
        if self.run is not None and not self.disabled:
            try:
                self.repository.finish(run=self.run, status=status, provider=provider, model=model, error_code=error_code)
            except Exception:
                self._rollback_if_supported()
                self.disabled = True

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.agent_runtime.contracts import RuntimeStep
from app.agent_runtime.models import AgentRun, AgentStepRecord
from app.agent_runtime.otel import OtelRunSpan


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

    def add_step(self, *, run: AgentRun, step: RuntimeStep) -> AgentStepRecord:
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

    def finish(
        self,
        *,
        run: AgentRun,
        status: str,
        provider: str | None,
        model: str | None,
        error_code: str | None,
    ) -> AgentRun:
        run.status = status
        run.provider = provider
        run.model = model
        run.error_code = error_code
        run.finished_at = datetime.utcnow()
        self.db.add(run)
        self.db.commit()
        self.db.refresh(run)
        return run


class SqlRuntimeTrace:
    """一个业务工作流对应一个持久化 run，Runtime 和确定性节点共享步骤序号。"""

    def __init__(
        self,
        db: Session,
        *,
        run_key: str,
        request_id: str,
        workflow: str,
        assistant_type: str,
        user_id: str | None = None,
        safe_metadata: dict[str, Any] | None = None,
    ) -> None:
        self.repository = AgentRunRepository(db)
        self.run_key = run_key
        self.request_id = request_id
        self.workflow = workflow
        self.assistant_type = assistant_type
        self.user_id = user_id
        self.safe_metadata = safe_metadata or {}
        self.run: AgentRun | None = None
        self.disabled = False
        self._sequence = 0
        self.steps: list[RuntimeStep] = []
        self.last_provider: str | None = None
        self.last_model: str | None = None
        self.otel: OtelRunSpan | None = None

    def start(self) -> "SqlRuntimeTrace":
        if self.disabled or self.run is not None:
            return self
        self.otel = OtelRunSpan(
            workflow=self.workflow, run_key=self.run_key, request_id=self.request_id, user_id=self.user_id, metadata=self.safe_metadata
        )
        try:
            self.run = self.repository.create(
                run_key=self.run_key,
                request_id=self.request_id,
                workflow=self.workflow,
                assistant_type=self.assistant_type,
                user_id=self.user_id,
                safe_metadata=self.safe_metadata,
            )
        except Exception:  # noqa: BLE001 - Tracing must never break the business request.
            self._rollback()
            self.disabled = True
        return self

    def next_sequence(self) -> int:
        self._sequence += 1
        return self._sequence

    def note_provider(self, *, provider: str | None, model: str | None) -> None:
        self.last_provider = provider or self.last_provider
        self.last_model = model or self.last_model

    def record_step(self, step: RuntimeStep) -> None:
        self.steps.append(step)
        if self.otel is not None:
            self.otel.record_step(step, model=self.last_model, provider=self.last_provider)
        if self.run is None or self.disabled:
            return
        try:
            self.repository.add_step(run=self.run, step=step)
        except Exception:  # noqa: BLE001
            self._rollback()
            self.disabled = True

    def record_workflow_step(
        self,
        *,
        component: str,
        kind: str,
        status: str,
        duration_ms: int | None = None,
        output_summary: dict[str, Any] | None = None,
        error_code: str | None = None,
    ) -> RuntimeStep:
        step = RuntimeStep(
            sequence=self.next_sequence(),
            component=component,
            kind=kind,
            status=status,
            duration_ms=duration_ms,
            output_summary=output_summary or {},
            error_code=error_code,
        )
        self.record_step(step)
        return step

    def finish(
        self,
        *,
        status: str,
        provider: str | None = None,
        model: str | None = None,
        error_code: str | None = None,
    ) -> None:
        if self.otel is not None:
            self.otel.finish(status=status, provider=provider or self.last_provider, model=model or self.last_model, error_code=error_code)
            self.otel = None
        if self.run is None or self.disabled:
            return
        try:
            self.repository.finish(
                run=self.run,
                status=status,
                provider=provider or self.last_provider,
                model=model or self.last_model,
                error_code=error_code,
            )
        except Exception:  # noqa: BLE001
            self._rollback()
            self.disabled = True

    def _rollback(self) -> None:
        rollback = getattr(self.repository.db, "rollback", None)
        if callable(rollback):
            rollback()


__all__ = ["AgentRunRepository", "SqlRuntimeTrace"]

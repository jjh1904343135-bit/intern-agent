from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from app.features.resumes.optimization_model import ResumeOptimizationReport


class ResumeOptimizationRepository:
    def __init__(self, db: Session):
        self.db = db

    def create(
        self,
        *,
        user_id: str,
        resume_id: str,
        job_id: str | None,
        target_role: str | None,
        input_snapshot: dict,
        report: dict,
        source: str,
        model: str | None,
        status: str,
        error_message: str | None = None,
    ) -> ResumeOptimizationReport:
        record = ResumeOptimizationReport(
            user_id=user_id,
            resume_id=resume_id,
            job_id=job_id,
            target_role=target_role,
            input_snapshot=input_snapshot,
            report=report,
            source=source,
            model=model,
            status=status,
            error_message=error_message,
        )
        self.db.add(record)
        self.db.commit()
        self.db.refresh(record)
        return record

    def get_latest(
        self,
        *,
        user_id: str,
        resume_id: str,
        job_id: str | None = None,
        target_role: str | None = None,
    ) -> ResumeOptimizationReport | None:
        stmt: Select[tuple[ResumeOptimizationReport]] = (
            select(ResumeOptimizationReport)
            .where(
                ResumeOptimizationReport.user_id == user_id,
                ResumeOptimizationReport.resume_id == resume_id,
            )
            .order_by(ResumeOptimizationReport.updated_at.desc(), ResumeOptimizationReport.created_at.desc())
        )
        if job_id is not None:
            stmt = stmt.where(ResumeOptimizationReport.job_id == job_id)
        elif target_role is not None:
            stmt = stmt.where(ResumeOptimizationReport.target_role == target_role)
        return self.db.execute(stmt.limit(1)).scalar_one_or_none()

    def touch(self, *, record: ResumeOptimizationReport) -> ResumeOptimizationReport:
        record.updated_at = datetime.now(UTC).replace(tzinfo=None)
        self.db.add(record)
        self.db.commit()
        self.db.refresh(record)
        return record

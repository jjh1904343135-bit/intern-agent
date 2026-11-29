from __future__ import annotations

import anyio

from fastapi import APIRouter, Depends, File, UploadFile
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import get_current_user_id
from app.features.resumes.repository import ResumeRepository
from app.features.jobs.repository import JobRepository
from app.features.resumes.optimization_repository import ResumeOptimizationRepository
from app.features.resumes.api_models import ResumeOptimizeRequest
from app.features.resumes.optimization import ResumeOptimizationWorkflow
from app.features.resumes.workflow import ResumeWorkflow
from app.core.redis import rate_limit
from app.jobs.queue import enqueue
from app.core.settings import settings

router = APIRouter(prefix="/api/v1/resume", tags=["resume"])


@router.post("/upload")
async def upload_resume(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user_id),
):
    service = ResumeWorkflow(ResumeRepository(db))
    file_bytes = await file.read()
    # 文件写盘 + 建记录是同步 IO，放线程池，避免阻塞事件循环。
    data = await anyio.to_thread.run_sync(
        lambda: service.upload_resume(user_id=user_id, file_name=file.filename or "resume.pdf", file_bytes=file_bytes)
    )
    # 解析交给 arq worker；入队失败时由 cron 兜底扫描补偿。
    await enqueue("parse_resume", data["resume_id"], job_id=f"resume:{data['resume_id']}")
    return {"code": 0, "data": data}


@router.get("/{resume_id}/status")
async def get_resume_status(
    resume_id: str,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user_id),
):
    service = ResumeWorkflow(ResumeRepository(db))
    data = await service.get_status(user_id=user_id, resume_id=resume_id)
    return {"code": 0, "data": data}


@router.post("/{resume_id}/optimize", dependencies=[rate_limit("llm", limit=settings.rate_limit_llm_per_minute, window_seconds=60)])
async def optimize_resume(
    resume_id: str,
    payload: ResumeOptimizeRequest,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user_id),
):
    service = ResumeOptimizationWorkflow(
        ResumeRepository(db),
        JobRepository(db),
        ResumeOptimizationRepository(db),
    )
    data = await service.optimize(
        user_id=user_id,
        resume_id=resume_id,
        job_id=payload.job_id,
        raw_jd=payload.raw_jd,
        target_role=payload.target_role,
        resume_already_submitted=payload.resume_already_submitted,
        force=payload.force,
    )
    return {"code": 0, "data": data}


@router.get("/{resume_id}/optimizations/latest")
def get_latest_resume_optimization(
    resume_id: str,
    job_id: str | None = None,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user_id),
):
    service = ResumeOptimizationWorkflow(
        ResumeRepository(db),
        JobRepository(db),
        ResumeOptimizationRepository(db),
    )
    data = service.latest(user_id=user_id, resume_id=resume_id, job_id=job_id)
    return {"code": 0, "data": data}

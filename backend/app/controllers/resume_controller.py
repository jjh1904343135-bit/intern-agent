from __future__ import annotations

from fastapi import APIRouter, Depends, File, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import get_current_user_id
from app.repositories.resume_repository import ResumeRepository
from app.repositories.job_repository import JobRepository
from app.repositories.resume_optimization_repository import ResumeOptimizationRepository
from app.schemas.resume import ResumeOptimizeRequest
from app.services.resume_optimization_service import ResumeOptimizationService, ResumeOptimizationServiceError
from app.services.resume_service import ResumeService, ResumeServiceError

router = APIRouter(prefix="/api/v1/resume", tags=["resume"])


@router.post("/upload")
async def upload_resume(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user_id),
):
    service = ResumeService(ResumeRepository(db))
    try:
        data = service.upload_resume(
            user_id=user_id,
            file_name=file.filename or "resume.pdf",
            file_bytes=await file.read(),
        )
        return {"code": 0, "data": data}
    except ResumeServiceError as exc:
        return JSONResponse(status_code=exc.status_code, content={"code": exc.code, "message": exc.message})


@router.get("/{resume_id}/status")
async def get_resume_status(
    resume_id: str,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user_id),
):
    service = ResumeService(ResumeRepository(db))
    try:
        data = await service.get_status(user_id=user_id, resume_id=resume_id)
        return {"code": 0, "data": data}
    except ResumeServiceError as exc:
        return JSONResponse(status_code=exc.status_code, content={"code": exc.code, "message": exc.message})


@router.post("/{resume_id}/optimize")
async def optimize_resume(
    resume_id: str,
    payload: ResumeOptimizeRequest,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user_id),
):
    service = ResumeOptimizationService(
        ResumeRepository(db),
        JobRepository(db),
        ResumeOptimizationRepository(db),
    )
    try:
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
    except ResumeOptimizationServiceError as exc:
        return JSONResponse(status_code=exc.status_code, content={"code": exc.code, "message": exc.message})


@router.get("/{resume_id}/optimizations/latest")
def get_latest_resume_optimization(
    resume_id: str,
    job_id: str | None = None,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user_id),
):
    service = ResumeOptimizationService(
        ResumeRepository(db),
        JobRepository(db),
        ResumeOptimizationRepository(db),
    )
    data = service.latest(user_id=user_id, resume_id=resume_id, job_id=job_id)
    return {"code": 0, "data": data}

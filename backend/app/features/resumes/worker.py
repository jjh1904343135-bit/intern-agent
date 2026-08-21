from __future__ import annotations

import asyncio
import time
from pathlib import Path
from uuid import uuid4

from app.agent_runtime import SqlRuntimeTrace
from app.core.database import session_local
from app.core.settings import settings
from app.features.resumes.repository import ResumeRepository
from app.features.resumes.workflow import ResumeWorkflow
from app.features.applications.worker import advance_pending_applications_once


def process_pending_resumes_once(limit: int = 10) -> int:
    processed = 0
    with session_local() as db:
        repository = ResumeRepository(db)
        resumes = repository.list_processing(limit=limit)
        for resume in resumes:
            run_key = f"resume-processing:{resume.id}:{uuid4()}"
            trace = SqlRuntimeTrace(
                db,
                run_key=run_key,
                request_id=run_key,
                workflow="resume_processing",
                assistant_type="resume_assistant",
                user_id=str(resume.user_id),
                safe_metadata={"resume_id": str(resume.id)},
            ).start()
            try:
                file_path = Path(resume.file_url)
                service = ResumeWorkflow(repository)
                trace.record_workflow_step(component="resume_worker", kind="load_file", status="completed")
                parsed_content = asyncio.run(
                    service.parse_resume_content(file_name=resume.file_name, file_bytes=file_path.read_bytes(), trace=trace, run_key=run_key)
                )
                repository.save_parsed_content_progress(resume=resume, parsed_content=parsed_content)
                score_report = asyncio.run(service.build_score_report(file_name=resume.file_name, parsed_content=parsed_content, trace=trace, run_key=run_key))
                repository.mark_done(resume=resume, parsed_content=parsed_content, score_report=score_report)
                trace.record_workflow_step(component="resume_worker", kind="persist", status="completed")
                trace.finish(status="completed")
            except Exception as exc:  # pragma: no cover - keep one bad resume from stopping the worker.
                repository.mark_failed(resume=resume, parse_error=str(exc))
                trace.record_workflow_step(component="resume_worker", kind="persist", status="failed", error_code="resume_processing_failed")
                trace.finish(status="failed", error_code="resume_processing_failed")
            finally:
                processed += 1
    return processed


def run_worker() -> None:
    while True:
        process_pending_resumes_once()
        advance_pending_applications_once()
        time.sleep(settings.resume_worker_interval_seconds)


if __name__ == "__main__":
    run_worker()

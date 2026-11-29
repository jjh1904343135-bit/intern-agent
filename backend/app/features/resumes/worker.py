from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import uuid4

import anyio

from app.agent_runtime import SqlRuntimeTrace
from app.core.database import session_local
from app.features.resumes.repository import ResumeRepository
from app.features.resumes.workflow import ResumeWorkflow


async def process_resume(resume_id: str) -> str:
    """处理单份简历：解析 → 落中间结果 → 评分 → 完成。返回最终状态。

    由 arq 任务 ``app.jobs.tasks.parse_resume`` 调用；上传接口入队后即返回。
    幂等：非 processing 状态直接跳过，arq 重试或兜底扫描重复投递都安全。
    """
    with session_local() as db:
        repository = ResumeRepository(db)
        resume = repository.get_by_id(resume_id=resume_id)
        if resume is None or resume.parse_status != "processing":
            return "skipped"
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
            service = ResumeWorkflow(repository)
            # 文件读取放到线程池，避免阻塞 worker 的事件循环。
            file_bytes = await anyio.to_thread.run_sync(Path(resume.file_url).read_bytes)
            trace.record_workflow_step(component="resume_worker", kind="load_file", status="completed")
            parsed_content = await service.parse_resume_content(
                file_name=resume.file_name, file_bytes=file_bytes, trace=trace, run_key=run_key
            )
            repository.save_parsed_content_progress(resume=resume, parsed_content=parsed_content)
            score_report = await service.build_score_report(
                file_name=resume.file_name, parsed_content=parsed_content, trace=trace, run_key=run_key
            )
            repository.mark_done(resume=resume, parsed_content=parsed_content, score_report=score_report)
            trace.record_workflow_step(component="resume_worker", kind="persist", status="completed")
            trace.finish(status="completed")
            return "done"
        except Exception as exc:  # noqa: BLE001 - 单份坏简历不应影响队列，失败原因落库供前端展示。
            db.rollback()
            repository.mark_failed(resume=resume, parse_error=str(exc))
            trace.record_workflow_step(component="resume_worker", kind="persist", status="failed", error_code="resume_processing_failed")
            trace.finish(status="failed", error_code="resume_processing_failed")
            return "failed"


async def process_pending_resumes(limit: int = 10) -> int:
    """兜底扫描：处理因入队失败或 worker 宕机而滞留在 processing 的简历。"""
    with session_local() as db:
        resume_ids = [str(resume.id) for resume in ResumeRepository(db).list_processing(limit=limit)]
    for resume_id in resume_ids:
        await process_resume(resume_id)
    return len(resume_ids)


def process_pending_resumes_once(limit: int = 10) -> int:
    """同步入口，供命令行与测试使用。"""
    return asyncio.run(process_pending_resumes(limit=limit))

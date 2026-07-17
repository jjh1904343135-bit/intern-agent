from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tool_support import bootstrap_project_paths, emit, fail, ok, resolve_user_id


def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect or generate a resume optimization report through the runtime tool.")
    parser.add_argument("--user-id")
    parser.add_argument("--email")
    parser.add_argument("--resume-id")
    parser.add_argument("--job-id")
    parser.add_argument("--target-role")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        emit(ok("resume-optimization-tool", {"self_test": True}))
        return 0

    input_payload = {"user_id": args.user_id, "email": args.email, "resume_id": args.resume_id, "job_id": args.job_id, "target_role": args.target_role}
    try:
        bootstrap_project_paths()
        from app.core.database import session_local

        db = session_local()
        try:
            user_id = resolve_user_id(db, user_id=args.user_id, email=args.email or "admin@example.com")
            if not user_id:
                emit(ok("resume-optimization-tool", {"available": False, "reason": "user_not_found"}, input_payload=input_payload))
                return 0
            from app.repositories.job_repository import JobRepository
            from app.repositories.resume_optimization_repository import ResumeOptimizationRepository
            from app.repositories.resume_repository import ResumeRepository
            from app.services.resume_optimization_service import ResumeOptimizationService

            resume_repository = ResumeRepository(db)
            resume = (
                resume_repository.get_by_id(resume_id=args.resume_id, user_id=user_id)
                if args.resume_id
                else resume_repository.get_default_by_user_id(user_id=user_id)
            )
            if resume is None:
                emit(ok("resume-optimization-tool", {"available": False, "reason": "resume_not_found"}, input_payload=input_payload))
                return 0
            payload = asyncio.run(
                ResumeOptimizationService(
                    resume_repository,
                    JobRepository(db),
                    ResumeOptimizationRepository(db),
                ).optimize(
                    user_id=user_id,
                    resume_id=str(resume.id),
                    job_id=args.job_id,
                    target_role=args.target_role,
                )
            )
            emit(ok("resume-optimization-tool", payload, input_payload=input_payload))
            return 0
        finally:
            db.close()
    except Exception as exc:
        emit(fail("resume-optimization-tool", str(exc), input_payload=input_payload))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

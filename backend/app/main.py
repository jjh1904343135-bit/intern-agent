"""FastAPI application entrypoint.

API 进程只负责处理请求：慢任务（岗位同步、索引重建、简历解析、定时任务）
全部交给 arq worker（``app.jobs.worker``），不再在 API 进程里起后台线程。
"""

from contextlib import asynccontextmanager

import anyio
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.commands.seed_default_user import ensure_default_admin_user
from app.core.database import session_local
from app.core.errors import register_exception_handlers
from app.core.health_router import router as health_router
from app.core.observability import RequestContextMiddleware, configure_logging
from app.core.settings import settings
from app.features.applications.router import router as application_router
from app.features.auth.router import router as auth_router
from app.features.chat.router import router as chat_router
from app.features.dashboard.router import router as dashboard_router
from app.features.interviews.router import router as interview_router
from app.features.jobs.router import router as job_router
from app.features.resumes.router import router as resume_router
from app.features.scheduling.router import router as scheduled_task_router
from app.features.telegram.router import router as telegram_router

configure_logging(settings.log_level, json_output=settings.log_json)


def _seed_admin() -> None:
    with session_local() as db:
        ensure_default_admin_user(db)


@asynccontextmanager
async def lifespan(_: FastAPI):
    await anyio.to_thread.run_sync(_seed_admin)
    yield


def create_app() -> FastAPI:
    application = FastAPI(title=settings.app_name, version="0.2.0", lifespan=lifespan)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=[origin.strip() for origin in settings.cors_origins.split(",") if origin.strip()],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID"],
    )
    application.add_middleware(RequestContextMiddleware)
    register_exception_handlers(application)
    for router in (
        health_router,
        auth_router,
        dashboard_router,
        job_router,
        resume_router,
        application_router,
        interview_router,
        chat_router,
        telegram_router,
        scheduled_task_router,
    ):
        application.include_router(router)
    return application


app = create_app()

"""统一的领域异常与全局异常处理。

业务层只抛 ``AppError`` 子类；HTTP 层由这里集中翻译成统一信封
``{"code": <int>, "message": <str>, "request_id": <str>}``，路由里不再重复 try/except。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

logger = logging.getLogger("app.errors")

INTERNAL_ERROR_CODE = 5000
VALIDATION_ERROR_CODE = 4220


@dataclass
class AppError(Exception):
    status_code: int
    code: int
    message: str

    def __str__(self) -> str:  # dataclass 默认 __str__ 会丢失 message
        return f"[{self.code}] {self.message}"


def _request_id(request: Request) -> str | None:
    return getattr(request.state, "request_id", None)


def error_response(request: Request, *, status_code: int, code: int, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"code": code, "message": message, "request_id": _request_id(request)},
    )


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(request: Request, exc: AppError) -> JSONResponse:
        return error_response(request, status_code=exc.status_code, code=exc.code, message=exc.message)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # 保留 FastAPI 默认的 detail 结构，前端和现有测试依赖它。
        return JSONResponse(
            status_code=422,
            content={
                "code": VALIDATION_ERROR_CODE,
                "message": "Request validation failed",
                "detail": exc.errors(),
                "request_id": _request_id(request),
            },
        )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("unhandled_error", extra={"path": request.url.path})
        return error_response(request, status_code=500, code=INTERNAL_ERROR_CODE, message="Internal server error")

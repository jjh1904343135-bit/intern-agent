from __future__ import annotations

from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import get_current_user_id
from app.features.chat.repository import ChatSessionRepository
from app.features.chat.api_models import ChatStreamRequest
from app.features.chat.workflow import ChatWorkflow, ChatWorkflowError
from app.core.streaming import stream_event
from app.core.redis import rate_limit
from app.core.settings import settings

router = APIRouter(prefix="/api/v1/chat", tags=["chat"])


@router.get("/sessions")
def list_chat_sessions(
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user_id),
):
    service = ChatWorkflow(ChatSessionRepository(db))
    data = service.list_sessions(user_id=user_id)
    return {"code": 0, "data": data}


@router.get("/sessions/{session_id}")
def get_chat_session(
    session_id: str,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user_id),
):
    service = ChatWorkflow(ChatSessionRepository(db))
    data = service.get_session(user_id=user_id, session_id=session_id)
    return {"code": 0, "data": data}


@router.post("/stream", dependencies=[rate_limit("llm", limit=settings.rate_limit_llm_per_minute, window_seconds=60)])
async def chat_stream(
    payload: ChatStreamRequest,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user_id),
):
    service = ChatWorkflow(ChatSessionRepository(db))

    async def event_generator() -> AsyncIterator[str]:
        try:
            async for event in service.stream_events(
                user_id=user_id,
                message=payload.message,
                session_id=payload.session_id,
                action=payload.action,
            ):
                yield ChatWorkflow.encode_sse([event])
        except ChatWorkflowError as exc:
            error_event = stream_event(
                "error",
                conversation_id=payload.session_id or "",
                message_id="",
                message=exc.message,
                code=exc.code,
            )
            yield ChatWorkflow.encode_sse([error_event])

    return StreamingResponse(event_generator(), media_type="text/event-stream")

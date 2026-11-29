from __future__ import annotations

from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import get_current_user_id
from app.features.chat.repository import ChatSessionRepository
from app.agent_runtime import ApprovalDecision
from app.features.chat.api_models import ChatStreamRequest, ResumeRunRequest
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

    events = service.stream_events(
        user_id=user_id,
        message=payload.message,
        session_id=payload.session_id,
        action=payload.action,
    )
    return StreamingResponse(_sse(events, conversation_id=payload.session_id or ""), media_type="text/event-stream")


@router.post(
    "/runs/{run_key}/resume",
    dependencies=[rate_limit("llm", limit=settings.rate_limit_llm_per_minute, window_seconds=60)],
)
async def resume_run(
    run_key: str,
    payload: ResumeRunRequest,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user_id),
):
    """提交人工审批结果（批准 / 拒绝 / 改参后批准），从断点继续执行同一次 Agent 运行。"""
    service = ChatWorkflow(ChatSessionRepository(db))
    decisions = [
        ApprovalDecision(call_id=item.call_id, approved=item.approved, arguments=item.arguments, reason=item.reason)
        for item in payload.decisions
    ]
    events = service.resume_events(user_id=user_id, run_key=run_key, decisions=decisions)
    return StreamingResponse(_sse(events, conversation_id=""), media_type="text/event-stream")


async def _sse(events: AsyncIterator[dict], *, conversation_id: str) -> AsyncIterator[str]:
    try:
        async for event in events:
            yield ChatWorkflow.encode_sse([event])
    except ChatWorkflowError as exc:
        yield ChatWorkflow.encode_sse(
            [stream_event("error", conversation_id=conversation_id, message_id="", message=exc.message, code=exc.code)]
        )

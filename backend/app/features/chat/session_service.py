from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from app.features.chat.repository import ChatSessionRepository
from app.prompts import PromptRegistry


@dataclass
class ChatWorkflowError(Exception):
    status_code: int
    code: int
    message: str


class ChatSessionService:
    """集中处理聊天会话动作、历史兼容和数据库持久化。"""

    def __init__(self, repository: ChatSessionRepository) -> None:
        self.repository = repository

    def list_sessions(self, *, user_id: str, limit: int = 30) -> dict[str, Any]:
        sessions = self.repository.list_by_user_id(user_id=user_id, limit=limit)
        return {
            "total": len(sessions),
            "sessions": [self._session_summary(session) for session in sessions],
        }

    def get_session(self, *, user_id: str, session_id: str) -> dict[str, Any]:
        session = self.repository.get_by_id(session_id=session_id, user_id=user_id)
        if session is None:
            raise ChatWorkflowError(status_code=404, code=6002, message="Chat session not found")
        return {
            "session_id": str(session.id),
            "messages": [self._normalize_stored_message(item) for item in list(session.messages or [])],
            "workflow_status": getattr(session, "workflow_status", None),
            "created_at": session.created_at.isoformat() if session.created_at else None,
            "updated_at": session.updated_at.isoformat() if session.updated_at else None,
        }

    def load_or_create(self, *, user_id: str, session_id: str | None):
        if session_id:
            session = self.repository.get_by_id(session_id=session_id, user_id=user_id)
            if session is None:
                raise ChatWorkflowError(status_code=404, code=6002, message="Chat session not found")
            return session
        return self.repository.create(
            user_id=user_id,
            messages=[],
            workflow_status={"component": "chat_agent", "status": "ready"},
            last_component="chat_agent",
            token_count=0,
        )

    def message_for_action(self, *, session, message: str | None, action: str) -> str:
        if action == "send":
            return (message or "").strip()
        if action == "regenerate":
            value = str(self.last_message(session=session, role="user").get("content") or "").strip()
            if not value:
                raise ChatWorkflowError(status_code=400, code=6003, message="No previous user message to regenerate")
            return value
        if action == "continue":
            value = str(self.last_message(session=session, role="assistant").get("content") or "").strip()
            if not value:
                raise ChatWorkflowError(status_code=400, code=6004, message="No previous assistant message to continue")
            return PromptRegistry().render("chat/continue", {"previous_answer": value[-1800:]}).user
        raise ChatWorkflowError(status_code=400, code=6005, message="Unsupported chat action")

    def assistant_message_id(self, *, session, action: str) -> str:
        if action in {"regenerate", "continue"}:
            existing = self.last_message(session=session, role="assistant").get("id")
            if existing:
                return str(existing)
        return f"assistant-{uuid4()}"

    def persist(
        self,
        *,
        session,
        action: str,
        user_message: str,
        assistant_message: str,
        assistant_full_content: str,
        user_message_id: str,
        assistant_message_id: str,
        metadata: dict[str, Any],
        status: str,
        intent: str,
        tools: tuple[str, ...],
    ) -> None:
        workflow_status = {
            "component": "chat_agent",
            "status": status,
            "intent": intent,
            "tools": list(tools),
        }
        if action == "send":
            self.repository.append_turn(
                session=session,
                user_message=user_message,
                assistant_message=assistant_message,
                last_component="chat_agent",
                workflow_status=workflow_status,
                user_message_id=user_message_id,
                assistant_message_id=assistant_message_id,
                assistant_metadata=metadata,
            )
            return
        if action == "regenerate":
            self.repository.replace_last_assistant(
                session=session,
                assistant_message=assistant_message,
                last_component="chat_agent",
                workflow_status=workflow_status,
                assistant_message_id=assistant_message_id,
                assistant_metadata=metadata,
            )
            return
        if action == "continue":
            previous = str(self.last_message(session=session, role="assistant").get("content") or "")
            delta = (
                assistant_full_content[len(previous) :]
                if assistant_full_content.startswith(previous)
                else assistant_full_content
            )
            self.repository.append_to_last_assistant(
                session=session,
                assistant_delta=delta,
                last_component="chat_agent",
                workflow_status=workflow_status,
                assistant_metadata=metadata,
            )
            return
        raise ChatWorkflowError(status_code=400, code=6005, message="Unsupported chat action")

    @staticmethod
    def last_message(*, session, role: str) -> dict[str, Any]:
        return next(
            (item for item in reversed(list(session.messages or [])) if item.get("role") == role),
            {},
        )

    @staticmethod
    def combine_continue(previous: str, continuation: str) -> str:
        return continuation if not previous else f"{previous.rstrip()}\n\n{continuation.lstrip()}"

    @staticmethod
    def _normalize_stored_message(message: dict[str, Any]) -> dict[str, Any]:
        normalized = dict(message)
        metadata = dict(normalized.get("metadata") or {})
        legacy_keys = {"agent_name", "agent_chain", "agent_pipeline", "tool_calls_summary"}
        had_legacy_trace = any(key in metadata for key in legacy_keys)
        for key in legacy_keys:
            metadata.pop(key, None)
        if had_legacy_trace and "runtime_trace" not in metadata:
            metadata["runtime_trace"] = {
                "run_key": metadata.get("agent_run_id"),
                "status": "legacy_unavailable",
                "finish_reason": "legacy_trace_was_not_persisted",
                "steps": [],
            }
        if metadata:
            normalized["metadata"] = metadata
        return normalized

    @staticmethod
    def _session_summary(session) -> dict[str, Any]:
        messages = list(session.messages or [])
        first_user = next(
            (str(item.get("content") or "") for item in messages if item.get("role") == "user"),
            "",
        )
        last_user = next(
            (str(item.get("content") or "") for item in reversed(messages) if item.get("role") == "user"),
            "",
        )
        last_message = next(
            (str(item.get("content") or "") for item in reversed(messages) if item.get("content")),
            "",
        )
        assistants = [str(item.get("content") or "") for item in messages if item.get("role") == "assistant"]
        turns = len([item for item in messages if item.get("role") == "user"])
        return {
            "session_id": str(session.id),
            "title": first_user[:32] or "新对话",
            "preview": last_message[:80],
            "summary": (assistants[-1] if assistants else last_message)[:120],
            "last_question": last_user[:120],
            "completion": f"{turns} turns",
            "message_count": len(messages),
            "created_at": session.created_at.isoformat() if session.created_at else None,
            "updated_at": session.updated_at.isoformat() if session.updated_at else None,
        }


__all__ = ["ChatSessionService", "ChatWorkflowError"]

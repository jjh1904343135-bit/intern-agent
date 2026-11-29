from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import anyio

from app.agent_runtime import SqlRuntimeTrace
from app.agent_runtime.providers.factory import get_provider
from app.features.chat.agent import ChatAgent
from app.features.chat.context import AI_ASSISTANT_TYPE, ChatContextAssembler
from app.features.chat.prompting import ChatPromptBuilder
from app.features.chat.response import ChatResponseBuilder
from app.features.chat.routing import ChatRoutePolicy
from app.features.chat.repository import ChatSessionRepository
from app.features.chat.session_service import ChatSessionService, ChatWorkflowError
from app.features.scheduling.repository import ScheduledTaskRepository
from app.features.memory.commands import AssistantMemoryCommandService
from app.features.chat.formatting import format_assistant_plain_text
from app.features.chat.tools import ChatToolSet
from app.features.reflection.service import ReflectionService
from app.features.scheduling.service import ScheduledTaskChatResult, ScheduledTaskService
from app.core.streaming import chunk_text, encode_sse_event, stream_event
from app.agent_runtime.metadata import new_agent_run_id, new_request_id


class ChatWorkflow:
    """一次聊天请求的应用工作流；模型决策只发生在 ChatAgent Runtime 中。"""

    def __init__(
        self,
        chat_repository: ChatSessionRepository,
        *,
        route_policy: ChatRoutePolicy | None = None,
        prompt_builder: ChatPromptBuilder | None = None,
    ) -> None:
        self.chat_repository = chat_repository
        self.route_policy = route_policy or ChatRoutePolicy()
        self.prompt_builder = prompt_builder or ChatPromptBuilder()
        self.context = ChatContextAssembler(chat_repository.db)
        self.responses = ChatResponseBuilder()
        self.sessions = ChatSessionService(chat_repository)

    async def stream_events(
        self,
        *,
        user_id: str,
        message: str | None,
        session_id: str | None = None,
        action: str = "send",
        skip_scheduled_task_detection: bool = False,
        channel: str = "web",
        telegram_chat_id: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        started_at = time.perf_counter()
        request_id = new_request_id()
        run_key = new_agent_run_id("chat")
        provider = get_provider()
        session = self.sessions.load_or_create(user_id=user_id, session_id=session_id)
        effective_message = self.sessions.message_for_action(
            session=session,
            message=message,
            action=action,
        )
        conversation_id = str(session.id)
        trace = SqlRuntimeTrace(
            self.chat_repository.db,
            run_key=run_key,
            request_id=request_id,
            workflow="chat",
            assistant_type=AI_ASSISTANT_TYPE,
            user_id=user_id,
            safe_metadata={"action": action, "channel": channel},
        ).start()

        if action == "send":
            memory_command = AssistantMemoryCommandService(db=self.chat_repository.db).handle(user_id=user_id, message=effective_message)
            if memory_command is not None:
                async for event in self._stream_command_result(
                    session=session,
                    user_id=user_id,
                    user_message=effective_message,
                    request_id=request_id,
                    run_key=run_key,
                    provider=provider,
                    result=memory_command,
                    trace=trace,
                    started_at=started_at,
                ):
                    yield event
                return

        if action == "send" and not skip_scheduled_task_detection:
            scheduled = await ScheduledTaskService(
                repository=ScheduledTaskRepository(self.chat_repository.db)
            ).handle_chat_message_async(
                user_id=user_id,
                message=effective_message,
                session_id=conversation_id,
                channel=channel,
                telegram_chat_id=telegram_chat_id,
                provider=provider,
                request_id=request_id,
                trace=trace,
            )
            if scheduled.handled:
                async for event in self._stream_scheduled_result(
                    session=session,
                    user_id=user_id,
                    user_message=effective_message,
                    request_id=request_id,
                    run_key=run_key,
                    provider=provider,
                    result=scheduled,
                    trace=trace,
                    started_at=started_at,
                ):
                    yield event
                return

        history = list(session.messages or [])
        # 记忆召回 = BM25 + 向量检索 + embedding，同步 IO 放线程池。
        memory = await anyio.to_thread.run_sync(
            lambda: self.context.load_memory(user_id=user_id, query=effective_message, recent_messages=history)
        )
        route = self.route_policy.route(effective_message)
        turn = self.prompt_builder.build(
            message=effective_message,
            history=history,
            memory_text=self.context.memory_text(memory),
            intent=route.intent,
            tools=route.visible_tools,
            response_contract=route.response_contract,
        )
        assistant_message_id = self.sessions.assistant_message_id(session=session, action=action)
        user_message_id = f"user-{uuid4()}"
        previous_assistant = (
            self.sessions.last_message(session=session, role="assistant").get("content", "")
            if action == "continue"
            else ""
        )
        trace.record_workflow_step(component="chat_route_policy", kind="routing", status="completed", output_summary={"intent": route.intent})

        yield stream_event(
            "start",
            conversation_id=conversation_id,
            message_id=assistant_message_id,
            metadata={
                "action": action,
                "assistant_type": AI_ASSISTANT_TYPE,
                "request_id": request_id,
                "agent_run_id": run_key,
                "model": provider.model,
                "provider": provider.name,
                "source": provider.name,
                "status": "running",
                "intent": route.intent,
                "runtime_trace": {"run_key": run_key, "status": "running", "finish_reason": None, "steps": []},
            },
        )

        executor = ChatToolSet(db=self.chat_repository.db)

        async def execute_tool(call):
            result = await executor.run_async(
                user_id=user_id,
                intent=route.intent,
                message=effective_message,
                tools=[call.name],
                tool_args={call.name: call.arguments},
                provider=provider,
                request_id=request_id,
                trace=trace,
            )
            return result.get(call.name) or {"available": False, "reason": "tool_returned_no_result"}

        result = await ChatAgent(provider=provider).execute(
            turn=turn,
            run_key=run_key,
            request_id=request_id,
            trace=trace,
            tool_executor=execute_tool,
        )
        evidence = result.observations.latest_payloads()
        final_text = format_assistant_plain_text(result.content)
        source = provider.name
        status = "ready"
        issues = list(result.issues)
        if result.status != "completed" or not final_text:
            final_text = format_assistant_plain_text(
                self.prompt_builder.fallback_text(message=effective_message, error=result.finish_reason)
            )
            source, status = "fallback_rule", "fallback"

        reflection = await ReflectionService(provider=provider, db=self.chat_repository.db).review_or_degrade(
            channel="rag" if evidence.get("knowledge_search") else "chat",
            user_request=effective_message,
            candidate=final_text,
            agent_run_id=run_key,
            tool_context=evidence,
            metadata={"intent": route.intent, "tools": list(route.visible_tools), "source": source, "status": status},
            trace=trace,
        )
        final_text = format_assistant_plain_text(reflection.content)
        if reflection.status == "blocked_or_degraded":
            source, status = "reflection_task", "blocked_or_degraded"
        issues.extend(reflection.issues)

        emitted_text = ""
        delta_count = 0
        first_token_latency_ms: int | None = None
        try:
            for delta in chunk_text(final_text):
                if first_token_latency_ms is None:
                    first_token_latency_ms = int((time.perf_counter() - started_at) * 1000)
                emitted_text += delta
                delta_count += 1
                yield stream_event("delta", conversation_id=conversation_id, message_id=assistant_message_id, content_delta=delta)
        except asyncio.CancelledError:
            trace.finish(status="interrupted", provider=result.provider, model=result.model, error_code="client_interrupted")
            if emitted_text:
                interrupted_metadata = self.responses.build_metadata(
                    turn=turn,
                    provider=provider,
                    source=source,
                    status="interrupted",
                    action=action,
                    request_id=request_id,
                    run_key=run_key,
                    evidence=evidence,
                    memory=memory,
                    trace=trace,
                    finish_reason="client_interrupted",
                    issues=[*issues, "client_interrupted"],
                    started_at=started_at,
                    first_token_latency_ms=first_token_latency_ms,
                    delta_count=delta_count,
                    reflection_metadata=reflection.metadata,
                )
                self.sessions.persist(
                    session=session,
                    action=action,
                    user_message=effective_message,
                    assistant_message=emitted_text,
                    assistant_full_content=emitted_text,
                    user_message_id=user_message_id,
                    assistant_message_id=assistant_message_id,
                    metadata=interrupted_metadata,
                    status="interrupted",
                    intent=route.intent,
                    tools=route.visible_tools,
                )
            raise

        final_status = "completed" if status == "ready" else status
        trace.finish(
            status=final_status,
            provider=result.provider or provider.name,
            model=result.model or provider.model,
            error_code=None if status == "ready" else status,
        )
        metadata = self.responses.build_metadata(
            turn=turn,
            provider=provider,
            source=source,
            status=status,
            action=action,
            request_id=request_id,
            run_key=run_key,
            evidence=evidence,
            memory=memory,
            trace=trace,
            finish_reason=result.finish_reason,
            issues=issues,
            started_at=started_at,
            first_token_latency_ms=first_token_latency_ms,
            delta_count=delta_count,
            reflection_metadata=reflection.metadata,
        )
        assistant_full_content = (
            self.sessions.combine_continue(previous_assistant, final_text)
            if action == "continue"
            else final_text
        )
        self.sessions.persist(
            session=session,
            action=action,
            user_message=effective_message,
            assistant_message=final_text,
            assistant_full_content=assistant_full_content,
            user_message_id=user_message_id,
            assistant_message_id=assistant_message_id,
            metadata=metadata,
            status=status,
            intent=route.intent,
            tools=route.visible_tools,
        )
        yield stream_event(
            "end",
            conversation_id=conversation_id,
            message_id=assistant_message_id,
            full_content=assistant_full_content,
            metadata=metadata,
        )

    def list_sessions(self, *, user_id: str, limit: int = 30) -> dict[str, Any]:
        return self.sessions.list_sessions(user_id=user_id, limit=limit)

    def get_session(self, *, user_id: str, session_id: str) -> dict[str, Any]:
        return self.sessions.get_session(user_id=user_id, session_id=session_id)

    async def _stream_command_result(self, *, session, user_id: str, user_message: str, request_id: str, run_key: str, provider, result, trace: SqlRuntimeTrace, started_at: float):
        trace.record_workflow_step(component="memory_command_service", kind="command", status=result.status)
        async for event in self._stream_deterministic_result(
            session=session,
            user_message=user_message,
            request_id=request_id,
            run_key=run_key,
            provider=provider,
            trace=trace,
            content=result.reply,
            intent="memory_command",
            source="memory_command",
            extra={"memory_command": result.command},
            started_at=started_at,
        ):
            yield event

    async def _stream_scheduled_result(self, *, session, user_id: str, user_message: str, request_id: str, run_key: str, provider, result: ScheduledTaskChatResult, trace: SqlRuntimeTrace, started_at: float):
        trace.record_workflow_step(component="scheduled_task_service", kind="command", status="completed")
        async for event in self._stream_deterministic_result(
            session=session,
            user_message=user_message,
            request_id=request_id,
            run_key=run_key,
            provider=provider,
            trace=trace,
            content=result.reply or "定时任务已处理。",
            intent="scheduled_task",
            source="scheduled_task",
            extra=result.metadata or {},
            started_at=started_at,
        ):
            yield event

    async def _stream_deterministic_result(self, *, session, user_message: str, request_id: str, run_key: str, provider, trace: SqlRuntimeTrace, content: str, intent: str, source: str, extra: dict[str, Any], started_at: float):
        message_id = f"assistant-{uuid4()}"
        yield stream_event(
            "start",
            conversation_id=str(session.id),
            message_id=message_id,
            metadata={"status": "running", "source": source, "intent": intent, "runtime_trace": {"run_key": run_key, "status": "running", "steps": []}},
        )
        # Memory and scheduling commands have already been validated and executed by
        # deterministic application code. A model judge must not rewrite their outcome.
        final_text = format_assistant_plain_text(content)
        delta_count = 0
        for delta in chunk_text(final_text):
            delta_count += 1
            yield stream_event("delta", conversation_id=str(session.id), message_id=message_id, content_delta=delta)
        trace.finish(status="completed", provider=provider.name, model=provider.model)
        metadata = self.responses.build_deterministic_metadata(
            request_id=request_id,
            run_key=run_key,
            provider=provider,
            source=source,
            intent=intent,
            trace=trace,
            delta_count=delta_count,
            started_at=started_at,
            extra=extra,
        )
        self.sessions.persist(
            session=session,
            action="send",
            user_message=user_message,
            assistant_message=final_text,
            assistant_full_content=final_text,
            user_message_id=f"user-{uuid4()}",
            assistant_message_id=message_id,
            metadata=metadata,
            status="ready",
            intent=intent,
            tools=(),
        )
        yield stream_event("end", conversation_id=str(session.id), message_id=message_id, full_content=final_text, metadata=metadata)

    @staticmethod
    def encode_sse(events: list[dict[str, Any]]) -> str:
        return "".join(encode_sse_event(event) for event in events)


__all__ = ["ChatWorkflow", "ChatWorkflowError"]

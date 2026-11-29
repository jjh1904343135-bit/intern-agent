"""聊天应用工作流：把 Agent Runtime 的事件流转成 SSE，并负责会话持久化、审批断点与后处理。

一次请求的流程：
  加载会话 → (斜杠命令快捷通道) → 构建真实多轮消息(窗口 + 摘要 + 画像)
  → AgentRuntime.run() 事件流：token / tool_call / tool_result / approval_required
  → 有证据(RAG)时先校验再输出；否则逐 token 直出
  → 持久化 → 挂起时保存断点 → 回复后异步：滚动摘要压缩、长期记忆抽取

与旧版的关键区别：
- 没有关键词意图路由，所有工具对模型可见，由模型自主决策（权限由工具的 access/approval 约束）；
- 定时任务不再被正则前置拦截，而是模型调用 manage_scheduled_task 工具；
- 真流式：token 由 provider 实时产出，不再把整段文本切成 18 字假装流式；
- 写操作可执行：低风险直接执行，高风险挂起等待用户审批，审批后从断点恢复。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any
from uuid import uuid4

import anyio

from app.agent_runtime import AgentMessage, AgentRuntime, ApprovalDecision, RuntimeCheckpoint, RuntimePolicy, RuntimeRequest, SqlRuntimeTrace
from app.agent_runtime.contracts import AgentEvent
from app.agent_runtime.metadata import new_agent_run_id, new_request_id
from app.agent_runtime.models import AgentCheckpoint
from app.agent_runtime.providers.factory import get_provider
from app.agent_runtime.runtime import _RunState
from app.agent_runtime.tools import CHAT_AGENT_TOOLS, chat_agent_tool_specs
from app.core.settings import settings
from app.core.streaming import encode_sse_event, stream_event
from app.features.chat.context import AI_ASSISTANT_TYPE, ChatContextAssembler
from app.features.chat.conversation import AgentPromptBuilder, ConversationCompressor
from app.features.chat.formatting import format_assistant_plain_text
from app.features.chat.guardrails import check_unsupported_claims
from app.features.chat.repository import ChatSessionRepository
from app.features.chat.response import ChatResponseBuilder, infer_intent
from app.features.chat.session_service import ChatSessionService, ChatWorkflowError
from app.features.chat.tools import ChatToolSet
from app.features.memory.commands import AssistantMemoryCommandService
from app.features.reflection.service import ReflectionService

EVIDENCE_TOOLS = {"knowledge_search", "news_search"}
# 写进历史的工具记录只保留少量结构化字段，让下一轮模型知道“上一轮真实做了什么”。
_TRACE_KEYS = {"available", "jobs_count", "items_count", "hits_count", "source_kind", "fallback_notice", "reason", "result_count"}


class ChatWorkflow:
    def __init__(self, chat_repository: ChatSessionRepository, *, prompt_builder: AgentPromptBuilder | None = None) -> None:
        self.chat_repository = chat_repository
        self.db = chat_repository.db
        self.prompt_builder = prompt_builder or AgentPromptBuilder()
        self.context = ChatContextAssembler(self.db)
        self.responses = ChatResponseBuilder()
        self.sessions = ChatSessionService(chat_repository)

    # ================================================================== entrypoints

    async def stream_events(
        self,
        *,
        user_id: str,
        message: str | None,
        session_id: str | None = None,
        action: str = "send",
        skip_scheduled_task_detection: bool = False,  # 兼容旧调用方；定时任务已改为工具，不再前置检测
        channel: str = "web",
        telegram_chat_id: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        del skip_scheduled_task_detection
        started_at = time.perf_counter()
        provider = get_provider()
        session = self.sessions.load_or_create(user_id=user_id, session_id=session_id)
        effective_message = self.sessions.message_for_action(session=session, message=message, action=action)
        ctx = _TurnContext(
            user_id=user_id,
            session=session,
            action=action,
            message=effective_message,
            channel=channel,
            telegram_chat_id=telegram_chat_id,
            provider=provider,
            started_at=started_at,
            request_id=new_request_id(),
            run_key=new_agent_run_id("chat"),
        )
        ctx.trace = self._start_trace(ctx)

        # 斜杠命令（/dream 等）是用户显式输入的快捷指令，保留确定性通道；普通对话不再被截走。
        if action == "send" and effective_message.startswith("/"):
            command = AssistantMemoryCommandService(db=self.db).handle(user_id=user_id, message=effective_message)
            if command is not None:
                async for event in self._stream_deterministic(ctx, content=command.reply, source="memory_command", extra={"memory_command": command.command}):
                    yield event
                return

        memory = await anyio.to_thread.run_sync(
            lambda: self.context.load_memory(user_id=user_id, query=effective_message, recent_messages=list(session.messages or []))
        )
        history = list(session.messages or [])
        if action in {"regenerate", "continue"}:
            # 重新生成：去掉最后一轮（用户问题 + 旧回答），用同一问题重跑。
            history = history[:-2] if action == "regenerate" else history
        messages, window, prompt_version = self.prompt_builder.build_messages(
            history=history,
            message=effective_message,
            user_profile=self.context.memory_text(memory),
            session_summary=session.summary,
            channel=channel,
        )
        ctx.memory, ctx.prompt_version, ctx.window_overflow = memory, prompt_version, list(window.overflow)
        ctx.assistant_message_id = self.sessions.assistant_message_id(session=session, action=action)
        ctx.previous_assistant = self.sessions.last_message(session=session, role="assistant").get("content", "") if action == "continue" else ""

        yield self._start_event(ctx)
        request = self._runtime_request(ctx, messages)
        async for event in self._drive(ctx, request):
            yield event

    async def resume_events(
        self,
        *,
        user_id: str,
        run_key: str,
        decisions: list[ApprovalDecision],
    ) -> AsyncIterator[dict[str, Any]]:
        """审批后从断点恢复同一次运行，继续以 SSE 输出。"""
        record = self.db.query(AgentCheckpoint).filter(AgentCheckpoint.run_key == run_key, AgentCheckpoint.user_id == user_id).one_or_none()
        if record is None:
            raise ChatWorkflowError(status_code=404, code=6010, message="Pending approval not found")
        if record.status != "pending":
            raise ChatWorkflowError(status_code=409, code=6011, message="Approval already resolved")
        record.status, record.resolved_at = "resolved", datetime.utcnow()
        self.db.commit()  # 先标记已处理，防止重复提交审批导致工具执行两次

        session = self.sessions.load_or_create(user_id=user_id, session_id=str(record.session_id))
        saved = record.context or {}
        ctx = _TurnContext(
            user_id=user_id,
            session=session,
            action="resume",
            message=saved.get("message", ""),
            channel=saved.get("channel", "web"),
            telegram_chat_id=saved.get("telegram_chat_id"),
            provider=get_provider(),
            started_at=time.perf_counter(),
            request_id=new_request_id(),
            run_key=run_key,
        )
        ctx.trace = self._start_trace(ctx, resumed=True)
        ctx.assistant_message_id = saved.get("assistant_message_id") or f"assistant-{uuid4()}"
        ctx.memory = saved.get("memory") or {}
        ctx.prompt_version = saved.get("prompt_version", "")
        checkpoint = RuntimeCheckpoint.from_dict(record.state)
        yield self._start_event(ctx)
        request = self._runtime_request(ctx, tuple(checkpoint.conversation))
        async for event in self._drive(ctx, request, checkpoint=checkpoint, decisions=decisions):
            yield event

    def list_sessions(self, *, user_id: str, limit: int = 30) -> dict[str, Any]:
        return self.sessions.list_sessions(user_id=user_id, limit=limit)

    def get_session(self, *, user_id: str, session_id: str) -> dict[str, Any]:
        return self.sessions.get_session(user_id=user_id, session_id=session_id)

    @staticmethod
    def encode_sse(events: list[dict[str, Any]]) -> str:
        return "".join(encode_sse_event(event) for event in events)

    # ================================================================== core loop

    async def _drive(self, ctx: "_TurnContext", request: RuntimeRequest, *, checkpoint=None, decisions=None, prior_observations=()) -> AsyncIterator[dict[str, Any]]:
        executor = ChatToolSet(db=self.db)

        async def execute_tool(call):
            result = await executor.run_async(
                user_id=ctx.user_id,
                intent="agent",
                message=ctx.message,
                tools=[call.name],
                tool_args={call.name: call.arguments},
                provider=ctx.provider,
                request_id=ctx.request_id,
                trace=ctx.trace,
                session_id=str(ctx.session.id),
                channel=ctx.channel,
                telegram_chat_id=ctx.telegram_chat_id,
                allow_write=True,  # Runtime 已按审批策略放行，这里是授权的交互会话
            )
            return result.get(call.name) or {"available": False, "reason": "tool_returned_no_result"}

        state = _RunState()
        # 纠正轮继承首轮已成功的工具观察：首轮真做过的事，纠正轮不应被误判为虚假完成。
        state.observations.extend(prior_observations)
        runtime = AgentRuntime(provider=ctx.provider)
        # 有证据工具参与时，答案要先经反思校验再外发，因此先缓冲；否则逐 token 直出。
        buffer_tokens = False
        buffered: list[str] = []
        emitted: list[str] = []
        try:
            async for event in runtime.run(request, tool_executor=execute_tool, checkpoint=checkpoint, decisions=decisions, _state=state):
                if event.type == "tool_call" and event.data.get("tool_name") in EVIDENCE_TOOLS and settings.chat_reflection_mode != "off":
                    buffer_tokens = True
                if event.type == "token":
                    if buffer_tokens or settings.chat_reflection_mode == "always":
                        buffered.append(event.data["text"])
                        continue
                    if ctx.first_token_ms is None:
                        ctx.first_token_ms = int((time.perf_counter() - ctx.started_at) * 1000)
                    emitted.append(event.data["text"])
                    ctx.delta_count += 1
                    yield stream_event("delta", conversation_id=ctx.conversation_id, message_id=ctx.assistant_message_id, content_delta=event.data["text"])
                    continue
                if event.type == "round" and event.data.get("round", 1) > 1 and emitted:
                    # 新一轮开始前已外发的文本是“边想边说”的中间话术（如“我来帮你查一下”），保留在最终内容里。
                    emitted.append("\n")
                    yield stream_event("delta", conversation_id=ctx.conversation_id, message_id=ctx.assistant_message_id, content_delta="\n")
                outward = self._agent_event_to_sse(ctx, event)
                if outward is not None:
                    yield outward
        except asyncio.CancelledError:
            await self._persist_interrupted(ctx, state, "".join(emitted))
            raise

        if state.status == "awaiting_approval":
            async for event in self._suspend(ctx, state, "".join(emitted)):
                yield event
            return

        # 护栏：回答声称完成了没执行的操作 / 编造岗位 → 撤回已显示内容，追加一轮纠正。
        if state.status == "completed" and not ctx.guardrail_retried:
            verdict = check_unsupported_claims(state.content, tuple(state.observations))
            if not verdict.ok:
                ctx.guardrail_retried = True
                ctx.guardrail_violations = list(verdict.violations)
                ctx.trace.record_workflow_step(
                    component="output_guardrail", kind="validation", status="failed",
                    error_code="unsupported_claim", output_summary={"violations": list(verdict.violations)},
                )
                if emitted:
                    yield stream_event("retract", conversation_id=ctx.conversation_id, message_id=ctx.assistant_message_id, reason="unsupported_claim")
                correction = RuntimeRequest(
                    **{
                        **request.__dict__,
                        "messages": (
                            *request.messages,
                            AgentMessage(role="assistant", content=state.content),
                            AgentMessage(role="user", content=verdict.correction_message()),
                        ),
                    }
                )
                ctx.first_token_ms = None
                async for event in self._drive(ctx, correction, prior_observations=tuple(state.observations)):
                    yield event
                return

        final_text, source, status, reflection_meta = await self._finalize_text(ctx, state, emitted="".join(emitted), buffered="".join(buffered))
        if buffered or not emitted:
            # 缓冲路径：校验通过后一次性外发（前端仍按 delta 拼接）。
            for piece in _chunks(final_text):
                if ctx.first_token_ms is None:
                    ctx.first_token_ms = int((time.perf_counter() - ctx.started_at) * 1000)
                ctx.delta_count += 1
                yield stream_event("delta", conversation_id=ctx.conversation_id, message_id=ctx.assistant_message_id, content_delta=piece)

        async for event in self._complete(ctx, state, final_text=final_text, source=source, status=status, reflection_meta=reflection_meta):
            yield event

    # ================================================================== event mapping

    def _agent_event_to_sse(self, ctx: "_TurnContext", event: AgentEvent) -> dict[str, Any] | None:
        base = {"conversation_id": ctx.conversation_id, "message_id": ctx.assistant_message_id}
        if event.type == "tool_call":
            ctx.tools_used.append(event.data["tool_name"])
            return stream_event("tool_call", **base, call_id=event.data["call_id"], tool_name=event.data["tool_name"], arguments=event.data.get("arguments") or {}, status=event.data.get("status"))
        if event.type == "tool_result":
            ctx.tool_trace.append(
                {
                    "tool": event.data["tool_name"],
                    "status": event.data["status"],
                    "error": event.data.get("error_code"),
                    "summary": {k: v for k, v in (event.data.get("summary") or {}).items() if k in _TRACE_KEYS},
                }
            )
            return stream_event(
                "tool_result",
                **base,
                call_id=event.data["call_id"],
                tool_name=event.data["tool_name"],
                status=event.data["status"],
                error_code=event.data.get("error_code"),
                duration_ms=event.data.get("duration_ms"),
                summary=event.data.get("summary") or {},
            )
        if event.type == "error":
            return stream_event("agent_error", **base, code=event.data.get("code"))
        return None  # round / done / approval_required 由工作流单独处理

    # ================================================================== finalize / persist

    async def _finalize_text(self, ctx, state: _RunState, *, emitted: str, buffered: str) -> tuple[str, str, str, dict[str, Any]]:
        source, status = ctx.provider.name, "ready"
        raw = (emitted + buffered) if state.status == "completed" else ""
        text = format_assistant_plain_text(raw) if raw.strip() else ""
        if state.status != "completed" or not text:
            reason = state.finish_reason or "empty_response"
            text = emitted.strip() or f"抱歉，这次没能得到稳定的结果（{reason}）。你可以换个说法，或补充目标岗位、城市等信息再试。"
            return format_assistant_plain_text(text), "fallback_rule", "fallback", {}

        if not buffered:
            return text, source, status, {}
        evidence = state.result.observations.latest_payloads()
        reflection = await ReflectionService(provider=ctx.provider, db=self.db).review_or_degrade(
            channel="rag",
            user_request=ctx.message,
            candidate=text,
            agent_run_id=ctx.run_key,
            tool_context=evidence,
            metadata={"tools": ctx.tools_used, "source": source},
            trace=ctx.trace,
        )
        if reflection.status == "blocked_or_degraded":
            source, status = "reflection_task", "blocked_or_degraded"
        return format_assistant_plain_text(reflection.content), source, status, reflection.metadata

    async def _complete(self, ctx, state: _RunState, *, final_text: str, source: str, status: str, reflection_meta: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        ctx.trace.finish(
            status="completed" if status == "ready" else status,
            provider=state.provider or ctx.provider.name,
            model=state.model or ctx.provider.model,
            error_code=None if status == "ready" else status,
        )
        metadata = self._metadata(ctx, state, source=source, status=status, reflection_meta=reflection_meta)
        full = self.sessions.combine_continue(ctx.previous_assistant, final_text) if ctx.action == "continue" else final_text
        self._persist(ctx, assistant_text=final_text, full=full, metadata=metadata, status=status)
        yield stream_event("end", conversation_id=ctx.conversation_id, message_id=ctx.assistant_message_id, full_content=full, metadata=metadata)
        await self._after_turn(ctx)

    async def _suspend(self, ctx, state: _RunState, emitted: str) -> AsyncIterator[dict[str, Any]]:
        assert state.checkpoint is not None
        context = {
            "message": ctx.message,
            "channel": ctx.channel,
            "telegram_chat_id": ctx.telegram_chat_id,
            "assistant_message_id": ctx.assistant_message_id,
            "prompt_version": ctx.prompt_version,
            "memory": {"count": (ctx.memory or {}).get("count", 0)},
        }
        existing = self.db.query(AgentCheckpoint).filter(AgentCheckpoint.run_key == ctx.run_key).one_or_none()
        if existing is None:
            self.db.add(
                AgentCheckpoint(
                    run_key=ctx.run_key,
                    user_id=ctx.user_id,
                    session_id=str(ctx.session.id),
                    status="pending",
                    state=state.checkpoint.to_dict(),
                    context=context,
                )
            )
        else:
            # 恢复后再次挂起（同一任务里连续多个需审批的操作）：复用同一 run_key，重置为 pending。
            existing.status, existing.state, existing.context, existing.resolved_at = "pending", state.checkpoint.to_dict(), context, None
        self.db.commit()
        ctx.trace.finish(status="awaiting_approval", provider=state.provider, model=state.model)
        pending = [
            {"call_id": call.id, "tool_name": call.name, "arguments": call.arguments}
            for call in state.checkpoint.pending_calls
        ]
        text = format_assistant_plain_text(emitted) if emitted.strip() else "这个操作需要你确认后我才会执行。"
        metadata = self._metadata(ctx, state, source=ctx.provider.name, status="awaiting_approval", reflection_meta={})
        metadata["pending_approval"] = {"run_key": ctx.run_key, "calls": pending}
        self._persist(ctx, assistant_text=text, full=text, metadata=metadata, status="awaiting_approval")
        yield stream_event("approval_required", conversation_id=ctx.conversation_id, message_id=ctx.assistant_message_id, run_key=ctx.run_key, calls=pending)
        yield stream_event("end", conversation_id=ctx.conversation_id, message_id=ctx.assistant_message_id, full_content=text, metadata=metadata)

    async def _persist_interrupted(self, ctx, state: _RunState, emitted: str) -> None:
        ctx.trace.finish(status="interrupted", provider=state.provider, model=state.model, error_code="client_interrupted")
        if emitted.strip():
            metadata = self._metadata(ctx, state, source=ctx.provider.name, status="interrupted", reflection_meta={})
            self._persist(ctx, assistant_text=emitted, full=emitted, metadata=metadata, status="interrupted")

    def _persist(self, ctx, *, assistant_text: str, full: str, metadata: dict[str, Any], status: str) -> None:
        intent = infer_intent(ctx.tools_used)
        if ctx.action == "resume":
            # 审批恢复：把结果追加到挂起时的那条助手消息上，而不是新开一轮。
            self.chat_repository.append_to_last_assistant(
                session=ctx.session,
                assistant_delta="\n\n" + assistant_text,
                last_component="chat_agent",
                workflow_status={"component": "chat_agent", "status": status, "intent": intent, "tools": ctx.tools_used},
                assistant_metadata=metadata,
            )
            return
        self.sessions.persist(
            session=ctx.session,
            action=ctx.action,
            user_message=ctx.message,
            assistant_message=assistant_text,
            assistant_full_content=full,
            user_message_id=f"user-{uuid4()}",
            assistant_message_id=ctx.assistant_message_id,
            metadata=metadata,
            status=status,
            intent=intent,
            tools=tuple(ctx.tools_used),
        )

    async def _after_turn(self, ctx) -> None:
        """回复已发送后的后处理：长期记忆抽取入队、溢出历史压缩。都不影响首 token。"""
        from app.jobs.queue import enqueue

        await enqueue("extract_memories", ctx.user_id, str(ctx.session.id), job_id=f"memx:{ctx.session.id}:{ctx.run_key}")
        if ctx.window_overflow and len(ctx.window_overflow) > ctx.session.summarized_count:
            await enqueue("compress_session", ctx.user_id, str(ctx.session.id), job_id=f"compress:{ctx.session.id}:{len(ctx.window_overflow)}")

    async def _stream_deterministic(self, ctx, *, content: str, source: str, extra: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        ctx.assistant_message_id = f"assistant-{uuid4()}"
        yield stream_event("start", conversation_id=ctx.conversation_id, message_id=ctx.assistant_message_id, metadata={"status": "running", "source": source, "intent": source})
        text = format_assistant_plain_text(content)
        for piece in _chunks(text):
            yield stream_event("delta", conversation_id=ctx.conversation_id, message_id=ctx.assistant_message_id, content_delta=piece)
        ctx.trace.record_workflow_step(component="memory_command_service", kind="command", status="completed")
        ctx.trace.finish(status="completed", provider=ctx.provider.name, model=ctx.provider.model)
        metadata = self.responses.build_deterministic_metadata(
            request_id=ctx.request_id, run_key=ctx.run_key, provider=ctx.provider, source=source, intent=source,
            trace=ctx.trace, delta_count=len(_chunks(text)), started_at=ctx.started_at, extra=extra,
        )
        self.sessions.persist(
            session=ctx.session, action="send", user_message=ctx.message, assistant_message=text, assistant_full_content=text,
            user_message_id=f"user-{uuid4()}", assistant_message_id=ctx.assistant_message_id, metadata=metadata,
            status="ready", intent=source, tools=(),
        )
        yield stream_event("end", conversation_id=ctx.conversation_id, message_id=ctx.assistant_message_id, full_content=text, metadata=metadata)

    # ================================================================== helpers

    def _start_trace(self, ctx, *, resumed: bool = False) -> SqlRuntimeTrace:
        return SqlRuntimeTrace(
            self.db,
            run_key=ctx.run_key if not resumed else f"{ctx.run_key}:resume:{uuid4().hex[:6]}",
            request_id=ctx.request_id,
            workflow="chat",
            assistant_type=AI_ASSISTANT_TYPE,
            user_id=ctx.user_id,
            safe_metadata={"action": ctx.action, "channel": ctx.channel, **({"resumed_from": ctx.run_key} if resumed else {})},
        ).start()

    def _start_event(self, ctx) -> dict[str, Any]:
        return stream_event(
            "start",
            conversation_id=ctx.conversation_id,
            message_id=ctx.assistant_message_id,
            metadata={
                "action": ctx.action,
                "assistant_type": AI_ASSISTANT_TYPE,
                "request_id": ctx.request_id,
                "agent_run_id": ctx.run_key,
                "model": ctx.provider.model,
                "provider": ctx.provider.name,
                "source": ctx.provider.name,
                "status": "running",
                "tools_available": list(CHAT_AGENT_TOOLS),
                "runtime_trace": {"run_key": ctx.run_key, "status": "running", "finish_reason": None, "steps": []},
            },
        )

    def _runtime_request(self, ctx, messages) -> RuntimeRequest:
        return RuntimeRequest(
            run_key=ctx.run_key,
            request_id=ctx.request_id,
            workflow="chat",
            component="chat_agent",
            assistant_type=AI_ASSISTANT_TYPE,
            mode="agent",
            messages=tuple(messages),
            tools=tuple(chat_agent_tool_specs()),
            policy=RuntimePolicy(
                max_model_rounds=settings.agent_max_model_rounds,
                max_tool_calls=settings.agent_max_tool_calls,
                tool_timeout_seconds=settings.agent_tool_timeout_seconds,
                tool_result_char_limit=settings.agent_tool_result_char_limit,
            ),
            recorder=ctx.trace,
            model_options={"temperature": 0.3, "max_tokens": 1200},
        )

    def _metadata(self, ctx, state: _RunState, *, source: str, status: str, reflection_meta: dict[str, Any]) -> dict[str, Any]:
        return self.responses.build_agent_metadata(
            provider=ctx.provider,
            source=source,
            status=status,
            action=ctx.action,
            request_id=ctx.request_id,
            run_key=ctx.run_key,
            evidence=state.result.observations.latest_payloads(),
            memory=ctx.memory or {},
            trace=ctx.trace,
            finish_reason=state.finish_reason,
            issues=list(state.issues),
            started_at=ctx.started_at,
            first_token_latency_ms=ctx.first_token_ms,
            tools_used=ctx.tools_used,
            usage=state.usage,
            delta_count=ctx.delta_count,
            tool_trace=ctx.tool_trace,
            guardrail_violations=ctx.guardrail_violations,
            prompt_version=ctx.prompt_version,
            reflection_metadata=reflection_meta,
        )


class _TurnContext:
    def __init__(self, *, user_id, session, action, message, channel, telegram_chat_id, provider, started_at, request_id, run_key) -> None:
        self.user_id = user_id
        self.session = session
        self.action = action
        self.message = message
        self.channel = channel
        self.telegram_chat_id = telegram_chat_id
        self.provider = provider
        self.started_at = started_at
        self.request_id = request_id
        self.run_key = run_key
        self.trace: SqlRuntimeTrace | None = None
        self.memory: dict[str, Any] | None = None
        self.prompt_version = ""
        self.window_overflow: list[dict[str, Any]] = []
        self.assistant_message_id = ""
        self.previous_assistant = ""
        self.first_token_ms: int | None = None
        self.tools_used: list[str] = []
        self.delta_count = 0
        self.guardrail_retried = False
        self.guardrail_violations: list[str] = []
        self.tool_trace: list[dict[str, Any]] = []

    @property
    def conversation_id(self) -> str:
        return str(self.session.id)


def _chunks(text: str, size: int = 24) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)] if text else []


__all__ = ["ChatWorkflow", "ChatWorkflowError"]

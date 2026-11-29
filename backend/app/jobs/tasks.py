"""arq 任务体。每个任务的第一个参数是 arq 的 ctx。

失败语义：任务内部抛异常 → arq 按 WorkerSettings.max_tries 指数退避重试；
重试耗尽后 ``on_job_failed`` 把任务写入 Redis 死信列表，供排查与人工重放。
"""

from __future__ import annotations

import anyio

from app.features.resumes.worker import process_pending_resumes, process_resume
from app.features.telegram import worker as telegram


async def parse_resume(ctx: dict, resume_id: str) -> str:
    return await process_resume(resume_id)


async def sweep_pending_resumes(ctx: dict) -> int:
    return await process_pending_resumes(limit=20)


async def poll_telegram(ctx: dict) -> int:
    return await telegram.poll_telegram_updates()


async def proactive_notifications(ctx: dict) -> int:
    return await telegram.run_proactive_notifications()


async def run_due_scheduled_tasks(ctx: dict) -> int:
    return await telegram.run_scheduled_tasks()


async def dream_memory(ctx: dict) -> int:
    # Dream 内部有 git 子进程与同步 DB，整体放线程池执行。
    return await anyio.to_thread.run_sync(telegram.run_dream_tick)


async def sync_job_catalog(ctx: dict) -> dict:
    from app.commands.bootstrap_jobs import bootstrap_job_catalog
    from app.commands.reindex_embeddings import rebuild_search_indexes

    def _run() -> dict:
        return {"catalog": bootstrap_job_catalog(), "indexes": rebuild_search_indexes()}

    return await anyio.to_thread.run_sync(_run)


async def extract_memories(ctx: dict, user_id: str, session_id: str) -> dict:
    """回复后抽取长期记忆。"""
    from app.agent_runtime.providers.factory import get_provider
    from app.core.database import session_local
    from app.features.chat.model import ChatSession
    from app.features.memory.extraction import MemoryExtractor

    with session_local() as db:
        session = db.get(ChatSession, session_id)
        if session is None or str(session.user_id) != user_id:
            return {"skipped": "session_not_found"}
        return await MemoryExtractor(db=db, provider=get_provider()).extract_from_messages(
            user_id=user_id, session_id=session_id, messages=list(session.messages or [])
        )


async def compress_session(ctx: dict, user_id: str, session_id: str) -> dict:
    """把溢出上下文窗口的较早对话压缩进会话滚动摘要。"""
    from app.agent_runtime.providers.factory import get_provider
    from app.core.database import session_local
    from app.core.settings import settings
    from app.features.chat.conversation import ConversationCompressor, build_window
    from app.features.chat.model import ChatSession

    with session_local() as db:
        session = db.get(ChatSession, session_id)
        if session is None or str(session.user_id) != user_id:
            return {"skipped": "session_not_found"}
        window = build_window(list(session.messages or []), budget_tokens=settings.chat_history_token_budget)
        overflow = list(window.overflow)
        new_items = overflow[session.summarized_count :]
        if not new_items:
            return {"skipped": "nothing_new"}
        summary = await ConversationCompressor(get_provider()).compress(previous_summary=session.summary, overflow=new_items)
        session.summary = summary
        session.summarized_count = len(overflow)
        db.commit()
        return {"summarized_count": session.summarized_count}

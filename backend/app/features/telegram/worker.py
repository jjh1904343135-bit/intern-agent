"""Telegram / 主动通知 / 定时任务 / Dream 的任务实现。

调度不在这里：每个函数都是一次性的 async 任务体，由 arq（``app.jobs.worker``）
按 cron 或事件触发。旧版的死循环轮询、手工线程和进程内时钟节流全部移除：
节流交给 cron 周期，互斥交给 arq 的 job 唯一性，进度（Telegram offset）存 Redis，
多副本部署也不会重复处理。
"""

from __future__ import annotations

import logging

from app.agent_runtime.providers.factory import get_provider
from app.core.database import session_local
from app.core.settings import settings
from app.features.memory.dream import DreamMemoryService
from app.features.notifications.proactive import ProactiveNotificationService
from app.features.scheduling.repository import ScheduledTaskRepository
from app.features.scheduling.service import ScheduledTaskService
from app.features.telegram.bridge import TelegramBridgeService
from app.features.telegram.client import TelegramBotClient
from app.features.telegram.offset_store import RedisOffsetStore

logger = logging.getLogger(__name__)


def telegram_configured() -> bool:
    return bool(settings.telegram_enabled and settings.telegram_bot_token)


async def poll_telegram_updates(offset_store: RedisOffsetStore | None = None) -> int:
    if not telegram_configured():
        return 0
    offset_store = offset_store or RedisOffsetStore()
    with TelegramBotClient(token=settings.telegram_bot_token) as client:
        offset = await offset_store.read()
        updates = client.get_updates(
            offset=offset,
            timeout_seconds=settings.telegram_poll_timeout_seconds,
            limit=settings.telegram_poll_limit,
        )
        processed = 0
        with session_local() as db:
            service = TelegramBridgeService(
                db=db,
                bot_client=client,
                allowed_values=_csv_set(settings.telegram_allowed_chat_ids),
                default_user_email=settings.telegram_default_user_email,
                allow_empty_allowlist=settings.app_env == "dev",
            )
            for update in updates:
                result = await service.handle_update(update)
                processed += 1 if result.processed else 0
                update_id = update.get("update_id")
                if isinstance(update_id, int):
                    # 每条处理完即推进 offset，崩溃重启最多重放一条。
                    await offset_store.write(update_id + 1)
        return processed


async def run_proactive_notifications(*, force: bool = False) -> int:
    if not telegram_configured():
        return 0
    with TelegramBotClient(token=settings.telegram_bot_token) as client:
        with session_local() as db:
            service = ProactiveNotificationService(
                db=db,
                bot_client=client,
                provider=get_provider(),
                timezone_name=settings.telegram_timezone,
                quiet_start_hour=settings.telegram_quiet_start_hour,
                quiet_end_hour=settings.telegram_quiet_end_hour,
                daily_limit=settings.proactive_daily_max,
                same_type_cooldown_hours=settings.telegram_same_type_cooldown_hours,
                allowed_chat_ids=_csv_set(settings.telegram_allowed_chat_ids),
                tick_prob=1.0 if force else settings.proactive_tick_prob,
                min_energy=settings.proactive_min_energy,
                enable_job_discovery=settings.proactive_enable_job_discovery,
                enable_news_discovery=settings.proactive_enable_news_discovery,
            )
            return await service.tick_once()


async def run_scheduled_tasks() -> int:
    """执行到期的用户定时任务；领取用 SELECT ... FOR UPDATE SKIP LOCKED，多 worker 安全。"""
    if not telegram_configured():
        with session_local() as db:
            return await ScheduledTaskService(repository=ScheduledTaskRepository(db)).execute_due_tasks()
    with TelegramBotClient(token=settings.telegram_bot_token) as client:
        with session_local() as db:
            return await ScheduledTaskService(repository=ScheduledTaskRepository(db)).execute_due_tasks(bot_client=client)


def run_dream_tick() -> int:
    if not settings.dream_enabled:
        return 0
    with session_local() as db:
        return DreamMemoryService(db=db).run_due_users(provider=get_provider())


def _csv_set(value: str | None) -> set[str]:
    return {item.strip() for item in (value or "").split(",") if item.strip()}

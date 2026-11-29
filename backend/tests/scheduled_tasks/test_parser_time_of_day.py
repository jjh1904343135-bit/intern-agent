from __future__ import annotations

from datetime import datetime

import pytest

from app.features.scheduling.parser import ScheduledTaskIntentDetector

NOW = datetime(2026, 11, 29, 20, 30)


@pytest.mark.parametrize(
    ("message", "schedule_type", "value", "next_local"),
    [
        # 回归：真实模型测试发现“每天早上9点”被解析成“从现在起每 24 小时”
        ("每天早上9点提醒我看新岗位", "cron", {"cron_expr": "0 9 * * *"}, "2026-11-30T09:00:00"),
        ("每天晚上8点半复盘", "cron", {"cron_expr": "30 20 * * *"}, "2026-11-30T20:30:00"),
        ("明天下午3点一刻提醒我投简历", "once", {"run_at": "2026-11-30T15:15:00"}, "2026-11-30T15:15:00"),
        ("每隔2天提醒我投简历", "interval", {"seconds": 172800}, "2026-12-01T20:30:00"),
        ("每天提醒我喝水", "interval", {"seconds": 86400}, "2026-11-30T20:30:00"),
    ],
)
def test_time_of_day_parsing(message, schedule_type, value, next_local):
    intent = ScheduledTaskIntentDetector().detect(message, now=NOW, timezone_name="Asia/Shanghai")
    assert (intent.schedule_type, intent.schedule_value, intent.next_run_at_local) == (schedule_type, value, next_local)


def test_agent_explicit_create_skips_keyword_gate():
    detector = ScheduledTaskIntentDetector()
    assert not detector.detect("每3小时检查一次新岗位", now=NOW).handled
    intent = detector.detect("每3小时检查一次新岗位", now=NOW, assume_create=True)
    assert intent.schedule_type == "interval" and intent.schedule_value == {"seconds": 10800}


def test_explicit_create_is_not_hijacked_by_list_command_words():
    # 回归：真实模型调用 create 时，请求里的“查看”被识别成“列出任务”
    intent = ScheduledTaskIntentDetector().detect("每天早上9点提醒我查看上海AI Agent开发实习新岗位", now=NOW, assume_create=True)
    assert intent.action == "create"
    assert intent.schedule_value == {"cron_expr": "0 9 * * *"}

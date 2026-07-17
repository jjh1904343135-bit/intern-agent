from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
CHECKED_FILES = [
    ROOT / "app/services/proactive_notification_service.py",
    ROOT / "app/services/news_search_service.py",
    ROOT / "app/services/knowledge_rag_service.py",
    ROOT / "app/tasks/telegram_tasks.py",
    ROOT / "app/core/settings.py",
    ROOT / "app/prompts/templates/notification/proactive_decision.yaml",
]
MOJIBAKE_MARKERS = [
    "澶фā",
    "闈掔",
    "鏈",
    "鏂板",
    "鐭ヨ瘑",
    "鎻愰啋",
    "鍙",
    "행넋",
    "鈥",
    "�",
]


def test_user_visible_notification_paths_do_not_contain_mojibake() -> None:
    offenders: list[str] = []
    for path in CHECKED_FILES:
        content = path.read_text(encoding="utf-8")
        for marker in MOJIBAKE_MARKERS:
            if marker in content:
                offenders.append(f"{path.relative_to(ROOT)} contains {marker!r}")

    assert offenders == []

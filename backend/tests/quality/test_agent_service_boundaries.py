from __future__ import annotations

from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_chat_tools_live_inside_chat_feature_and_runtime_is_feature_independent() -> None:
    assert not (PROJECT_ROOT / "app" / "agents" / "chat" / "tools.py").exists()
    assert (PROJECT_ROOT / "app" / "features" / "chat" / "tools.py").exists()
    runtime_sources = "\n".join(path.read_text(encoding="utf-8") for path in (PROJECT_ROOT / "app" / "agent_runtime").rglob("*.py"))
    assert "app.features" not in runtime_sources


def test_old_horizontal_source_directories_are_removed() -> None:
    app_root = PROJECT_ROOT / "app"
    for name in ("agents", "controllers", "models", "repositories", "schemas", "scripts", "services", "tasks", "tools"):
        directory = app_root / name
        assert not any(path.suffix == ".py" for path in directory.rglob("*.py")) if directory.exists() else True

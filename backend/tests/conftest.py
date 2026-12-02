"""全局测试配置：测试使用独立数据库，绝不触碰开发库。

历史问题：30 个测试文件用 ``DELETE FROM users/jobs/resumes`` 清表，而它们连的是开发库——
跑一次测试就清空本地数据。这里在任何 ``app`` 模块导入之前（pytest_configure 阶段）把
``DATABASE_URL`` 重定向到 ``<dbname>_test``，自动建库并迁移到最新版本。
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]


def _test_database_url(url: str) -> str:
    base, _, name = url.rpartition("/")
    name = name.split("?")[0]
    return url if name.endswith("_test") else f"{base}/{name}_test"


def pytest_configure(config) -> None:
    source = os.environ.get("DATABASE_URL") or "postgresql+psycopg2://intern:intern123@localhost:5432/internagent"
    test_url = _test_database_url(source)
    os.environ["DATABASE_URL"] = test_url
    os.environ.setdefault("APP_ENV", "test")
    # 运行时目录默认是容器内的 /app/runtime：Linux CI 上没有写权限，Windows 上会悄悄写到当前盘符下的 app 目录。
    # 测试统一写到本次会话的临时目录。
    runtime = Path(tempfile.mkdtemp(prefix="qingcheng-test-runtime-"))
    os.environ["MEMORY_RUNTIME_ROOT"] = str(runtime)
    os.environ["RESUME_STORAGE_DIR"] = str(runtime / "resumes")
    os.environ["AI_ASSISTANT_MEMORY_DIR"] = str(runtime / "ai_assistant_memory")
    _ensure_database(test_url)
    # 迁移在子进程中执行，避免在 pytest 进程里提前导入 app 并创建指向错误库的 engine。
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=BACKEND,
        env={**os.environ, "DATABASE_URL": test_url},
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        # 输出迁移日志，否则 CI 上只能看到 pytest 的 exit code 3
        raise pytest.UsageError(f"alembic upgrade failed for test database:\n{result.stdout}\n{result.stderr}")


def _ensure_database(url: str) -> None:
    from sqlalchemy import create_engine, text

    base, _, name = url.rpartition("/")
    admin = create_engine(f"{base}/postgres", isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        exists = conn.execute(text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": name}).scalar()
        if not exists:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
    admin.dispose()


@pytest.fixture(autouse=True)
def _deterministic_runtime(monkeypatch):
    from app.core.settings import settings

    # 交叉编码器重排依赖本地 1GB 模型；单元测试用启发式重排保证确定性与速度。
    monkeypatch.setattr(settings, "rerank_model", "")
    yield


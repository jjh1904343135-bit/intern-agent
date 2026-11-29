"""全局测试配置。"""

from __future__ import annotations

import pytest

from app.core.settings import settings


@pytest.fixture(autouse=True)
def _deterministic_runtime(monkeypatch):
    # 交叉编码器重排依赖本地 1GB 模型；单元测试用启发式重排保证确定性与速度。
    monkeypatch.setattr(settings, "rerank_model", "")
    yield

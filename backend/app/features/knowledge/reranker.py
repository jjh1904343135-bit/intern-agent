"""交叉编码器重排（Cross-Encoder Reranker）。

两阶段检索：第一阶段 dense + 全文检索做高召回（双塔/倒排，便宜但粗）；第二阶段对候选用交叉编码器
逐对打分（query 与文档拼接后过 Transformer，精度高但贵，只对几十个候选做）。

模型：BAAI/bge-reranker-base（中英双语，经 fastembed ONNX 本地 CPU 推理，无需 GPU/外部 API）。
模型未下载或加载失败时返回 None，调用方退回启发式加权重排——检索永远可用。
"""

from __future__ import annotations

import logging
import math
import threading
from functools import lru_cache

from app.core.settings import settings

logger = logging.getLogger(__name__)
_lock = threading.Lock()


@lru_cache(maxsize=1)
def _load_model():
    if not settings.rerank_model:
        return None
    try:
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        with _lock:
            if settings.rerank_model_path:
                return TextCrossEncoder(settings.rerank_model, specific_model_path=settings.rerank_model_path)
            return TextCrossEncoder(settings.rerank_model, cache_dir=settings.rerank_cache_dir or None, local_files_only=settings.rerank_local_only)
    except Exception as exc:  # noqa: BLE001 - 模型不可用时退回启发式重排
        logger.warning("reranker_unavailable", extra={"model": settings.rerank_model, "error": type(exc).__name__})
        return None


def cross_encoder_scores(query: str, documents: list[str]) -> list[float] | None:
    """返回与 documents 对齐、sigmoid 归一到 0~1 的相关性分数；模型不可用返回 None。"""
    if not documents:
        return []
    model = _load_model()
    if model is None:
        return None
    try:
        logits = list(model.rerank(query, [doc[:1200] for doc in documents], batch_size=16))
    except Exception as exc:  # noqa: BLE001
        logger.warning("reranker_failed", extra={"error": type(exc).__name__})
        return None
    return [1.0 / (1.0 + math.exp(-float(value))) for value in logits]

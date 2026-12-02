"""中英混合分词：Postgres 全文检索没有内置中文分词，在应用侧用 jieba 搜索模式切词，
以空格拼接后写入 ``to_tsvector('simple', ...)``；查询同样切词后构造 ``to_tsquery``。
这样无需安装 zhparser 扩展，部署在任何标准 Postgres 上。
"""

from __future__ import annotations

import logging
import re
from functools import lru_cache

_STOPWORDS = {
    "的", "了", "和", "是", "在", "有", "与", "及", "或", "等", "吗", "呢", "啊", "吧", "一下", "哪些", "什么",
    "为什么", "怎么", "如何", "常见", "情况", "面试", "讲", "说", "请", "下", "个", "一个", "可以", "这个", "那个",
}
_KEEP = re.compile(r"[\w一-鿿]+", re.UNICODE)


@lru_cache(maxsize=1)
def _jieba():
    import jieba

    jieba.setLogLevel(logging.WARNING)
    for term in ("最左前缀", "回表", "覆盖索引", "缓存穿透", "缓存雪崩", "缓存击穿", "分布式锁", "双亲委派", "垃圾回收", "混合持久化"):
        jieba.add_word(term)
    return jieba


def tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    for raw in _jieba().cut_for_search(text or ""):
        token = raw.strip().lower()
        if not token or token in _STOPWORDS or not _KEEP.fullmatch(token):
            continue
        if len(token) == 1 and not token.isascii():
            continue  # 单个汉字区分度太低
        tokens.append(token)
    return tokens


def to_document_text(text: str) -> str:
    """写入 tsvector 的分词文本。"""
    return " ".join(tokenize(text))


def to_tsquery(text: str, *, max_terms: int = 12) -> str | None:
    """OR 连接的 tsquery：召回阶段宁多勿漏，排序交给 ts_rank_cd 与后续重排。"""
    seen: list[str] = []
    for token in tokenize(text):
        safe = re.sub(r"[^\w一-鿿]", "", token)
        if safe and safe not in seen:
            seen.append(safe)
        if len(seen) >= max_terms:
            break
    return " | ".join(seen) if seen else None

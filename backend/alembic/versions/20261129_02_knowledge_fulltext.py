"""knowledge_chunks 全文检索：tsvector + GIN 索引（jieba 分词后写入 simple 配置）。

旧的“BM25”实现先用 LIKE 取最近创建的 limit*5 行，再在内存里算 BM25——相关文档只要不在最近
100 行里就永远召回不到。改为数据库侧对全量做 ts_rank_cd 排序。

Revision ID: 20261129_02
Revises: 20261129_01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261129_02"
down_revision = "20261129_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("knowledge_chunks", sa.Column("search_vector", postgresql.TSVECTOR(), nullable=True))
    op.create_index("ix_knowledge_chunks_search_vector", "knowledge_chunks", ["search_vector"], postgresql_using="gin")

    # 回填：分词在应用侧完成（jieba），分批写入。
    from app.features.knowledge.tokenizer import to_document_text

    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT id, coalesce(question, ''), coalesce(text, ''), coalesce(source_file, '') FROM knowledge_chunks")).fetchall()
    batch = []
    for row in rows:
        question, body, source = row[1], row[2], row[3]
        # question 权重 A、正文 B：问题标题命中更相关
        batch.append({"id": row[0], "q": to_document_text(question), "b": to_document_text(f"{body} {source}")})
        if len(batch) >= 500:
            _write(bind, batch)
            batch = []
    if batch:
        _write(bind, batch)


def _write(bind, batch) -> None:
    bind.execute(
        sa.text(
            "UPDATE knowledge_chunks SET search_vector = "
            "setweight(to_tsvector('simple', :q), 'A') || setweight(to_tsvector('simple', :b), 'B') WHERE id = :id"
        ),
        batch,
    )


def downgrade() -> None:
    op.drop_index("ix_knowledge_chunks_search_vector", table_name="knowledge_chunks")
    op.drop_column("knowledge_chunks", "search_vector")

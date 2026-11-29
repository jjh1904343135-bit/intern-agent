"""Agent 审批断点表 + 会话滚动摘要。

Revision ID: 20261129_01
Revises: 20260824_01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261129_01"
down_revision = "20260824_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_checkpoints",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("run_key", sa.String(100), nullable=False, unique=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("session_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="pending"),
        sa.Column("state", postgresql.JSONB(), nullable=False),
        sa.Column("context", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=False), nullable=False, server_default=sa.func.now()),
        sa.Column("resolved_at", sa.DateTime(timezone=False), nullable=True),
        sa.CheckConstraint("status IN ('pending', 'resolved', 'expired')", name="ck_agent_checkpoints_status"),
    )
    op.create_index("ix_agent_checkpoints_user_status", "agent_checkpoints", ["user_id", "status"])
    op.add_column("chat_sessions", sa.Column("summary", sa.Text(), nullable=True))
    op.add_column("chat_sessions", sa.Column("summarized_count", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    op.drop_column("chat_sessions", "summarized_count")
    op.drop_column("chat_sessions", "summary")
    op.drop_index("ix_agent_checkpoints_user_status", table_name="agent_checkpoints")
    op.drop_table("agent_checkpoints")

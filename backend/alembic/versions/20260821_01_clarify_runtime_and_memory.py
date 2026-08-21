"""clarify workflow status and memory projection

Revision ID: 20260821_01
Revises: 20260712_01
Create Date: 2026-08-21
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "20260821_01"
down_revision = "20260712_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("chat_sessions", "agent_states", new_column_name="workflow_status")
    op.alter_column("chat_sessions", "last_agent", new_column_name="last_component")
    op.create_table(
        "memory_projection_states",
        sa.Column("id", postgresql.UUID(as_uuid=True), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("assistant_type", sa.String(length=50), nullable=False),
        sa.Column("last_session_updated_at", sa.DateTime(), nullable=True),
        sa.Column("last_run_at", sa.DateTime(), nullable=True),
        sa.Column("snapshot_hash", sa.String(length=64), nullable=True),
        sa.Column("last_commit", sa.String(length=64), nullable=True),
        sa.Column("projection_metadata", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "assistant_type", name="uq_memory_projection_user_assistant"),
    )


def downgrade() -> None:
    op.drop_table("memory_projection_states")
    op.alter_column("chat_sessions", "last_component", new_column_name="last_agent")
    op.alter_column("chat_sessions", "workflow_status", new_column_name="agent_states")

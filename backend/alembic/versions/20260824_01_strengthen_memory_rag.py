"""strengthen memory rag and isolate interviews

Revision ID: 20260824_01
Revises: 20260821_01
Create Date: 2026-08-24
"""

from alembic import op
import sqlalchemy as sa


revision = "20260824_01"
down_revision = "20260821_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Preserve unexpected historical interview rows as soft-deleted audit data. They
    # can no longer collide with or enter the career assistant's active memory.
    op.execute("""
        UPDATE assistant_memories
        SET key = CASE
                WHEN source_ref->>'legacy_assistant_type' = 'interview_assistant' THEN key
                ELSE 'legacy_interview::' || id::text || '::' || key
            END,
            source = 'legacy_interview_memory',
            source_ref = COALESCE(source_ref, '{}'::jsonb)
                || jsonb_build_object(
                    'legacy_assistant_type', assistant_type,
                    'legacy_key', COALESCE(source_ref->>'legacy_key', key)
                ),
            deleted_at = COALESCE(deleted_at, now()),
            updated_at = now()
        WHERE assistant_type = 'interview_assistant'
    """)
    op.execute("DROP INDEX IF EXISTS uq_assistant_memories_identity")
    op.drop_index("ix_assistant_memories_user_assistant", table_name="assistant_memories")
    op.drop_constraint("ck_assistant_memories_assistant_type", "assistant_memories", type_="check")
    op.drop_column("assistant_memories", "assistant_type")
    op.create_index("ix_assistant_memories_user", "assistant_memories", ["user_id"])
    op.execute("""
        CREATE UNIQUE INDEX uq_assistant_memories_identity
        ON assistant_memories (
            user_id, scope_type,
            COALESCE(scope_id, '00000000-0000-0000-0000-000000000000'::uuid), key
        )
    """)

    # A projection is per user because only the career assistant owns durable memory.
    op.execute("DELETE FROM memory_projection_states WHERE assistant_type <> 'ai_assistant'")
    op.drop_constraint("uq_memory_projection_user_assistant", "memory_projection_states", type_="unique")
    op.drop_column("memory_projection_states", "assistant_type")
    op.add_column("memory_projection_states", sa.Column("last_memory_updated_at", sa.DateTime(), nullable=True))
    op.create_unique_constraint("uq_memory_projection_user", "memory_projection_states", ["user_id"])


def downgrade() -> None:
    op.drop_constraint("uq_memory_projection_user", "memory_projection_states", type_="unique")
    op.drop_column("memory_projection_states", "last_memory_updated_at")
    op.add_column(
        "memory_projection_states",
        sa.Column("assistant_type", sa.String(length=50), server_default="ai_assistant", nullable=False),
    )
    op.create_unique_constraint(
        "uq_memory_projection_user_assistant", "memory_projection_states", ["user_id", "assistant_type"]
    )

    op.execute("DROP INDEX IF EXISTS uq_assistant_memories_identity")
    op.drop_index("ix_assistant_memories_user", table_name="assistant_memories")
    op.add_column(
        "assistant_memories",
        sa.Column("assistant_type", sa.String(length=50), server_default="ai_assistant", nullable=False),
    )
    op.execute("""
        UPDATE assistant_memories
        SET assistant_type = 'interview_assistant',
            key = COALESCE(source_ref->>'legacy_key', key)
        WHERE source = 'legacy_interview_memory'
          AND source_ref->>'legacy_assistant_type' = 'interview_assistant'
    """)
    op.create_check_constraint(
        "ck_assistant_memories_assistant_type", "assistant_memories",
        "assistant_type IN ('ai_assistant', 'interview_assistant')",
    )
    op.create_index(
        "ix_assistant_memories_user_assistant", "assistant_memories", ["user_id", "assistant_type"]
    )
    op.execute("""
        CREATE UNIQUE INDEX uq_assistant_memories_identity
        ON assistant_memories (
            user_id, assistant_type, scope_type,
            COALESCE(scope_id, '00000000-0000-0000-0000-000000000000'::uuid), key
        )
    """)

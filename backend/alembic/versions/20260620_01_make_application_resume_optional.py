"""Make application resume optional for saved bookmarks.

Revision ID: 20260620_01
Revises: 20260605_01
Create Date: 2026-06-20 14:35:00.000000
"""

from alembic import op
from sqlalchemy.dialects import postgresql


revision = "20260620_01"
down_revision = "20260605_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "applications",
        "resume_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=True,
    )


def downgrade() -> None:
    op.alter_column(
        "applications",
        "resume_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=False,
    )

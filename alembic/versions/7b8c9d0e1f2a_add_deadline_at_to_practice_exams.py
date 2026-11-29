"""add deadline_at to practice_exams

Revision ID: 7b8c9d0e1f2a
Revises: 6a7b8c9d0e1f
Create Date: 2026-11-29 14:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "7b8c9d0e1f2a"
down_revision: Union[str, Sequence[str], None] = "6a7b8c9d0e1f"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "practice_exams",
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_practice_exams_deadline_at",
        "practice_exams",
        ["deadline_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_practice_exams_deadline_at", table_name="practice_exams")
    op.drop_column("practice_exams", "deadline_at")

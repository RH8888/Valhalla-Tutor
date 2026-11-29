"""add_allow_resume_to_practice_exams

Revision ID: 6a7b8c9d0e1f
Revises: 5f6a7b8c9d0e
Create Date: 2026-11-29 14:25:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa


revision: str = "6a7b8c9d0e1f"
down_revision: Union[str, Sequence[str], None] = "5f6a7b8c9d0e"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("practice_exams", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("allow_resume", sa.Boolean(), server_default="false", nullable=False)
        )


def downgrade() -> None:
    with op.batch_alter_table("practice_exams", schema=None) as batch_op:
        batch_op.drop_column("allow_resume")

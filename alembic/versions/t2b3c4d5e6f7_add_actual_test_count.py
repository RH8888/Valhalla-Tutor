"""add actual_test_count to plan_assignments

Revision ID: t2b3c4d5e6f7
Revises: s1a2b3c4d5e6
Create Date: 2026-12-10 21:01:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "t2b3c4d5e6f7"
down_revision: Union[str, Sequence[str], None] = "s1a2b3c4d5e6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "plan_assignments",
        sa.Column("actual_test_count", sa.Integer(), nullable=True),
    )
    op.add_column(
        "completion_audit_logs",
        sa.Column("actual_test_count", sa.Integer(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("completion_audit_logs", "actual_test_count")
    op.drop_column("plan_assignments", "actual_test_count")

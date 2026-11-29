"""add active_session_id device lock to student_practice_attempts

Revision ID: 9d0e1f2a3b4c
Revises: 8c9d0e1f2a3b
Create Date: 2026-11-29 16:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "9d0e1f2a3b4c"
down_revision: Union[str, Sequence[str], None] = "8c9d0e1f2a3b"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("student_practice_attempts") as batch_op:
        batch_op.add_column(sa.Column("active_session_id", sa.Uuid(), nullable=True))
        batch_op.add_column(
            sa.Column(
                "multi_device_attempts",
                sa.Integer(),
                server_default="0",
                nullable=False,
            )
        )
        batch_op.add_column(
            sa.Column("last_multi_device_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.create_index(
            "ix_student_practice_attempts_active_session_id",
            ["active_session_id"],
        )
        batch_op.create_foreign_key(
            "fk_student_practice_attempts_active_session_id_user_sessions",
            "user_sessions",
            ["active_session_id"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    with op.batch_alter_table("student_practice_attempts") as batch_op:
        batch_op.drop_constraint(
            "fk_student_practice_attempts_active_session_id_user_sessions",
            type_="foreignkey",
        )
        batch_op.drop_index("ix_student_practice_attempts_active_session_id")
        batch_op.drop_column("last_multi_device_at")
        batch_op.drop_column("multi_device_attempts")
        batch_op.drop_column("active_session_id")

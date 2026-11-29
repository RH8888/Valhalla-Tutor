"""add sealed real exam fields and solution pdf support

Revision ID: 8c9d0e1f2a3b
Revises: 7b8c9d0e1f2a
Create Date: 2026-11-29 15:15:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "8c9d0e1f2a3b"
down_revision: Union[str, Sequence[str], None] = "7b8c9d0e1f2a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "practice_exams",
        sa.Column("is_sealed_exam", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column(
        "practice_exams",
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "practice_exams",
        sa.Column("sealed_answer_key", sa.Text(), nullable=True),
    )
    op.add_column(
        "practice_exams",
        sa.Column("results_processed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "practice_exams",
        sa.Column("failed_unlock_attempts", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "practice_exams",
        sa.Column("unlock_locked_until", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "practice_exams",
        sa.Column("solution_pdf_path", sa.String(length=500), nullable=True),
    )
    op.add_column(
        "practice_exams",
        sa.Column("solution_pdf_name", sa.String(length=255), nullable=True),
    )
    op.create_index("ix_practice_exams_starts_at", "practice_exams", ["starts_at"])

    op.add_column(
        "student_practice_attempts",
        sa.Column("result_viewed_at", sa.DateTime(timezone=True), nullable=True),
    )

    with op.batch_alter_table("practice_exam_questions") as batch_op:
        batch_op.alter_column(
            "correct_choice",
            existing_type=sa.Integer(),
            nullable=True,
        )


def downgrade() -> None:
    with op.batch_alter_table("practice_exam_questions") as batch_op:
        batch_op.alter_column(
            "correct_choice",
            existing_type=sa.Integer(),
            nullable=False,
        )

    op.drop_column("student_practice_attempts", "result_viewed_at")

    op.drop_index("ix_practice_exams_starts_at", table_name="practice_exams")
    op.drop_column("practice_exams", "solution_pdf_name")
    op.drop_column("practice_exams", "solution_pdf_path")
    op.drop_column("practice_exams", "unlock_locked_until")
    op.drop_column("practice_exams", "failed_unlock_attempts")
    op.drop_column("practice_exams", "results_processed_at")
    op.drop_column("practice_exams", "sealed_answer_key")
    op.drop_column("practice_exams", "starts_at")
    op.drop_column("practice_exams", "is_sealed_exam")

"""add_exam_question_analyses

Revision ID: p7e8f9a0b1c2
Revises: o6d7e8f9a0b1
Create Date: 2026-12-04 21:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "p7e8f9a0b1c2"
down_revision: Union[str, Sequence[str], None] = "o6d7e8f9a0b1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "exam_question_analyses",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("student_id", sa.Uuid(), nullable=False),
        sa.Column("practice_attempt_id", sa.Uuid(), nullable=True),
        sa.Column("exam_result_id", sa.Uuid(), nullable=True),
        sa.Column("historical_exam_result_id", sa.Uuid(), nullable=True),
        sa.Column("question_number", sa.Integer(), nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=True),
        sa.Column("subject_name", sa.String(length=150), server_default="", nullable=False),
        sa.Column("question_status", sa.String(length=20), server_default="wrong", nullable=False),
        sa.Column("mistake_tags", sa.JSON(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("is_mastered", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("elapsed_seconds", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.CheckConstraint(
            "(CASE WHEN practice_attempt_id IS NOT NULL THEN 1 ELSE 0 END + "
            "CASE WHEN exam_result_id IS NOT NULL THEN 1 ELSE 0 END + "
            "CASE WHEN historical_exam_result_id IS NOT NULL THEN 1 ELSE 0 END) = 1",
            name=op.f("ck_exam_question_analyses_exactly_one_source"),
        ),
        sa.CheckConstraint(
            "question_status IN ('wrong', 'unanswered')",
            name=op.f("ck_exam_question_analyses_valid_question_status"),
        ),
        sa.CheckConstraint(
            "question_number >= 1",
            name=op.f("ck_exam_question_analyses_positive_question_number"),
        ),
        sa.ForeignKeyConstraint(
            ["exam_result_id"],
            ["student_exam_results.id"],
            name=op.f("fk_exam_question_analyses_exam_result_id_student_exam_results"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["historical_exam_result_id"],
            ["historical_exam_results.id"],
            name=op.f("fk_exam_question_analyses_historical_exam_result_id_historical_exam_results"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["practice_attempt_id"],
            ["student_practice_attempts.id"],
            name=op.f("fk_exam_question_analyses_practice_attempt_id_student_practice_attempts"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["student_id"],
            ["users.id"],
            name=op.f("fk_exam_question_analyses_student_id_users"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["subject_id"],
            ["subjects.id"],
            name=op.f("fk_exam_question_analyses_subject_id_subjects"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_exam_question_analyses")),
    )
    op.create_index(
        op.f("ix_exam_question_analyses_student_id"),
        "exam_question_analyses",
        ["student_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_exam_question_analyses_practice_attempt_id"),
        "exam_question_analyses",
        ["practice_attempt_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_exam_question_analyses_exam_result_id"),
        "exam_question_analyses",
        ["exam_result_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_exam_question_analyses_historical_exam_result_id"),
        "exam_question_analyses",
        ["historical_exam_result_id"],
        unique=False,
    )
    op.create_index(
        "uq_eqa_practice_attempt_qnum",
        "exam_question_analyses",
        ["practice_attempt_id", "question_number"],
        unique=True,
        postgresql_where=sa.text("practice_attempt_id IS NOT NULL"),
        sqlite_where=sa.text("practice_attempt_id IS NOT NULL"),
    )
    op.create_index(
        "uq_eqa_exam_result_subj_qnum",
        "exam_question_analyses",
        ["exam_result_id", "subject_name", "question_number"],
        unique=True,
        postgresql_where=sa.text("exam_result_id IS NOT NULL"),
        sqlite_where=sa.text("exam_result_id IS NOT NULL"),
    )
    op.create_index(
        "uq_eqa_historical_result_subj_qnum",
        "exam_question_analyses",
        ["historical_exam_result_id", "subject_name", "question_number"],
        unique=True,
        postgresql_where=sa.text("historical_exam_result_id IS NOT NULL"),
        sqlite_where=sa.text("historical_exam_result_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_eqa_historical_result_subj_qnum", table_name="exam_question_analyses")
    op.drop_index("uq_eqa_exam_result_subj_qnum", table_name="exam_question_analyses")
    op.drop_index("uq_eqa_practice_attempt_qnum", table_name="exam_question_analyses")
    op.drop_index(op.f("ix_exam_question_analyses_historical_exam_result_id"), table_name="exam_question_analyses")
    op.drop_index(op.f("ix_exam_question_analyses_exam_result_id"), table_name="exam_question_analyses")
    op.drop_index(op.f("ix_exam_question_analyses_practice_attempt_id"), table_name="exam_question_analyses")
    op.drop_index(op.f("ix_exam_question_analyses_student_id"), table_name="exam_question_analyses")
    op.drop_table("exam_question_analyses")

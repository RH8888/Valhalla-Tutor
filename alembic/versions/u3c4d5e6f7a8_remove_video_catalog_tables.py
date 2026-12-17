"""remove video catalog tables

Revision ID: u3c4d5e6f7a8
Revises: t2b3c4d5e6f7
Create Date: 2026-12-10 21:10:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "u3c4d5e6f7a8"
down_revision: Union[str, Sequence[str], None] = "t2b3c4d5e6f7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("plan_assignments") as batch_op:
        batch_op.drop_column("course_id")
        batch_op.drop_column("course_chapter_id")
        batch_op.drop_column("course_name_snapshot")
        batch_op.drop_column("course_chapter_name_snapshot")

    op.drop_table("course_chapters")
    op.drop_table("courses")


def downgrade() -> None:
    op.create_table(
        "courses",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("subject_id", sa.Uuid(), sa.ForeignKey("subjects.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("academic_track_id", sa.Uuid(), nullable=True),
        sa.Column("teacher_name", sa.String(length=120), nullable=False),
        sa.Column("name", sa.String(length=150), nullable=False),
        sa.Column("grade", sa.String(length=20), nullable=False),
        sa.Column("description", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["academic_track_id"],
            ["academic_tracks.id"],
            name="fk_courses_academic_track_id_academic_tracks",
            ondelete="SET NULL",
        ),
    )
    op.create_index("ix_courses_academic_track_id", "courses", ["academic_track_id"])
    op.create_table(
        "course_chapters",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("course_id", sa.Uuid(), sa.ForeignKey("courses.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("video_count", sa.Integer(), nullable=False),
        sa.Column("display_order", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    with op.batch_alter_table("plan_assignments") as batch_op:
        batch_op.add_column(sa.Column("course_id", sa.Uuid(), nullable=True))
        batch_op.add_column(sa.Column("course_chapter_id", sa.Uuid(), nullable=True))
        batch_op.add_column(sa.Column("course_name_snapshot", sa.String(length=200), nullable=True))
        batch_op.add_column(sa.Column("course_chapter_name_snapshot", sa.String(length=200), nullable=True))

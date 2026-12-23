"""add student comparison settings, subject equivalence families, overrides, and saved groups

Revision ID: d4e5f6a7b8c9
Revises: c3e4f5a6b7c8
Create Date: 2026-12-23 20:30:00.000000
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "d4e5f6a7b8c9"
down_revision = "c3e4f5a6b7c8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "comparison_settings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("default_range_key", sa.String(length=20), server_default="30d", nullable=False),
        sa.Column("default_mode", sa.String(length=32), server_default="overall", nullable=False),
        sa.Column("min_exam_samples", sa.Integer(), server_default="2", nullable=False),
        sa.Column("min_study_days", sa.Integer(), server_default="5", nullable=False),
        sa.Column("min_questions_for_efficiency", sa.Integer(), server_default="20", nullable=False),
        sa.Column("meaningful_diff_score_pct", sa.Float(), server_default="8.0", nullable=False),
        sa.Column("meaningful_diff_hours", sa.Float(), server_default="2.0", nullable=False),
        sa.Column("meaningful_diff_completion_pct", sa.Float(), server_default="12.0", nullable=False),
        sa.Column("weak_subject_threshold", sa.Float(), server_default="60.0", nullable=False),
        sa.Column("strong_subject_threshold", sa.Float(), server_default="80.0", nullable=False),
        sa.Column("enable_composite_score", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("scoring_weights_json", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "subject_equivalence_families",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("name_fa", sa.String(length=120), nullable=False),
        sa.Column("name_en", sa.String(length=120), nullable=False),
        sa.Column("description", sa.String(length=400), nullable=True),
        sa.Column("aliases_json", sa.JSON(), nullable=False),
        sa.Column("is_builtin", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("display_order", sa.Integer(), server_default="100", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_subject_equivalence_families_slug",
        "subject_equivalence_families",
        ["slug"],
        unique=True,
    )

    op.create_table(
        "subject_equivalence_overrides",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=True),
        sa.Column("normalized_name", sa.String(length=120), nullable=True),
        sa.Column("family_id", sa.Uuid(), nullable=False),
        sa.Column("notes", sa.String(length=300), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "subject_id IS NOT NULL OR normalized_name IS NOT NULL",
            name="ck_subject_equiv_override_target",
        ),
        sa.ForeignKeyConstraint(["family_id"], ["subject_equivalence_families.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["subject_id"], ["subjects.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_subject_equivalence_overrides_subject_id",
        "subject_equivalence_overrides",
        ["subject_id"],
        unique=True,
    )
    op.create_index(
        "ix_subject_equivalence_overrides_normalized_name",
        "subject_equivalence_overrides",
        ["normalized_name"],
        unique=True,
    )
    op.create_index(
        "ix_subject_equivalence_overrides_family_id",
        "subject_equivalence_overrides",
        ["family_id"],
        unique=False,
    )

    op.create_table(
        "saved_comparison_groups",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("owner_user_id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(length=120), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("student_ids_json", sa.JSON(), nullable=False),
        sa.Column("default_range_key", sa.String(length=20), server_default="30d", nullable=False),
        sa.Column("default_mode", sa.String(length=32), server_default="overall", nullable=False),
        sa.Column("is_shared", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["owner_user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_saved_comparison_groups_owner_user_id",
        "saved_comparison_groups",
        ["owner_user_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_saved_comparison_groups_owner_user_id", table_name="saved_comparison_groups")
    op.drop_table("saved_comparison_groups")

    op.drop_index("ix_subject_equivalence_overrides_family_id", table_name="subject_equivalence_overrides")
    op.drop_index("ix_subject_equivalence_overrides_normalized_name", table_name="subject_equivalence_overrides")
    op.drop_index("ix_subject_equivalence_overrides_subject_id", table_name="subject_equivalence_overrides")
    op.drop_table("subject_equivalence_overrides")

    op.drop_index("ix_subject_equivalence_families_slug", table_name="subject_equivalence_families")
    op.drop_table("subject_equivalence_families")

    op.drop_table("comparison_settings")

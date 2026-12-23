"""add relationship-driven advisor teams, scoped connections, templates, positions, and history

Revision ID: a7c8d9e0f1a2
Revises: f6b7c8d9e0f1
Create Date: 2026-12-23 23:40:00.000000
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "a7c8d9e0f1a2"
down_revision = "f6b7c8d9e0f1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "org_teams",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("advisor_user_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("name_en", sa.String(length=120), nullable=True),
        sa.Column("color", sa.String(length=24), server_default="#4f46e5", nullable=False),
        sa.Column("description", sa.String(length=500), server_default="", nullable=False),
        sa.Column("is_collapsed_default", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("advisor_student_warn_override", sa.Integer(), nullable=True),
        sa.Column("advisor_student_overload_override", sa.Integer(), nullable=True),
        sa.Column("notify_on_student_transfer", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("notify_on_overload", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("allow_team_billing_ops", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("allow_team_academic_edits", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("operational_notes", sa.String(length=600), nullable=True),
        sa.Column("settings_json", sa.JSON(), nullable=True),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["advisor_user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_org_teams_advisor_user_id", "org_teams", ["advisor_user_id"], unique=True)

    op.create_table(
        "org_relationship_templates",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("name_en", sa.String(length=120), nullable=True),
        sa.Column("relationship_type", sa.String(length=40), nullable=False),
        sa.Column("default_permission_keys", sa.JSON(), nullable=False),
        sa.Column("default_student_scope_mode", sa.String(length=24), server_default="team_all", nullable=False),
        sa.Column("default_read_only", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("default_historical_access", sa.String(length=20), server_default="none", nullable=False),
        sa.Column("color", sa.String(length=24), server_default="#6366f1", nullable=False),
        sa.Column("line_style", sa.String(length=16), server_default="solid", nullable=False),
        sa.Column("is_system", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_org_relationship_templates_slug", "org_relationship_templates", ["slug"], unique=True)

    op.create_table(
        "org_relationships",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("source_user_id", sa.Uuid(), nullable=False),
        sa.Column("target_user_id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=True),
        sa.Column("template_id", sa.Uuid(), nullable=True),
        sa.Column("relationship_type", sa.String(length=40), nullable=False),
        sa.Column("label", sa.String(length=120), nullable=True),
        sa.Column("status", sa.String(length=20), server_default="active", nullable=False),
        sa.Column("permission_keys", sa.JSON(), nullable=False),
        sa.Column("student_scope_mode", sa.String(length=24), server_default="team_all", nullable=False),
        sa.Column("auto_include_future_students", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("selected_student_ids", sa.JSON(), nullable=True),
        sa.Column("allowed_subject_ids", sa.JSON(), nullable=True),
        sa.Column("allowed_grades", sa.JSON(), nullable=True),
        sa.Column("allowed_track_ids", sa.JSON(), nullable=True),
        sa.Column("read_only", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("historical_access_mode", sa.String(length=20), server_default="none", nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("pending_approval_id", sa.Uuid(), nullable=True),
        sa.Column("pending_patch_json", sa.JSON(), nullable=True),
        sa.Column("notes", sa.String(length=500), nullable=True),
        sa.Column("created_by_id", sa.Uuid(), nullable=True),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('pending_vps', 'active', 'suspended', 'revoked', 'expired')",
            name="ck_org_relationships_status",
        ),
        sa.CheckConstraint(
            "student_scope_mode IN ('team_all', 'selected', 'team_filtered')",
            name="ck_org_relationships_scope_mode",
        ),
        sa.CheckConstraint(
            "historical_access_mode IN ('none', 'read_only')",
            name="ck_org_relationships_hist_mode",
        ),
        sa.ForeignKeyConstraint(["created_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["pending_approval_id"], ["staff_approval_requests.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["source_user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["target_user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["team_id"], ["org_teams.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["template_id"], ["org_relationship_templates.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_org_relationships_source_user_id", "org_relationships", ["source_user_id"], unique=False)
    op.create_index("ix_org_relationships_target_user_id", "org_relationships", ["target_user_id"], unique=False)
    op.create_index("ix_org_relationships_team_id", "org_relationships", ["team_id"], unique=False)
    op.create_index("ix_org_relationships_relationship_type", "org_relationships", ["relationship_type"], unique=False)
    op.create_index("ix_org_relationships_status", "org_relationships", ["status"], unique=False)
    op.create_index("ix_org_relationships_expires_at", "org_relationships", ["expires_at"], unique=False)

    op.create_table(
        "org_node_positions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("node_key", sa.String(length=80), nullable=False),
        sa.Column("pos_x", sa.Float(), nullable=False),
        sa.Column("pos_y", sa.Float(), nullable=False),
        sa.Column("is_pinned", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("updated_by_id", sa.Uuid(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["updated_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_org_node_positions_node_key", "org_node_positions", ["node_key"], unique=True)

    op.create_table(
        "org_student_team_history",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("advisor_user_id", sa.Uuid(), nullable=False),
        sa.Column("student_id", sa.Uuid(), nullable=False),
        sa.Column("assigned_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("transferred_to_advisor_id", sa.Uuid(), nullable=True),
        sa.Column("actor_id", sa.Uuid(), nullable=True),
        sa.ForeignKeyConstraint(["actor_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["advisor_user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["student_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["transferred_to_advisor_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_org_student_team_history_advisor_user_id", "org_student_team_history", ["advisor_user_id"], unique=False)
    op.create_index("ix_org_student_team_history_student_id", "org_student_team_history", ["student_id"], unique=False)
    op.create_index("ix_org_student_team_history_removed_at", "org_student_team_history", ["removed_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_org_student_team_history_removed_at", table_name="org_student_team_history")
    op.drop_index("ix_org_student_team_history_student_id", table_name="org_student_team_history")
    op.drop_index("ix_org_student_team_history_advisor_user_id", table_name="org_student_team_history")
    op.drop_table("org_student_team_history")

    op.drop_index("ix_org_node_positions_node_key", table_name="org_node_positions")
    op.drop_table("org_node_positions")

    op.drop_index("ix_org_relationships_expires_at", table_name="org_relationships")
    op.drop_index("ix_org_relationships_status", table_name="org_relationships")
    op.drop_index("ix_org_relationships_relationship_type", table_name="org_relationships")
    op.drop_index("ix_org_relationships_team_id", table_name="org_relationships")
    op.drop_index("ix_org_relationships_target_user_id", table_name="org_relationships")
    op.drop_index("ix_org_relationships_source_user_id", table_name="org_relationships")
    op.drop_table("org_relationships")

    op.drop_index("ix_org_relationship_templates_slug", table_name="org_relationship_templates")
    op.drop_table("org_relationship_templates")

    op.drop_index("ix_org_teams_advisor_user_id", table_name="org_teams")
    op.drop_table("org_teams")

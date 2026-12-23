"""add visual organization chart workspace tables

Revision ID: f6b7c8d9e0f1
Revises: e5a6b7c8d9e0
Create Date: 2026-12-23 21:25:00.000000
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "f6b7c8d9e0f1"
down_revision = "e5a6b7c8d9e0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "org_settings",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("default_view_mode", sa.String(length=32), server_default="hierarchy", nullable=False),
        sa.Column("default_layout", sa.String(length=24), server_default="canvas", nullable=False),
        sa.Column("advisor_student_warn_threshold", sa.Integer(), server_default="20", nullable=False),
        sa.Column("advisor_student_overload_threshold", sa.Integer(), server_default="30", nullable=False),
        sa.Column("teacher_open_qa_warn_threshold", sa.Integer(), server_default="10", nullable=False),
        sa.Column("teacher_open_qa_overload_threshold", sa.Integer(), server_default="20", nullable=False),
        sa.Column("max_direct_reports_warn", sa.Integer(), server_default="8", nullable=False),
        sa.Column("show_archived_by_default", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("show_student_counts_on_cards", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("show_workload_bars_on_cards", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("compact_cards", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("structure_version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("updated_by_id", sa.Uuid(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_org_settings_singleton"),
        sa.CheckConstraint(
            "advisor_student_warn_threshold >= 1 AND advisor_student_overload_threshold >= advisor_student_warn_threshold",
            name="ck_org_settings_advisor_thresholds",
        ),
        sa.CheckConstraint(
            "teacher_open_qa_warn_threshold >= 1 AND teacher_open_qa_overload_threshold >= teacher_open_qa_warn_threshold",
            name="ck_org_settings_teacher_thresholds",
        ),
        sa.CheckConstraint("max_direct_reports_warn >= 1", name="ck_org_settings_max_reports"),
        sa.ForeignKeyConstraint(["updated_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "org_departments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("name_en", sa.String(length=120), nullable=True),
        sa.Column("slug", sa.String(length=80), nullable=False),
        sa.Column("code", sa.String(length=24), nullable=True),
        sa.Column("color", sa.String(length=24), server_default="#6366f1", nullable=False),
        sa.Column("icon", sa.String(length=16), server_default="🏢", nullable=False),
        sa.Column("description", sa.String(length=500), server_default="", nullable=False),
        sa.Column("parent_department_id", sa.Uuid(), nullable=True),
        sa.Column("head_user_id", sa.Uuid(), nullable=True),
        sa.Column("sort_order", sa.Integer(), server_default="0", nullable=False),
        sa.Column("is_archived", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["head_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["parent_department_id"], ["org_departments.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_org_departments_slug", "org_departments", ["slug"], unique=True)
    op.create_index("ix_org_departments_parent_department_id", "org_departments", ["parent_department_id"], unique=False)
    op.create_index("ix_org_departments_head_user_id", "org_departments", ["head_user_id"], unique=False)
    op.create_index("ix_org_departments_is_archived", "org_departments", ["is_archived"], unique=False)

    op.create_table(
        "org_positions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(length=120), nullable=False),
        sa.Column("title_en", sa.String(length=120), nullable=True),
        sa.Column("department_id", sa.Uuid(), nullable=False),
        sa.Column("reports_to_position_id", sa.Uuid(), nullable=True),
        sa.Column("is_management", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("target_headcount", sa.Integer(), server_default="1", nullable=False),
        sa.Column("max_student_capacity", sa.Integer(), nullable=True),
        sa.Column("sort_order", sa.Integer(), server_default="0", nullable=False),
        sa.Column("is_archived", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("target_headcount >= 0", name="ck_org_positions_headcount_nonneg"),
        sa.CheckConstraint(
            "max_student_capacity IS NULL OR max_student_capacity >= 0",
            name="ck_org_positions_capacity_nonneg",
        ),
        sa.ForeignKeyConstraint(["department_id"], ["org_departments.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["reports_to_position_id"], ["org_positions.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_org_positions_department_id", "org_positions", ["department_id"], unique=False)
    op.create_index("ix_org_positions_reports_to_position_id", "org_positions", ["reports_to_position_id"], unique=False)
    op.create_index("ix_org_positions_is_archived", "org_positions", ["is_archived"], unique=False)

    op.create_table(
        "org_staff_profiles",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("manager_user_id", sa.Uuid(), nullable=True),
        sa.Column("primary_department_id", sa.Uuid(), nullable=True),
        sa.Column("job_title", sa.String(length=120), nullable=True),
        sa.Column("job_title_en", sa.String(length=120), nullable=True),
        sa.Column("employment_status", sa.String(length=24), server_default="active", nullable=False),
        sa.Column("max_student_capacity", sa.Integer(), nullable=True),
        sa.Column("sort_order", sa.Integer(), server_default="0", nullable=False),
        sa.Column("notes", sa.String(length=600), nullable=True),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "employment_status IN ('active', 'on_leave', 'acting', 'external')",
            name="ck_org_staff_profiles_status",
        ),
        sa.CheckConstraint(
            "max_student_capacity IS NULL OR max_student_capacity >= 0",
            name="ck_org_staff_profiles_capacity_nonneg",
        ),
        sa.ForeignKeyConstraint(["manager_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["primary_department_id"], ["org_departments.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
    )
    op.create_index("ix_org_staff_profiles_manager_user_id", "org_staff_profiles", ["manager_user_id"], unique=False)
    op.create_index("ix_org_staff_profiles_primary_department_id", "org_staff_profiles", ["primary_department_id"], unique=False)

    op.create_table(
        "org_memberships",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("department_id", sa.Uuid(), nullable=False),
        sa.Column("position_id", sa.Uuid(), nullable=True),
        sa.Column("responsibility_label", sa.String(length=120), nullable=True),
        sa.Column("allocation_pct", sa.Integer(), server_default="100", nullable=False),
        sa.Column("is_primary", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "allocation_pct >= 0 AND allocation_pct <= 200",
            name="ck_org_memberships_allocation_range",
        ),
        sa.ForeignKeyConstraint(["department_id"], ["org_departments.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["position_id"], ["org_positions.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_org_memberships_user_id", "org_memberships", ["user_id"], unique=False)
    op.create_index("ix_org_memberships_department_id", "org_memberships", ["department_id"], unique=False)
    op.create_index("ix_org_memberships_position_id", "org_memberships", ["position_id"], unique=False)

    op.create_table(
        "org_delegations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("delegator_user_id", sa.Uuid(), nullable=False),
        sa.Column("delegate_user_id", sa.Uuid(), nullable=False),
        sa.Column("department_id", sa.Uuid(), nullable=True),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("reason", sa.String(length=400), nullable=True),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=20), server_default="active", nullable=False),
        sa.Column("created_by_id", sa.Uuid(), nullable=True),
        sa.Column("revoked_by_id", sa.Uuid(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("status IN ('active', 'revoked', 'expired')", name="ck_org_delegations_status"),
        sa.ForeignKeyConstraint(["created_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["delegate_user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["delegator_user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["department_id"], ["org_departments.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["revoked_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_org_delegations_delegator_user_id", "org_delegations", ["delegator_user_id"], unique=False)
    op.create_index("ix_org_delegations_delegate_user_id", "org_delegations", ["delegate_user_id"], unique=False)
    op.create_index("ix_org_delegations_department_id", "org_delegations", ["department_id"], unique=False)
    op.create_index("ix_org_delegations_expires_at", "org_delegations", ["expires_at"], unique=False)
    op.create_index("ix_org_delegations_status", "org_delegations", ["status"], unique=False)

    op.create_table(
        "org_audit_logs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=True),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("entity_type", sa.String(length=32), nullable=False),
        sa.Column("entity_id", sa.String(length=64), nullable=True),
        sa.Column("target_user_id", sa.Uuid(), nullable=True),
        sa.Column("summary", sa.String(length=300), server_default="", nullable=False),
        sa.Column("before_json", sa.JSON(), nullable=True),
        sa.Column("after_json", sa.JSON(), nullable=True),
        sa.Column("ip_address", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["actor_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["target_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_org_audit_logs_actor_id", "org_audit_logs", ["actor_id"], unique=False)
    op.create_index("ix_org_audit_logs_action", "org_audit_logs", ["action"], unique=False)
    op.create_index("ix_org_audit_logs_target_user_id", "org_audit_logs", ["target_user_id"], unique=False)
    op.create_index("ix_org_audit_logs_created_at", "org_audit_logs", ["created_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_org_audit_logs_created_at", table_name="org_audit_logs")
    op.drop_index("ix_org_audit_logs_target_user_id", table_name="org_audit_logs")
    op.drop_index("ix_org_audit_logs_action", table_name="org_audit_logs")
    op.drop_index("ix_org_audit_logs_actor_id", table_name="org_audit_logs")
    op.drop_table("org_audit_logs")

    op.drop_index("ix_org_delegations_status", table_name="org_delegations")
    op.drop_index("ix_org_delegations_expires_at", table_name="org_delegations")
    op.drop_index("ix_org_delegations_department_id", table_name="org_delegations")
    op.drop_index("ix_org_delegations_delegate_user_id", table_name="org_delegations")
    op.drop_index("ix_org_delegations_delegator_user_id", table_name="org_delegations")
    op.drop_table("org_delegations")

    op.drop_index("ix_org_memberships_position_id", table_name="org_memberships")
    op.drop_index("ix_org_memberships_department_id", table_name="org_memberships")
    op.drop_index("ix_org_memberships_user_id", table_name="org_memberships")
    op.drop_table("org_memberships")

    op.drop_index("ix_org_staff_profiles_primary_department_id", table_name="org_staff_profiles")
    op.drop_index("ix_org_staff_profiles_manager_user_id", table_name="org_staff_profiles")
    op.drop_table("org_staff_profiles")

    op.drop_index("ix_org_positions_is_archived", table_name="org_positions")
    op.drop_index("ix_org_positions_reports_to_position_id", table_name="org_positions")
    op.drop_index("ix_org_positions_department_id", table_name="org_positions")
    op.drop_table("org_positions")

    op.drop_index("ix_org_departments_is_archived", table_name="org_departments")
    op.drop_index("ix_org_departments_head_user_id", table_name="org_departments")
    op.drop_index("ix_org_departments_parent_department_id", table_name="org_departments")
    op.drop_index("ix_org_departments_slug", table_name="org_departments")
    op.drop_table("org_departments")

    op.drop_table("org_settings")

"""Add unified manual and automatic bug reporting & error tracking tables.

Revision ID: c3e4f5a6b7c8
Revises: b2d3e4f5a6b7
Create Date: 2026-12-23
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "c3e4f5a6b7c8"
down_revision = "b2d3e4f5a6b7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "bug_reporting_settings",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("manual_reporting_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("auto_backend_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("auto_frontend_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("auto_htmx_api_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("auto_websocket_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("auto_background_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("categories", sa.JSON(), nullable=False),
        sa.Column("retention_days", sa.Integer(), server_default="60", nullable=False),
        sa.Column("max_occurrences_per_group", sa.Integer(), server_default="50", nullable=False),
        sa.Column("max_total_occurrences", sa.Integer(), server_default="5000", nullable=False),
        sa.Column("sampling_rate", sa.Float(), server_default="1.0", nullable=False),
        sa.Column("notify_in_app_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("notify_telegram_enabled", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("notify_min_severity", sa.String(length=20), server_default="high", nullable=False),
        sa.Column("notify_occurrence_threshold", sa.Integer(), server_default="1", nullable=False),
        sa.Column("notify_cooldown_minutes", sa.Integer(), server_default="30", nullable=False),
        sa.Column("manual_rate_limit_per_hour", sa.Integer(), server_default="6", nullable=False),
        sa.Column("auto_rate_limit_per_minute", sa.Integer(), server_default="30", nullable=False),
        sa.Column("max_attachment_size_mb", sa.Integer(), server_default="5", nullable=False),
        sa.Column("max_attachments_per_report", sa.Integer(), server_default="3", nullable=False),
        sa.Column("last_cleanup_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_bug_settings_singleton"),
        sa.CheckConstraint("retention_days >= 7 AND retention_days <= 365", name="ck_bug_settings_retention"),
        sa.CheckConstraint(
            "max_occurrences_per_group >= 5 AND max_occurrences_per_group <= 500",
            name="ck_bug_settings_max_occ_group",
        ),
        sa.CheckConstraint(
            "max_total_occurrences >= 100 AND max_total_occurrences <= 50000",
            name="ck_bug_settings_max_occ_total",
        ),
        sa.CheckConstraint("sampling_rate >= 0.05 AND sampling_rate <= 1.0", name="ck_bug_settings_sampling"),
        sa.CheckConstraint(
            "notify_min_severity IN ('critical', 'high', 'medium', 'low')",
            name="ck_bug_settings_min_sev",
        ),
        sa.CheckConstraint(
            "notify_occurrence_threshold >= 1 AND notify_occurrence_threshold <= 100",
            name="ck_bug_settings_notify_thresh",
        ),
        sa.CheckConstraint(
            "notify_cooldown_minutes >= 1 AND notify_cooldown_minutes <= 1440",
            name="ck_bug_settings_notify_cooldown",
        ),
        sa.CheckConstraint(
            "manual_rate_limit_per_hour >= 1 AND manual_rate_limit_per_hour <= 60",
            name="ck_bug_settings_manual_rl",
        ),
        sa.CheckConstraint(
            "auto_rate_limit_per_minute >= 5 AND auto_rate_limit_per_minute <= 300",
            name="ck_bug_settings_auto_rl",
        ),
        sa.CheckConstraint(
            "max_attachment_size_mb >= 1 AND max_attachment_size_mb <= 15",
            name="ck_bug_settings_att_size",
        ),
        sa.CheckConstraint(
            "max_attachments_per_report >= 1 AND max_attachments_per_report <= 5",
            name="ck_bug_settings_att_count",
        ),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "error_groups",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("exception_type", sa.String(length=160), nullable=False),
        sa.Column("title", sa.String(length=240), nullable=False),
        sa.Column("route_template", sa.String(length=200), nullable=False),
        sa.Column("severity", sa.String(length=20), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("merged_into_id", sa.Uuid(), nullable=True),
        sa.Column("assigned_to_id", sa.Uuid(), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_by_id", sa.Uuid(), nullable=True),
        sa.Column("resolved_release", sa.String(length=64), nullable=True),
        sa.Column("regression_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("occurrence_count", sa.Integer(), server_default="1", nullable=False),
        sa.Column("affected_user_hashes", sa.JSON(), nullable=False),
        sa.Column("affected_users_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("latest_release", sa.String(length=64), nullable=False),
        sa.Column("latest_reference_id", sa.String(length=24), nullable=False),
        sa.Column("last_notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_notified_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("severity IN ('critical', 'high', 'medium', 'low')", name="ck_error_groups_severity"),
        sa.CheckConstraint(
            "status IN ('open', 'investigating', 'resolved', 'ignored', 'regressed')",
            name="ck_error_groups_status",
        ),
        sa.ForeignKeyConstraint(["assigned_to_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["merged_into_id"], ["error_groups.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["resolved_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("fingerprint"),
    )
    op.create_index("ix_error_groups_fingerprint", "error_groups", ["fingerprint"], unique=True)
    op.create_index("ix_error_groups_source", "error_groups", ["source"])
    op.create_index("ix_error_groups_route_template", "error_groups", ["route_template"])
    op.create_index("ix_error_groups_severity", "error_groups", ["severity"])
    op.create_index("ix_error_groups_status", "error_groups", ["status"])
    op.create_index("ix_error_groups_assigned_to_id", "error_groups", ["assigned_to_id"])
    op.create_index("ix_error_groups_last_seen_at", "error_groups", ["last_seen_at"])
    op.create_index("ix_error_groups_latest_reference_id", "error_groups", ["latest_reference_id"])
    op.create_index(
        "ix_error_groups_status_severity_seen", "error_groups", ["status", "severity", "last_seen_at"]
    )

    op.create_table(
        "error_occurrences",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("reference_id", sa.String(length=24), nullable=False),
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("exception_type", sa.String(length=160), nullable=False),
        sa.Column("route_template", sa.String(length=200), nullable=False),
        sa.Column("http_method", sa.String(length=12), nullable=True),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("release_version", sa.String(length=64), nullable=False),
        sa.Column("user_pseudo_hash", sa.String(length=32), nullable=True),
        sa.Column("user_role_label", sa.String(length=20), nullable=True),
        sa.Column("stack_frames_json", sa.JSON(), nullable=False),
        sa.Column("context_json", sa.JSON(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["group_id"], ["error_groups.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("reference_id"),
    )
    op.create_index("ix_error_occurrences_reference_id", "error_occurrences", ["reference_id"], unique=True)
    op.create_index("ix_error_occurrences_group_id", "error_occurrences", ["group_id"])
    op.create_index("ix_error_occurrences_user_pseudo_hash", "error_occurrences", ["user_pseudo_hash"])
    op.create_index("ix_error_occurrences_occurred_at", "error_occurrences", ["occurred_at"])
    op.create_index("ix_error_occurrences_group_time", "error_occurrences", ["group_id", "occurred_at"])

    op.create_table(
        "bug_reports",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("reference_id", sa.String(length=24), nullable=False),
        sa.Column("reporter_id", sa.Uuid(), nullable=False),
        sa.Column("reporter_role_label", sa.String(length=20), nullable=False),
        sa.Column("category", sa.String(length=40), nullable=False),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("reproduction_steps", sa.Text(), nullable=True),
        sa.Column("severity", sa.String(length=20), nullable=False),
        sa.Column("status", sa.String(length=28), nullable=False),
        sa.Column("assigned_to_id", sa.Uuid(), nullable=True),
        sa.Column("linked_error_group_id", sa.Uuid(), nullable=True),
        sa.Column("linked_error_reference_id", sa.String(length=24), nullable=True),
        sa.Column("context_json", sa.JSON(), nullable=False),
        sa.Column("reporter_confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_by_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("severity IN ('critical', 'high', 'medium', 'low')", name="ck_bug_reports_severity"),
        sa.CheckConstraint(
            "status IN ('open', 'in_progress', 'needs_info', 'resolved', 'confirmed', 'closed', 'ignored')",
            name="ck_bug_reports_status",
        ),
        sa.ForeignKeyConstraint(["assigned_to_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["linked_error_group_id"], ["error_groups.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["reporter_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["resolved_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("reference_id"),
    )
    op.create_index("ix_bug_reports_reference_id", "bug_reports", ["reference_id"], unique=True)
    op.create_index("ix_bug_reports_reporter_id", "bug_reports", ["reporter_id"])
    op.create_index("ix_bug_reports_category", "bug_reports", ["category"])
    op.create_index("ix_bug_reports_severity", "bug_reports", ["severity"])
    op.create_index("ix_bug_reports_status", "bug_reports", ["status"])
    op.create_index("ix_bug_reports_assigned_to_id", "bug_reports", ["assigned_to_id"])
    op.create_index("ix_bug_reports_linked_error_group_id", "bug_reports", ["linked_error_group_id"])
    op.create_index("ix_bug_reports_linked_error_reference_id", "bug_reports", ["linked_error_reference_id"])
    op.create_index("ix_bug_reports_created_at", "bug_reports", ["created_at"])
    op.create_index("ix_bug_reports_status_created", "bug_reports", ["status", "created_at"])

    op.create_table(
        "bug_report_attachments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("report_id", sa.Uuid(), nullable=False),
        sa.Column("storage_path", sa.String(length=500), nullable=False),
        sa.Column("original_name", sa.String(length=255), nullable=False),
        sa.Column("mime_type", sa.String(length=80), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["report_id"], ["bug_reports.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_bug_report_attachments_report_id", "bug_report_attachments", ["report_id"])

    op.create_table(
        "bug_report_comments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("report_id", sa.Uuid(), nullable=True),
        sa.Column("error_group_id", sa.Uuid(), nullable=True),
        sa.Column("author_id", sa.Uuid(), nullable=True),
        sa.Column("author_role_label", sa.String(length=24), nullable=False),
        sa.Column("is_internal", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(CASE WHEN report_id IS NOT NULL THEN 1 ELSE 0 END + "
            "CASE WHEN error_group_id IS NOT NULL THEN 1 ELSE 0 END) = 1",
            name="ck_bug_comments_exactly_one_target",
        ),
        sa.ForeignKeyConstraint(["author_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["error_group_id"], ["error_groups.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["report_id"], ["bug_reports.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_bug_report_comments_report_id", "bug_report_comments", ["report_id"])
    op.create_index("ix_bug_report_comments_error_group_id", "bug_report_comments", ["error_group_id"])
    op.create_index("ix_bug_report_comments_created_at", "bug_report_comments", ["created_at"])

    op.create_table(
        "bug_audit_logs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=True),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("target_type", sa.String(length=32), nullable=False),
        sa.Column("target_id", sa.String(length=80), nullable=True),
        sa.Column("details_json", sa.JSON(), nullable=True),
        sa.Column("ip_address", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["actor_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_bug_audit_logs_actor_id", "bug_audit_logs", ["actor_id"])
    op.create_index("ix_bug_audit_logs_action", "bug_audit_logs", ["action"])
    op.create_index("ix_bug_audit_logs_created_at", "bug_audit_logs", ["created_at"])


def downgrade() -> None:
    op.drop_table("bug_audit_logs")
    op.drop_table("bug_report_comments")
    op.drop_table("bug_report_attachments")
    op.drop_table("bug_reports")
    op.drop_table("error_occurrences")
    op.drop_table("error_groups")
    op.drop_table("bug_reporting_settings")

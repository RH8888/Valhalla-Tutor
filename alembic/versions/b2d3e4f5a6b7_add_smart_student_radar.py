"""Add Smart Student Radar & configurable monitoring tables.

Revision ID: b2d3e4f5a6b7
Revises: a1c2d3e4f5a6
Create Date: 2026-12-23
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "b2d3e4f5a6b7"
down_revision = "a1c2d3e4f5a6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "radar_settings",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("radar_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("evaluation_interval_minutes", sa.Integer(), server_default="30", nullable=False),
        sa.Column("default_rest_weekdays", sa.JSON(), nullable=False),
        sa.Column("new_student_grace_days", sa.Integer(), server_default="3", nullable=False),
        sa.Column("daily_briefing_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("briefing_hour_local", sa.Integer(), server_default="8", nullable=False),
        sa.Column("external_notifications_enabled", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("in_app_notifications_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("last_evaluated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_briefing_date_local", sa.Date(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_radar_settings_singleton"),
        sa.CheckConstraint(
            "evaluation_interval_minutes >= 5 AND evaluation_interval_minutes <= 1440",
            name="ck_radar_settings_interval_range",
        ),
        sa.CheckConstraint(
            "new_student_grace_days >= 0 AND new_student_grace_days <= 60",
            name="ck_radar_settings_grace_days",
        ),
        sa.CheckConstraint(
            "briefing_hour_local >= 0 AND briefing_hour_local <= 23",
            name="ck_radar_settings_briefing_hour",
        ),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "radar_rule_configs",
        sa.Column("rule_key", sa.String(length=64), nullable=False),
        sa.Column("category", sa.String(length=30), nullable=False),
        sa.Column("is_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("threshold_value", sa.Float(), nullable=False),
        sa.Column("threshold_unit", sa.String(length=24), nullable=False),
        sa.Column("evaluation_period_days", sa.Integer(), nullable=False),
        sa.Column("priority", sa.String(length=20), nullable=False),
        sa.Column("min_observations", sa.Integer(), nullable=False),
        sa.Column("notify_in_app", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("notify_external", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("repeat_interval_hours", sa.Integer(), server_default="24", nullable=False),
        sa.Column("cooldown_hours", sa.Integer(), server_default="48", nullable=False),
        sa.Column("respect_rest_days", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("applicable_grades", sa.JSON(), nullable=True),
        sa.Column("applicable_track_ids", sa.JSON(), nullable=True),
        sa.Column("excluded_student_ids", sa.JSON(), nullable=True),
        sa.Column("updated_by_id", sa.Uuid(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "category IN ('attention', 'warning', 'reminder', 'positive')",
            name="ck_radar_rule_configs_category",
        ),
        sa.CheckConstraint(
            "priority IN ('critical', 'high', 'medium', 'low', 'positive')",
            name="ck_radar_rule_configs_priority",
        ),
        sa.CheckConstraint(
            "evaluation_period_days >= 1 AND evaluation_period_days <= 365",
            name="ck_radar_rule_configs_period_days",
        ),
        sa.CheckConstraint(
            "min_observations >= 0 AND min_observations <= 100",
            name="ck_radar_rule_configs_min_obs",
        ),
        sa.CheckConstraint(
            "repeat_interval_hours >= 1 AND repeat_interval_hours <= 720",
            name="ck_radar_rule_configs_repeat_hours",
        ),
        sa.CheckConstraint(
            "cooldown_hours >= 0 AND cooldown_hours <= 720",
            name="ck_radar_rule_configs_cooldown_hours",
        ),
        sa.ForeignKeyConstraint(["updated_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("rule_key"),
    )
    op.create_index("ix_radar_rule_configs_category", "radar_rule_configs", ["category"])

    op.create_table(
        "radar_rule_overrides",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("rule_key", sa.String(length=64), nullable=False),
        sa.Column("scope_type", sa.String(length=20), nullable=False),
        sa.Column("student_id", sa.Uuid(), nullable=True),
        sa.Column("grade", sa.String(length=20), nullable=True),
        sa.Column("academic_track_id", sa.Uuid(), nullable=True),
        sa.Column("is_enabled", sa.Boolean(), nullable=True),
        sa.Column("threshold_value", sa.Float(), nullable=True),
        sa.Column("evaluation_period_days", sa.Integer(), nullable=True),
        sa.Column("priority", sa.String(length=20), nullable=True),
        sa.Column("min_observations", sa.Integer(), nullable=True),
        sa.Column("cooldown_hours", sa.Integer(), nullable=True),
        sa.Column("respect_rest_days", sa.Boolean(), nullable=True),
        sa.Column("note", sa.String(length=255), nullable=True),
        sa.Column("created_by_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("scope_type IN ('student', 'group')", name="ck_radar_rule_overrides_scope_type"),
        sa.CheckConstraint(
            "priority IS NULL OR priority IN ('critical', 'high', 'medium', 'low', 'positive')",
            name="ck_radar_rule_overrides_priority",
        ),
        sa.ForeignKeyConstraint(["academic_track_id"], ["academic_tracks.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["rule_key"], ["radar_rule_configs.rule_key"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["student_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_radar_rule_overrides_rule_key", "radar_rule_overrides", ["rule_key"])
    op.create_index("ix_radar_rule_overrides_student_id", "radar_rule_overrides", ["student_id"])
    op.create_index("ix_radar_overrides_rule_scope", "radar_rule_overrides", ["rule_key", "scope_type"])

    op.create_table(
        "radar_student_absences",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("student_id", sa.Uuid(), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=False),
        sa.Column("reason", sa.String(length=255), nullable=True),
        sa.Column("created_by_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("end_date >= start_date", name="ck_radar_absences_date_range"),
        sa.ForeignKeyConstraint(["created_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["student_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_radar_student_absences_student_id", "radar_student_absences", ["student_id"])
    op.create_index(
        "ix_radar_absences_student_dates",
        "radar_student_absences",
        ["student_id", "start_date", "end_date"],
    )

    op.create_table(
        "radar_alerts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("student_id", sa.Uuid(), nullable=False),
        sa.Column("rule_key", sa.String(length=64), nullable=False),
        sa.Column("dedup_key", sa.String(length=160), nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=True),
        sa.Column("category", sa.String(length=30), nullable=False),
        sa.Column("priority", sa.String(length=20), nullable=False),
        sa.Column("status", sa.String(length=24), server_default="open", nullable=False),
        sa.Column("observed_value", sa.Float(), nullable=False),
        sa.Column("observed_display", sa.String(length=120), nullable=False),
        sa.Column("threshold_value", sa.Float(), nullable=False),
        sa.Column("threshold_unit", sa.String(length=24), nullable=False),
        sa.Column("reason_fa", sa.String(length=400), nullable=False),
        sa.Column("reason_en", sa.String(length=400), nullable=False),
        sa.Column("evidence_json", sa.JSON(), nullable=True),
        sa.Column("assigned_staff_id", sa.Uuid(), nullable=True),
        sa.Column("followup_due_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("snoozed_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("first_detected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_detected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("occurrence_count", sa.Integer(), server_default="1", nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_by_id", sa.Uuid(), nullable=True),
        sa.Column("resolution_note", sa.String(length=400), nullable=True),
        sa.Column("is_improved_resolution", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "category IN ('attention', 'warning', 'reminder', 'positive')",
            name="ck_radar_alerts_category",
        ),
        sa.CheckConstraint(
            "priority IN ('critical', 'high', 'medium', 'low', 'positive')",
            name="ck_radar_alerts_priority",
        ),
        sa.CheckConstraint(
            "status IN ('open', 'reviewed', 'snoozed', 'resolved', 'auto_resolved', 'dismissed')",
            name="ck_radar_alerts_status",
        ),
        sa.ForeignKeyConstraint(["assigned_staff_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["resolved_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["rule_key"], ["radar_rule_configs.rule_key"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["student_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["subject_id"], ["subjects.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_radar_alerts_student_id", "radar_alerts", ["student_id"])
    op.create_index("ix_radar_alerts_rule_key", "radar_alerts", ["rule_key"])
    op.create_index("ix_radar_alerts_dedup_key", "radar_alerts", ["dedup_key"])
    op.create_index("ix_radar_alerts_category", "radar_alerts", ["category"])
    op.create_index("ix_radar_alerts_priority", "radar_alerts", ["priority"])
    op.create_index("ix_radar_alerts_status", "radar_alerts", ["status"])
    op.create_index("ix_radar_alerts_assigned_staff_id", "radar_alerts", ["assigned_staff_id"])
    op.create_index("ix_radar_alerts_status_priority", "radar_alerts", ["status", "priority"])
    op.create_index("ix_radar_alerts_student_status", "radar_alerts", ["student_id", "status"])
    op.create_index("ix_radar_alerts_dedup_status", "radar_alerts", ["dedup_key", "status"])
    op.create_index("ix_radar_alerts_assigned_due", "radar_alerts", ["assigned_staff_id", "followup_due_at"])

    op.create_table(
        "radar_followups",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("alert_id", sa.Uuid(), nullable=True),
        sa.Column("student_id", sa.Uuid(), nullable=False),
        sa.Column("author_id", sa.Uuid(), nullable=False),
        sa.Column("action_type", sa.String(length=30), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("reminder_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_reminder_done", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["alert_id"], ["radar_alerts.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["author_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["student_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_radar_followups_alert_id", "radar_followups", ["alert_id"])
    op.create_index("ix_radar_followups_student_id", "radar_followups", ["student_id"])
    op.create_index("ix_radar_followups_reminder_at", "radar_followups", ["reminder_at"])

    op.create_table(
        "radar_audit_logs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=True),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("target_type", sa.String(length=40), nullable=False),
        sa.Column("target_id", sa.String(length=80), nullable=True),
        sa.Column("details_json", sa.JSON(), nullable=True),
        sa.Column("ip_address", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["actor_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_radar_audit_logs_actor_id", "radar_audit_logs", ["actor_id"])
    op.create_index("ix_radar_audit_logs_action", "radar_audit_logs", ["action"])
    op.create_index("ix_radar_audit_logs_created_at", "radar_audit_logs", ["created_at"])


def downgrade() -> None:
    op.drop_table("radar_audit_logs")
    op.drop_table("radar_followups")
    op.drop_table("radar_alerts")
    op.drop_table("radar_student_absences")
    op.drop_table("radar_rule_overrides")
    op.drop_table("radar_rule_configs")
    op.drop_table("radar_settings")

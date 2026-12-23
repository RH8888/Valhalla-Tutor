"""add student preview sessions, audit logs, command palette items, and system defaults

Revision ID: e5a6b7c8d9e0
Revises: d4f5a6b7c8d9
Create Date: 2026-12-23 21:00:00.000000
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "e5a6b7c8d9e0"
down_revision = "d4f5a6b7c8d9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "system_settings",
        sa.Column("student_preview_ttl_minutes", sa.Integer(), server_default="30", nullable=False),
    )
    op.add_column(
        "system_settings",
        sa.Column("command_palette_max_results", sa.Integer(), server_default="6", nullable=False),
    )

    op.create_table(
        "student_preview_sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("staff_user_id", sa.Uuid(), nullable=False),
        sa.Column("staff_session_id", sa.Uuid(), nullable=False),
        sa.Column("student_id", sa.Uuid(), nullable=False),
        sa.Column("return_url", sa.String(length=500), nullable=False),
        sa.Column("viewport", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_revoked", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("ip_address", sa.String(length=64), nullable=True),
        sa.ForeignKeyConstraint(["staff_session_id"], ["user_sessions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["staff_user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["student_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_student_preview_sessions_token_hash", "student_preview_sessions", ["token_hash"], unique=True)
    op.create_index("ix_student_preview_sessions_staff_user_id", "student_preview_sessions", ["staff_user_id"], unique=False)
    op.create_index("ix_student_preview_sessions_staff_session_id", "student_preview_sessions", ["staff_session_id"], unique=False)
    op.create_index("ix_student_preview_sessions_student_id", "student_preview_sessions", ["student_id"], unique=False)
    op.create_index("ix_student_preview_sessions_expires_at", "student_preview_sessions", ["expires_at"], unique=False)

    op.create_table(
        "student_preview_audit_logs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("preview_session_id", sa.Uuid(), nullable=True),
        sa.Column("staff_user_id", sa.Uuid(), nullable=True),
        sa.Column("student_id", sa.Uuid(), nullable=True),
        sa.Column("action", sa.String(length=40), nullable=False),
        sa.Column("path", sa.String(length=300), nullable=True),
        sa.Column("method", sa.String(length=12), nullable=True),
        sa.Column("details_json", sa.JSON(), nullable=True),
        sa.Column("ip_address", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["preview_session_id"], ["student_preview_sessions.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["staff_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["student_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_student_preview_audit_logs_staff_user_id", "student_preview_audit_logs", ["staff_user_id"], unique=False)
    op.create_index("ix_student_preview_audit_logs_student_id", "student_preview_audit_logs", ["student_id"], unique=False)
    op.create_index("ix_student_preview_audit_logs_action", "student_preview_audit_logs", ["action"], unique=False)
    op.create_index("ix_student_preview_audit_logs_created_at", "student_preview_audit_logs", ["created_at"], unique=False)

    op.create_table(
        "command_palette_items",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("item_key", sa.String(length=160), nullable=False),
        sa.Column("item_type", sa.String(length=32), nullable=False),
        sa.Column("title", sa.String(length=180), nullable=False),
        sa.Column("subtitle", sa.String(length=200), nullable=True),
        sa.Column("url", sa.String(length=400), nullable=False),
        sa.Column("icon", sa.String(length=16), server_default="⚡", nullable=False),
        sa.Column("is_favorite", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("use_count", sa.Integer(), server_default="1", nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "item_key", name="uq_cmd_palette_user_item"),
    )
    op.create_index("ix_command_palette_items_user_id", "command_palette_items", ["user_id"], unique=False)
    op.create_index("ix_command_palette_items_last_used_at", "command_palette_items", ["last_used_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_command_palette_items_last_used_at", table_name="command_palette_items")
    op.drop_index("ix_command_palette_items_user_id", table_name="command_palette_items")
    op.drop_table("command_palette_items")

    op.drop_index("ix_student_preview_audit_logs_created_at", table_name="student_preview_audit_logs")
    op.drop_index("ix_student_preview_audit_logs_action", table_name="student_preview_audit_logs")
    op.drop_index("ix_student_preview_audit_logs_student_id", table_name="student_preview_audit_logs")
    op.drop_index("ix_student_preview_audit_logs_staff_user_id", table_name="student_preview_audit_logs")
    op.drop_table("student_preview_audit_logs")

    op.drop_index("ix_student_preview_sessions_expires_at", table_name="student_preview_sessions")
    op.drop_index("ix_student_preview_sessions_student_id", table_name="student_preview_sessions")
    op.drop_index("ix_student_preview_sessions_staff_session_id", table_name="student_preview_sessions")
    op.drop_index("ix_student_preview_sessions_staff_user_id", table_name="student_preview_sessions")
    op.drop_index("ix_student_preview_sessions_token_hash", table_name="student_preview_sessions")
    op.drop_table("student_preview_sessions")

    op.drop_column("system_settings", "command_palette_max_results")
    op.drop_column("system_settings", "student_preview_ttl_minutes")

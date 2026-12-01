"""add_calendar_integrations

Revision ID: e4f5a6b7c8d9
Revises: d3e4f5a6b7c8
Create Date: 2026-12-01 14:35:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa


revision: str = "e4f5a6b7c8d9"
down_revision: Union[str, Sequence[str], None] = "d3e4f5a6b7c8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "calendar_integration_settings",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tutor_id", sa.Uuid(), nullable=False),
        sa.Column("auto_sync_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("background_sync_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("sync_interval_minutes", sa.Integer(), nullable=False, server_default="15"),
        sa.Column("next_sync_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("respect_external_busy", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("include_private_notes", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("public_base_url", sa.String(length=500), nullable=True),
        sa.Column("google_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("google_sync_direction", sa.String(length=16), nullable=False, server_default="two_way"),
        sa.Column("google_client_id", sa.String(length=512), nullable=True),
        sa.Column("google_client_secret_encrypted", sa.Text(), nullable=True),
        sa.Column("google_client_secret_mask", sa.String(length=64), nullable=True),
        sa.Column("google_access_token_encrypted", sa.Text(), nullable=True),
        sa.Column("google_refresh_token_encrypted", sa.Text(), nullable=True),
        sa.Column("google_refresh_token_mask", sa.String(length=64), nullable=True),
        sa.Column("google_token_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("google_account_email", sa.String(length=320), nullable=True),
        sa.Column("google_calendar_id", sa.String(length=512), nullable=False, server_default="primary"),
        sa.Column("google_calendar_name", sa.String(length=255), nullable=True),
        sa.Column("google_invite_students", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("google_delete_on_cancel", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("google_last_sync_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("google_last_sync_success", sa.Boolean(), nullable=True),
        sa.Column("google_last_sync_message", sa.String(length=500), nullable=True),
        sa.Column("notion_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("notion_sync_direction", sa.String(length=16), nullable=False, server_default="two_way"),
        sa.Column("notion_token_encrypted", sa.Text(), nullable=True),
        sa.Column("notion_token_mask", sa.String(length=64), nullable=True),
        sa.Column("notion_workspace_name", sa.String(length=255), nullable=True),
        sa.Column("notion_database_id", sa.String(length=128), nullable=True),
        sa.Column("notion_database_name", sa.String(length=255), nullable=True),
        sa.Column("notion_title_prop", sa.String(length=128), nullable=False, server_default="Name"),
        sa.Column("notion_date_prop", sa.String(length=128), nullable=False, server_default="Date"),
        sa.Column("notion_status_prop", sa.String(length=128), nullable=True, server_default="Status"),
        sa.Column("notion_type_prop", sa.String(length=128), nullable=True, server_default="Type"),
        sa.Column("notion_student_prop", sa.String(length=128), nullable=True, server_default="Student"),
        sa.Column("notion_url_prop", sa.String(length=128), nullable=True, server_default="Meeting Link"),
        sa.Column("notion_location_prop", sa.String(length=128), nullable=True, server_default="Location"),
        sa.Column("notion_archive_on_cancel", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("notion_last_sync_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("notion_last_sync_success", sa.Boolean(), nullable=True),
        sa.Column("notion_last_sync_message", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "google_sync_direction IN ('push', 'pull', 'two_way')",
            name=op.f("ck_calendar_integration_settings_google_sync_direction"),
        ),
        sa.CheckConstraint(
            "notion_sync_direction IN ('push', 'pull', 'two_way')",
            name=op.f("ck_calendar_integration_settings_notion_sync_direction"),
        ),
        sa.CheckConstraint(
            "sync_interval_minutes >= 5 AND sync_interval_minutes <= 1440",
            name=op.f("ck_calendar_integration_settings_sync_interval_minutes"),
        ),
        sa.ForeignKeyConstraint(
            ["tutor_id"],
            ["users.id"],
            name=op.f("fk_calendar_integration_settings_tutor_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_calendar_integration_settings")),
        sa.UniqueConstraint("tutor_id", name=op.f("uq_calendar_integration_settings_tutor_id")),
    )
    op.create_index(
        op.f("ix_calendar_integration_settings_tutor_id"),
        "calendar_integration_settings",
        ["tutor_id"],
        unique=True,
    )

    op.create_table(
        "calendar_meeting_sync_links",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("meeting_id", sa.Uuid(), nullable=False),
        sa.Column("tutor_id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(length=20), nullable=False),
        sa.Column("external_id", sa.String(length=512), nullable=False),
        sa.Column("external_container_id", sa.String(length=512), nullable=True),
        sa.Column("external_url", sa.String(length=1024), nullable=True),
        sa.Column("external_etag_or_updated", sa.String(length=255), nullable=True),
        sa.Column("sync_status", sa.String(length=24), nullable=False, server_default="SYNCED"),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "provider IN ('google', 'notion')",
            name=op.f("ck_calendar_meeting_sync_links_provider"),
        ),
        sa.ForeignKeyConstraint(
            ["meeting_id"],
            ["tutor_meetings.id"],
            name=op.f("fk_calendar_meeting_sync_links_meeting_id_tutor_meetings"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tutor_id"],
            ["users.id"],
            name=op.f("fk_calendar_meeting_sync_links_tutor_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_calendar_meeting_sync_links")),
        sa.UniqueConstraint(
            "meeting_id",
            "provider",
            name="uq_calendar_meeting_sync_links_meeting_provider",
        ),
        sa.UniqueConstraint(
            "tutor_id",
            "provider",
            "external_id",
            name="uq_calendar_meeting_sync_links_tutor_provider_ext",
        ),
    )
    op.create_index(
        op.f("ix_calendar_meeting_sync_links_meeting_id"),
        "calendar_meeting_sync_links",
        ["meeting_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_calendar_meeting_sync_links_tutor_id"),
        "calendar_meeting_sync_links",
        ["tutor_id"],
        unique=False,
    )

    op.create_table(
        "external_calendar_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tutor_id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(length=20), nullable=False),
        sa.Column("external_id", sa.String(length=512), nullable=False),
        sa.Column("external_container_id", sa.String(length=512), nullable=True),
        sa.Column("title", sa.String(length=500), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("start_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("is_all_day", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("status", sa.String(length=64), nullable=True),
        sa.Column("location", sa.String(length=500), nullable=True),
        sa.Column("external_url", sa.String(length=1024), nullable=True),
        sa.Column("remote_updated_at", sa.String(length=128), nullable=True),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "provider IN ('google', 'notion')",
            name=op.f("ck_external_calendar_events_provider"),
        ),
        sa.ForeignKeyConstraint(
            ["tutor_id"],
            ["users.id"],
            name=op.f("fk_external_calendar_events_tutor_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_external_calendar_events")),
        sa.UniqueConstraint(
            "tutor_id",
            "provider",
            "external_id",
            name="uq_external_calendar_events_tutor_provider_ext",
        ),
    )
    op.create_index(
        op.f("ix_external_calendar_events_tutor_id"),
        "external_calendar_events",
        ["tutor_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_external_calendar_events_start_time"),
        "external_calendar_events",
        ["start_time"],
        unique=False,
    )
    op.create_index(
        op.f("ix_external_calendar_events_end_time"),
        "external_calendar_events",
        ["end_time"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_external_calendar_events_end_time"), table_name="external_calendar_events")
    op.drop_index(op.f("ix_external_calendar_events_start_time"), table_name="external_calendar_events")
    op.drop_index(op.f("ix_external_calendar_events_tutor_id"), table_name="external_calendar_events")
    op.drop_table("external_calendar_events")

    op.drop_index(op.f("ix_calendar_meeting_sync_links_tutor_id"), table_name="calendar_meeting_sync_links")
    op.drop_index(op.f("ix_calendar_meeting_sync_links_meeting_id"), table_name="calendar_meeting_sync_links")
    op.drop_table("calendar_meeting_sync_links")

    op.drop_index(op.f("ix_calendar_integration_settings_tutor_id"), table_name="calendar_integration_settings")
    op.drop_table("calendar_integration_settings")

import enum
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Optional

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.timezone import now_utc
from app.models.base import Base

if TYPE_CHECKING:
    from app.models.meeting import TutorMeeting
    from app.models.user import User


class CalendarProvider(str, enum.Enum):
    GOOGLE = "google"
    NOTION = "notion"


class CalendarSyncDirection(str, enum.Enum):
    PUSH = "push"
    PULL = "pull"
    TWO_WAY = "two_way"


class CalendarIntegrationSettings(Base):
    """Per-tutor configuration and encrypted credentials for Google Calendar and Notion."""

    __tablename__ = "calendar_integration_settings"
    __table_args__ = (
        CheckConstraint(
            "google_sync_direction IN ('push', 'pull', 'two_way')",
            name="google_sync_direction",
        ),
        CheckConstraint(
            "notion_sync_direction IN ('push', 'pull', 'two_way')",
            name="notion_sync_direction",
        ),
        CheckConstraint(
            "sync_interval_minutes >= 5 AND sync_interval_minutes <= 1440",
            name="sync_interval_minutes",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        primary_key=True,
        default=uuid.uuid4,
    )
    tutor_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )

    # General sync behavior
    auto_sync_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    background_sync_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    sync_interval_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=15)
    next_sync_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    respect_external_busy: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    include_private_notes: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    public_base_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)

    # Google Calendar settings
    google_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    google_sync_direction: Mapped[str] = mapped_column(String(16), nullable=False, default="two_way")
    google_client_id: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    google_client_secret_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    google_client_secret_mask: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    google_access_token_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    google_refresh_token_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    google_refresh_token_mask: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    google_token_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    google_account_email: Mapped[Optional[str]] = mapped_column(String(320), nullable=True)
    google_calendar_id: Mapped[str] = mapped_column(String(512), nullable=False, default="primary")
    google_calendar_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    google_invite_students: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    google_delete_on_cancel: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    google_last_sync_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    google_last_sync_success: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    google_last_sync_message: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)

    # Notion settings
    notion_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    notion_sync_direction: Mapped[str] = mapped_column(String(16), nullable=False, default="two_way")
    notion_token_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    notion_token_mask: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    notion_workspace_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    notion_database_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    notion_database_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    notion_title_prop: Mapped[str] = mapped_column(String(128), nullable=False, default="Name")
    notion_date_prop: Mapped[str] = mapped_column(String(128), nullable=False, default="Date")
    notion_status_prop: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, default="Status")
    notion_type_prop: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, default="Type")
    notion_student_prop: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, default="Student")
    notion_url_prop: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, default="Meeting Link")
    notion_location_prop: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, default="Location")
    notion_archive_on_cancel: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    notion_last_sync_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    notion_last_sync_success: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    notion_last_sync_message: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=now_utc,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=now_utc,
        onupdate=now_utc,
    )

    tutor: Mapped["User"] = relationship("User", foreign_keys=[tutor_id])


class CalendarMeetingSyncLink(Base):
    """Maps a TutorMeeting to an external Google Calendar event or Notion database page."""

    __tablename__ = "calendar_meeting_sync_links"
    __table_args__ = (
        UniqueConstraint(
            "meeting_id",
            "provider",
            name="uq_calendar_meeting_sync_links_meeting_provider",
        ),
        UniqueConstraint(
            "tutor_id",
            "provider",
            "external_id",
            name="uq_calendar_meeting_sync_links_tutor_provider_ext",
        ),
        CheckConstraint("provider IN ('google', 'notion')", name="provider"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    meeting_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("tutor_meetings.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    tutor_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    external_id: Mapped[str] = mapped_column(String(512), nullable=False)
    external_container_id: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    external_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    external_etag_or_updated: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    sync_status: Mapped[str] = mapped_column(String(24), nullable=False, default="SYNCED")
    last_error: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    last_synced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )

    meeting: Mapped["TutorMeeting"] = relationship("TutorMeeting", back_populates="sync_links")


class ExternalCalendarEvent(Base):
    """Cached external events pulled from Google Calendar and Notion for calendar display & busy-slot checks."""

    __tablename__ = "external_calendar_events"
    __table_args__ = (
        UniqueConstraint(
            "tutor_id",
            "provider",
            "external_id",
            name="uq_external_calendar_events_tutor_provider_ext",
        ),
        CheckConstraint("provider IN ('google', 'notion')", name="provider"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    tutor_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    external_id: Mapped[str] = mapped_column(String(512), nullable=False)
    external_container_id: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    start_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    end_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    is_all_day: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    status: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    location: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    external_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    remote_updated_at: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    last_synced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )

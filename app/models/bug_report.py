"""SQLAlchemy models for unified manual and automatic bug reporting & error tracking."""
from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.timezone import now_utc
from app.models.base import Base

if TYPE_CHECKING:
    from app.models.user import User


class ErrorSource(str, enum.Enum):
    BACKEND_EXCEPTION = "backend_exception"
    HTTP_5XX = "http_5xx"
    FRONTEND_JS = "frontend_js"
    FRONTEND_PROMISE = "frontend_promise"
    HTMX_API = "htmx_api"
    WEBSOCKET = "websocket"
    BACKGROUND_TASK = "background_task"


class BugSeverity(str, enum.Enum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class ErrorGroupStatus(str, enum.Enum):
    OPEN = "open"
    INVESTIGATING = "investigating"
    RESOLVED = "resolved"
    IGNORED = "ignored"
    REGRESSED = "regressed"


class BugReportStatus(str, enum.Enum):
    OPEN = "open"
    IN_PROGRESS = "in_progress"
    NEEDS_INFO = "needs_info"
    RESOLVED = "resolved"
    CONFIRMED = "confirmed"
    CLOSED = "closed"
    IGNORED = "ignored"


DEFAULT_BUG_CATEGORIES: List[Dict[str, str]] = [
    {"key": "ui_bug", "label_fa": "مشکل ظاهری یا رابط کاربری", "label_en": "UI / Layout Issue"},
    {"key": "study_plan", "label_fa": "برنامه مطالعاتی و تکالیف", "label_en": "Study Plan & Tasks"},
    {"key": "exam_issue", "label_fa": "آزمون‌ها و کارنامه", "label_en": "Exams & Scores"},
    {"key": "chat_qa", "label_fa": "پیام‌ها و رفع اشکال", "label_en": "Messages & Q&A"},
    {"key": "billing_issue", "label_fa": "شهریه و پرداخت", "label_en": "Billing & Payments"},
    {"key": "performance", "label_fa": "کندی یا خطای بارگذاری", "label_en": "Performance & Loading"},
    {"key": "other", "label_fa": "سایر موارد", "label_en": "Other"},
]


def default_bug_categories() -> List[Dict[str, str]]:
    return [dict(item) for item in DEFAULT_BUG_CATEGORIES]


class BugReportingSettings(Base):
    """Owner-configurable singleton settings for bug reporting & error tracking."""

    __tablename__ = "bug_reporting_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_bug_settings_singleton"),
        CheckConstraint("retention_days >= 7 AND retention_days <= 365", name="ck_bug_settings_retention"),
        CheckConstraint(
            "max_occurrences_per_group >= 5 AND max_occurrences_per_group <= 500",
            name="ck_bug_settings_max_occ_group",
        ),
        CheckConstraint(
            "max_total_occurrences >= 100 AND max_total_occurrences <= 50000",
            name="ck_bug_settings_max_occ_total",
        ),
        CheckConstraint("sampling_rate >= 0.05 AND sampling_rate <= 1.0", name="ck_bug_settings_sampling"),
        CheckConstraint(
            "notify_min_severity IN ('critical', 'high', 'medium', 'low')",
            name="ck_bug_settings_min_sev",
        ),
        CheckConstraint(
            "notify_occurrence_threshold >= 1 AND notify_occurrence_threshold <= 100",
            name="ck_bug_settings_notify_thresh",
        ),
        CheckConstraint(
            "notify_cooldown_minutes >= 1 AND notify_cooldown_minutes <= 1440",
            name="ck_bug_settings_notify_cooldown",
        ),
        CheckConstraint(
            "manual_rate_limit_per_hour >= 1 AND manual_rate_limit_per_hour <= 60",
            name="ck_bug_settings_manual_rl",
        ),
        CheckConstraint(
            "auto_rate_limit_per_minute >= 5 AND auto_rate_limit_per_minute <= 300",
            name="ck_bug_settings_auto_rl",
        ),
        CheckConstraint(
            "max_attachment_size_mb >= 1 AND max_attachment_size_mb <= 15",
            name="ck_bug_settings_att_size",
        ),
        CheckConstraint(
            "max_attachments_per_report >= 1 AND max_attachments_per_report <= 5",
            name="ck_bug_settings_att_count",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False, default=1)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    manual_reporting_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    auto_backend_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    auto_frontend_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    auto_htmx_api_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    auto_websocket_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    auto_background_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")

    categories: Mapped[List[Dict[str, str]]] = mapped_column(
        JSON, nullable=False, default=default_bug_categories
    )

    retention_days: Mapped[int] = mapped_column(Integer, nullable=False, default=60, server_default="60")
    max_occurrences_per_group: Mapped[int] = mapped_column(Integer, nullable=False, default=50, server_default="50")
    max_total_occurrences: Mapped[int] = mapped_column(Integer, nullable=False, default=5000, server_default="5000")
    sampling_rate: Mapped[float] = mapped_column(Float, nullable=False, default=1.0, server_default="1.0")

    notify_in_app_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    notify_telegram_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    notify_min_severity: Mapped[str] = mapped_column(String(20), nullable=False, default="high", server_default="high")
    notify_occurrence_threshold: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    notify_cooldown_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=30, server_default="30")

    manual_rate_limit_per_hour: Mapped[int] = mapped_column(Integer, nullable=False, default=6, server_default="6")
    auto_rate_limit_per_minute: Mapped[int] = mapped_column(Integer, nullable=False, default=30, server_default="30")
    max_attachment_size_mb: Mapped[int] = mapped_column(Integer, nullable=False, default=5, server_default="5")
    max_attachments_per_report: Mapped[int] = mapped_column(Integer, nullable=False, default=3, server_default="3")

    last_cleanup_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )


class ErrorGroup(Base):
    """Deduplicated automatic error issue grouped by stable sanitized fingerprint."""

    __tablename__ = "error_groups"
    __table_args__ = (
        CheckConstraint(
            "severity IN ('critical', 'high', 'medium', 'low')",
            name="ck_error_groups_severity",
        ),
        CheckConstraint(
            "status IN ('open', 'investigating', 'resolved', 'ignored', 'regressed')",
            name="ck_error_groups_status",
        ),
        Index("ix_error_groups_status_severity_seen", "status", "severity", "last_seen_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    fingerprint: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    exception_type: Mapped[str] = mapped_column(String(160), nullable=False)
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    route_template: Mapped[str] = mapped_column(String(200), nullable=False, default="/", index=True)
    severity: Mapped[str] = mapped_column(String(20), nullable=False, default="high", index=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="open", index=True)

    merged_into_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("error_groups.id", ondelete="SET NULL"), nullable=True
    )
    assigned_to_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )

    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now_utc)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now_utc, index=True)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    resolved_release: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    regression_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    occurrence_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    affected_user_hashes: Mapped[List[str]] = mapped_column(JSON, nullable=False, default=list)
    affected_users_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    latest_release: Mapped[str] = mapped_column(String(64), nullable=False, default="0.1.0")
    latest_reference_id: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    last_notified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_notified_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now_utc)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )

    assigned_to: Mapped[Optional["User"]] = relationship("User", foreign_keys=[assigned_to_id])
    resolved_by: Mapped[Optional["User"]] = relationship("User", foreign_keys=[resolved_by_id])
    occurrences: Mapped[List["ErrorOccurrence"]] = relationship(
        "ErrorOccurrence",
        back_populates="group",
        cascade="all, delete-orphan",
        order_by="desc(ErrorOccurrence.occurred_at)",
    )
    comments: Mapped[List["BugReportComment"]] = relationship(
        "BugReportComment",
        back_populates="error_group",
        cascade="all, delete-orphan",
        order_by="asc(BugReportComment.created_at)",
    )


class ErrorOccurrence(Base):
    """Sanitized single occurrence belonging to an ErrorGroup."""

    __tablename__ = "error_occurrences"
    __table_args__ = (
        Index("ix_error_occurrences_group_time", "group_id", "occurred_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    reference_id: Mapped[str] = mapped_column(String(24), unique=True, nullable=False, index=True)
    group_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("error_groups.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    exception_type: Mapped[str] = mapped_column(String(160), nullable=False)
    route_template: Mapped[str] = mapped_column(String(200), nullable=False, default="/")
    http_method: Mapped[Optional[str]] = mapped_column(String(12), nullable=True)
    http_status: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    release_version: Mapped[str] = mapped_column(String(64), nullable=False, default="0.1.0")
    user_pseudo_hash: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, index=True)
    user_role_label: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    stack_frames_json: Mapped[List[Dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    context_json: Mapped[Dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now_utc, index=True)

    group: Mapped["ErrorGroup"] = relationship("ErrorGroup", back_populates="occurrences")


class BugReport(Base):
    """User-submitted manual bug report."""

    __tablename__ = "bug_reports"
    __table_args__ = (
        CheckConstraint(
            "severity IN ('critical', 'high', 'medium', 'low')",
            name="ck_bug_reports_severity",
        ),
        CheckConstraint(
            "status IN ('open', 'in_progress', 'needs_info', 'resolved', 'confirmed', 'closed', 'ignored')",
            name="ck_bug_reports_status",
        ),
        Index("ix_bug_reports_status_created", "status", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    reference_id: Mapped[str] = mapped_column(String(24), unique=True, nullable=False, index=True)
    reporter_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    reporter_role_label: Mapped[str] = mapped_column(String(20), nullable=False, default="STUDENT")
    category: Mapped[str] = mapped_column(String(40), nullable=False, default="other", index=True)
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    reproduction_steps: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    severity: Mapped[str] = mapped_column(String(20), nullable=False, default="medium", index=True)
    status: Mapped[str] = mapped_column(String(28), nullable=False, default="open", index=True)

    assigned_to_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    linked_error_group_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("error_groups.id", ondelete="SET NULL"), nullable=True, index=True
    )
    linked_error_reference_id: Mapped[Optional[str]] = mapped_column(String(24), nullable=True, index=True)
    context_json: Mapped[Dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)

    reporter_confirmed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now_utc, index=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )

    reporter: Mapped["User"] = relationship("User", foreign_keys=[reporter_id])
    assigned_to: Mapped[Optional["User"]] = relationship("User", foreign_keys=[assigned_to_id])
    resolved_by: Mapped[Optional["User"]] = relationship("User", foreign_keys=[resolved_by_id])
    linked_error_group: Mapped[Optional["ErrorGroup"]] = relationship("ErrorGroup", foreign_keys=[linked_error_group_id])
    attachments: Mapped[List["BugReportAttachment"]] = relationship(
        "BugReportAttachment",
        back_populates="report",
        cascade="all, delete-orphan",
        order_by="asc(BugReportAttachment.created_at)",
    )
    comments: Mapped[List["BugReportComment"]] = relationship(
        "BugReportComment",
        back_populates="report",
        cascade="all, delete-orphan",
        order_by="asc(BugReportComment.created_at)",
    )


class BugReportAttachment(Base):
    """Sanitized raster screenshot attachment on a manual bug report."""

    __tablename__ = "bug_report_attachments"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    report_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("bug_reports.id", ondelete="CASCADE"), nullable=False, index=True
    )
    storage_path: Mapped[str] = mapped_column(String(500), nullable=False)
    original_name: Mapped[str] = mapped_column(String(255), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(80), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now_utc)

    report: Mapped["BugReport"] = relationship("BugReport", back_populates="attachments")


class BugReportComment(Base):
    """Comment on either a BugReport (public or internal) or an ErrorGroup (internal)."""

    __tablename__ = "bug_report_comments"
    __table_args__ = (
        CheckConstraint(
            "(CASE WHEN report_id IS NOT NULL THEN 1 ELSE 0 END + "
            "CASE WHEN error_group_id IS NOT NULL THEN 1 ELSE 0 END) = 1",
            name="ck_bug_comments_exactly_one_target",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    report_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("bug_reports.id", ondelete="CASCADE"), nullable=True, index=True
    )
    error_group_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("error_groups.id", ondelete="CASCADE"), nullable=True, index=True
    )
    author_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    author_role_label: Mapped[str] = mapped_column(String(24), nullable=False, default="DEVELOPER")
    is_internal: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    body: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now_utc, index=True)

    report: Mapped[Optional["BugReport"]] = relationship("BugReport", back_populates="comments")
    error_group: Mapped[Optional["ErrorGroup"]] = relationship("ErrorGroup", back_populates="comments")
    author: Mapped[Optional["User"]] = relationship("User", foreign_keys=[author_id])


class BugAuditLog(Base):
    """Audit log for developer triage actions, merges, regressions, and config changes."""

    __tablename__ = "bug_audit_logs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    actor_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    action: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    target_type: Mapped[str] = mapped_column(String(32), nullable=False)
    target_id: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    details_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    ip_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now_utc, index=True)

    actor: Mapped[Optional["User"]] = relationship("User", foreign_keys=[actor_id])

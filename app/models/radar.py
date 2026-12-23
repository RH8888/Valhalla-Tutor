"""SQLAlchemy models for the Smart Student Radar & configurable monitoring system."""
from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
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
    from app.models.subject import Subject
    from app.models.track import AcademicTrack
    from app.models.user import User


class RadarCategory(str, enum.Enum):
    ATTENTION = "attention"
    WARNING = "warning"
    REMINDER = "reminder"
    POSITIVE = "positive"


class RadarPriority(str, enum.Enum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    POSITIVE = "positive"


class RadarAlertStatus(str, enum.Enum):
    OPEN = "open"
    REVIEWED = "reviewed"
    SNOOZED = "snoozed"
    RESOLVED = "resolved"
    AUTO_RESOLVED = "auto_resolved"
    DISMISSED = "dismissed"


class RadarSettings(Base):
    __tablename__ = "radar_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_radar_settings_singleton"),
        CheckConstraint(
            "evaluation_interval_minutes >= 5 AND evaluation_interval_minutes <= 1440",
            name="ck_radar_settings_interval_range",
        ),
        CheckConstraint(
            "new_student_grace_days >= 0 AND new_student_grace_days <= 60",
            name="ck_radar_settings_grace_days",
        ),
        CheckConstraint(
            "briefing_hour_local >= 0 AND briefing_hour_local <= 23",
            name="ck_radar_settings_briefing_hour",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False, default=1)
    radar_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    evaluation_interval_minutes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=30, server_default="30"
    )
    default_rest_weekdays: Mapped[List[int]] = mapped_column(
        JSON, nullable=False, default=lambda: [4]
    )
    new_student_grace_days: Mapped[int] = mapped_column(
        Integer, nullable=False, default=3, server_default="3"
    )
    daily_briefing_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    briefing_hour_local: Mapped[int] = mapped_column(
        Integer, nullable=False, default=8, server_default="8"
    )
    external_notifications_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    in_app_notifications_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    last_evaluated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_briefing_date_local: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )


class RadarRuleConfig(Base):
    __tablename__ = "radar_rule_configs"
    __table_args__ = (
        CheckConstraint(
            "category IN ('attention', 'warning', 'reminder', 'positive')",
            name="ck_radar_rule_configs_category",
        ),
        CheckConstraint(
            "priority IN ('critical', 'high', 'medium', 'low', 'positive')",
            name="ck_radar_rule_configs_priority",
        ),
        CheckConstraint(
            "evaluation_period_days >= 1 AND evaluation_period_days <= 365",
            name="ck_radar_rule_configs_period_days",
        ),
        CheckConstraint(
            "min_observations >= 0 AND min_observations <= 100",
            name="ck_radar_rule_configs_min_obs",
        ),
        CheckConstraint(
            "repeat_interval_hours >= 1 AND repeat_interval_hours <= 720",
            name="ck_radar_rule_configs_repeat_hours",
        ),
        CheckConstraint(
            "cooldown_hours >= 0 AND cooldown_hours <= 720",
            name="ck_radar_rule_configs_cooldown_hours",
        ),
    )

    rule_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    category: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    is_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    threshold_value: Mapped[float] = mapped_column(Float, nullable=False)
    threshold_unit: Mapped[str] = mapped_column(String(24), nullable=False)
    evaluation_period_days: Mapped[int] = mapped_column(Integer, nullable=False, default=7)
    priority: Mapped[str] = mapped_column(String(20), nullable=False, default="medium")
    min_observations: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    notify_in_app: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    notify_external: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    repeat_interval_hours: Mapped[int] = mapped_column(
        Integer, nullable=False, default=24, server_default="24"
    )
    cooldown_hours: Mapped[int] = mapped_column(
        Integer, nullable=False, default=48, server_default="48"
    )
    respect_rest_days: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    applicable_grades: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)
    applicable_track_ids: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)
    excluded_student_ids: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)
    updated_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )

    overrides: Mapped[List["RadarRuleOverride"]] = relationship(
        "RadarRuleOverride",
        back_populates="rule",
        cascade="all, delete-orphan",
    )


class RadarRuleOverride(Base):
    __tablename__ = "radar_rule_overrides"
    __table_args__ = (
        CheckConstraint(
            "scope_type IN ('student', 'group')",
            name="ck_radar_rule_overrides_scope_type",
        ),
        CheckConstraint(
            "priority IS NULL OR priority IN ('critical', 'high', 'medium', 'low', 'positive')",
            name="ck_radar_rule_overrides_priority",
        ),
        Index("ix_radar_overrides_rule_scope", "rule_key", "scope_type"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    rule_key: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("radar_rule_configs.rule_key", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    scope_type: Mapped[str] = mapped_column(String(20), nullable=False)
    student_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    grade: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    academic_track_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("academic_tracks.id", ondelete="CASCADE"), nullable=True
    )
    is_enabled: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    threshold_value: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    evaluation_period_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    priority: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    min_observations: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    cooldown_hours: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    respect_rest_days: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    note: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )

    rule: Mapped["RadarRuleConfig"] = relationship("RadarRuleConfig", back_populates="overrides")
    student: Mapped[Optional["User"]] = relationship("User", foreign_keys=[student_id])
    academic_track: Mapped[Optional["AcademicTrack"]] = relationship(
        "AcademicTrack", foreign_keys=[academic_track_id]
    )


class RadarStudentAbsence(Base):
    __tablename__ = "radar_student_absences"
    __table_args__ = (
        CheckConstraint("end_date >= start_date", name="ck_radar_absences_date_range"),
        Index("ix_radar_absences_student_dates", "student_id", "start_date", "end_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    student_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )

    student: Mapped["User"] = relationship("User", foreign_keys=[student_id])


class RadarAlert(Base):
    __tablename__ = "radar_alerts"
    __table_args__ = (
        CheckConstraint(
            "category IN ('attention', 'warning', 'reminder', 'positive')",
            name="ck_radar_alerts_category",
        ),
        CheckConstraint(
            "priority IN ('critical', 'high', 'medium', 'low', 'positive')",
            name="ck_radar_alerts_priority",
        ),
        CheckConstraint(
            "status IN ('open', 'reviewed', 'snoozed', 'resolved', 'auto_resolved', 'dismissed')",
            name="ck_radar_alerts_status",
        ),
        Index("ix_radar_alerts_status_priority", "status", "priority"),
        Index("ix_radar_alerts_student_status", "student_id", "status"),
        Index("ix_radar_alerts_dedup_status", "dedup_key", "status"),
        Index("ix_radar_alerts_assigned_due", "assigned_staff_id", "followup_due_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    student_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    rule_key: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("radar_rule_configs.rule_key", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    dedup_key: Mapped[str] = mapped_column(String(160), nullable=False, index=True)
    subject_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("subjects.id", ondelete="SET NULL"), nullable=True
    )
    category: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    priority: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=RadarAlertStatus.OPEN.value,
        server_default="open",
        index=True,
    )
    observed_value: Mapped[float] = mapped_column(Float, nullable=False)
    observed_display: Mapped[str] = mapped_column(String(120), nullable=False)
    threshold_value: Mapped[float] = mapped_column(Float, nullable=False)
    threshold_unit: Mapped[str] = mapped_column(String(24), nullable=False)
    reason_fa: Mapped[str] = mapped_column(String(400), nullable=False)
    reason_en: Mapped[str] = mapped_column(String(400), nullable=False)
    evidence_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)

    assigned_staff_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    followup_due_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    snoozed_until: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    first_detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )
    last_detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )
    last_notified_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    occurrence_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    resolved_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    resolved_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    resolution_note: Mapped[Optional[str]] = mapped_column(String(400), nullable=True)
    is_improved_resolution: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )

    student: Mapped["User"] = relationship("User", foreign_keys=[student_id])
    subject: Mapped[Optional["Subject"]] = relationship("Subject", foreign_keys=[subject_id])
    assigned_staff: Mapped[Optional["User"]] = relationship("User", foreign_keys=[assigned_staff_id])
    resolved_by: Mapped[Optional["User"]] = relationship("User", foreign_keys=[resolved_by_id])
    followups: Mapped[List["RadarFollowup"]] = relationship(
        "RadarFollowup",
        back_populates="alert",
        order_by="desc(RadarFollowup.created_at)",
    )


class RadarFollowup(Base):
    __tablename__ = "radar_followups"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    alert_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("radar_alerts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    student_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    author_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    action_type: Mapped[str] = mapped_column(String(30), nullable=False, default="note")
    note: Mapped[str] = mapped_column(Text, nullable=False)
    reminder_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    is_reminder_done: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )

    alert: Mapped[Optional["RadarAlert"]] = relationship("RadarAlert", back_populates="followups")
    student: Mapped["User"] = relationship("User", foreign_keys=[student_id])
    author: Mapped["User"] = relationship("User", foreign_keys=[author_id])


class RadarAuditLog(Base):
    __tablename__ = "radar_audit_logs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    actor_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    action: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    target_type: Mapped[str] = mapped_column(String(40), nullable=False)
    target_id: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    details_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    ip_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, index=True
    )

    actor: Mapped[Optional["User"]] = relationship("User", foreign_keys=[actor_id])

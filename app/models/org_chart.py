"""SQLAlchemy models for the interactive Visual Organization Chart & org management workspace.

Design invariant:
    Organizational structure (departments, positions, reporting manager lines, memberships,
    and temporary delegations) is strictly independent of RBAC permissions, access scopes,
    and authoritative staff/student/teacher assignments. Authoritative records live in
    `users`, `staff_user_roles`, `staff_access_scopes`, `staff_student_assignments`,
    `teacher_profiles`, `teacher_subject_assignments`, and `teacher_student_assignments`.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    JSON,
    String,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.timezone import now_utc
from app.models.base import Base


class OrgSettings(Base):
    """Singleton defaults, workload thresholds, and display settings for the org chart."""

    __tablename__ = "org_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_org_settings_singleton"),
        CheckConstraint(
            "advisor_student_warn_threshold >= 1 AND advisor_student_overload_threshold >= advisor_student_warn_threshold",
            name="ck_org_settings_advisor_thresholds",
        ),
        CheckConstraint(
            "teacher_open_qa_warn_threshold >= 1 AND teacher_open_qa_overload_threshold >= teacher_open_qa_warn_threshold",
            name="ck_org_settings_teacher_thresholds",
        ),
        CheckConstraint(
            "max_direct_reports_warn >= 1",
            name="ck_org_settings_max_reports",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False, default=1)
    default_view_mode: Mapped[str] = mapped_column(
        String(32), nullable=False, default="hierarchy", server_default="hierarchy"
    )
    default_layout: Mapped[str] = mapped_column(
        String(24), nullable=False, default="canvas", server_default="canvas"
    )
    advisor_student_warn_threshold: Mapped[int] = mapped_column(
        Integer, nullable=False, default=20, server_default="20"
    )
    advisor_student_overload_threshold: Mapped[int] = mapped_column(
        Integer, nullable=False, default=30, server_default="30"
    )
    teacher_open_qa_warn_threshold: Mapped[int] = mapped_column(
        Integer, nullable=False, default=10, server_default="10"
    )
    teacher_open_qa_overload_threshold: Mapped[int] = mapped_column(
        Integer, nullable=False, default=20, server_default="20"
    )
    max_direct_reports_warn: Mapped[int] = mapped_column(
        Integer, nullable=False, default=8, server_default="8"
    )
    show_archived_by_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    show_student_counts_on_cards: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    show_workload_bars_on_cards: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    compact_cards: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    structure_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    updated_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )


class OrgDepartment(Base):
    """Customizable organizational department with optional nested subdepartment parent."""

    __tablename__ = "org_departments"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    name_en: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    slug: Mapped[str] = mapped_column(String(80), unique=True, nullable=False, index=True)
    code: Mapped[Optional[str]] = mapped_column(String(24), nullable=True)
    color: Mapped[str] = mapped_column(
        String(24), nullable=False, default="#6366f1", server_default="#6366f1"
    )
    icon: Mapped[str] = mapped_column(
        String(16), nullable=False, default="🏢", server_default="🏢"
    )
    description: Mapped[str] = mapped_column(
        String(500), nullable=False, default="", server_default=""
    )
    parent_department_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("org_departments.id", ondelete="SET NULL"), nullable=True, index=True
    )
    head_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    sort_order: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    is_archived: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false", index=True
    )
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )


class OrgPosition(Base):
    """Named organizational position/seat within a department (supports vacancy detection)."""

    __tablename__ = "org_positions"
    __table_args__ = (
        CheckConstraint("target_headcount >= 0", name="ck_org_positions_headcount_nonneg"),
        CheckConstraint(
            "max_student_capacity IS NULL OR max_student_capacity >= 0",
            name="ck_org_positions_capacity_nonneg",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    title_en: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    department_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("org_departments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    reports_to_position_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("org_positions.id", ondelete="SET NULL"), nullable=True, index=True
    )
    is_management: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    target_headcount: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    max_student_capacity: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    sort_order: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    is_archived: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false", index=True
    )
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )


class OrgStaffProfile(Base):
    """Per-staff organizational metadata anchored to the authoritative `users` record."""

    __tablename__ = "org_staff_profiles"
    __table_args__ = (
        CheckConstraint(
            "employment_status IN ('active', 'on_leave', 'acting', 'external')",
            name="ck_org_staff_profiles_status",
        ),
        CheckConstraint(
            "max_student_capacity IS NULL OR max_student_capacity >= 0",
            name="ck_org_staff_profiles_capacity_nonneg",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    manager_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    primary_department_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("org_departments.id", ondelete="SET NULL"), nullable=True, index=True
    )
    job_title: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    job_title_en: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    employment_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="active", server_default="active"
    )
    max_student_capacity: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    sort_order: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    notes: Mapped[Optional[str]] = mapped_column(String(600), nullable=True)
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )


class OrgMembership(Base):
    """Multi-department, multi-position, and multi-responsibility link for a staff member."""

    __tablename__ = "org_memberships"
    __table_args__ = (
        CheckConstraint(
            "allocation_pct >= 0 AND allocation_pct <= 200",
            name="ck_org_memberships_allocation_range",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    department_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("org_departments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    position_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("org_positions.id", ondelete="SET NULL"), nullable=True, index=True
    )
    responsibility_label: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    allocation_pct: Mapped[int] = mapped_column(
        Integer, nullable=False, default=100, server_default="100"
    )
    is_primary: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )


class OrgDelegation(Base):
    """Temporary organizational responsibility delegation with automatic expiration.

    Security invariant: Delegations NEVER grant RBAC permissions, access scopes,
    or student visibility.
    """

    __tablename__ = "org_delegations"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'revoked', 'expired')",
            name="ck_org_delegations_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    delegator_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    delegate_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    department_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("org_departments.id", ondelete="SET NULL"), nullable=True, index=True
    )
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    reason: Mapped[Optional[str]] = mapped_column(String(400), nullable=True)
    starts_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="active", server_default="active", index=True
    )
    created_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    revoked_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    revoked_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )


class OrgAuditLog(Base):
    """Immutable audit log for all organizational structure and delegation changes."""

    __tablename__ = "org_audit_logs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    actor_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    action: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    target_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    summary: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    before_json: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    after_json: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    ip_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, index=True
    )

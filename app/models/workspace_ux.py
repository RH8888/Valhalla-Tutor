"""Models for read-only View as Student preview sessions, audit logs, and Command Palette state."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Dict, Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    JSON,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.timezone import now_utc
from app.models.base import Base


class StudentPreviewSession(Base):
    """Per-tab, read-only, expiring student preview token bound to a staff UserSession."""

    __tablename__ = "student_preview_sessions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    staff_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    staff_session_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("user_sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    student_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    return_url: Mapped[str] = mapped_column(String(500), nullable=False, default="/tutor/students")
    viewport: Mapped[str] = mapped_column(String(16), nullable=False, default="desktop")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now_utc)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    is_revoked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    ip_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    staff_user: Mapped["User"] = relationship("User", foreign_keys=[staff_user_id])
    student: Mapped["User"] = relationship("User", foreign_keys=[student_id])


class StudentPreviewAuditLog(Base):
    """Security audit trail for View as Student lifecycle and blocked actions."""

    __tablename__ = "student_preview_audit_logs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    preview_session_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("student_preview_sessions.id", ondelete="SET NULL"), nullable=True
    )
    staff_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    student_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    action: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    path: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    method: Mapped[Optional[str]] = mapped_column(String(12), nullable=True)
    details_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    ip_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, index=True
    )

    staff_user: Mapped[Optional["User"]] = relationship("User", foreign_keys=[staff_user_id])
    student: Mapped[Optional["User"]] = relationship("User", foreign_keys=[student_id])


class CommandPaletteItem(Base):
    """Per-user recent, frequent, and favorite Command Palette entries."""

    __tablename__ = "command_palette_items"
    __table_args__ = (
        UniqueConstraint("user_id", "item_key", name="uq_cmd_palette_user_item"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    item_key: Mapped[str] = mapped_column(String(160), nullable=False)
    item_type: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(String(180), nullable=False)
    subtitle: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    url: Mapped[str] = mapped_column(String(400), nullable=False)
    icon: Mapped[str] = mapped_column(String(16), nullable=False, default="⚡")
    is_favorite: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    use_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    last_used_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, index=True
    )

    user: Mapped["User"] = relationship("User", foreign_keys=[user_id])

import enum
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any, List, Optional
from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, JSON, String, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.timezone import now_utc
from app.models.base import Base
from app.models.track import student_custom_subjects

if TYPE_CHECKING:
    from app.models.session import UserSession
    from app.models.track import AcademicTrack
    from app.models.subject import Subject


class UserRole(str, enum.Enum):
    TUTOR = "TUTOR"
    STUDENT = "STUDENT"


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        Index(
            "uq_users_single_owner",
            "is_owner",
            unique=True,
            postgresql_where=text("is_owner IS TRUE"),
            sqlite_where=text("is_owner = 1"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        primary_key=True,
        default=uuid.uuid4,
    )
    username: Mapped[str] = mapped_column(
        String(50),
        unique=True,
        nullable=False,
        index=True,
    )
    email: Mapped[Optional[str]] = mapped_column(
        String(255),
        unique=True,
        nullable=True,
    )
    hashed_password: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
    )
    role: Mapped[UserRole] = mapped_column(
        String(20),
        nullable=False,
        index=True,
        default=UserRole.STUDENT,
    )
    full_name: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
    )
    timezone: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default="Asia/Tehran",
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
    )
    is_owner: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
        index=True,
    )
    rbac_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default="1",
    )
    academic_track_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid,
        ForeignKey("academic_tracks.id", ondelete="SET NULL"),
        nullable=True,
    )
    is_subjects_customized: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
    )
    grade: Mapped[Optional[str]] = mapped_column(
        String(20),
        nullable=True,
        index=True,
    )
    totp_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
    )
    totp_secret_encrypted: Mapped[Optional[str]] = mapped_column(
        String(512),
        nullable=True,
    )
    totp_pending_secret_encrypted: Mapped[Optional[str]] = mapped_column(
        String(512),
        nullable=True,
    )
    totp_recovery_codes_hash: Mapped[Optional[str]] = mapped_column(
        String(2048),
        nullable=True,
    )
    ui_preferences: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSON,
        nullable=True,
    )
    billing_mode: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="default",
        server_default="default",
    )
    custom_tuition_amount: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        nullable=True,
    )
    custom_due_days: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
    )
    telegram_chat_id: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        unique=True,
        nullable=True,
        index=True,
    )
    telegram_username: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
    )
    telegram_linked_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    telegram_link_token: Mapped[Optional[str]] = mapped_column(
        String(128),
        unique=True,
        nullable=True,
        index=True,
    )
    telegram_link_token_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    tg_notify_billing: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default="true",
    )
    tg_notify_academic: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default="true",
    )
    tg_notify_messages: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default="true",
    )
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

    sessions: Mapped[List["UserSession"]] = relationship(
        "UserSession",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    academic_track: Mapped[Optional["AcademicTrack"]] = relationship(
        "AcademicTrack",
        foreign_keys=[academic_track_id],
    )
    custom_subjects: Mapped[List["Subject"]] = relationship(
        "Subject",
        secondary=student_custom_subjects,
        order_by="Subject.name",
    )


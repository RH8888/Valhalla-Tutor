"""SQLAlchemy models for subject-based teachers, academic Q&A threads, and in-app notifications."""
from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any, List, Optional

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.timezone import now_utc
from app.models.base import Base

if TYPE_CHECKING:
    from app.models.book import Book, BookChapter
    from app.models.plan import PlanAssignment
    from app.models.practice_exam import PracticeExam
    from app.models.subject import Subject
    from app.models.user import User


class TeacherStudentScopeMode(str, enum.Enum):
    ALL_ELIGIBLE = "all_eligible"
    ASSIGNED_ONLY = "assigned_only"


class QaQuestionStatus(str, enum.Enum):
    PENDING_ASSIGNMENT = "pending_assignment"
    NEW = "new"
    IN_PROGRESS = "in_progress"
    WAITING_STUDENT = "waiting_student"
    ANSWERED = "answered"
    RESOLVED = "resolved"
    CLOSED = "closed"


class TeacherProfile(Base):
    __tablename__ = "teacher_profiles"
    __table_args__ = (
        CheckConstraint(
            "student_scope_mode IN ('all_eligible', 'assigned_only')",
            name="ck_teacher_profiles_student_scope_mode",
        ),
        CheckConstraint(
            "daily_capacity IS NULL OR daily_capacity >= 1",
            name="ck_teacher_profiles_daily_capacity_positive",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    bio: Mapped[Optional[str]] = mapped_column(String(1000), nullable=True)
    avatar_path: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    avatar_mime: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    student_scope_mode: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=TeacherStudentScopeMode.ALL_ELIGIBLE.value,
        server_default="all_eligible",
    )
    is_available: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true", index=True
    )
    daily_capacity: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )

    user: Mapped["User"] = relationship("User", foreign_keys=[user_id])


class TeacherSubjectAssignment(Base):
    __tablename__ = "teacher_subject_assignments"
    __table_args__ = (
        UniqueConstraint("teacher_user_id", "subject_id", name="uq_teacher_subject_assignment"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    teacher_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    subject_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("subjects.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    allowed_grades: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)
    allowed_track_ids: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )

    teacher: Mapped["User"] = relationship("User", foreign_keys=[teacher_user_id])
    subject: Mapped["Subject"] = relationship("Subject", foreign_keys=[subject_id])


class TeacherStudentAssignment(Base):
    __tablename__ = "teacher_student_assignments"
    __table_args__ = (
        UniqueConstraint("teacher_user_id", "student_id", name="uq_teacher_student_assignment"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    teacher_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    student_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    assigned_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )

    teacher: Mapped["User"] = relationship("User", foreign_keys=[teacher_user_id])
    student: Mapped["User"] = relationship("User", foreign_keys=[student_id])


class QaSettings(Base):
    __tablename__ = "qa_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_qa_settings_singleton"),
        CheckConstraint(
            "daily_question_limit_per_student >= 1 AND daily_question_limit_per_student <= 100",
            name="ck_qa_settings_daily_limit",
        ),
        CheckConstraint(
            "max_open_questions_per_student >= 1 AND max_open_questions_per_student <= 100",
            name="ck_qa_settings_max_open",
        ),
        CheckConstraint(
            "max_attachment_size_mb >= 1 AND max_attachment_size_mb <= 25",
            name="ck_qa_settings_max_att_mb",
        ),
        CheckConstraint(
            "expected_response_hours >= 1 AND expected_response_hours <= 336",
            name="ck_qa_settings_sla_hours",
        ),
        CheckConstraint(
            "reopen_window_days >= 0 AND reopen_window_days <= 365",
            name="ck_qa_settings_reopen_days",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False, default=1)
    qa_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    daily_question_limit_per_student: Mapped[int] = mapped_column(
        Integer, nullable=False, default=5, server_default="5"
    )
    max_open_questions_per_student: Mapped[int] = mapped_column(
        Integer, nullable=False, default=5, server_default="5"
    )
    max_attachment_size_mb: Mapped[int] = mapped_column(
        Integer, nullable=False, default=10, server_default="10"
    )
    allowed_attachment_types: Mapped[List[str]] = mapped_column(
        JSON, nullable=False, default=lambda: ["image", "pdf", "voice"]
    )
    auto_assignment_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    expected_response_hours: Mapped[int] = mapped_column(
        Integer, nullable=False, default=24, server_default="24"
    )
    allow_student_reopen: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    reopen_window_days: Mapped[int] = mapped_column(
        Integer, nullable=False, default=7, server_default="7"
    )
    ratings_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    disabled_subject_ids: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )


class QaQuestion(Base):
    __tablename__ = "qa_questions"
    __table_args__ = (
        CheckConstraint(
            "rating IS NULL OR (rating >= 1 AND rating <= 5)",
            name="ck_qa_questions_rating_range",
        ),
        Index("ix_qa_questions_teacher_status", "assigned_teacher_id", "status"),
        Index("ix_qa_questions_student_status", "student_id", "status"),
        Index("ix_qa_questions_subject_status", "subject_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    student_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    subject_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("subjects.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    assigned_teacher_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    assignment_mode: Mapped[str] = mapped_column(
        String(20), nullable=False, default="auto", server_default="auto"
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default=QaQuestionStatus.NEW.value,
        server_default="new",
        index=True,
    )
    reference_type: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    reference_assignment_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("plan_assignments.id", ondelete="SET NULL"), nullable=True
    )
    reference_book_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("books.id", ondelete="SET NULL"), nullable=True
    )
    reference_chapter_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("book_chapters.id", ondelete="SET NULL"), nullable=True
    )
    reference_practice_exam_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("practice_exams.id", ondelete="SET NULL"), nullable=True
    )
    reference_question_number: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    reference_label_snapshot: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    student_unread_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    teacher_unread_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    first_assigned_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    first_response_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_message_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, index=True
    )
    resolved_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    closed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    overdue_notified_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    reopened_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    rating: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    rating_comment: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    rated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )

    student: Mapped["User"] = relationship("User", foreign_keys=[student_id])
    assigned_teacher: Mapped[Optional["User"]] = relationship(
        "User", foreign_keys=[assigned_teacher_id]
    )
    subject: Mapped["Subject"] = relationship("Subject", foreign_keys=[subject_id])
    messages: Mapped[List["QaMessage"]] = relationship(
        "QaMessage",
        back_populates="question",
        cascade="all, delete-orphan",
        order_by="QaMessage.created_at.asc()",
    )
    audit_logs: Mapped[List["QaAuditLog"]] = relationship(
        "QaAuditLog",
        back_populates="question",
        cascade="all, delete-orphan",
        order_by="QaAuditLog.created_at.desc()",
    )


class QaMessage(Base):
    __tablename__ = "qa_messages"
    __table_args__ = (
        Index("ix_qa_messages_question_created", "question_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    question_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("qa_questions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    sender_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    sender_role_label: Mapped[str] = mapped_column(String(20), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_clarification_request: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    is_hidden_by_moderation: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    moderation_reason: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    moderated_by_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    moderated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    edited_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, index=True
    )

    question: Mapped["QaQuestion"] = relationship("QaQuestion", back_populates="messages")
    sender: Mapped[Optional["User"]] = relationship("User", foreign_keys=[sender_id])
    attachments: Mapped[List["QaAttachment"]] = relationship(
        "QaAttachment",
        back_populates="message",
        cascade="all, delete-orphan",
        order_by="QaAttachment.created_at.asc()",
    )


class QaAttachment(Base):
    __tablename__ = "qa_attachments"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    message_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("qa_messages.id", ondelete="CASCADE"), nullable=False, index=True
    )
    question_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("qa_questions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    storage_path: Mapped[str] = mapped_column(String(500), nullable=False)
    original_name: Mapped[str] = mapped_column(String(255), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(120), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    attachment_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    voice_duration_seconds: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )

    message: Mapped["QaMessage"] = relationship("QaMessage", back_populates="attachments")


class QaBookmark(Base):
    __tablename__ = "qa_bookmarks"

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    question_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("qa_questions.id", ondelete="CASCADE"), primary_key=True
    )
    note: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )


class QaAnswerTemplate(Base):
    __tablename__ = "qa_answer_templates"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    teacher_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    subject_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("subjects.id", ondelete="SET NULL"), nullable=True
    )
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )

    subject: Mapped[Optional["Subject"]] = relationship("Subject", foreign_keys=[subject_id])


class QaAuditLog(Base):
    __tablename__ = "qa_audit_logs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    question_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("qa_questions.id", ondelete="CASCADE"), nullable=True, index=True
    )
    actor_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    action: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    details: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, index=True
    )

    question: Mapped[Optional["QaQuestion"]] = relationship("QaQuestion", back_populates="audit_logs")
    actor: Mapped[Optional["User"]] = relationship("User", foreign_keys=[actor_id])


class InAppNotification(Base):
    __tablename__ = "in_app_notifications"
    __table_args__ = (
        Index(
            "ix_in_app_notifications_user_read_created",
            "user_id",
            "is_read",
            "created_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    category: Mapped[str] = mapped_column(
        String(40), nullable=False, default="qa", server_default="qa", index=True
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(180), nullable=False)
    body: Mapped[str] = mapped_column(String(500), nullable=False, default="", server_default="")
    link_url: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    is_read: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false", index=True
    )
    read_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, index=True
    )

    user: Mapped["User"] = relationship("User", foreign_keys=[user_id])

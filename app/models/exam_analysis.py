import uuid
from datetime import datetime
from typing import List, Optional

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
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func

from app.models.base import Base


class ExamQuestionAnalysis(Base):
    """Per-question student mistake analysis across practice, external, and historical exams."""

    __tablename__ = "exam_question_analyses"

    __table_args__ = (
        CheckConstraint(
            "(CASE WHEN practice_attempt_id IS NOT NULL THEN 1 ELSE 0 END + "
            "CASE WHEN exam_result_id IS NOT NULL THEN 1 ELSE 0 END + "
            "CASE WHEN historical_exam_result_id IS NOT NULL THEN 1 ELSE 0 END) = 1",
            name="exactly_one_source",
        ),
        CheckConstraint(
            "question_status IN ('wrong', 'unanswered')",
            name="valid_question_status",
        ),
        CheckConstraint(
            "question_number >= 1",
            name="positive_question_number",
        ),
        Index(
            "uq_eqa_practice_attempt_qnum",
            "practice_attempt_id",
            "question_number",
            unique=True,
            postgresql_where=text("practice_attempt_id IS NOT NULL"),
            sqlite_where=text("practice_attempt_id IS NOT NULL"),
        ),
        Index(
            "uq_eqa_exam_result_subj_qnum",
            "exam_result_id",
            "subject_name",
            "question_number",
            unique=True,
            postgresql_where=text("exam_result_id IS NOT NULL"),
            sqlite_where=text("exam_result_id IS NOT NULL"),
        ),
        Index(
            "uq_eqa_historical_result_subj_qnum",
            "historical_exam_result_id",
            "subject_name",
            "question_number",
            unique=True,
            postgresql_where=text("historical_exam_result_id IS NOT NULL"),
            sqlite_where=text("historical_exam_result_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        primary_key=True,
        default=uuid.uuid4,
    )
    student_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    practice_attempt_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid,
        ForeignKey("student_practice_attempts.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    exam_result_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid,
        ForeignKey("student_exam_results.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    historical_exam_result_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid,
        ForeignKey("historical_exam_results.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    question_number: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )
    subject_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid,
        ForeignKey("subjects.id", ondelete="SET NULL"),
        nullable=True,
    )
    subject_name: Mapped[str] = mapped_column(
        String(150),
        nullable=False,
        default="",
        server_default="",
    )
    question_status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="wrong",
        server_default="wrong",
    )
    mistake_tags: Mapped[List[str]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    note: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
    )
    is_mastered: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    elapsed_seconds: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    student = relationship("User")
    subject = relationship("Subject")
    practice_attempt = relationship("StudentPracticeAttempt")
    exam_result = relationship("StudentExamResult")
    historical_exam_result = relationship("HistoricalExamResult")

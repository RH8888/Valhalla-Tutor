"""Core domain service for the Academic Q&A system (threads, assignment, moderation, templates, analytics)."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from fastapi import UploadFile
from sqlalchemy import func, or_, update
from sqlalchemy.orm import Session, joinedload

from app.core.storage import delete_stored_file, save_qa_attachment
from app.core.timezone import now_utc, today_local
from app.models.book import Book, BookChapter
from app.models.plan import PlanAssignment, PlanStatus, StudyPlan
from app.models.practice_exam import (
    PracticeExam,
    PracticeExamQuestion,
    StudentPracticeAttempt,
)
from app.models.qa import (
    QaAnswerTemplate,
    QaAttachment,
    QaAuditLog,
    QaBookmark,
    QaMessage,
    QaQuestion,
    QaQuestionStatus,
    QaSettings,
)
from app.models.subject import Subject
from app.models.user import User, UserRole
from app.services.academic_service import get_student_effective_subjects
from app.services.notification_service import (
    notify_qa_pending_assignment,
    notify_qa_question_assigned,
    notify_qa_question_overdue,
    notify_qa_question_reassigned,
    notify_qa_student_followup,
    notify_qa_teacher_replied,
)
from app.services.teacher_service import (
    OPEN_QA_STATUSES,
    UNANSWERED_QA_STATUSES,
    find_eligible_teachers,
    pick_auto_assigned_teacher,
)

VALID_ATTACHMENT_TYPES = ("image", "pdf", "voice")
ALL_QA_STATUSES = tuple(s.value for s in QaQuestionStatus)
STATUS_TRANSITIONS_ADMIN = set(ALL_QA_STATUSES)
STATUS_TRANSITIONS_TEACHER = {
    QaQuestionStatus.IN_PROGRESS.value,
    QaQuestionStatus.WAITING_STUDENT.value,
    QaQuestionStatus.ANSWERED.value,
    QaQuestionStatus.RESOLVED.value,
}


class QaError(Exception):
    """Base error for academic Q&A operations."""


class QaNotFoundError(QaError):
    pass


class QaPermissionError(QaError):
    pass


class QaValidationError(QaError):
    pass


class QaLimitError(QaError):
    pass


class QaConflictError(QaError):
    pass


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _today_start_utc(tz_name: str = "Asia/Tehran") -> datetime:
    from zoneinfo import ZoneInfo

    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc
    local_today = today_local(tz_name)
    start_local = datetime(local_today.year, local_today.month, local_today.day, tzinfo=tz)
    return start_local.astimezone(timezone.utc)


def log_qa_audit(
    db: Session,
    *,
    question_id: Optional[uuid.UUID],
    actor_id: Optional[uuid.UUID],
    action: str,
    details: Optional[Dict[str, Any]] = None,
) -> QaAuditLog:
    entry = QaAuditLog(
        question_id=question_id,
        actor_id=actor_id,
        action=action[:64],
        details=details or {},
    )
    db.add(entry)
    db.flush()
    return entry


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def get_or_create_qa_settings(db: Session, *, commit: bool = False) -> QaSettings:
    rec = db.get(QaSettings, 1)
    if rec is None:
        rec = QaSettings(
            id=1,
            qa_enabled=True,
            daily_question_limit_per_student=5,
            max_open_questions_per_student=5,
            max_attachment_size_mb=10,
            allowed_attachment_types=list(VALID_ATTACHMENT_TYPES),
            auto_assignment_enabled=True,
            expected_response_hours=24,
            allow_student_reopen=True,
            reopen_window_days=7,
            ratings_enabled=True,
            disabled_subject_ids=[],
        )
        db.add(rec)
        if commit:
            db.commit()
            db.refresh(rec)
        else:
            db.flush()
    return rec


def update_qa_settings(
    db: Session,
    actor: User,
    *,
    qa_enabled: bool,
    daily_question_limit_per_student: int,
    max_open_questions_per_student: int,
    max_attachment_size_mb: int,
    allowed_attachment_types: Iterable[str],
    auto_assignment_enabled: bool,
    expected_response_hours: int,
    allow_student_reopen: bool,
    reopen_window_days: int,
    ratings_enabled: bool,
    disabled_subject_ids: Iterable[str] = (),
) -> QaSettings:
    rec = get_or_create_qa_settings(db)
    daily = max(1, min(100, int(daily_question_limit_per_student)))
    max_open = max(1, min(100, int(max_open_questions_per_student)))
    max_mb = max(1, min(25, int(max_attachment_size_mb)))
    sla_h = max(1, min(336, int(expected_response_hours)))
    reopen_d = max(0, min(365, int(reopen_window_days)))

    clean_types = [
        t for t in (str(x).strip().lower() for x in allowed_attachment_types)
        if t in VALID_ATTACHMENT_TYPES
    ]
    if not clean_types:
        clean_types = ["image", "pdf", "voice"]
    clean_types = sorted(set(clean_types))

    clean_disabled: List[str] = []
    for raw_sid in disabled_subject_ids:
        try:
            u = str(uuid.UUID(str(raw_sid).strip()))
            if u not in clean_disabled:
                clean_disabled.append(u)
        except (TypeError, ValueError):
            continue

    rec.qa_enabled = bool(qa_enabled)
    rec.daily_question_limit_per_student = daily
    rec.max_open_questions_per_student = max_open
    rec.max_attachment_size_mb = max_mb
    rec.allowed_attachment_types = clean_types
    rec.auto_assignment_enabled = bool(auto_assignment_enabled)
    rec.expected_response_hours = sla_h
    rec.allow_student_reopen = bool(allow_student_reopen)
    rec.reopen_window_days = reopen_d
    rec.ratings_enabled = bool(ratings_enabled)
    rec.disabled_subject_ids = clean_disabled

    log_qa_audit(
        db,
        question_id=None,
        actor_id=actor.id,
        action="SETTINGS_UPDATED",
        details={
            "qa_enabled": rec.qa_enabled,
            "daily_limit": daily,
            "max_open": max_open,
            "max_attachment_size_mb": max_mb,
            "allowed_attachment_types": clean_types,
            "auto_assignment_enabled": rec.auto_assignment_enabled,
            "expected_response_hours": sla_h,
            "allow_student_reopen": rec.allow_student_reopen,
            "reopen_window_days": reopen_d,
            "ratings_enabled": rec.ratings_enabled,
            "disabled_subject_count": len(clean_disabled),
        },
    )
    db.commit()
    db.refresh(rec)
    return rec


# ---------------------------------------------------------------------------
# Eligibility & Safe Academic References
# ---------------------------------------------------------------------------

def get_student_qa_eligible_subjects(db: Session, student: User) -> List[Subject]:
    cfg = get_or_create_qa_settings(db)
    disabled = set(cfg.disabled_subject_ids or [])
    subjects = get_student_effective_subjects(student)
    return [s for s in subjects if str(s.id) not in disabled]


def get_student_accessible_references(
    db: Session,
    student: User,
    subject_id: uuid.UUID,
) -> Dict[str, List[Dict[str, Any]]]:
    """Return ONLY academic references the student is authorized to see.

    Never exposes draft plans, other students' assignments, unpublished/unstarted exams,
    unprocessed sealed exams, restricted answer keys, or solution PDFs.
    """
    cur_now = now_utc()

    # 1. Published/archived assignments belonging strictly to this student
    assignments = (
        db.query(PlanAssignment)
        .join(StudyPlan, StudyPlan.id == PlanAssignment.study_plan_id)
        .filter(
            PlanAssignment.student_id == student.id,
            PlanAssignment.subject_id == subject_id,
            StudyPlan.status != PlanStatus.DRAFT,
        )
        .order_by(PlanAssignment.scheduled_date.desc())
        .limit(40)
        .all()
    )
    assignment_items = [
        {"id": str(a.id), "label": f"{a.title} ({a.scheduled_date.isoformat()})"}
        for a in assignments
    ]

    # 2. Books & chapters for this subject matching student's grade/track when specified
    book_query = (
        db.query(Book)
        .options(joinedload(Book.chapters))
        .filter(Book.subject_id == subject_id)
    )
    if student.grade:
        book_query = book_query.filter(or_(Book.grade == student.grade, Book.grade == "", Book.grade.is_(None)))
    if student.academic_track_id:
        book_query = book_query.filter(
            or_(Book.academic_track_id == student.academic_track_id, Book.academic_track_id.is_(None))
        )
    books = book_query.order_by(Book.title.asc()).limit(50).all()
    book_items = []
    for b in books:
        book_items.append(
            {
                "id": str(b.id),
                "title": b.title,
                "chapters": [{"id": str(c.id), "title": c.title} for c in b.chapters],
            }
        )

    # 3. Released & completed practice exams where THIS student has a submitted attempt
    attempts = (
        db.query(StudentPracticeAttempt)
        .options(joinedload(StudentPracticeAttempt.practice_exam))
        .filter(
            StudentPracticeAttempt.student_id == student.id,
            StudentPracticeAttempt.status.in_(("SUBMITTED", "COMPLETED", "GRADED")),
        )
        .order_by(StudentPracticeAttempt.created_at.desc())
        .limit(30)
        .all()
    )
    exam_items: List[Dict[str, Any]] = []
    seen_exam_ids: Set[uuid.UUID] = set()
    for att in attempts:
        exam = att.practice_exam
        if exam is None or exam.id in seen_exam_ids or not exam.is_active:
            continue
        if exam.starts_at is not None and _as_utc(exam.starts_at) > cur_now:
            continue
        if exam.is_sealed_exam and exam.results_processed_at is None:
            continue
        q_nums = [
            row[0]
            for row in db.query(PracticeExamQuestion.question_number)
            .filter(
                PracticeExamQuestion.practice_exam_id == exam.id,
                PracticeExamQuestion.subject_id == subject_id,
            )
            .order_by(PracticeExamQuestion.question_number.asc())
            .all()
        ]
        if not q_nums:
            continue
        seen_exam_ids.add(exam.id)
        exam_items.append(
            {
                "id": str(exam.id),
                "title": exam.title,
                "question_numbers": q_nums,
            }
        )

    return {
        "assignments": assignment_items,
        "books": book_items,
        "practice_exams": exam_items,
    }


def _resolve_and_validate_reference(
    db: Session,
    student: User,
    subject_id: uuid.UUID,
    *,
    ref_type: Optional[str],
    ref_assignment_id: Optional[uuid.UUID],
    ref_book_id: Optional[uuid.UUID],
    ref_chapter_id: Optional[uuid.UUID],
    ref_practice_exam_id: Optional[uuid.UUID],
    ref_question_number: Optional[int],
) -> Dict[str, Any]:
    clean_type = (ref_type or "").strip().lower()
    result: Dict[str, Any] = {
        "reference_type": None,
        "reference_assignment_id": None,
        "reference_book_id": None,
        "reference_chapter_id": None,
        "reference_practice_exam_id": None,
        "reference_question_number": None,
        "reference_label_snapshot": None,
    }
    if not clean_type or clean_type == "none":
        return result

    if clean_type == "assignment":
        if ref_assignment_id is None:
            return result
        row = (
            db.query(PlanAssignment)
            .join(StudyPlan, StudyPlan.id == PlanAssignment.study_plan_id)
            .filter(PlanAssignment.id == ref_assignment_id)
            .first()
        )
        if row is None or row.student_id != student.id or row.subject_id != subject_id:
            raise QaPermissionError("Referenced assignment is not accessible.")
        plan = db.get(StudyPlan, row.study_plan_id)
        if plan is None or plan.status == PlanStatus.DRAFT:
            raise QaPermissionError("Cannot reference a draft study plan assignment.")
        result.update(
            {
                "reference_type": "assignment",
                "reference_assignment_id": row.id,
                "reference_label_snapshot": f"تکلیف: {row.title}"[:255],
            }
        )
        return result

    if clean_type == "book":
        if ref_book_id is None:
            return result
        book = db.get(Book, ref_book_id)
        if book is None or book.subject_id != subject_id:
            raise QaValidationError("Referenced book does not belong to the selected subject.")
        if student.grade and book.grade and book.grade != student.grade:
            raise QaPermissionError("Referenced book is not available for your grade.")
        if student.academic_track_id and book.academic_track_id and book.academic_track_id != student.academic_track_id:
            raise QaPermissionError("Referenced book is not available for your academic track.")
        chapter_title = None
        valid_chapter_id = None
        if ref_chapter_id is not None:
            chap = db.get(BookChapter, ref_chapter_id)
            if chap is None or chap.book_id != book.id:
                raise QaValidationError("Referenced chapter does not belong to the selected book.")
            valid_chapter_id = chap.id
            chapter_title = chap.title
        label = f"منبع: {book.title}" + (f" — {chapter_title}" if chapter_title else "")
        result.update(
            {
                "reference_type": "book",
                "reference_book_id": book.id,
                "reference_chapter_id": valid_chapter_id,
                "reference_label_snapshot": label[:255],
            }
        )
        return result

    if clean_type == "exam_question":
        if ref_practice_exam_id is None:
            return result
        exam = db.get(PracticeExam, ref_practice_exam_id)
        if exam is None or not exam.is_active:
            raise QaPermissionError("Referenced exam is not available.")
        if exam.starts_at is not None and _as_utc(exam.starts_at) > now_utc():
            raise QaPermissionError("Referenced exam has not started yet.")
        if exam.is_sealed_exam and exam.results_processed_at is None:
            raise QaPermissionError("Referenced exam has not been released yet.")
        attempt = (
            db.query(StudentPracticeAttempt)
            .filter(
                StudentPracticeAttempt.practice_exam_id == exam.id,
                StudentPracticeAttempt.student_id == student.id,
                StudentPracticeAttempt.status.in_(("SUBMITTED", "COMPLETED", "GRADED")),
            )
            .first()
        )
        if attempt is None:
            raise QaPermissionError("You can only reference questions from released exams you have completed.")
        valid_q_num = None
        if ref_question_number is not None:
            pq = (
                db.query(PracticeExamQuestion)
                .filter(
                    PracticeExamQuestion.practice_exam_id == exam.id,
                    PracticeExamQuestion.subject_id == subject_id,
                    PracticeExamQuestion.question_number == int(ref_question_number),
                )
                .first()
            )
            if pq is None:
                raise QaValidationError("Referenced question number does not exist in this exam for the selected subject.")
            valid_q_num = int(ref_question_number)
        label = f"آزمون: {exam.title}" + (f" — سوال {valid_q_num}" if valid_q_num else "")
        result.update(
            {
                "reference_type": "exam_question",
                "reference_practice_exam_id": exam.id,
                "reference_question_number": valid_q_num,
                "reference_label_snapshot": label[:255],
            }
        )
        return result

    raise QaValidationError("Unsupported academic reference type.")


# ---------------------------------------------------------------------------
# Authorization Gate
# ---------------------------------------------------------------------------

def _assigned_question_scope(db, user, key="qa.view_assigned"):
    """Keep normal teacher assignments independent of relationship-only grants."""
    from app.services.org_relationship_service import get_active_relationship_grants
    from app.services.rbac_service import get_base_role_permissions

    if user is None or not user.is_active:
        return False
    if key in get_base_role_permissions(db, user):
        return True
    clauses = []
    for grant in get_active_relationship_grants(db, user):
        ids = set(grant.student_ids) if key in grant.permissions else set()
        if key in grant.historical_permissions:
            ids.update(grant.historical_student_ids)
        if ids:
            clause = QaQuestion.student_id.in_(ids)
            if grant.allowed_subject_ids:
                clause &= QaQuestion.subject_id.in_(grant.allowed_subject_ids)
            clauses.append(clause)
    return or_(*clauses) if clauses else False


def assert_can_access_question(
    db: Session,
    user: User,
    question: QaQuestion,
    *,
    require_write: bool = False,
) -> str:
    """Enforce strict server-side authorization for a Q&A thread or its attachments.

    Returns viewer role label: `'student'`, `'teacher'`, or `'admin'`.
    """
    if user is None or not user.is_active:
        raise QaPermissionError("Account is inactive.")

    if user.role == UserRole.STUDENT:
        if question.student_id != user.id:
            raise QaPermissionError("You do not have permission to access this question.")
        return "student"

    if user.role != UserRole.TUTOR:
        raise QaPermissionError("Access denied.")

    if user.is_owner:
        return "admin"

    from app.services.rbac_service import can_access_student, user_has_permission, can_perform_on_student, get_base_role_permissions

    base = get_base_role_permissions(db, user)

    def has_teacher_access(key):
        return key in base or can_perform_on_student(
            db, user, key, question.student_id, subject_id=question.subject_id
        )

    if user_has_permission(db, user, "qa.view_all"):
        if not can_access_student(db, user, question.student_id, permission_key="qa.view_all"):
            raise QaPermissionError("This student is outside your authorized scope.")
        if require_write and not (
            user_has_permission(db, user, "qa.moderate")
            or (question.assigned_teacher_id == user.id and has_teacher_access("qa.answer"))
        ):
            raise QaPermissionError("Permission denied to reply or moderate this question.")
        return "admin" if user_has_permission(db, user, "qa.moderate") or question.assigned_teacher_id != user.id else "teacher"

    # Pure teacher path: strictly own assigned threads only
    if not has_teacher_access("qa.view_assigned"):
        raise QaPermissionError("Permission denied: 'qa.view_assigned' required.")
    if question.assigned_teacher_id != user.id:
        raise QaPermissionError("You can only access questions assigned to you.")
    if require_write and not has_teacher_access("qa.answer"):
        raise QaPermissionError("Permission denied: 'qa.answer' required.")
    return "teacher"


def get_question_for_user(
    db: Session,
    user: User,
    question_id: uuid.UUID,
    *,
    require_write: bool = False,
    load_messages: bool = True,
) -> Tuple[QaQuestion, str]:
    q = db.query(QaQuestion)
    if load_messages:
        q = q.options(
            joinedload(QaQuestion.subject),
            joinedload(QaQuestion.student),
            joinedload(QaQuestion.assigned_teacher),
            joinedload(QaQuestion.messages).joinedload(QaMessage.attachments),
            joinedload(QaQuestion.messages).joinedload(QaMessage.sender),
            joinedload(QaQuestion.audit_logs).joinedload(QaAuditLog.actor),
        )
    question = q.filter(QaQuestion.id == question_id).first()
    if question is None:
        raise QaNotFoundError("Question not found.")
    role_label = assert_can_access_question(db, user, question, require_write=require_write)
    return question, role_label


# ---------------------------------------------------------------------------
# Attachment Helper
# ---------------------------------------------------------------------------

def _save_uploaded_qa_attachments(
    db: Session,
    files: Sequence[UploadFile],
    *,
    voice_duration_seconds: Optional[int] = None,
) -> List[Tuple[str, str, str, int, str, Optional[int]]]:
    cfg = get_or_create_qa_settings(db)
    saved: List[Tuple[str, str, str, int, str, Optional[int]]] = []
    valid_files = [f for f in files if f is not None and getattr(f, "filename", None)]
    if len(valid_files) > 5:
        raise QaValidationError("At most 5 attachments are allowed per message.")
    try:
        for f in valid_files:
            rel_path, orig_name, mime, size_b, kind = save_qa_attachment(
                f,
                max_size_mb=cfg.max_attachment_size_mb,
                allowed_types=cfg.allowed_attachment_types,
            )
            dur = None
            if kind == "voice" and voice_duration_seconds is not None:
                try:
                    dur = max(0, min(3600, int(voice_duration_seconds)))
                except (TypeError, ValueError):
                    dur = None
            saved.append((rel_path, orig_name, mime, size_b, kind, dur))
    except Exception:
        for item in saved:
            delete_stored_file(item[0])
        raise
    return saved


# ---------------------------------------------------------------------------
# Create Question & Conversation Operations
# ---------------------------------------------------------------------------

def create_student_question(
    db: Session,
    student: User,
    *,
    subject_id: uuid.UUID,
    title: str,
    content: str,
    teacher_id: Optional[uuid.UUID] = None,
    assignment_mode: str = "auto",
    ref_type: Optional[str] = None,
    ref_assignment_id: Optional[uuid.UUID] = None,
    ref_book_id: Optional[uuid.UUID] = None,
    ref_chapter_id: Optional[uuid.UUID] = None,
    ref_practice_exam_id: Optional[uuid.UUID] = None,
    ref_question_number: Optional[int] = None,
    attachments: Sequence[UploadFile] = (),
    voice_duration_seconds: Optional[int] = None,
) -> QaQuestion:
    if student.role != UserRole.STUDENT or not student.is_active:
        raise QaPermissionError("Only active students can create questions.")

    cfg = get_or_create_qa_settings(db)
    if not cfg.qa_enabled:
        raise QaValidationError("Academic Q&A is temporarily disabled by the administrator.")

    clean_title = (title or "").strip()
    clean_content = (content or "").strip()
    if len(clean_title) < 3 or len(clean_title) > 200:
        raise QaValidationError("Question title must be between 3 and 200 characters.")
    if not clean_content and not any(f and getattr(f, "filename", None) for f in attachments):
        raise QaValidationError("Please provide a question description or attach a file.")
    if len(clean_content) > 10000:
        raise QaValidationError("Question description exceeds maximum length (10,000 characters).")

    eligible_subjects = get_student_qa_eligible_subjects(db, student)
    if not any(s.id == subject_id for s in eligible_subjects):
        raise QaPermissionError("Selected subject is not eligible for Q&A in your curriculum.")

    # Enforce student limits
    today_start = _today_start_utc(student.timezone or "Asia/Tehran")
    created_today = int(
        db.query(func.count(QaQuestion.id))
        .filter(QaQuestion.student_id == student.id, QaQuestion.created_at >= today_start)
        .scalar()
        or 0
    )
    if created_today >= int(cfg.daily_question_limit_per_student):
        raise QaLimitError(
            f"Daily question limit reached ({cfg.daily_question_limit_per_student} per day)."
        )

    open_count = int(
        db.query(func.count(QaQuestion.id))
        .filter(
            QaQuestion.student_id == student.id,
            QaQuestion.status.in_(OPEN_QA_STATUSES),
        )
        .scalar()
        or 0
    )
    if open_count >= int(cfg.max_open_questions_per_student):
        raise QaLimitError(
            f"Maximum open questions limit reached ({cfg.max_open_questions_per_student}). Please resolve an existing question first."
        )

    ref_data = _resolve_and_validate_reference(
        db,
        student,
        subject_id,
        ref_type=ref_type,
        ref_assignment_id=ref_assignment_id,
        ref_book_id=ref_book_id,
        ref_chapter_id=ref_chapter_id,
        ref_practice_exam_id=ref_practice_exam_id,
        ref_question_number=ref_question_number,
    )

    # Resolve teacher assignment
    assigned_teacher: Optional[User] = None
    final_mode = "pending"
    if teacher_id is not None:
        eligible = find_eligible_teachers(
            db,
            student=student,
            subject_id=subject_id,
            require_available=True,
            respect_capacity=True,
        )
        match = next((e["user"] for e in eligible if e["user"].id == teacher_id), None)
        if match is None:
            raise QaValidationError("Selected teacher is not eligible, unavailable, or at daily capacity.")
        assigned_teacher = match
        final_mode = "manual"
    elif cfg.auto_assignment_enabled:
        picked = pick_auto_assigned_teacher(db, student=student, subject_id=subject_id)
        if picked is not None:
            assigned_teacher = picked
            final_mode = "auto"

    saved_atts = _save_uploaded_qa_attachments(
        db, attachments, voice_duration_seconds=voice_duration_seconds
    )

    cur_now = now_utc()
    try:
        question = QaQuestion(
            student_id=student.id,
            subject_id=subject_id,
            assigned_teacher_id=assigned_teacher.id if assigned_teacher else None,
            assignment_mode=final_mode,
            title=clean_title,
            status=(
                QaQuestionStatus.NEW.value
                if assigned_teacher is not None
                else QaQuestionStatus.PENDING_ASSIGNMENT.value
            ),
            student_unread_count=0,
            teacher_unread_count=1 if assigned_teacher is not None else 0,
            first_assigned_at=cur_now if assigned_teacher is not None else None,
            last_message_at=cur_now,
            version=1,
            **ref_data,
        )
        db.add(question)
        db.flush()

        msg = QaMessage(
            question_id=question.id,
            sender_id=student.id,
            sender_role_label="student",
            content=clean_content,
        )
        db.add(msg)
        db.flush()

        for rel_path, orig_name, mime, size_b, kind, dur in saved_atts:
            db.add(
                QaAttachment(
                    message_id=msg.id,
                    question_id=question.id,
                    storage_path=rel_path,
                    original_name=orig_name,
                    mime_type=mime,
                    size_bytes=size_b,
                    attachment_kind=kind,
                    voice_duration_seconds=dur,
                )
            )

        log_qa_audit(
            db,
            question_id=question.id,
            actor_id=student.id,
            action="QUESTION_CREATED",
            details={
                "subject_id": str(subject_id),
                "assignment_mode": final_mode,
                "assigned_teacher_id": str(assigned_teacher.id) if assigned_teacher else None,
                "attachment_count": len(saved_atts),
            },
        )
        if assigned_teacher is not None:
            notify_qa_question_assigned(db, question, assigned_teacher)
        else:
            notify_qa_pending_assignment(db, question)

        db.commit()
        db.refresh(question)
        return question
    except Exception:
        db.rollback()
        for item in saved_atts:
            delete_stored_file(item[0])
        raise


def add_question_message(
    db: Session,
    user: User,
    question_id: uuid.UUID,
    *,
    content: str,
    attachments: Sequence[UploadFile] = (),
    voice_duration_seconds: Optional[int] = None,
    is_clarification_request: bool = False,
) -> QaMessage:
    question, viewer_role = get_question_for_user(
        db, user, question_id, require_write=True, load_messages=False
    )
    if viewer_role in ("student", "teacher") and question.status in (
        QaQuestionStatus.CLOSED.value,
    ):
        raise QaValidationError("This question is closed and cannot receive new messages.")
    if viewer_role == "student" and question.status == QaQuestionStatus.RESOLVED.value:
        raise QaValidationError("Please reopen this question before sending a follow-up message.")

    clean_content = (content or "").strip()
    has_files = any(f and getattr(f, "filename", None) for f in attachments)
    if not clean_content and not has_files:
        raise QaValidationError("Message content or attachment is required.")
    if len(clean_content) > 10000:
        raise QaValidationError("Message exceeds maximum length (10,000 characters).")

    saved_atts = _save_uploaded_qa_attachments(
        db, attachments, voice_duration_seconds=voice_duration_seconds
    )

    cur_now = now_utc()
    try:
        is_clarif = bool(is_clarification_request) and viewer_role in ("teacher", "admin")
        msg = QaMessage(
            question_id=question.id,
            sender_id=user.id,
            sender_role_label=viewer_role,
            content=clean_content,
            is_clarification_request=is_clarif,
        )
        db.add(msg)
        db.flush()

        for rel_path, orig_name, mime, size_b, kind, dur in saved_atts:
            db.add(
                QaAttachment(
                    message_id=msg.id,
                    question_id=question.id,
                    storage_path=rel_path,
                    original_name=orig_name,
                    mime_type=mime,
                    size_bytes=size_b,
                    attachment_kind=kind,
                    voice_duration_seconds=dur,
                )
            )

        question.last_message_at = cur_now
        if viewer_role == "student":
            question.teacher_unread_count = int(question.teacher_unread_count or 0) + 1
            if question.status in (QaQuestionStatus.WAITING_STUDENT.value, QaQuestionStatus.ANSWERED.value):
                question.status = QaQuestionStatus.IN_PROGRESS.value
            log_qa_audit(
                db,
                question_id=question.id,
                actor_id=user.id,
                action="STUDENT_FOLLOWUP",
                details={"message_id": str(msg.id), "attachments": len(saved_atts)},
            )
            notify_qa_student_followup(db, question, user, message_id=msg.id)
        else:
            if question.first_response_at is None:
                question.first_response_at = cur_now
            question.student_unread_count = int(question.student_unread_count or 0) + 1
            question.teacher_unread_count = 0
            if is_clarif:
                question.status = QaQuestionStatus.WAITING_STUDENT.value
            elif question.status in (
                QaQuestionStatus.NEW.value,
                QaQuestionStatus.IN_PROGRESS.value,
                QaQuestionStatus.WAITING_STUDENT.value,
            ):
                question.status = QaQuestionStatus.ANSWERED.value
            log_qa_audit(
                db,
                question_id=question.id,
                actor_id=user.id,
                action="CLARIFICATION_REQUESTED" if is_clarif else "TEACHER_REPLIED",
                details={"message_id": str(msg.id), "attachments": len(saved_atts)},
            )
            notify_qa_teacher_replied(
                db, question, user, is_clarification=is_clarif, message_id=msg.id
            )

        db.commit()
        db.refresh(msg)
        return msg
    except Exception:
        db.rollback()
        for item in saved_atts:
            delete_stored_file(item[0])
        raise


def mark_question_read(db: Session, user: User, question: QaQuestion) -> None:
    changed = False
    if user.role == UserRole.STUDENT and question.student_id == user.id:
        if question.student_unread_count:
            question.student_unread_count = 0
            changed = True
    elif user.role == UserRole.TUTOR and question.assigned_teacher_id == user.id:
        if question.teacher_unread_count:
            question.teacher_unread_count = 0
            changed = True
    if changed:
        db.commit()


def update_question_status(
    db: Session,
    user: User,
    question_id: uuid.UUID,
    new_status: str,
    *,
    reason: Optional[str] = None,
) -> QaQuestion:
    question, viewer_role = get_question_for_user(
        db, user, question_id, require_write=False, load_messages=False
    )
    target = (new_status or "").strip().lower()
    if target not in ALL_QA_STATUSES:
        raise QaValidationError(f"Unsupported question status '{new_status}'.")

    old_status = question.status
    if old_status == target:
        return question

    cfg = get_or_create_qa_settings(db)
    cur_now = now_utc()

    if viewer_role == "student":
        if target == QaQuestionStatus.RESOLVED.value:
            if old_status == QaQuestionStatus.CLOSED.value:
                raise QaValidationError("Cannot resolve a closed question.")
        elif target == QaQuestionStatus.IN_PROGRESS.value:
            # Student reopening a resolved question
            if old_status != QaQuestionStatus.RESOLVED.value:
                raise QaValidationError("Only resolved questions can be reopened.")
            if not cfg.allow_student_reopen:
                raise QaPermissionError("Reopening resolved questions is disabled.")
            if cfg.reopen_window_days > 0 and question.resolved_at is not None:
                deadline = _as_utc(question.resolved_at) + timedelta(days=int(cfg.reopen_window_days))
                if cur_now > deadline:
                    raise QaValidationError("The reopening window for this question has expired.")
            open_count = int(
                db.query(func.count(QaQuestion.id))
                .filter(
                    QaQuestion.student_id == user.id,
                    QaQuestion.status.in_(OPEN_QA_STATUSES),
                )
                .scalar()
                or 0
            )
            if open_count >= int(cfg.max_open_questions_per_student):
                raise QaLimitError("Maximum open questions limit reached.")
            question.reopened_count = int(question.reopened_count or 0) + 1
            question.resolved_at = None
            question.teacher_unread_count = int(question.teacher_unread_count or 0) + 1
        else:
            raise QaPermissionError("Students can only resolve or reopen their questions.")
    elif viewer_role == "teacher":
        assert_can_access_question(db, user, question, require_write=True)
        if target not in STATUS_TRANSITIONS_TEACHER:
            raise QaPermissionError("Teachers cannot set this status.")
    else:
        from app.services.rbac_service import user_has_permission

        if not (user.is_owner or user_has_permission(db, user, "qa.moderate")):
            raise QaPermissionError("Permission denied: 'qa.moderate' required.")

    question.status = target
    if target == QaQuestionStatus.RESOLVED.value:
        question.resolved_at = cur_now
    elif target == QaQuestionStatus.CLOSED.value:
        question.closed_at = cur_now
    elif target in (QaQuestionStatus.IN_PROGRESS.value, QaQuestionStatus.NEW.value):
        if old_status == QaQuestionStatus.CLOSED.value:
            question.closed_at = None
        if old_status == QaQuestionStatus.RESOLVED.value:
            question.resolved_at = None

    log_qa_audit(
        db,
        question_id=question.id,
        actor_id=user.id,
        action="STATUS_CHANGED",
        details={
            "from": old_status,
            "to": target,
            "reason": (reason or "").strip()[:300] or None,
        },
    )
    if viewer_role == "student" and target == QaQuestionStatus.IN_PROGRESS.value and question.assigned_teacher_id:
        notify_qa_student_followup(db, question, user)
    db.commit()
    db.refresh(question)
    return question


def reassign_question(
    db: Session,
    actor: User,
    question_id: uuid.UUID,
    *,
    new_teacher_id: uuid.UUID,
    expected_version: Optional[int] = None,
    reason: Optional[str] = None,
) -> QaQuestion:
    from app.services.rbac_service import user_has_permission

    if not (actor.is_owner or user_has_permission(db, actor, "qa.reassign")):
        raise QaPermissionError("Permission denied: 'qa.reassign' required.")

    question = (
        db.query(QaQuestion)
        .options(joinedload(QaQuestion.student), joinedload(QaQuestion.subject))
        .filter(QaQuestion.id == question_id)
        .first()
    )
    if question is None:
        raise QaNotFoundError("Question not found.")

    eligible = find_eligible_teachers(
        db,
        student=question.student,
        subject_id=question.subject_id,
        require_available=False,
        respect_capacity=False,
    )
    new_teacher = next((e["user"] for e in eligible if e["user"].id == new_teacher_id), None)
    if new_teacher is None:
        raise QaValidationError(
            "Target teacher is not active or not eligible for this student/subject/grade/track."
        )

    old_teacher_id = question.assigned_teacher_id
    cur_ver = int(question.version or 1)
    if expected_version is not None and int(expected_version) != cur_ver:
        raise QaConflictError(
            "This question was modified by another administrator. Please reload and try again."
        )

    next_status = (
        QaQuestionStatus.NEW.value
        if question.status == QaQuestionStatus.PENDING_ASSIGNMENT.value
        else question.status
    )
    cur_now = now_utc()
    # Atomic conditional update to prevent conflicting concurrent claims/reassignments
    updated = db.execute(
        update(QaQuestion)
        .where(QaQuestion.id == question.id, QaQuestion.version == cur_ver)
        .values(
            assigned_teacher_id=new_teacher.id,
            assignment_mode="manual",
            status=next_status,
            first_assigned_at=question.first_assigned_at or cur_now,
            teacher_unread_count=max(1, int(question.teacher_unread_count or 0)),
            version=cur_ver + 1,
            updated_at=cur_now,
        )
    )
    if updated.rowcount != 1:
        db.rollback()
        raise QaConflictError("Concurrent assignment conflict detected. Please retry.")

    db.expire(question)
    question = db.get(QaQuestion, question_id)
    assert question is not None

    clean_reason = (reason or "").strip()[:300] or None
    sys_text = f"این پرسش به دبیر {new_teacher.full_name} بازتخصیص یافت."
    if clean_reason:
        sys_text += f" (دلیل: {clean_reason})"
    db.add(
        QaMessage(
            question_id=question.id,
            sender_id=actor.id,
            sender_role_label="system",
            content=sys_text,
        )
    )
    log_qa_audit(
        db,
        question_id=question.id,
        actor_id=actor.id,
        action="REASSIGNED",
        details={
            "from_teacher_id": str(old_teacher_id) if old_teacher_id else None,
            "to_teacher_id": str(new_teacher.id),
            "reason": clean_reason,
            "new_version": cur_ver + 1,
        },
    )
    notify_qa_question_reassigned(db, question, new_teacher)
    db.commit()
    db.refresh(question)
    return question


def bulk_reassign_teacher_open_questions(
    db: Session,
    actor: User,
    from_teacher_id: uuid.UUID,
    *,
    target_teacher_id: Optional[uuid.UUID] = None,
) -> Dict[str, int]:
    from app.services.rbac_service import user_has_permission

    if not (actor.is_owner or user_has_permission(db, actor, "qa.reassign")):
        raise QaPermissionError("Permission denied: 'qa.reassign' required.")

    open_questions = (
        db.query(QaQuestion)
        .options(joinedload(QaQuestion.student))
        .filter(
            QaQuestion.assigned_teacher_id == from_teacher_id,
            QaQuestion.status.in_(OPEN_QA_STATUSES),
        )
        .all()
    )
    reassigned = 0
    pending = 0
    for q in open_questions:
        if target_teacher_id is not None and target_teacher_id != from_teacher_id:
            try:
                reassign_question(
                    db,
                    actor,
                    q.id,
                    new_teacher_id=target_teacher_id,
                    reason="Bulk reassignment",
                )
                reassigned += 1
                continue
            except QaValidationError:
                pass
        picked = pick_auto_assigned_teacher(
            db,
            student=q.student,
            subject_id=q.subject_id,
            exclude_teacher_ids={from_teacher_id},
        )
        if picked is not None:
            reassign_question(
                db,
                actor,
                q.id,
                new_teacher_id=picked.id,
                reason="Auto-reassigned",
            )
            reassigned += 1
        else:
            q.assigned_teacher_id = None
            q.assignment_mode = "pending"
            q.status = QaQuestionStatus.PENDING_ASSIGNMENT.value
            q.version = int(q.version or 1) + 1
            log_qa_audit(
                db,
                question_id=q.id,
                actor_id=actor.id,
                action="UNASSIGNED_TO_PENDING",
                details={"from_teacher_id": str(from_teacher_id)},
            )
            notify_qa_pending_assignment(db, q)
            db.commit()
            pending += 1
    return {"reassigned": reassigned, "pending": pending, "total": len(open_questions)}


def toggle_bookmark(db: Session, user: User, question_id: uuid.UUID) -> bool:
    question, _ = get_question_for_user(db, user, question_id, load_messages=False)
    existing = (
        db.query(QaBookmark)
        .filter(QaBookmark.user_id == user.id, QaBookmark.question_id == question.id)
        .first()
    )
    if existing is not None:
        db.delete(existing)
        db.commit()
        return False
    db.add(QaBookmark(user_id=user.id, question_id=question.id))
    db.commit()
    return True


def rate_question(
    db: Session,
    student: User,
    question_id: uuid.UUID,
    *,
    rating: int,
    comment: Optional[str] = None,
) -> QaQuestion:
    cfg = get_or_create_qa_settings(db)
    if not cfg.ratings_enabled:
        raise QaValidationError("Answer ratings are currently disabled.")
    question, role = get_question_for_user(db, student, question_id, load_messages=False)
    if role != "student":
        raise QaPermissionError("Only the asking student can rate this answer.")
    if question.status not in (
        QaQuestionStatus.ANSWERED.value,
        QaQuestionStatus.RESOLVED.value,
        QaQuestionStatus.CLOSED.value,
    ):
        raise QaValidationError("You can only rate answered, resolved, or closed questions.")
    try:
        score = int(rating)
    except (TypeError, ValueError):
        raise QaValidationError("Rating must be between 1 and 5.")
    if score < 1 or score > 5:
        raise QaValidationError("Rating must be between 1 and 5.")

    question.rating = score
    question.rating_comment = (comment or "").strip()[:500] or None
    question.rated_at = now_utc()
    log_qa_audit(
        db,
        question_id=question.id,
        actor_id=student.id,
        action="QUESTION_RATED",
        details={"rating": score},
    )
    db.commit()
    db.refresh(question)
    return question


def moderate_message(
    db: Session,
    actor: User,
    question_id: uuid.UUID,
    message_id: uuid.UUID,
    *,
    hide: bool,
    reason: Optional[str] = None,
) -> QaMessage:
    from app.services.rbac_service import user_has_permission

    if not (actor.is_owner or user_has_permission(db, actor, "qa.moderate")):
        raise QaPermissionError("Permission denied: 'qa.moderate' required.")
    msg = (
        db.query(QaMessage)
        .filter(QaMessage.id == message_id, QaMessage.question_id == question_id)
        .first()
    )
    if msg is None:
        raise QaNotFoundError("Message not found.")
    msg.is_hidden_by_moderation = bool(hide)
    msg.moderation_reason = (reason or "").strip()[:300] or None
    msg.moderated_by_id = actor.id
    msg.moderated_at = now_utc()
    log_qa_audit(
        db,
        question_id=question_id,
        actor_id=actor.id,
        action="MESSAGE_HIDDEN" if hide else "MESSAGE_RESTORED",
        details={"message_id": str(message_id), "reason": msg.moderation_reason},
    )
    db.commit()
    db.refresh(msg)
    return msg


def get_attachment_for_user(
    db: Session,
    user: User,
    attachment_id: uuid.UUID,
) -> QaAttachment:
    att = db.get(QaAttachment, attachment_id)
    if att is None:
        raise QaNotFoundError("Attachment not found.")
    question = db.get(QaQuestion, att.question_id)
    if question is None:
        raise QaNotFoundError("Question not found.")
    assert_can_access_question(db, user, question, require_write=False)
    msg = db.get(QaMessage, att.message_id)
    if msg is not None and msg.is_hidden_by_moderation and user.role == UserRole.STUDENT:
        raise QaPermissionError("Attachment is hidden by moderation.")
    return att


# ---------------------------------------------------------------------------
# Overdue SLA Notification Tick
# ---------------------------------------------------------------------------

def run_qa_overdue_check_tick(db: Session) -> int:
    """Idempotently notify teachers and admins about unanswered questions past SLA."""
    cfg = get_or_create_qa_settings(db)
    if not cfg.qa_enabled:
        return 0
    cutoff = now_utc() - timedelta(hours=max(1, int(cfg.expected_response_hours or 24)))
    overdue_qs = (
        db.query(QaQuestion)
        .filter(
            QaQuestion.status.in_(UNANSWERED_QA_STATUSES),
            QaQuestion.first_response_at.is_(None),
            QaQuestion.overdue_notified_at.is_(None),
            QaQuestion.created_at <= cutoff,
        )
        .all()
    )
    notified = 0
    cur_now = now_utc()
    for q in overdue_qs:
        q.overdue_notified_at = cur_now
        log_qa_audit(
            db,
            question_id=q.id,
            actor_id=None,
            action="OVERDUE_NOTIFIED",
            details={"sla_hours": int(cfg.expected_response_hours)},
        )
        notify_qa_question_overdue(db, q)
        notified += 1
    if notified:
        db.commit()
    return notified


# ---------------------------------------------------------------------------
# Unread Counters
# ---------------------------------------------------------------------------

def get_student_qa_unread_total(db: Session, student_id: uuid.UUID) -> int:
    return int(
        db.query(func.coalesce(func.sum(QaQuestion.student_unread_count), 0))
        .filter(QaQuestion.student_id == student_id)
        .scalar()
        or 0
    )


def get_teacher_qa_unread_total(db: Session, teacher_id: uuid.UUID) -> int:
    return int(
        db.query(func.coalesce(func.sum(QaQuestion.teacher_unread_count), 0))
        .filter(QaQuestion.assigned_teacher_id == teacher_id, _assigned_question_scope(db, db.get(User, teacher_id)))
        .scalar()
        or 0
    )


# ---------------------------------------------------------------------------
# Reusable Answer Templates (Teacher-Private)
# ---------------------------------------------------------------------------

def list_teacher_templates(db: Session, teacher_id: uuid.UUID) -> List[QaAnswerTemplate]:
    return (
        db.query(QaAnswerTemplate)
        .options(joinedload(QaAnswerTemplate.subject))
        .filter(QaAnswerTemplate.teacher_user_id == teacher_id)
        .order_by(QaAnswerTemplate.updated_at.desc())
        .all()
    )


def create_teacher_template(
    db: Session,
    teacher: User,
    *,
    title: str,
    content: str,
    subject_id: Optional[uuid.UUID] = None,
) -> QaAnswerTemplate:
    clean_title = (title or "").strip()
    clean_content = (content or "").strip()
    if not clean_title or not clean_content:
        raise QaValidationError("Template title and content are required.")
    tpl = QaAnswerTemplate(
        teacher_user_id=teacher.id,
        subject_id=subject_id,
        title=clean_title[:120],
        content=clean_content[:10000],
    )
    db.add(tpl)
    db.commit()
    db.refresh(tpl)
    return tpl


def update_teacher_template(
    db: Session,
    teacher: User,
    template_id: uuid.UUID,
    *,
    title: str,
    content: str,
    subject_id: Optional[uuid.UUID] = None,
) -> QaAnswerTemplate:
    tpl = db.get(QaAnswerTemplate, template_id)
    if tpl is None:
        raise QaNotFoundError("Template not found.")
    if tpl.teacher_user_id != teacher.id:
        raise QaPermissionError("You can only edit your own templates.")
    clean_title = (title or "").strip()
    clean_content = (content or "").strip()
    if not clean_title or not clean_content:
        raise QaValidationError("Template title and content are required.")
    tpl.title = clean_title[:120]
    tpl.content = clean_content[:10000]
    tpl.subject_id = subject_id
    db.commit()
    db.refresh(tpl)
    return tpl


def delete_teacher_template(
    db: Session,
    teacher: User,
    template_id: uuid.UUID,
) -> None:
    tpl = db.get(QaAnswerTemplate, template_id)
    if tpl is None:
        raise QaNotFoundError("Template not found.")
    if tpl.teacher_user_id != teacher.id:
        raise QaPermissionError("You can only delete your own templates.")
    db.delete(tpl)
    db.commit()


# ---------------------------------------------------------------------------
# Queries & Analytics
# ---------------------------------------------------------------------------

def list_student_questions(
    db: Session,
    student_id: uuid.UUID,
    *,
    search: str = "",
    subject_id: Optional[uuid.UUID] = None,
    status_filter: str = "all",
    bookmarked_only: bool = False,
) -> Dict[str, Any]:
    query = (
        db.query(QaQuestion)
        .options(joinedload(QaQuestion.subject), joinedload(QaQuestion.assigned_teacher))
        .filter(QaQuestion.student_id == student_id)
    )
    if subject_id is not None:
        query = query.filter(QaQuestion.subject_id == subject_id)
    st = (status_filter or "all").strip().lower()
    if st in ALL_QA_STATUSES:
        query = query.filter(QaQuestion.status == st)
    elif st == "open":
        query = query.filter(QaQuestion.status.in_(OPEN_QA_STATUSES))

    bookmarked_ids = {
        r[0]
        for r in db.query(QaBookmark.question_id).filter(QaBookmark.user_id == student_id).all()
    }
    if bookmarked_only:
        if not bookmarked_ids:
            return {"items": [], "bookmarked_ids": set(), "unread_total": 0}
        query = query.filter(QaQuestion.id.in_(list(bookmarked_ids)))

    rows = query.order_by(QaQuestion.last_message_at.desc()).all()
    q_clean = (search or "").strip().lower()
    if q_clean:
        rows = [
            r for r in rows
            if q_clean in (r.title or "").lower()
            or (r.subject and q_clean in r.subject.name.lower())
        ]
    return {
        "items": rows,
        "bookmarked_ids": bookmarked_ids,
        "unread_total": get_student_qa_unread_total(db, student_id),
    }


def get_teacher_dashboard_data(
    db: Session,
    teacher: User,
    *,
    tab: str = "new",
    search: str = "",
    subject_id: Optional[uuid.UUID] = None,
    grade: str = "",
    sort_by: str = "latest",
) -> Dict[str, Any]:
    from app.services.teacher_service import _compute_teachers_stats_map, get_or_create_teacher_profile

    profile = get_or_create_teacher_profile(db, teacher.id, commit=True)
    base_q = (
        db.query(QaQuestion)
        .options(joinedload(QaQuestion.subject), joinedload(QaQuestion.student))
        .filter(QaQuestion.assigned_teacher_id == teacher.id, _assigned_question_scope(db, teacher))
    )
    all_mine = base_q.all()
    bookmarked_ids = {
        r[0]
        for r in db.query(QaBookmark.question_id).filter(QaBookmark.user_id == teacher.id).all()
    }

    counts = {
        "new": sum(1 for q in all_mine if q.status == QaQuestionStatus.NEW.value),
        "in_progress": sum(1 for q in all_mine if q.status == QaQuestionStatus.IN_PROGRESS.value),
        "waiting_student": sum(1 for q in all_mine if q.status == QaQuestionStatus.WAITING_STUDENT.value),
        "answered": sum(1 for q in all_mine if q.status == QaQuestionStatus.ANSWERED.value),
        "resolved": sum(
            1 for q in all_mine if q.status in (QaQuestionStatus.RESOLVED.value, QaQuestionStatus.CLOSED.value)
        ),
        "bookmarked": sum(1 for q in all_mine if q.id in bookmarked_ids),
        "all": len(all_mine),
    }
    unread_total = sum(int(q.teacher_unread_count or 0) for q in all_mine)

    tab_clean = (tab or "new").strip().lower()
    filtered: List[QaQuestion] = []
    q_clean = (search or "").strip().lower()
    for q in all_mine:
        if tab_clean == "new" and q.status != QaQuestionStatus.NEW.value:
            continue
        elif tab_clean == "in_progress" and q.status != QaQuestionStatus.IN_PROGRESS.value:
            continue
        elif tab_clean == "waiting_student" and q.status != QaQuestionStatus.WAITING_STUDENT.value:
            continue
        elif tab_clean == "answered" and q.status != QaQuestionStatus.ANSWERED.value:
            continue
        elif tab_clean == "resolved" and q.status not in (
            QaQuestionStatus.RESOLVED.value, QaQuestionStatus.CLOSED.value
        ):
            continue
        elif tab_clean == "bookmarked" and q.id not in bookmarked_ids:
            continue
        if subject_id is not None and q.subject_id != subject_id:
            continue
        if grade and (not q.student or (q.student.grade or "") != grade):
            continue
        if q_clean:
            hay = f"{q.title} {q.student.full_name if q.student else ''} {q.subject.name if q.subject else ''}".lower()
            if q_clean not in hay:
                continue
        filtered.append(q)

    if sort_by == "oldest":
        filtered.sort(key=lambda x: _as_utc(x.created_at) or now_utc())
    elif sort_by == "unread":
        filtered.sort(key=lambda x: (-int(x.teacher_unread_count or 0), -(_as_utc(x.last_message_at) or now_utc()).timestamp()))
    else:
        filtered.sort(key=lambda x: _as_utc(x.last_message_at) or now_utc(), reverse=True)

    stats = _compute_teachers_stats_map(db, [teacher.id]).get(teacher.id, {})
    return {
        "profile": profile,
        "items": filtered,
        "counts": counts,
        "unread_total": unread_total,
        "bookmarked_ids": bookmarked_ids,
        "stats": stats,
    }


def get_admin_qa_analytics_and_list(
    db: Session,
    actor: User,
    *,
    status_filter: str = "all",
    subject_id: Optional[uuid.UUID] = None,
    teacher_id: Optional[uuid.UUID] = None,
    search: str = "",
    overdue_only: bool = False,
    page: int = 1,
    per_page: int = 25,
) -> Dict[str, Any]:
    from app.services.rbac_service import get_accessible_student_ids

    cfg = get_or_create_qa_settings(db)
    sla_hours = int(cfg.expected_response_hours or 24)
    cur_now = now_utc()
    cutoff = cur_now - timedelta(hours=sla_hours)

    query = db.query(QaQuestion).options(
        joinedload(QaQuestion.subject),
        joinedload(QaQuestion.student),
        joinedload(QaQuestion.assigned_teacher),
    )
    if not actor.is_owner:
        accessible_sids = get_accessible_student_ids(db, actor, permission_key="qa.view_all")
        if accessible_sids is not None:
            if not accessible_sids:
                query = query.filter(QaQuestion.id.is_(None))
            else:
                query = query.filter(QaQuestion.student_id.in_(list(accessible_sids)))

    all_qs = query.all()
    total = len(all_qs)
    unanswered = sum(1 for q in all_qs if q.status in UNANSWERED_QA_STATUSES)
    pending = sum(1 for q in all_qs if q.status == QaQuestionStatus.PENDING_ASSIGNMENT.value)
    resolved = sum(
        1 for q in all_qs if q.status in (QaQuestionStatus.RESOLVED.value, QaQuestionStatus.CLOSED.value)
    )
    overdue_ids: Set[uuid.UUID] = set()
    resp_hours: List[float] = []
    ratings: List[int] = []
    daily_c = weekly_c = monthly_c = 0
    by_subject: Dict[str, Dict[str, Any]] = {}
    by_teacher: Dict[str, Dict[str, Any]] = {}

    d1 = cur_now - timedelta(days=1)
    d7 = cur_now - timedelta(days=7)
    d30 = cur_now - timedelta(days=30)

    for q in all_qs:
        created = _as_utc(q.created_at) or cur_now
        if created >= d1:
            daily_c += 1
        if created >= d7:
            weekly_c += 1
        if created >= d30:
            monthly_c += 1
        if q.status in UNANSWERED_QA_STATUSES and q.first_response_at is None and created <= cutoff:
            overdue_ids.add(q.id)
        if q.first_response_at is not None:
            assigned_ref = _as_utc(q.first_assigned_at) or created
            resp_hours.append(max(0.0, (_as_utc(q.first_response_at) - assigned_ref).total_seconds() / 3600.0))
        if q.rating is not None:
            ratings.append(int(q.rating))

        s_key = q.subject.name if q.subject else str(q.subject_id)
        bs = by_subject.setdefault(s_key, {"name": s_key, "total": 0, "unanswered": 0, "resolved": 0})
        bs["total"] += 1
        if q.status in UNANSWERED_QA_STATUSES:
            bs["unanswered"] += 1
        if q.status in (QaQuestionStatus.RESOLVED.value, QaQuestionStatus.CLOSED.value):
            bs["resolved"] += 1

        t_key = q.assigned_teacher.full_name if q.assigned_teacher else "Unassigned"
        bt = by_teacher.setdefault(t_key, {"name": t_key, "total": 0, "open": 0, "unanswered": 0, "resolved": 0})
        bt["total"] += 1
        if q.status in OPEN_QA_STATUSES:
            bt["open"] += 1
        if q.status in UNANSWERED_QA_STATUSES:
            bt["unanswered"] += 1
        if q.status in (QaQuestionStatus.RESOLVED.value, QaQuestionStatus.CLOSED.value):
            bt["resolved"] += 1

    # Filtered list
    st_clean = (status_filter or "all").strip().lower()
    q_clean = (search or "").strip().lower()
    filtered = []
    for q in all_qs:
        if st_clean in ALL_QA_STATUSES and q.status != st_clean:
            continue
        if st_clean == "open" and q.status not in OPEN_QA_STATUSES:
            continue
        if subject_id is not None and q.subject_id != subject_id:
            continue
        if teacher_id is not None and q.assigned_teacher_id != teacher_id:
            continue
        if overdue_only and q.id not in overdue_ids:
            continue
        if q_clean:
            hay = f"{q.title} {q.student.full_name if q.student else ''} {q.subject.name if q.subject else ''} {q.assigned_teacher.full_name if q.assigned_teacher else ''}".lower()
            if q_clean not in hay:
                continue
        filtered.append(q)

    filtered.sort(key=lambda x: _as_utc(x.last_message_at) or cur_now, reverse=True)
    safe_per = max(5, min(100, int(per_page or 25)))
    total_filtered = len(filtered)
    total_pages = max(1, (total_filtered + safe_per - 1) // safe_per)
    safe_page = max(1, min(int(page or 1), total_pages))
    page_items = filtered[(safe_page - 1) * safe_per : safe_page * safe_per]

    return {
        "settings": cfg,
        "items": page_items,
        "overdue_ids": overdue_ids,
        "total_filtered": total_filtered,
        "page": safe_page,
        "per_page": safe_per,
        "total_pages": total_pages,
        "analytics": {
            "total": total,
            "unanswered": unanswered,
            "pending_assignment": pending,
            "overdue": len(overdue_ids),
            "resolved": resolved,
            "resolution_rate": round((resolved / total) * 100.0, 1) if total else 0.0,
            "avg_response_hours": round(sum(resp_hours) / len(resp_hours), 1) if resp_hours else None,
            "avg_rating": round(sum(ratings) / len(ratings), 2) if ratings else None,
            "rating_count": len(ratings),
            "activity_daily": daily_c,
            "activity_weekly": weekly_c,
            "activity_monthly": monthly_c,
            "by_subject": sorted(by_subject.values(), key=lambda x: -x["total"]),
            "by_teacher": sorted(by_teacher.values(), key=lambda x: -x["total"]),
        },
    }

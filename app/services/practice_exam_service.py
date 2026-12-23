import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple
from sqlalchemy import and_, desc, or_
from sqlalchemy.orm import Session, joinedload

from app.core.exam_seal import ExamSealError, seal_answer_keys, unseal_answer_keys
from app.core.timezone import now_utc, to_utc
from app.models.practice_exam import (
    PracticeExam,
    PracticeExamAssignment,
    PracticeExamBooklet,
    PracticeExamQuestion,
    PracticeExamReportingGroup,
    StudentPracticeAnswer,
    StudentPracticeAttempt,
    StudentPracticeBookletAttempt,
)
from app.models.subject import Subject
from app.models.track import AcademicTrack
from app.models.user import User
from app.services.academic_service import get_subject_by_id, get_track_by_id

SEALED_UNLOCK_DELAY_MINUTES = 30
MAX_FAILED_UNLOCK_ATTEMPTS = 5
UNLOCK_COOLDOWN_MINUTES = 5
_UNSET = object()


class PracticeExamNotFoundError(Exception):
    pass


class PracticeExamValidationError(Exception):
    pass


class PracticeExamLockedError(Exception):
    pass


class PracticeExamDeviceLockError(PracticeExamValidationError):
    pass


def _verify_attempt_device_session(
    db: Session,
    attempt: StudentPracticeAttempt,
    session_id: Optional[uuid.UUID],
) -> None:
    """Bind an IN_PROGRESS attempt to one active UserSession and block/record other devices."""
    if session_id is None or attempt.status != "IN_PROGRESS":
        return
    if attempt.active_session_id is None:
        attempt.active_session_id = session_id
        db.commit()
        db.refresh(attempt)
        return
    if attempt.active_session_id != session_id:
        attempt.multi_device_attempts = (attempt.multi_device_attempts or 0) + 1
        attempt.last_multi_device_at = now_utc()
        db.commit()
        raise PracticeExamDeviceLockError(
            "This exam is currently active on another device/session and cannot be opened from a second device."
        )


def create_practice_exam(
    db: Session,
    title: str,
    grade: str,
    academic_track_id: uuid.UUID,
    description: Optional[str] = None,
    is_timed: bool = True,
    allow_retake: bool = False,
    allow_resume: bool = False,
    deadline_at: Optional[datetime] = None,
    is_sealed_exam: bool = False,
    starts_at: Optional[datetime] = None,
) -> PracticeExam:
    clean_title = (title or "").strip()
    if not clean_title:
        raise PracticeExamValidationError("Practice exam title cannot be empty.")

    clean_grade = (grade or "").strip()
    if clean_grade.lower() in ("konkur", "graduate") or clean_grade in ("فارغ‌التحصیل", "فارغ التحصیل", "پشت کنکور"):
        clean_grade = "Konkur"
    if clean_grade not in ["10", "11", "12", "Konkur"]:
        raise PracticeExamValidationError("Valid academic grade (10, 11, 12, or Konkur) is required.")

    track = get_track_by_id(db, academic_track_id)
    if not track:
        raise PracticeExamValidationError(f"Academic track with id {academic_track_id} not found.")

    norm_starts = to_utc(starts_at) if starts_at is not None else None
    norm_deadline = to_utc(deadline_at) if deadline_at is not None else None

    if is_sealed_exam:
        if norm_starts is None or norm_deadline is None:
            raise PracticeExamValidationError(
                "Both Start Time and Deadline are required for a Scheduled Real Exam."
            )
        allow_retake = False

    if norm_starts is not None and norm_deadline is not None and norm_starts >= norm_deadline:
        raise PracticeExamValidationError("Exam start time must be strictly before the deadline.")

    exam = PracticeExam(
        title=clean_title,
        description=description.strip() if description and description.strip() else None,
        grade=clean_grade,
        academic_track_id=track.id,
        is_timed=is_timed,
        allow_retake=allow_retake,
        allow_resume=allow_resume,
        is_sealed_exam=is_sealed_exam,
        starts_at=norm_starts,
        deadline_at=norm_deadline,
        is_active=True,
    )
    db.add(exam)
    db.commit()
    db.refresh(exam)
    return exam


def update_practice_exam_deadline(
    db: Session,
    exam_id: uuid.UUID,
    deadline_at: Optional[datetime],
    starts_at: Any = _UNSET,
) -> PracticeExam:
    """Set, update, or clear the start time and hard deadline for a practice exam."""
    exam = db.query(PracticeExam).filter(PracticeExam.id == exam_id).first()
    if not exam:
        raise PracticeExamNotFoundError(f"Practice exam with id {exam_id} not found.")

    if exam.is_sealed_exam and exam.results_processed_at is not None:
        raise PracticeExamValidationError("Cannot modify schedule after exam results have been processed.")

    new_deadline = to_utc(deadline_at) if deadline_at is not None else None
    new_starts = exam.starts_at if starts_at is _UNSET else (to_utc(starts_at) if starts_at is not None else None)

    if exam.is_sealed_exam and (new_starts is None or new_deadline is None):
        raise PracticeExamValidationError(
            "Scheduled Real Exams require both a start time and a deadline."
        )
    if new_starts is not None and new_deadline is not None and new_starts >= new_deadline:
        raise PracticeExamValidationError("Exam start time must be strictly before the deadline.")

    exam.starts_at = new_starts
    exam.deadline_at = new_deadline
    db.commit()
    db.refresh(exam)
    return exam


def toggle_practice_exam_resume(db: Session, exam_id: uuid.UUID) -> PracticeExam:
    """Toggle whether students may resume an in-progress attempt with remaining time."""
    exam = db.query(PracticeExam).filter(PracticeExam.id == exam_id).first()
    if not exam:
        raise PracticeExamNotFoundError(f"Practice exam with id {exam_id} not found.")
    exam.allow_resume = not bool(exam.allow_resume)
    db.commit()
    db.refresh(exam)
    return exam


def get_practice_exam_by_id(
    db: Session, exam_id: uuid.UUID, populate_existing: bool = False
) -> Optional[PracticeExam]:
    query = db.query(PracticeExam)
    if populate_existing:
        query = query.populate_existing()
    return (
        query
        .options(
            joinedload(PracticeExam.track),
            joinedload(PracticeExam.booklets),
            joinedload(PracticeExam.reporting_groups),
            joinedload(PracticeExam.questions).joinedload(PracticeExamQuestion.subject),
            joinedload(PracticeExam.questions).joinedload(PracticeExamQuestion.reporting_group),
            joinedload(PracticeExam.assignments).joinedload(PracticeExamAssignment.student),
        )
        .filter(PracticeExam.id == exam_id)
        .first()
    )


def list_practice_exams(
    db: Session,
    grade: Optional[str] = None,
    track_id: Optional[uuid.UUID] = None,
    include_inactive: bool = True,
) -> List[PracticeExam]:
    query = db.query(PracticeExam).options(
        joinedload(PracticeExam.track),
        joinedload(PracticeExam.booklets),
    )
    if not include_inactive:
        query = query.filter(PracticeExam.is_active.is_(True))
    if grade:
        query = query.filter(PracticeExam.grade == grade)
    if track_id:
        query = query.filter(PracticeExam.academic_track_id == track_id)
    return query.order_by(desc(PracticeExam.created_at)).all()


def add_practice_exam_booklet(
    db: Session,
    practice_exam_id: uuid.UUID,
    title: str,
    pdf_file_path: str,
    pdf_file_name: str,
    question_start: int,
    question_end: int,
    duration_minutes: Optional[int] = None,
    order_index: Optional[int] = None,
) -> PracticeExamBooklet:
    # Acquire exclusive row lock on the practice exam to serialize with attempt starts
    locked_exam = (
        db.query(PracticeExam.id)
        .filter(PracticeExam.id == practice_exam_id)
        .with_for_update()
        .first()
    )
    if not locked_exam:
        raise PracticeExamNotFoundError(f"Practice exam with id {practice_exam_id} not found.")

    exam = get_practice_exam_by_id(db, practice_exam_id, populate_existing=True)
    if not exam:
        raise PracticeExamNotFoundError(f"Practice exam with id {practice_exam_id} not found.")

    has_attempts = (
        db.query(StudentPracticeAttempt.id)
        .filter(StudentPracticeAttempt.practice_exam_id == exam.id)
        .first()
    )
    if has_attempts:
        raise PracticeExamValidationError(
            "Cannot add booklets to a practice exam that already has student attempts."
        )

    if question_start <= 0 or question_end < question_start:
        raise PracticeExamValidationError("Invalid question range: start must be >= 1 and end >= start.")

    for b in exam.booklets:
        if max(question_start, b.question_start) <= min(question_end, b.question_end):
            raise PracticeExamValidationError(
                f"Question range {question_start}–{question_end} overlaps with booklet '{b.title}' ({b.question_start}–{b.question_end})."
            )

    if order_index is None:
        order_index = max((b.order_index for b in exam.booklets), default=0) + 1
    elif order_index < 1:
        raise PracticeExamValidationError("Booklet order index must be at least 1.")

    booklet = PracticeExamBooklet(
        practice_exam_id=exam.id,
        order_index=order_index,
        title=title.strip() if title else f"Booklet {order_index}",
        pdf_file_path=pdf_file_path,
        pdf_file_name=pdf_file_name,
        question_start=question_start,
        question_end=question_end,
        duration_minutes=duration_minutes if duration_minutes and duration_minutes > 0 else None,
    )
    db.add(booklet)
    db.commit()
    db.refresh(booklet)
    return booklet


def create_practice_reporting_group(
    db: Session,
    practice_exam_id: uuid.UUID,
    title: str,
) -> PracticeExamReportingGroup:
    exam = get_practice_exam_by_id(db, practice_exam_id, populate_existing=True)
    if not exam:
        raise PracticeExamNotFoundError(f"Practice exam with id {practice_exam_id} not found.")
    clean_title = (title or "").strip()
    if not clean_title:
        raise PracticeExamValidationError("Reporting group title cannot be empty.")

    group = PracticeExamReportingGroup(
        practice_exam_id=exam.id,
        title=clean_title,
    )
    db.add(group)
    db.commit()
    db.refresh(group)
    return group


def configure_practice_exam_questions(
    db: Session,
    practice_exam_id: uuid.UUID,
    question_definitions: List[Dict[str, Any]],
    seal_passkey: Optional[str] = None,
) -> List[PracticeExamQuestion]:
    """Configure questions, answer key (1, 2, 3, 4), and subject/reporting group assignment."""
    locked_exam = (
        db.query(PracticeExam.id)
        .filter(PracticeExam.id == practice_exam_id)
        .with_for_update()
        .first()
    )
    if not locked_exam:
        raise PracticeExamNotFoundError(f"Practice exam with id {practice_exam_id} not found.")

    exam = get_practice_exam_by_id(db, practice_exam_id, populate_existing=True)
    if not exam:
        raise PracticeExamNotFoundError(f"Practice exam with id {practice_exam_id} not found.")

    # Preserve historical records: forbid reconfiguring questions once attempts exist or once sealed
    if exam.is_sealed_exam and (exam.sealed_answer_key or exam.results_processed_at is not None):
        raise PracticeExamValidationError(
            "Answer keys are already encrypted and sealed for this exam."
        )

    has_attempts = db.query(StudentPracticeAttempt).filter(
        StudentPracticeAttempt.practice_exam_id == exam.id
    ).first()
    if has_attempts:
        raise PracticeExamValidationError(
            "Cannot reconfigure questions for a practice exam with existing student attempts."
        )

    track_subject_ids = {s.id for s in exam.track.subjects}
    valid_group_ids = {rg.id for rg in exam.reporting_groups}
    parsed_questions: List[Tuple[int, int, uuid.UUID, Optional[uuid.UUID]]] = []
    seen_numbers: Set[int] = set()

    for item in question_definitions:
        q_num = int(item["question_number"])
        if q_num < 1:
            raise PracticeExamValidationError(f"Question number {q_num} must be at least 1.")
        if q_num in seen_numbers:
            raise PracticeExamValidationError(f"Duplicate question number {q_num} in exam configuration.")
        seen_numbers.add(q_num)

        choice = int(item["correct_choice"])
        if choice not in [1, 2, 3, 4]:
            raise PracticeExamValidationError(f"Question {q_num} correct choice must be 1, 2, 3, or 4.")

        sub_id = uuid.UUID(str(item["subject_id"]))
        if sub_id not in track_subject_ids:
            sub = get_subject_by_id(db, sub_id)
            sub_name = sub.name if sub else str(sub_id)
            raise PracticeExamValidationError(f"Subject '{sub_name}' is not in track '{exam.track.name}'.")

        group_id = uuid.UUID(str(item["reporting_group_id"])) if item.get("reporting_group_id") else None
        if group_id is not None and group_id not in valid_group_ids:
            raise PracticeExamValidationError("Reporting group does not belong to this practice exam.")

        parsed_questions.append((q_num, choice, sub_id, group_id))

    if exam.is_sealed_exam:
        if not parsed_questions:
            raise PracticeExamValidationError("At least one question is required.")
        try:
            answer_map = {q_num: choice for q_num, choice, _, _ in parsed_questions}
            sealed_payload = seal_answer_keys(exam.id, answer_map, seal_passkey or "")
        except ExamSealError as exc:
            raise PracticeExamValidationError(str(exc)) from exc
        exam.sealed_answer_key = sealed_payload
        exam.results_processed_at = None
        exam.failed_unlock_attempts = 0
        exam.unlock_locked_until = None

    # Remove existing questions only after every incoming definition has passed validation
    for q in list(exam.questions):
        db.delete(q)
    db.flush()

    created_questions = []
    for q_num, choice, sub_id, group_id in parsed_questions:
        question = PracticeExamQuestion(
            practice_exam_id=exam.id,
            question_number=q_num,
            correct_choice=None if exam.is_sealed_exam else choice,
            subject_id=sub_id,
            reporting_group_id=group_id,
        )
        db.add(question)
        created_questions.append(question)

    db.commit()
    return created_questions


def assign_practice_exam_to_students(
    db: Session,
    practice_exam_id: uuid.UUID,
    student_ids: List[uuid.UUID],
    sync_omitted: bool = True,
    scope_ids: Optional[set[uuid.UUID]] = None,
) -> None:
    locked = (
        db.query(PracticeExam.id)
        .filter(PracticeExam.id == practice_exam_id)
        .with_for_update()
        .first()
    )
    if not locked:
        raise PracticeExamNotFoundError(f"Practice exam with id {practice_exam_id} not found.")
    exam = get_practice_exam_by_id(db, practice_exam_id, populate_existing=True)
    if not exam:
        raise PracticeExamNotFoundError(f"Practice exam with id {practice_exam_id} not found.")
    if not exam.is_active:
        raise PracticeExamValidationError("Cannot assign students to an inactive practice exam.")

    unique_ids = list(dict.fromkeys(student_ids))
    selected_set = set(unique_ids)
    newly_assigned_ids: List[uuid.UUID] = []

    for sid in unique_ids:
        existing = db.query(PracticeExamAssignment).filter(
            PracticeExamAssignment.practice_exam_id == exam.id,
            PracticeExamAssignment.student_id == sid,
        ).first()
        if not existing:
            assignment = PracticeExamAssignment(practice_exam_id=exam.id, student_id=sid)
            db.add(assignment)
            newly_assigned_ids.append(sid)

    if sync_omitted:
        existing_assignments = db.query(PracticeExamAssignment).filter(
            PracticeExamAssignment.practice_exam_id == exam.id,
        ).all()
        for existing_row in existing_assignments:
            if scope_ids is not None and existing_row.student_id not in scope_ids:
                continue
            if existing_row.student_id not in selected_set:
                db.delete(existing_row)

    db.commit()
    if newly_assigned_ids:
        try:
            from app.services.telegram_service import notify_exam_published

            students_map = {
                u.id: u
                for u in db.query(User).filter(User.id.in_(newly_assigned_ids)).all()
            }
            for sid in newly_assigned_ids:
                st = students_map.get(sid)
                if st is not None:
                    notify_exam_published(
                        db,
                        student=st,
                        exam_title=exam.title,
                        idempotency_key=f"practice_exam_published:{exam.id}:{st.id}",
                        target_path="/student/practice-exams",
                    )
        except Exception:
            pass


def get_student_available_practice_exams(
    db: Session,
    student: User,
    session_id: Optional[uuid.UUID] = None,
) -> List[PracticeExam]:
    """Retrieve practice exams eligible for student by grade/track or direct assignment."""
    assigned_exam_ids = [
        row[0]
        for row in db.query(PracticeExamAssignment.practice_exam_id)
        .filter(PracticeExamAssignment.student_id == student.id)
        .all()
    ]

    eligibility_clauses = []
    if assigned_exam_ids:
        eligibility_clauses.append(PracticeExam.id.in_(assigned_exam_ids))
    if student.grade and student.academic_track_id:
        eligibility_clauses.append(
            and_(
                PracticeExam.grade == student.grade,
                PracticeExam.academic_track_id == student.academic_track_id,
            )
        )
    if not eligibility_clauses:
        return []

    eligible_exams = (
        db.query(PracticeExam)
        .options(
            joinedload(PracticeExam.track),
            joinedload(PracticeExam.booklets),
        )
        .filter(
            PracticeExam.is_active.is_(True),
            or_(*eligibility_clauses),
        )
        .order_by(desc(PracticeExam.created_at))
        .all()
    )
    if not eligible_exams:
        return []

    exam_ids = [exam.id for exam in eligible_exams]
    student_attempts = (
        db.query(StudentPracticeAttempt)
        .filter(
            StudentPracticeAttempt.student_id == student.id,
            StudentPracticeAttempt.practice_exam_id.in_(exam_ids),
        )
        .order_by(StudentPracticeAttempt.started_at.asc())
        .all()
    )
    latest_by_exam: Dict[uuid.UUID, StudentPracticeAttempt] = {}
    for att in student_attempts:
        latest_by_exam[att.practice_exam_id] = att

    current_now = now_utc()
    for exam in eligible_exams:
        att = latest_by_exam.get(exam.id)
        if att and att.status == "IN_PROGRESS":
            finalize_expired_attempt_if_needed(db, att, exam=exam, now=current_now, commit=True)
        exam.latest_attempt = att
        exam_starts = _as_utc(getattr(exam, "starts_at", None))
        exam_deadline = _as_utc(getattr(exam, "deadline_at", None))
        exam.is_before_start = bool(exam_starts is not None and current_now < exam_starts)
        exam.is_deadline_passed = bool(exam_deadline is not None and current_now >= exam_deadline)
        exam.results_released = _are_exam_results_released(exam, current_now)
        exam.sealed_unlock_at = _get_sealed_unlock_at(exam) if getattr(exam, "is_sealed_exam", False) else None
        exam.locked_to_other_device = bool(
            att
            and att.status == "IN_PROGRESS"
            and att.active_session_id is not None
            and session_id is not None
            and att.active_session_id != session_id
        )
    return eligible_exams


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _get_sealed_unlock_at(exam: PracticeExam) -> Optional[datetime]:
    deadline = _as_utc(getattr(exam, "deadline_at", None))
    if deadline is None:
        return None
    return deadline + timedelta(minutes=SEALED_UNLOCK_DELAY_MINUTES)


def _are_exam_results_released(
    exam: PracticeExam,
    now: Optional[datetime] = None,
) -> bool:
    if not getattr(exam, "is_sealed_exam", False):
        return True
    return getattr(exam, "results_processed_at", None) is not None


def _get_attempt_effective_deadline(
    exam: PracticeExam,
    attempt: StudentPracticeAttempt,
) -> Optional[datetime]:
    """Compute the strict UTC deadline for an attempt from duration and/or exam deadline."""
    candidates: List[datetime] = []
    if attempt.is_timed:
        total_timed_minutes = sum((b.duration_minutes or 0) for b in exam.booklets)
        if total_timed_minutes > 0:
            att_start = _as_utc(attempt.started_at)
            if att_start is not None:
                candidates.append(att_start + timedelta(minutes=total_timed_minutes))
    exam_deadline = _as_utc(getattr(exam, "deadline_at", None))
    if exam_deadline is not None:
        candidates.append(exam_deadline)
    return min(candidates) if candidates else None


def finalize_expired_attempt_if_needed(
    db: Session,
    attempt: StudentPracticeAttempt,
    exam: Optional[PracticeExam] = None,
    now: Optional[datetime] = None,
    commit: bool = True,
) -> bool:
    """Auto-submit and grade an IN_PROGRESS attempt if its time budget or exam deadline has passed."""
    if attempt.status != "IN_PROGRESS":
        return False

    if exam is None:
        exam = get_practice_exam_by_id(db, attempt.practice_exam_id)
    if not exam:
        return False

    current_now = now or now_utc()
    effective_deadline = _get_attempt_effective_deadline(exam, attempt)

    is_expired = effective_deadline is not None and current_now >= effective_deadline
    if not is_expired:
        # Also finalize if the active/last booklet expired and no remaining booklet exists
        booklet_attempts = (
            db.query(StudentPracticeBookletAttempt)
            .filter(StudentPracticeBookletAttempt.attempt_id == attempt.id)
            .all()
        )
        booklets_by_id = {b.id: b for b in exam.booklets}
        max_order = max(
            (booklets_by_id[ba.booklet_id].order_index for ba in booklet_attempts if ba.booklet_id in booklets_by_id),
            default=-1,
        )
        has_remaining_booklet = any(b.order_index > max_order for b in exam.booklets)
        if not has_remaining_booklet and booklet_attempts:
            last_ba = max(
                booklet_attempts,
                key=lambda ba: booklets_by_id[ba.booklet_id].order_index if ba.booklet_id in booklets_by_id else -1,
            )
            if attempt.is_timed and last_ba.expires_at:
                last_exp = _as_utc(last_ba.expires_at)
                if last_exp is not None and current_now >= last_exp:
                    is_expired = True
                    effective_deadline = effective_deadline or last_exp

    if not is_expired:
        return False

    booklet_attempts = (
        db.query(StudentPracticeBookletAttempt)
        .filter(StudentPracticeBookletAttempt.attempt_id == attempt.id)
        .all()
    )
    for ba in booklet_attempts:
        if not ba.is_locked:
            ba.is_locked = True
            ba_exp = _as_utc(ba.expires_at)
            if ba_exp is not None:
                ba.locked_at = min(current_now, ba_exp)
            elif effective_deadline is not None:
                ba.locked_at = min(current_now, effective_deadline)
            else:
                ba.locked_at = current_now

    attempt.status = "COMPLETED"
    attempt.completed_at = min(current_now, effective_deadline) if effective_deadline is not None else current_now
    db.flush()
    if _are_exam_results_released(exam, current_now):
        calculate_practice_exam_results(db, attempt.id, commit=commit)
    elif commit:
        db.commit()
        db.refresh(attempt)
    return True


def start_practice_attempt(
    db: Session,
    student: User,
    practice_exam_id: uuid.UUID,
    session_id: Optional[uuid.UUID] = None,
) -> StudentPracticeAttempt:
    # Concurrency control: lock student row then share-lock exam row to serialize against booklet/question changes
    db.query(User.id).filter(User.id == student.id).with_for_update().first()
    db.query(PracticeExam.id).filter(PracticeExam.id == practice_exam_id).with_for_update(read=True).first()

    exam = get_practice_exam_by_id(db, practice_exam_id, populate_existing=True)
    if not exam:
        raise PracticeExamNotFoundError(f"Practice exam with id {practice_exam_id} not found.")
    if not exam.is_active:
        raise PracticeExamValidationError("This practice exam is not currently active.")

    has_direct_assignment = any(a.student_id == student.id for a in exam.assignments)
    is_eligible = student.grade == exam.grade and student.academic_track_id == exam.academic_track_id
    if not (has_direct_assignment or is_eligible):
        raise PracticeExamValidationError("You are not eligible to take this practice exam.")

    if not exam.booklets:
        raise PracticeExamValidationError("This practice exam has no PDF booklets configured.")

    now = now_utc()
    exam_starts = _as_utc(getattr(exam, "starts_at", None))
    exam_deadline = _as_utc(getattr(exam, "deadline_at", None))

    if exam_starts is not None and now < exam_starts:
        raise PracticeExamValidationError("This practice exam has not started yet.")

    # Handle existing in-progress attempt: auto-submit if expired, otherwise resume
    existing = (
        db.query(StudentPracticeAttempt)
        .filter(
            StudentPracticeAttempt.student_id == student.id,
            StudentPracticeAttempt.practice_exam_id == exam.id,
            StudentPracticeAttempt.status == "IN_PROGRESS",
        )
        .first()
    )
    if existing:
        if finalize_expired_attempt_if_needed(db, existing, exam=exam, now=now, commit=True):
            if getattr(exam, "is_sealed_exam", False) and not _are_exam_results_released(exam, now):
                raise PracticeExamValidationError(
                    "Your exam attempt has been submitted. Results will be available after the deadline + 30 minutes once processed."
                )
            if exam_deadline is not None and now >= exam_deadline:
                raise PracticeExamValidationError(
                    "The deadline for this practice exam has passed. Your attempt has been automatically submitted."
                )
            if not getattr(exam, "allow_retake", False):
                raise PracticeExamValidationError(
                    "Time has expired and your exam has been automatically submitted. You may review your results."
                )
        else:
            _verify_attempt_device_session(db, existing, session_id)
            return existing

    if exam_deadline is not None and now >= exam_deadline:
        raise PracticeExamValidationError("The deadline for this practice exam has passed.")

    # If already completed and retakes are not permitted, forbid starting a new attempt
    completed_attempt = (
        db.query(StudentPracticeAttempt)
        .filter(
            StudentPracticeAttempt.student_id == student.id,
            StudentPracticeAttempt.practice_exam_id == exam.id,
            StudentPracticeAttempt.status == "COMPLETED",
        )
        .first()
    )
    if completed_attempt and not getattr(exam, "allow_retake", False):
        if getattr(exam, "is_sealed_exam", False) and not _are_exam_results_released(exam, now):
            raise PracticeExamValidationError(
                "Your exam attempt has been submitted. Results will be available after the deadline + 30 minutes once processed."
            )
        raise PracticeExamValidationError("Retakes are not permitted for this practice exam. You may review your completed results.")

    attempt = StudentPracticeAttempt(
        student_id=student.id,
        practice_exam_id=exam.id,
        is_timed=exam.is_timed,
        status="IN_PROGRESS",
        started_at=now,
        active_session_id=session_id,
    )
    db.add(attempt)
    db.flush()

    # Unlock first booklet, capping expires_at by exam.deadline_at if set
    first_booklet = exam.booklets[0]
    expires = None
    if exam.is_timed and first_booklet.duration_minutes:
        expires = attempt.started_at + timedelta(minutes=first_booklet.duration_minutes)
    if exam_deadline is not None:
        expires = min(expires, exam_deadline) if expires is not None else exam_deadline

    b_attempt = StudentPracticeBookletAttempt(
        attempt_id=attempt.id,
        booklet_id=first_booklet.id,
        started_at=attempt.started_at,
        expires_at=expires,
        is_locked=False,
    )
    db.add(b_attempt)
    db.commit()
    db.refresh(attempt)
    return attempt


def get_student_booklet_state(
    db: Session,
    attempt_id: uuid.UUID,
    booklet_id: uuid.UUID,
    student_id: Optional[uuid.UUID] = None,
    session_id: Optional[uuid.UUID] = None,
) -> Dict[str, Any]:
    """Retrieve booklet questions, current timer state, and enforce server-side expiration."""
    attempt = db.query(StudentPracticeAttempt).filter(StudentPracticeAttempt.id == attempt_id).first()
    if not attempt:
        raise PracticeExamNotFoundError("Attempt not found.")
    if student_id is not None and attempt.student_id != student_id:
        raise PracticeExamValidationError("Unauthorized access to this practice exam attempt.")
    if attempt.status == "IN_PROGRESS":
        _verify_attempt_device_session(db, attempt, session_id)

    booklet = db.query(PracticeExamBooklet).filter(PracticeExamBooklet.id == booklet_id).first()
    if not booklet:
        raise PracticeExamNotFoundError("Booklet not found.")

    b_attempt = (
        db.query(StudentPracticeBookletAttempt)
        .filter(
            StudentPracticeBookletAttempt.attempt_id == attempt.id,
            StudentPracticeBookletAttempt.booklet_id == booklet.id,
        )
        .first()
    )

    exam = get_practice_exam_by_id(db, attempt.practice_exam_id)
    exam_deadline = _as_utc(getattr(exam, "deadline_at", None)) if exam else None

    effective_exp: Optional[datetime] = None
    if b_attempt and (attempt.is_timed or exam_deadline is not None) and b_attempt.expires_at:
        effective_exp = _as_utc(b_attempt.expires_at)
    if exam_deadline is not None:
        effective_exp = min(effective_exp, exam_deadline) if effective_exp is not None else exam_deadline

    now = now_utc()
    # Server-side timer & deadline enforcement
    if b_attempt and not b_attempt.is_locked and effective_exp is not None and now >= effective_exp:
        b_attempt.is_locked = True
        b_attempt.locked_at = effective_exp
        db.commit()

    if attempt.status == "IN_PROGRESS":
        finalize_expired_attempt_if_needed(db, attempt, exam=exam, now=now, commit=True)

    is_unlocked = b_attempt is not None and not b_attempt.is_locked
    is_completed_attempt = attempt.status == "COMPLETED" and b_attempt is not None
    can_access_questions = is_unlocked or is_completed_attempt

    if can_access_questions:
        answers = (
            db.query(StudentPracticeAnswer)
            .filter(
                StudentPracticeAnswer.attempt_id == attempt.id,
                StudentPracticeAnswer.question_number >= booklet.question_start,
                StudentPracticeAnswer.question_number <= booklet.question_end,
            )
            .all()
        )
        answers_map = {a.question_number: a.selected_choice for a in answers}

        questions = (
            db.query(PracticeExamQuestion)
            .filter(
                PracticeExamQuestion.practice_exam_id == attempt.practice_exam_id,
                PracticeExamQuestion.question_number >= booklet.question_start,
                PracticeExamQuestion.question_number <= booklet.question_end,
            )
            .order_by(PracticeExamQuestion.question_number)
            .all()
        )
    else:
        answers_map = {}
        questions = []

    remaining_seconds = 0
    if b_attempt and not b_attempt.is_locked and effective_exp is not None:
        diff = (effective_exp - now).total_seconds()
        remaining_seconds = max(0, int(diff))

    return {
        "attempt": attempt,
        "booklet": booklet,
        "booklet_attempt": b_attempt,
        "is_locked": b_attempt.is_locked if b_attempt else True,
        "remaining_seconds": remaining_seconds,
        "questions": questions,
        "answers_map": answers_map,
    }


def save_student_answer(
    db: Session,
    student: User,
    attempt_id: uuid.UUID,
    booklet_id: uuid.UUID,
    question_number: int,
    selected_choice: Optional[int],
    session_id: Optional[uuid.UUID] = None,
) -> StudentPracticeAnswer:
    """Immediately persist or update a student's answer for a single question."""
    attempt = db.query(StudentPracticeAttempt).filter(StudentPracticeAttempt.id == attempt_id).first()
    if not attempt:
        raise PracticeExamNotFoundError("Attempt not found.")
    if attempt.student_id != student.id:
        raise PracticeExamValidationError("Unauthorized access to this practice exam attempt.")
    if attempt.status != "IN_PROGRESS":
        raise PracticeExamValidationError("Practice exam attempt is not active.")
    _verify_attempt_device_session(db, attempt, session_id)

    booklet = db.query(PracticeExamBooklet).filter(
        PracticeExamBooklet.id == booklet_id,
        PracticeExamBooklet.practice_exam_id == attempt.practice_exam_id,
    ).first()
    if not booklet:
        raise PracticeExamNotFoundError("Booklet not found.")

    b_attempt = (
        db.query(StudentPracticeBookletAttempt)
        .filter(
            StudentPracticeBookletAttempt.attempt_id == attempt.id,
            StudentPracticeBookletAttempt.booklet_id == booklet.id,
        )
        .with_for_update()
        .first()
    )
    if not b_attempt or b_attempt.is_locked:
        raise PracticeExamLockedError("This booklet is locked. Answers cannot be modified.")

    exam = get_practice_exam_by_id(db, attempt.practice_exam_id)
    exam_deadline = _as_utc(getattr(exam, "deadline_at", None)) if exam else None
    effective_exp: Optional[datetime] = None
    if attempt.is_timed and b_attempt.expires_at:
        effective_exp = _as_utc(b_attempt.expires_at)
    if exam_deadline is not None:
        effective_exp = min(effective_exp, exam_deadline) if effective_exp is not None else exam_deadline

    now = now_utc()
    if effective_exp is not None and now >= effective_exp:
        b_attempt.is_locked = True
        b_attempt.locked_at = effective_exp
        db.commit()
        finalize_expired_attempt_if_needed(db, attempt, exam=exam, now=now, commit=True)
        raise PracticeExamLockedError("Time has expired for this booklet. Answers cannot be modified.")

    if not (booklet.question_start <= question_number <= booklet.question_end):
        raise PracticeExamValidationError(
            f"Question {question_number} is outside the question range for this booklet ({booklet.question_start}–{booklet.question_end})."
        )

    q_def = (
        db.query(PracticeExamQuestion)
        .filter(
            PracticeExamQuestion.practice_exam_id == attempt.practice_exam_id,
            PracticeExamQuestion.question_number == question_number,
        )
        .first()
    )
    if not q_def:
        raise PracticeExamValidationError(f"Question {question_number} does not exist in this practice exam.")

    if isinstance(selected_choice, str) and selected_choice.strip() == "":
        selected_choice = None
    if isinstance(selected_choice, bool) or (selected_choice is not None and selected_choice not in [1, 2, 3, 4]):
        raise PracticeExamValidationError(f"Invalid choice '{selected_choice}' for question {question_number}. Must be 1, 2, 3, or 4.")

    ans_rec = (
        db.query(StudentPracticeAnswer)
        .filter(
            StudentPracticeAnswer.attempt_id == attempt.id,
            StudentPracticeAnswer.question_number == question_number,
        )
        .first()
    )
    if not ans_rec:
        ans_rec = StudentPracticeAnswer(
            attempt_id=attempt.id,
            booklet_attempt_id=b_attempt.id,
            question_number=question_number,
            selected_choice=selected_choice,
        )
        db.add(ans_rec)
    else:
        if ans_rec.booklet_attempt_id != b_attempt.id:
            raise PracticeExamLockedError(f"Question {question_number} belongs to another booklet and cannot be modified.")
        ans_rec.selected_choice = selected_choice
        if selected_choice is None:
            ans_rec.is_correct = None

    db.commit()
    db.refresh(ans_rec)
    return ans_rec


def submit_booklet_answers(
    db: Session,
    student: User,
    attempt_id: uuid.UUID,
    booklet_id: uuid.UUID,
    answers: Dict[int, Optional[int]],
    advance_to_next: bool = False,
    session_id: Optional[uuid.UUID] = None,
) -> Dict[str, Any]:
    """Save answers for questions in a booklet and optionally lock/advance to next booklet."""
    state = get_student_booklet_state(
        db,
        attempt_id,
        booklet_id,
        student_id=student.id,
        session_id=session_id,
    )
    attempt = state["attempt"]
    booklet = state["booklet"]

    # Concurrency control: atomically lock the booklet attempt row to prevent writes after expiration/lock
    b_attempt = (
        db.query(StudentPracticeBookletAttempt)
        .filter(
            StudentPracticeBookletAttempt.attempt_id == attempt.id,
            StudentPracticeBookletAttempt.booklet_id == booklet.id,
        )
        .with_for_update()
        .first()
    )
    if not b_attempt:
        raise PracticeExamValidationError("Booklet is not unlocked for this attempt.")

    # Concurrency control: refresh attempt to observe status committed by concurrent requests
    db.refresh(attempt)
    if attempt.status == "COMPLETED":
        db.commit()
        if not advance_to_next:
            raise PracticeExamLockedError("Time has expired for this booklet. Answers cannot be modified.")
        return {"advanced": False, "completed": True, "next_booklet_id": None}

    exam = get_practice_exam_by_id(db, attempt.practice_exam_id)
    exam_deadline = _as_utc(getattr(exam, "deadline_at", None)) if exam else None
    effective_exp: Optional[datetime] = None
    if attempt.is_timed and b_attempt.expires_at:
        effective_exp = _as_utc(b_attempt.expires_at)
    if exam_deadline is not None:
        effective_exp = min(effective_exp, exam_deadline) if effective_exp is not None else exam_deadline

    now = now_utc()
    is_time_expired = False
    if effective_exp is not None and now >= effective_exp:
        is_time_expired = True
        if not b_attempt.is_locked:
            b_attempt.is_locked = True
            b_attempt.locked_at = effective_exp

    # Reject answer modification if booklet is already locked or expired
    if not advance_to_next:
        if b_attempt.is_locked or is_time_expired:
            db.commit()
            if is_time_expired:
                raise PracticeExamLockedError("Time has expired for this booklet. Answers cannot be modified.")
            raise PracticeExamLockedError("This booklet is locked. Answers cannot be modified.")

    # Only save new answers if booklet was not already locked or expired
    if not b_attempt.is_locked and not is_time_expired:
        valid_q_nums = {
            q.question_number for q in state["questions"]
            if booklet.question_start <= q.question_number <= booklet.question_end
        }

        for q_num, choice in answers.items():
            if q_num not in valid_q_nums:
                continue
            if isinstance(choice, str) and choice.strip() == "":
                choice = None
            if isinstance(choice, bool) or (choice is not None and choice not in [1, 2, 3, 4]):
                raise PracticeExamValidationError(f"Invalid choice '{choice}' for question {q_num}. Must be 1, 2, 3, or 4.")

            ans_rec = (
                db.query(StudentPracticeAnswer)
                .filter(
                    StudentPracticeAnswer.attempt_id == attempt.id,
                    StudentPracticeAnswer.question_number == q_num,
                )
                .first()
            )
            if not ans_rec:
                if choice is None:
                    continue
                ans_rec = StudentPracticeAnswer(
                    attempt_id=attempt.id,
                    booklet_attempt_id=b_attempt.id,
                    question_number=q_num,
                    selected_choice=choice,
                )
                db.add(ans_rec)
            else:
                if ans_rec.booklet_attempt_id != b_attempt.id:
                    raise PracticeExamLockedError(f"Question {q_num} belongs to another booklet and cannot be modified.")
                ans_rec.selected_choice = choice
                if choice is None:
                    ans_rec.is_correct = None
                ans_rec.booklet_attempt_id = b_attempt.id

        db.flush()

    if advance_to_next:
        b_attempt.is_locked = True
        if not b_attempt.locked_at:
            b_attempt.locked_at = now

        db.refresh(attempt)
        if attempt.status == "COMPLETED":
            db.commit()
            return {"advanced": False, "completed": True, "next_booklet_id": None}

        exam_booklets = (
            db.query(PracticeExamBooklet)
            .filter(PracticeExamBooklet.practice_exam_id == attempt.practice_exam_id)
            .order_by(PracticeExamBooklet.order_index)
            .all()
        )
        attempt_deadline = _get_attempt_effective_deadline(exam, attempt) if exam else None

        # Anchor expired booklet transitions to their scheduled expiration rather than wall-clock now
        anchor_time = now
        if is_time_expired and b_attempt.locked_at:
            locked_utc = b_attempt.locked_at
            if locked_utc.tzinfo is None:
                locked_utc = locked_utc.replace(tzinfo=timezone.utc)
            anchor_time = min(now, locked_utc)

        remaining_booklets = [b for b in exam_booklets if b.order_index > booklet.order_index]
        for next_booklet in remaining_booklets:
            existing_next = (
                db.query(StudentPracticeBookletAttempt)
                .filter(
                    StudentPracticeBookletAttempt.attempt_id == attempt.id,
                    StudentPracticeBookletAttempt.booklet_id == next_booklet.id,
                )
                .first()
            )
            if existing_next:
                if existing_next.is_locked:
                    anchor_time = existing_next.locked_at or anchor_time
                    if anchor_time.tzinfo is None:
                        anchor_time = anchor_time.replace(tzinfo=timezone.utc)
                    continue
                db.commit()
                return {"advanced": True, "completed": False, "next_booklet_id": str(next_booklet.id)}

            next_expires = None
            if attempt.is_timed and next_booklet.duration_minutes:
                next_expires = anchor_time + timedelta(minutes=next_booklet.duration_minutes)
            if attempt_deadline is not None:
                next_expires = min(next_expires, attempt_deadline) if next_expires is not None else attempt_deadline

            if next_expires is not None and now >= next_expires:
                # Booklet's window from start time has already elapsed; lock and keep advancing
                expired_ba = StudentPracticeBookletAttempt(
                    attempt_id=attempt.id,
                    booklet_id=next_booklet.id,
                    started_at=anchor_time,
                    expires_at=next_expires,
                    is_locked=True,
                    locked_at=next_expires,
                )
                db.add(expired_ba)
                anchor_time = next_expires
                continue

            next_b_attempt = StudentPracticeBookletAttempt(
                attempt_id=attempt.id,
                booklet_id=next_booklet.id,
                started_at=anchor_time,
                expires_at=next_expires,
                is_locked=False,
            )
            db.add(next_b_attempt)
            db.commit()
            return {"advanced": True, "completed": False, "next_booklet_id": str(next_booklet.id)}

        attempt.status = "COMPLETED"
        attempt.completed_at = now
        db.flush()
        if exam and not _are_exam_results_released(exam, now):
            db.commit()
            db.refresh(attempt)
            return {
                "advanced": False,
                "completed": True,
                "next_booklet_id": None,
                "results_pending": True,
            }
        calculate_practice_exam_results(db, attempt.id, commit=True)
        return {
            "advanced": False,
            "completed": True,
            "next_booklet_id": None,
            "results_pending": False,
        }

    db.commit()
    return {"advanced": False, "completed": False, "next_booklet_id": None}


def calculate_practice_exam_results(
    db: Session,
    attempt_id: uuid.UUID,
    commit: bool = True,
) -> StudentPracticeAttempt:
    """Calculate correct, incorrect, unanswered, and percentages per group and overall."""
    attempt = (
        db.query(StudentPracticeAttempt)
        .options(
            joinedload(StudentPracticeAttempt.practice_exam).joinedload(PracticeExam.questions),
            joinedload(StudentPracticeAttempt.answers),
        )
        .filter(StudentPracticeAttempt.id == attempt_id)
        .first()
    )
    if not attempt:
        raise PracticeExamNotFoundError("Attempt not found.")
    if attempt.status != "COMPLETED":
        raise PracticeExamValidationError("Results and answer-key feedback are only available after the exam attempt is completed.")

    exam = attempt.practice_exam
    if not _are_exam_results_released(exam, now_utc()):
        raise PracticeExamValidationError(
            "Results are sealed until 30 minutes after the exam deadline and tutor processing."
        )
    if any(q.correct_choice is None for q in exam.questions):
        raise PracticeExamValidationError("Answer key has not been unlocked yet.")

    questions_by_num = {q.question_number: q for q in exam.questions}
    answers_by_num = {a.question_number: a for a in attempt.answers}

    total_correct = 0
    total_incorrect = 0
    total_unanswered = 0

    for q_num, q in questions_by_num.items():
        ans = answers_by_num.get(q_num)
        choice = ans.selected_choice if ans else None
        if choice is not None:
            if choice == q.correct_choice:
                total_correct += 1
                if ans:
                    ans.is_correct = True
            else:
                total_incorrect += 1
                if ans:
                    ans.is_correct = False
        else:
            total_unanswered += 1
            if ans:
                ans.is_correct = None

    total_q = len(exam.questions)
    if total_q > 0:
        raw_pct = ((3 * total_correct - total_incorrect) / (3 * total_q)) * 100
        overall_pct = round(raw_pct, 2)
    else:
        overall_pct = 0.0

    attempt.total_correct = total_correct
    attempt.total_incorrect = total_incorrect
    attempt.total_unanswered = total_unanswered
    attempt.overall_percentage = overall_pct
    if commit:
        db.commit()
        db.refresh(attempt)
    else:
        db.flush()
    return attempt


def get_practice_exam_detailed_results(
    db: Session,
    attempt_id: uuid.UUID,
    mark_student_viewed: bool = False,
) -> Dict[str, Any]:
    """Breakdown of practice exam results by configured reporting groups and individual subjects."""
    attempt = (
        db.query(StudentPracticeAttempt)
        .options(
            joinedload(StudentPracticeAttempt.student),
            joinedload(StudentPracticeAttempt.practice_exam).joinedload(PracticeExam.reporting_groups),
            joinedload(StudentPracticeAttempt.practice_exam)
            .joinedload(PracticeExam.questions)
            .joinedload(PracticeExamQuestion.subject),
            joinedload(StudentPracticeAttempt.practice_exam)
            .joinedload(PracticeExam.questions)
            .joinedload(PracticeExamQuestion.reporting_group),
            joinedload(StudentPracticeAttempt.answers),
        )
        .filter(StudentPracticeAttempt.id == attempt_id)
        .first()
    )
    if not attempt:
        raise PracticeExamNotFoundError("Attempt not found.")
    if attempt.status != "COMPLETED":
        raise PracticeExamValidationError("Results and answer-key feedback are only available after the exam attempt is completed.")

    exam = attempt.practice_exam
    now = now_utc()
    if not _are_exam_results_released(exam, now):
        raise PracticeExamValidationError(
            "Results are sealed until 30 minutes after the exam deadline and tutor processing."
        )
    if any(q.correct_choice is None for q in exam.questions):
        raise PracticeExamValidationError("Answer key has not been unlocked yet.")

    if mark_student_viewed and attempt.result_viewed_at is None:
        attempt.result_viewed_at = now
        db.commit()
        db.refresh(attempt)

    questions = sorted(exam.questions, key=lambda q: q.question_number)
    answers_map = {a.question_number: a.selected_choice for a in attempt.answers}

    # Group questions by reporting group or subject
    groups_data: Dict[str, Dict[str, Any]] = {}
    subjects_data: Dict[str, Dict[str, Any]] = {}

    for q in questions:
        choice = answers_map.get(q.question_number)
        is_corr = choice == q.correct_choice if choice is not None else False
        is_incorr = choice is not None and choice != q.correct_choice
        is_unans = choice is None

        # 1. Reporting Group breakdown
        g_name = q.reporting_group.title if q.reporting_group else q.subject.name
        if g_name not in groups_data:
            groups_data[g_name] = {"name": g_name, "total": 0, "correct": 0, "incorrect": 0, "unanswered": 0}
        groups_data[g_name]["total"] += 1
        if is_corr:
            groups_data[g_name]["correct"] += 1
        elif is_incorr:
            groups_data[g_name]["incorrect"] += 1
        elif is_unans:
            groups_data[g_name]["unanswered"] += 1

        # 2. Individual Subject breakdown
        s_name = q.subject.name
        if s_name not in subjects_data:
            subjects_data[s_name] = {"name": s_name, "total": 0, "correct": 0, "incorrect": 0, "unanswered": 0}
        subjects_data[s_name]["total"] += 1
        if is_corr:
            subjects_data[s_name]["correct"] += 1
        elif is_incorr:
            subjects_data[s_name]["incorrect"] += 1
        elif is_unans:
            subjects_data[s_name]["unanswered"] += 1

    for d in [groups_data, subjects_data]:
        for item in d.values():
            tot = item["total"]
            c = item["correct"]
            inc = item["incorrect"]
            item["percentage"] = round(((3 * c - inc) / (3 * tot)) * 100, 2) if tot > 0 else 0.0

    return {
        "attempt": attempt,
        "exam": exam,
        "overall_percentage": attempt.overall_percentage,
        "total_correct": attempt.total_correct,
        "total_incorrect": attempt.total_incorrect,
        "total_unanswered": attempt.total_unanswered,
        "total_questions": len(questions),
        "reporting_groups": list(groups_data.values()),
        "individual_subjects": list(subjects_data.values()),
        "questions": questions,
        "answers_map": answers_map,
    }


def process_sealed_practice_exam(
    db: Session,
    exam_id: uuid.UUID,
    passkey: str,
    solution_pdf_path: Optional[str] = None,
    solution_pdf_name: Optional[str] = None,
) -> Tuple[PracticeExam, Optional[str]]:
    """
    Unlock a sealed real exam whenever the tutor submits the passkey,
    decrypt the answer keys, finalize any open attempts, and compute all student results.
    Returns (exam, previous_solution_pdf_path).
    """
    locked_row = (
        db.query(PracticeExam.id)
        .filter(PracticeExam.id == exam_id)
        .with_for_update()
        .first()
    )
    if not locked_row:
        raise PracticeExamNotFoundError(f"Practice exam with id {exam_id} not found.")

    exam = get_practice_exam_by_id(db, exam_id, populate_existing=True)
    if not exam:
        raise PracticeExamNotFoundError(f"Practice exam with id {exam_id} not found.")
    if not exam.is_sealed_exam:
        raise PracticeExamValidationError("Only Scheduled Real Exams use sealed passkey processing.")
    if exam.results_processed_at is not None:
        raise PracticeExamValidationError("Results for this exam have already been processed.")

    now = now_utc()

    if exam.unlock_locked_until is not None:
        locked_until = _as_utc(exam.unlock_locked_until)
        if locked_until is not None and now < locked_until:
            raise PracticeExamValidationError(
                "Too many invalid passkey attempts. Please wait a few minutes before trying again."
            )

    if not exam.sealed_answer_key:
        raise PracticeExamValidationError("No encrypted answer key has been configured for this exam.")

    try:
        decrypted_keys = unseal_answer_keys(exam.id, exam.sealed_answer_key, passkey)
    except ExamSealError as exc:
        exam.failed_unlock_attempts = (exam.failed_unlock_attempts or 0) + 1
        if exam.failed_unlock_attempts >= MAX_FAILED_UNLOCK_ATTEMPTS:
            exam.unlock_locked_until = now + timedelta(minutes=UNLOCK_COOLDOWN_MINUTES)
        db.commit()
        raise PracticeExamValidationError("Invalid passkey. Could not unlock exam answer key.") from exc

    for q in exam.questions:
        ch = decrypted_keys.get(q.question_number)
        if ch not in (1, 2, 3, 4):
            raise PracticeExamValidationError(
                f"Decrypted answer key is missing a valid choice for question #{q.question_number}."
            )
        q.correct_choice = ch

    exam.failed_unlock_attempts = 0
    exam.unlock_locked_until = None
    exam.results_processed_at = now
    exam.sealed_answer_key = None

    old_pdf_path: Optional[str] = None
    if solution_pdf_path:
        old_pdf_path = exam.solution_pdf_path
        exam.solution_pdf_path = solution_pdf_path
        exam.solution_pdf_name = solution_pdf_name

    # Force-finalize any remaining in-progress attempts before grading
    attempts = (
        db.query(StudentPracticeAttempt)
        .filter(StudentPracticeAttempt.practice_exam_id == exam.id)
        .all()
    )
    deadline_utc = _as_utc(exam.deadline_at) or now
    for att in attempts:
        if att.status == "IN_PROGRESS":
            booklet_attempts = (
                db.query(StudentPracticeBookletAttempt)
                .filter(StudentPracticeBookletAttempt.attempt_id == att.id)
                .all()
            )
            for ba in booklet_attempts:
                if not ba.is_locked:
                    ba.is_locked = True
                    ba_exp = _as_utc(ba.expires_at)
                    ba.locked_at = min(now, ba_exp) if ba_exp is not None else min(now, deadline_utc)
            att.status = "COMPLETED"
            eff = _get_attempt_effective_deadline(exam, att)
            att.completed_at = min(now, eff) if eff is not None else min(now, deadline_utc)

    db.flush()

    for att in attempts:
        if att.status == "COMPLETED":
            calculate_practice_exam_results(db, att.id, commit=False)

    db.commit()
    db.refresh(exam)
    try:
        from app.services.telegram_service import notify_exam_graded

        for att in attempts:
            if att.status == "COMPLETED":
                db.refresh(att)
                st = db.get(User, att.student_id)
                if st is not None:
                    pct = getattr(att, "overall_percentage", None)
                    score_txt = f"{pct:.1f}%" if pct is not None else "نتیجه آزمون آماده شد"
                    notify_exam_graded(
                        db,
                        student=st,
                        exam_title=exam.title,
                        idempotency_key=f"exam_graded:{att.id}",
                        score_line=score_txt,
                        target_path=f"/student/practice-exams/attempts/{att.id}/results",
                    )
    except Exception:
        pass
    return exam, old_pdf_path


def save_practice_exam_solution_pdf(
    db: Session,
    exam_id: uuid.UUID,
    solution_pdf_path: str,
    solution_pdf_name: str,
) -> Tuple[PracticeExam, Optional[str]]:
    """Attach or replace the official Answer Key & Explanations PDF after processing (or on standard exams)."""
    exam = db.query(PracticeExam).filter(PracticeExam.id == exam_id).first()
    if not exam:
        raise PracticeExamNotFoundError(f"Practice exam with id {exam_id} not found.")

    if exam.is_sealed_exam and not _are_exam_results_released(exam, now_utc()):
        raise PracticeExamValidationError(
            "Unlock and process exam results with your passkey before uploading the solutions PDF."
        )

    old_pdf_path = exam.solution_pdf_path
    exam.solution_pdf_path = solution_pdf_path
    exam.solution_pdf_name = solution_pdf_name
    db.commit()
    db.refresh(exam)
    try:
        from app.services.telegram_service import notify_exam_graded

        for att in attempts:
            if att.status == "COMPLETED":
                db.refresh(att)
                st = db.get(User, att.student_id)
                if st is not None:
                    pct = getattr(att, "overall_percentage", None)
                    score_txt = f"{pct:.1f}%" if pct is not None else "نتیجه آزمون آماده شد"
                    notify_exam_graded(
                        db,
                        student=st,
                        exam_title=exam.title,
                        idempotency_key=f"exam_graded:{att.id}",
                        score_line=score_txt,
                        target_path=f"/student/practice-exams/attempts/{att.id}/results",
                    )
    except Exception:
        pass
    return exam, old_pdf_path


def reset_practice_attempt_device_lock(
    db: Session,
    attempt_id: uuid.UUID,
) -> StudentPracticeAttempt:
    """Allow a tutor to clear the device/session lock on an in-progress attempt."""
    attempt = db.query(StudentPracticeAttempt).filter(StudentPracticeAttempt.id == attempt_id).first()
    if not attempt:
        raise PracticeExamNotFoundError("Attempt not found.")
    attempt.active_session_id = None
    db.commit()
    db.refresh(attempt)
    return attempt


def get_practice_exam_question_analytics(
    db: Session,
    exam: PracticeExam,
) -> Optional[Dict[str, Any]]:
    """Aggregate per-question correct, incorrect, and unanswered counts across completed attempts."""
    if exam.is_sealed_exam and not _are_exam_results_released(exam):
        return None
    if not exam.questions or any(q.correct_choice is None for q in exam.questions):
        return None

    completed_ids = [a.id for a in exam.attempts if a.status == "COMPLETED"]
    if not completed_ids:
        return None

    all_answers = (
        db.query(
            StudentPracticeAnswer.attempt_id,
            StudentPracticeAnswer.question_number,
            StudentPracticeAnswer.selected_choice,
        )
        .filter(StudentPracticeAnswer.attempt_id.in_(completed_ids))
        .all()
    )
    ans_lookup: Dict[Tuple[uuid.UUID, int], Optional[int]] = {
        (row[0], row[1]): row[2] for row in all_answers
    }

    total_attempts = len(completed_ids)
    q_stats: List[Dict[str, Any]] = []
    for q in sorted(exam.questions, key=lambda x: x.question_number):
        correct = 0
        incorrect = 0
        unanswered = 0
        for aid in completed_ids:
            ch = ans_lookup.get((aid, q.question_number))
            if ch is None:
                unanswered += 1
            elif ch == q.correct_choice:
                correct += 1
            else:
                incorrect += 1
        q_stats.append(
            {
                "question_number": q.question_number,
                "subject_name": q.subject.name if q.subject else "",
                "correct": correct,
                "incorrect": incorrect,
                "unanswered": unanswered,
                "missed": incorrect + unanswered,
            }
        )

    most_incorrect = max(q_stats, key=lambda x: (x["incorrect"], -x["question_number"])) if q_stats else None
    most_unanswered = max(q_stats, key=lambda x: (x["unanswered"], -x["question_number"])) if q_stats else None
    most_missed = max(q_stats, key=lambda x: (x["missed"], -x["question_number"])) if q_stats else None

    if most_incorrect and most_incorrect["incorrect"] == 0:
        most_incorrect = None
    if most_unanswered and most_unanswered["unanswered"] == 0:
        most_unanswered = None
    if most_missed and most_missed["missed"] == 0:
        most_missed = None

    return {
        "total_attempts": total_attempts,
        "most_incorrect": most_incorrect,
        "most_unanswered": most_unanswered,
        "most_missed": most_missed,
        "questions": q_stats,
    }

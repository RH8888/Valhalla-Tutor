import uuid
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.core.i18n import format_jalali, to_persian_digits
from app.core.timezone import to_local
from app.models.exam import (
    ExamSession,
    HistoricalExamResult,
    StudentExamResult,
    StudentExamSubjectResult,
)
from app.models.exam_analysis import ExamQuestionAnalysis
from app.models.subject import Subject
from app.models.user import User
from app.services.academic_service import get_student_effective_subjects
from app.services.practice_exam_service import (
    PracticeExamNotFoundError,
    PracticeExamValidationError,
    get_practice_exam_detailed_results,
)


class ExamAnalysisError(Exception):
    """Base error for exam analysis service."""


class ExamAnalysisNotFoundError(ExamAnalysisError):
    """Raised when the target exam record or analysis item cannot be found."""


class ExamAnalysisForbiddenError(ExamAnalysisError):
    """Raised when a student tries to access or mutate another student's exam analysis."""


class ExamAnalysisValidationError(ExamAnalysisError):
    """Raised on invalid input or an unanalyzable exam state."""


MISTAKE_TAGS: List[Dict[str, str]] = [
    {"id": "careless", "label": "بی‌دقتی محاسباتی"},
    {"id": "forgot_formula", "label": "فراموشی نکته / فرمول"},
    {"id": "trap_choice", "label": "دام تستی"},
    {"id": "time_shortage", "label": "کمبود وقت"},
    {"id": "relearn_needed", "label": "نیاز به تجدید آموزش"},
]
VALID_MISTAKE_TAG_IDS = {tag["id"] for tag in MISTAKE_TAGS}
VALID_QUESTION_STATUSES = {"wrong", "unanswered"}
VALID_SOURCE_TYPES = {"practice_attempt", "exam_result", "historical_exam_result"}

_DIGIT_TRANS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_MAX_BATCH_QUESTIONS = 50
_MAX_QUESTION_NUMBER = 2000
_MAX_NOTE_LENGTH = 2000
_MAX_SUBJECT_NAME_LENGTH = 150
_MAX_ELAPSED_SECONDS = 86400


def normalize_digits(text: str) -> str:
    """Convert Persian and Arabic-Indic digits to ASCII digits."""
    return (text or "").translate(_DIGIT_TRANS)


def sanitize_mistake_tags(tags: Optional[Sequence[Any]]) -> List[str]:
    """Keep only valid known mistake tag IDs in stable deduplicated order."""
    if not tags:
        return []
    cleaned: List[str] = []
    seen = set()
    for raw in tags:
        if not isinstance(raw, str):
            continue
        tag_id = raw.strip()
        if tag_id in VALID_MISTAKE_TAG_IDS and tag_id not in seen:
            seen.add(tag_id)
            cleaned.append(tag_id)
    return cleaned


def sanitize_note(note: Optional[str]) -> Optional[str]:
    """Normalize personal note text; return None if blank."""
    if note is None:
        return None
    stripped = str(note).strip()
    if not stripped:
        return None
    return stripped[:_MAX_NOTE_LENGTH]


def sanitize_elapsed_seconds(value: Any) -> int:
    """Clamp elapsed seconds to a safe non-negative integer range."""
    try:
        num = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, min(_MAX_ELAPSED_SECONDS, num))


def parse_question_numbers_input(raw_input: str) -> List[int]:
    """Parse single or comma/space-separated question numbers (ASCII, Persian, or Arabic digits)."""
    normalized = normalize_digits(raw_input or "")
    for sep in ("،", ";", "؛", "\n", "\r", "\t", " "):
        normalized = normalized.replace(sep, ",")

    tokens = [tok.strip() for tok in normalized.split(",") if tok.strip()]
    if not tokens:
        raise ExamAnalysisValidationError("لطفاً حداقل یک شماره سؤال معتبر وارد کنید.")

    numbers: List[int] = []
    seen = set()
    for tok in tokens:
        if not tok.isdigit():
            raise ExamAnalysisValidationError(f"شماره سؤال نامعتبر است: {tok}")
        num = int(tok)
        if num < 1 or num > _MAX_QUESTION_NUMBER:
            raise ExamAnalysisValidationError(
                f"شماره سؤال باید بین ۱ تا {_MAX_QUESTION_NUMBER} باشد."
            )
        if num not in seen:
            seen.add(num)
            numbers.append(num)
        if len(numbers) > _MAX_BATCH_QUESTIONS:
            raise ExamAnalysisValidationError(
                f"در هر مرحله حداکثر {_MAX_BATCH_QUESTIONS} شماره سؤال قابل ثبت است."
            )
    return numbers


def _source_fk_column(source_type: str):
    if source_type == "practice_attempt":
        return ExamQuestionAnalysis.practice_attempt_id
    if source_type == "exam_result":
        return ExamQuestionAnalysis.exam_result_id
    if source_type == "historical_exam_result":
        return ExamQuestionAnalysis.historical_exam_result_id
    raise ExamAnalysisValidationError("نوع آزمون انتخاب‌شده نامعتبر است.")


def _serialize_analysis_row(row: ExamQuestionAnalysis) -> Dict[str, Any]:
    return {
        "id": str(row.id),
        "question_number": row.question_number,
        "subject_id": str(row.subject_id) if row.subject_id else None,
        "subject_name": row.subject_name or "عمومی / نامشخص",
        "raw_subject_name": row.subject_name or "",
        "status": row.question_status,
        "mistake_tags": list(row.mistake_tags or []),
        "note": row.note or "",
        "is_mastered": bool(row.is_mastered),
        "elapsed_seconds": int(row.elapsed_seconds or 0),
        "can_delete": row.practice_attempt_id is None,
    }


def _load_owned_practice_attempt_details(
    db: Session,
    student: User,
    attempt_id: uuid.UUID,
) -> Dict[str, Any]:
    from app.models.practice_exam import StudentPracticeAttempt

    attempt = (
        db.query(StudentPracticeAttempt)
        .filter(StudentPracticeAttempt.id == attempt_id)
        .first()
    )
    if not attempt:
        raise ExamAnalysisNotFoundError("نتیجه آزمون تمرینی موردنظر یافت نشد.")
    if attempt.student_id != student.id:
        raise ExamAnalysisForbiddenError("شما به تحلیل این آزمون دسترسی ندارید.")

    try:
        return get_practice_exam_detailed_results(db, attempt_id, mark_student_viewed=True)
    except PracticeExamNotFoundError as exc:
        raise ExamAnalysisNotFoundError(str(exc)) from exc
    except PracticeExamValidationError as exc:
        raise ExamAnalysisValidationError(str(exc)) from exc


def _load_owned_exam_result(
    db: Session,
    student: User,
    result_id: uuid.UUID,
) -> StudentExamResult:
    result = (
        db.query(StudentExamResult)
        .options(
            joinedload(StudentExamResult.exam_session).joinedload(ExamSession.exam),
            joinedload(StudentExamResult.subject_results).joinedload(StudentExamSubjectResult.subject),
            joinedload(StudentExamResult.group_results),
        )
        .filter(StudentExamResult.id == result_id)
        .first()
    )
    if not result:
        raise ExamAnalysisNotFoundError("کارنامه آزمون موردنظر یافت نشد.")
    if result.student_id != student.id:
        raise ExamAnalysisForbiddenError("شما به تحلیل این کارنامه دسترسی ندارید.")
    return result


def _load_owned_historical_result(
    db: Session,
    student: User,
    result_id: uuid.UUID,
) -> HistoricalExamResult:
    result = (
        db.query(HistoricalExamResult)
        .options(
            joinedload(HistoricalExamResult.academic_track),
            joinedload(HistoricalExamResult.subject_results),
        )
        .filter(HistoricalExamResult.id == result_id)
        .first()
    )
    if not result:
        raise ExamAnalysisNotFoundError("سابقه آزمون موردنظر یافت نشد.")
    if result.student_id != student.id:
        raise ExamAnalysisForbiddenError("شما به تحلیل این سابقه آزمون دسترسی ندارید.")
    return result


def _build_subject_options_for_exam_result(
    db: Session,
    student: User,
    result: StudentExamResult,
) -> List[Dict[str, Optional[str]]]:
    options: List[Dict[str, Optional[str]]] = []
    seen_names = set()

    def _add(subject_id: Optional[uuid.UUID], name: Optional[str]) -> None:
        clean = (name or "").strip()
        if not clean:
            return
        key = clean.lower()
        if key in seen_names:
            return
        seen_names.add(key)
        options.append({"id": str(subject_id) if subject_id else "", "name": clean})

    for sr in result.subject_results:
        if sr.subject:
            _add(sr.subject_id, sr.subject.name)

    if result.exam_session and result.exam_session.track_configs:
        for tc in result.exam_session.track_configs:
            if student.academic_track_id and tc.track_id != student.academic_track_id:
                continue
            for sc in tc.subject_configs:
                if sc.subject:
                    _add(sc.subject_id, sc.subject.name)

    for subj in get_student_effective_subjects(student):
        _add(subj.id, subj.name)

    return options


def _build_subject_options_for_historical_result(
    db: Session,
    student: User,
    result: HistoricalExamResult,
) -> List[Dict[str, Optional[str]]]:
    effective_subjects = get_student_effective_subjects(student)
    effective_by_name = {s.name.strip().lower(): s for s in effective_subjects if s.name}

    options: List[Dict[str, Optional[str]]] = []
    seen_names = set()

    def _add(subject_id: Optional[uuid.UUID], name: Optional[str]) -> None:
        clean = (name or "").strip()
        if not clean:
            return
        key = clean.lower()
        if key in seen_names:
            return
        seen_names.add(key)
        options.append({"id": str(subject_id) if subject_id else "", "name": clean})

    for sr in result.subject_results:
        clean = (sr.subject_name or "").strip()
        matched = effective_by_name.get(clean.lower())
        _add(matched.id if matched else None, clean)

    for subj in effective_subjects:
        _add(subj.id, subj.name)

    return options


def build_analysis_workspace_payload(
    db: Session,
    student: User,
    source_type: str,
    source_id: uuid.UUID,
) -> Dict[str, Any]:
    """Build complete Exam Analysis payload for practice, external, or historical exams."""
    if source_type not in VALID_SOURCE_TYPES:
        raise ExamAnalysisValidationError("نوع آزمون انتخاب‌شده نامعتبر است.")

    fk_col = _source_fk_column(source_type)
    saved_rows = (
        db.query(ExamQuestionAnalysis)
        .filter(
            ExamQuestionAnalysis.student_id == student.id,
            fk_col == source_id,
        )
        .order_by(ExamQuestionAnalysis.question_number.asc(), ExamQuestionAnalysis.subject_name.asc())
        .all()
    )

    if source_type == "practice_attempt":
        details = _load_owned_practice_attempt_details(db, student, source_id)
        exam = details["exam"]
        attempt = details["attempt"]
        answers_map: Dict[int, Optional[int]] = details["answers_map"]
        questions = details["questions"]
        booklets = list(getattr(exam, "booklets", []) or [])

        saved_by_qnum = {row.question_number: row for row in saved_rows}
        items: List[Dict[str, Any]] = []

        for q in questions:
            selected_choice = answers_map.get(q.question_number)
            if selected_choice is not None and selected_choice == q.correct_choice:
                continue

            q_status = "unanswered" if selected_choice is None else "wrong"
            booklet_title = None
            for b in booklets:
                if b.question_start <= q.question_number <= b.question_end:
                    booklet_title = b.title
                    break

            saved = saved_by_qnum.get(q.question_number)
            subject_name = q.subject.name if q.subject else "عمومی"
            items.append(
                {
                    "id": str(saved.id) if saved else None,
                    "question_number": q.question_number,
                    "subject_id": str(q.subject_id) if q.subject_id else None,
                    "subject_name": subject_name,
                    "raw_subject_name": subject_name,
                    "reporting_group": q.reporting_group.title if q.reporting_group else None,
                    "booklet_title": booklet_title,
                    "status": q_status,
                    "selected_choice": selected_choice,
                    "correct_choice": q.correct_choice,
                    "mistake_tags": list(saved.mistake_tags or []) if saved else [],
                    "note": (saved.note or "") if saved else "",
                    "is_mastered": bool(saved.is_mastered) if saved else False,
                    "elapsed_seconds": int(saved.elapsed_seconds or 0) if saved else 0,
                    "can_delete": False,
                }
            )

        booklet_links = [
            {
                "id": str(b.id),
                "title": b.title,
                "question_start": b.question_start,
                "question_end": b.question_end,
                "download_url": f"/student/practice-exams/booklets/{b.id}/download?attempt_id={attempt.id}",
            }
            for b in booklets
        ]

        return {
            "source_type": source_type,
            "source_id": str(source_id),
            "mode": "practice_exam",
            "is_manual_question_entry": False,
            "exam_meta": {
                "title": exam.title,
                "subtitle": "تحلیل آزمون تمرینی سیستم",
                "back_url": f"/student/practice-exams/attempts/{attempt.id}/results",
                "back_label": "بازگشت به کارنامه آزمون",
                "date_label": (
                    f"{format_jalali(to_local(attempt.completed_at))} - {to_persian_digits(to_local(attempt.completed_at).strftime('%H:%M'))}"
                    if attempt.completed_at
                    else "اخیراً"
                ),
                "overall_percentage": details["overall_percentage"],
                "total_correct": details["total_correct"],
                "total_incorrect": details["total_incorrect"],
                "total_unanswered": details["total_unanswered"],
                "total_questions": details["total_questions"],
                "solution_pdf_url": (
                    f"/student/practice-exams/attempts/{attempt.id}/solution-pdf"
                    if exam.solution_pdf_path
                    else None
                ),
                "booklets": booklet_links,
                "subject_summary": details["individual_subjects"],
                "group_summary": details["reporting_groups"],
                "report_card_url": None,
                "overall_rank": None,
                "exam_notes": None,
            },
            "subject_options": [],
            "mistake_tags": MISTAKE_TAGS,
            "items": items,
        }

    if source_type == "exam_result":
        result = _load_owned_exam_result(db, student, source_id)
        session = result.exam_session
        exam = session.exam if session else None
        subject_summary = [
            {
                "name": sr.subject.name if sr.subject else "نامشخص",
                "correct": sr.correct_answers,
                "incorrect": sr.incorrect_answers,
                "percentage": sr.percentage,
            }
            for sr in result.subject_results
        ]
        group_summary = [
            {
                "name": gr.group_title,
                "included_subjects": gr.included_subject_names,
                "percentage": gr.percentage,
            }
            for gr in result.group_results
        ]
        items = [_serialize_analysis_row(row) for row in saved_rows]
        title = exam.title if exam else "آزمون آزمایشی"
        if session and session.title:
            title = f"{title} — {session.title}"

        return {
            "source_type": source_type,
            "source_id": str(source_id),
            "mode": "external_exam",
            "is_manual_question_entry": True,
            "exam_meta": {
                "title": title,
                "subtitle": "تحلیل آزمون بیرونی (ثبت شماره سؤالات غلط و نزده)",
                "back_url": "/student/exams",
                "back_label": "بازگشت به آزمون‌ها",
                "date_label": format_jalali(session.date) if session and session.date else "",
                "overall_rank": result.overall_rank,
                "exam_notes": result.notes,
                "report_card_url": (
                    f"/student/exams/results/{result.id}/report-card"
                    if result.report_card_file_path
                    else None
                ),
                "solution_pdf_url": None,
                "booklets": [],
                "subject_summary": subject_summary,
                "group_summary": group_summary,
            },
            "subject_options": _build_subject_options_for_exam_result(db, student, result),
            "mistake_tags": MISTAKE_TAGS,
            "items": items,
        }

    # historical_exam_result
    hist = _load_owned_historical_result(db, student, source_id)
    subject_summary = [
        {
            "name": sr.subject_name,
            "percentage": sr.percentage,
        }
        for sr in hist.subject_results
    ]
    items = [_serialize_analysis_row(row) for row in saved_rows]
    return {
        "source_type": source_type,
        "source_id": str(source_id),
        "mode": "historical_exam",
        "is_manual_question_entry": True,
        "exam_meta": {
            "title": hist.exam_name,
            "subtitle": "تحلیل سابقه آزمون (ثبت شماره سؤالات غلط و نزده)",
            "back_url": "/student/historical-exams",
            "back_label": "بازگشت به سوابق آزمون",
            "date_label": format_jalali(hist.exam_date) if hist.exam_date else "",
            "overall_rank": hist.overall_rank,
            "exam_notes": hist.notes,
            "report_card_url": (
                f"/student/historical-exams/{hist.id}/download-report-card"
                if hist.report_card_file_path
                else None
            ),
            "solution_pdf_url": None,
            "booklets": [],
            "subject_summary": subject_summary,
            "group_summary": [],
        },
        "subject_options": _build_subject_options_for_historical_result(db, student, hist),
        "mistake_tags": MISTAKE_TAGS,
        "items": items,
    }


def _resolve_subject_choice(
    db: Session,
    subject_id_raw: Optional[str],
    subject_name_raw: Optional[str],
) -> Tuple[Optional[uuid.UUID], str]:
    subject_id: Optional[uuid.UUID] = None
    if subject_id_raw and str(subject_id_raw).strip():
        try:
            subject_id = uuid.UUID(str(subject_id_raw).strip())
        except ValueError as exc:
            raise ExamAnalysisValidationError("شناسه درس انتخاب‌شده نامعتبر است.") from exc
        subject = db.query(Subject).filter(Subject.id == subject_id).first()
        if not subject:
            raise ExamAnalysisValidationError("درس انتخاب‌شده در سیستم یافت نشد.")
        return subject.id, subject.name[:_MAX_SUBJECT_NAME_LENGTH]

    clean_name = (subject_name_raw or "").strip()[:_MAX_SUBJECT_NAME_LENGTH]
    return None, clean_name


def add_manual_analysis_questions(
    db: Session,
    student: User,
    source_type: str,
    source_id: uuid.UUID,
    question_numbers_input: str,
    question_status: str = "wrong",
    subject_id_raw: Optional[str] = None,
    subject_name_raw: Optional[str] = None,
    mistake_tags: Optional[Sequence[Any]] = None,
    note: Optional[str] = None,
) -> Dict[str, Any]:
    """Add one or more missed/unanswered question numbers for an external or historical exam."""
    if source_type not in ("exam_result", "historical_exam_result"):
        raise ExamAnalysisValidationError("افزودن دستی شماره سؤال فقط برای آزمون‌های بیرونی و سوابق امکان‌پذیر است.")

    if question_status not in VALID_QUESTION_STATUSES:
        raise ExamAnalysisValidationError("وضعیت سؤال باید غلط یا نزده باشد.")

    if source_type == "exam_result":
        _load_owned_exam_result(db, student, source_id)
    else:
        _load_owned_historical_result(db, student, source_id)

    numbers = parse_question_numbers_input(question_numbers_input)
    resolved_subject_id, resolved_subject_name = _resolve_subject_choice(
        db, subject_id_raw, subject_name_raw
    )
    cleaned_tags = sanitize_mistake_tags(mistake_tags)
    cleaned_note = sanitize_note(note)

    fk_col = _source_fk_column(source_type)
    existing_rows = (
        db.query(ExamQuestionAnalysis)
        .filter(
            ExamQuestionAnalysis.student_id == student.id,
            fk_col == source_id,
            ExamQuestionAnalysis.subject_name == resolved_subject_name,
            ExamQuestionAnalysis.question_number.in_(numbers),
        )
        .all()
    )
    existing_by_qnum = {row.question_number: row for row in existing_rows}

    created_count = 0
    skipped_count = 0
    first_target_qnum: Optional[int] = None

    for qnum in numbers:
        if first_target_qnum is None:
            first_target_qnum = qnum
        if qnum in existing_by_qnum:
            skipped_count += 1
            continue
        row = ExamQuestionAnalysis(
            student_id=student.id,
            practice_attempt_id=source_id if source_type == "practice_attempt" else None,
            exam_result_id=source_id if source_type == "exam_result" else None,
            historical_exam_result_id=source_id if source_type == "historical_exam_result" else None,
            question_number=qnum,
            subject_id=resolved_subject_id,
            subject_name=resolved_subject_name,
            question_status=question_status,
            mistake_tags=cleaned_tags,
            note=cleaned_note,
            is_mastered=False,
            elapsed_seconds=0,
        )
        db.add(row)
        created_count += 1

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ExamAnalysisValidationError("برخی از این شماره سؤالات قبلاً ثبت شده‌اند.") from exc

    all_rows = (
        db.query(ExamQuestionAnalysis)
        .filter(
            ExamQuestionAnalysis.student_id == student.id,
            fk_col == source_id,
        )
        .order_by(ExamQuestionAnalysis.question_number.asc(), ExamQuestionAnalysis.subject_name.asc())
        .all()
    )
    return {
        "created": created_count,
        "skipped": skipped_count,
        "focus_question_number": first_target_qnum,
        "focus_subject_name": resolved_subject_name,
        "items": [_serialize_analysis_row(r) for r in all_rows],
    }


def upsert_question_analysis(
    db: Session,
    student: User,
    source_type: str,
    source_id: uuid.UUID,
    question_number: Any,
    mistake_tags: Optional[Sequence[Any]] = None,
    note: Optional[str] = None,
    is_mastered: bool = False,
    elapsed_seconds: Any = 0,
    subject_name_raw: Optional[str] = None,
    question_status: Optional[str] = None,
    analysis_id: Optional[uuid.UUID] = None,
) -> Dict[str, Any]:
    """Create or update a student's analysis record for a single question."""
    if source_type not in VALID_SOURCE_TYPES:
        raise ExamAnalysisValidationError("نوع آزمون نامعتبر است.")

    try:
        qnum = int(normalize_digits(str(question_number)).strip())
    except (TypeError, ValueError) as exc:
        raise ExamAnalysisValidationError("شماره سؤال نامعتبر است.") from exc

    if qnum < 1 or qnum > _MAX_QUESTION_NUMBER:
        raise ExamAnalysisValidationError("شماره سؤال خارج از بازه مجاز است.")

    cleaned_tags = sanitize_mistake_tags(mistake_tags)
    cleaned_note = sanitize_note(note)
    cleaned_mastered = bool(is_mastered)
    cleaned_elapsed = sanitize_elapsed_seconds(elapsed_seconds)
    fk_col = _source_fk_column(source_type)

    if source_type == "practice_attempt":
        details = _load_owned_practice_attempt_details(db, student, source_id)
        answers_map: Dict[int, Optional[int]] = details["answers_map"]
        target_q = next((q for q in details["questions"] if q.question_number == qnum), None)
        if not target_q:
            raise ExamAnalysisValidationError("شماره سؤال در این آزمون تمرینی یافت نشد.")

        selected_choice = answers_map.get(qnum)
        if selected_choice is not None and selected_choice == target_q.correct_choice:
            raise ExamAnalysisValidationError("تحلیل خطا فقط برای سؤالات غلط یا نزده مجاز است.")

        authoritative_status = "unanswered" if selected_choice is None else "wrong"
        authoritative_subject_id = target_q.subject_id
        authoritative_subject_name = (
            target_q.subject.name[:_MAX_SUBJECT_NAME_LENGTH]
            if target_q.subject
            else "عمومی"
        )

        row = (
            db.query(ExamQuestionAnalysis)
            .filter(
                ExamQuestionAnalysis.student_id == student.id,
                ExamQuestionAnalysis.practice_attempt_id == source_id,
                ExamQuestionAnalysis.question_number == qnum,
            )
            .first()
        )
        if row:
            row.subject_id = authoritative_subject_id
            row.subject_name = authoritative_subject_name
            row.question_status = authoritative_status
            row.mistake_tags = cleaned_tags
            row.note = cleaned_note
            row.is_mastered = cleaned_mastered
            row.elapsed_seconds = cleaned_elapsed
        else:
            row = ExamQuestionAnalysis(
                student_id=student.id,
                practice_attempt_id=source_id,
                question_number=qnum,
                subject_id=authoritative_subject_id,
                subject_name=authoritative_subject_name,
                question_status=authoritative_status,
                mistake_tags=cleaned_tags,
                note=cleaned_note,
                is_mastered=cleaned_mastered,
                elapsed_seconds=cleaned_elapsed,
            )
            db.add(row)

        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            row = (
                db.query(ExamQuestionAnalysis)
                .filter(
                    ExamQuestionAnalysis.student_id == student.id,
                    ExamQuestionAnalysis.practice_attempt_id == source_id,
                    ExamQuestionAnalysis.question_number == qnum,
                )
                .first()
            )
            if not row:
                raise
            row.mistake_tags = cleaned_tags
            row.note = cleaned_note
            row.is_mastered = cleaned_mastered
            row.elapsed_seconds = cleaned_elapsed
            db.commit()

        db.refresh(row)
        return _serialize_analysis_row(row)

    # External or historical exam
    if source_type == "exam_result":
        _load_owned_exam_result(db, student, source_id)
    else:
        _load_owned_historical_result(db, student, source_id)

    clean_subject_name = (subject_name_raw or "").strip()[:_MAX_SUBJECT_NAME_LENGTH]
    row = None
    if analysis_id is not None:
        row = (
            db.query(ExamQuestionAnalysis)
            .filter(
                ExamQuestionAnalysis.id == analysis_id,
                ExamQuestionAnalysis.student_id == student.id,
                fk_col == source_id,
            )
            .first()
        )
        if not row:
            raise ExamAnalysisNotFoundError("آیتم تحلیل سؤال موردنظر یافت نشد.")
    else:
        row = (
            db.query(ExamQuestionAnalysis)
            .filter(
                ExamQuestionAnalysis.student_id == student.id,
                fk_col == source_id,
                ExamQuestionAnalysis.subject_name == clean_subject_name,
                ExamQuestionAnalysis.question_number == qnum,
            )
            .first()
        )
        if not row:
            raise ExamAnalysisNotFoundError("ابتدا این شماره سؤال را به لیست تحلیل اضافه کنید.")

    if question_status is not None:
        if question_status not in VALID_QUESTION_STATUSES:
            raise ExamAnalysisValidationError("وضعیت سؤال نامعتبر است.")
        row.question_status = question_status

    row.mistake_tags = cleaned_tags
    row.note = cleaned_note
    row.is_mastered = cleaned_mastered
    row.elapsed_seconds = cleaned_elapsed
    db.commit()
    db.refresh(row)
    return _serialize_analysis_row(row)


def delete_manual_analysis_question(
    db: Session,
    student: User,
    source_type: str,
    source_id: uuid.UUID,
    analysis_id: uuid.UUID,
) -> None:
    """Delete a student-added question entry from an external or historical exam analysis."""
    if source_type not in ("exam_result", "historical_exam_result"):
        raise ExamAnalysisValidationError("حذف سؤال فقط برای آزمون‌های بیرونی و سوابق امکان‌پذیر است.")

    if source_type == "exam_result":
        _load_owned_exam_result(db, student, source_id)
    else:
        _load_owned_historical_result(db, student, source_id)

    fk_col = _source_fk_column(source_type)
    row = (
        db.query(ExamQuestionAnalysis)
        .filter(
            ExamQuestionAnalysis.id == analysis_id,
            ExamQuestionAnalysis.student_id == student.id,
            fk_col == source_id,
        )
        .first()
    )
    if not row:
        raise ExamAnalysisNotFoundError("سؤال موردنظر یافت نشد.")

    db.delete(row)
    db.commit()

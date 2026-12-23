"""Student 360° Dashboard aggregation service.

Aggregates existing student records across plans, exams, analytics, Smart Student Radar,
meetings, direct messages, academic Q&A, billing, and unified activity timeline with:
- Zero schema changes (reuses existing models including RadarFollowup for staff notes).
- Strict server-side RBAC enforcement (unauthorized sections are never queried).
- Strict teacher student-scope & subject-scope isolation.
- Naive/aware UTC datetime safety for both SQLite and PostgreSQL.
"""
from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple

from sqlalchemy import func, or_
from sqlalchemy.orm import Session, joinedload, selectinload

from app.core.i18n import format_jalali
from app.core.timezone import now_utc, today_local
from app.models.billing import Invoice, InvoiceStatus
from app.models.exam import (
    Exam,
    ExamSeriesAssignment,
    ExamSession,
    ExternalExamAssignment,
    HistoricalExamResult,
    StudentExamResult,
)
from app.models.meeting import MeetingStatus, TutorMeeting
from app.models.message import Conversation, Message
from app.models.plan import PlanAssignment, PlanStatus, StudyPlan
from app.models.practice_exam import (
    PracticeExam,
    PracticeExamAssignment,
    PracticeExamQuestion,
    StudentPracticeAttempt,
)
from app.models.qa import (
    QaQuestion,
    QaQuestionStatus,
    TeacherProfile,
    TeacherStudentAssignment,
    TeacherStudentScopeMode,
    TeacherSubjectAssignment,
)
from app.models.radar import RadarAlert, RadarAlertStatus, RadarAuditLog, RadarFollowup
from app.models.subject import Subject
from app.models.user import User
from app.services.academic_service import get_student_effective_subjects
from app.services.analytics_service import (
    _clamp_percent,
    _compute_batch_peer_averages,
    _load_student_assessments,
    _mastery_status,
    get_analytics_thresholds,
)
from app.services.billing_service import (
    OPEN_INVOICE_STATUSES,
    get_student_billing_overview,
    resolve_student_tuition_plan,
)
from app.services.meeting_service import list_student_meetings
from app.services.plan_service import format_duration_minutes, get_student_monitoring_data
from app.services.radar_service import (
    ACTIVE_ALERT_STATUSES,
    PRIORITY_RANK,
    RADAR_RULE_DEFS_BY_KEY,
)
from app.services.rbac_service import can_access_student, get_effective_permissions, get_effective_permissions_for_student, user_has_permission
from app.services.teacher_service import OPEN_QA_STATUSES, is_teacher_user

# Configurable analytics & dashboard defaults
DEFAULT_ANALYTICS_RANGE = "30d"
ALLOWED_ANALYTICS_RANGES = ("7d", "14d", "30d", "90d", "all", "custom")
DEFAULT_TIMELINE_LIMIT = 40
VALID_NOTE_TYPES = ("note", "call", "meeting_note", "reminder")
CONSISTENCY_CALENDAR_DAYS = 84  # 12 weeks


class Student360Error(Exception):
    """Base error for Student 360° service."""


class Student360PermissionError(Student360Error):
    """Raised when the viewer lacks permission or student/subject scope."""


class Student360ValidationError(Student360Error):
    """Raised when input validation fails."""


class Student360NotFoundError(Student360Error):
    """Raised when a referenced Student 360° record is missing."""


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_date_label(d: date, locale: str, *, short: bool = False) -> str:
    if locale == "fa":
        full = format_jalali(d)
        if short:
            parts = full.split("/")
            if len(parts) == 3:
                return f"{parts[1]}/{parts[2]}"
        return full
    return d.strftime("%b %d" if short else "%b %d, %Y")


def _safe_delta_pct(current: float, previous: float) -> Optional[float]:
    if previous <= 0:
        return None
    return round(((current - previous) / previous) * 100.0, 1)


@dataclass(frozen=True)
class Student360ViewerContext:
    user: User
    permissions: FrozenSet[str]
    is_teacher_scoped: bool = False
    allowed_subject_ids: Optional[Set[uuid.UUID]] = None

    def can(self, perm: str) -> bool:
        return bool(self.user.is_owner) or perm in self.permissions

    def can_any(self, *perms: str) -> bool:
        return bool(self.user.is_owner) or any(p in self.permissions for p in perms)

    def allows_subject(self, subject_id: Optional[uuid.UUID]) -> bool:
        if self.allowed_subject_ids is None:
            return True
        if subject_id is None:
            return False
        return subject_id in self.allowed_subject_ids


def resolve_student_360_viewer_context(
    db: Session,
    current_user: User,
    student: User,
) -> Student360ViewerContext:
    """Resolve effective permissions plus teacher student/subject isolation."""
    perms = get_effective_permissions_for_student(db, current_user, student.id)
    if current_user.is_owner or not is_teacher_user(db, current_user):
        return Student360ViewerContext(
            user=current_user,
            permissions=perms,
            is_teacher_scoped=False,
            allowed_subject_ids=None,
        )

    profile = db.get(TeacherProfile, current_user.id)
    if profile and profile.student_scope_mode == TeacherStudentScopeMode.ASSIGNED_ONLY.value:
        assigned = (
            db.query(TeacherStudentAssignment.id)
            .filter(
                TeacherStudentAssignment.teacher_user_id == current_user.id,
                TeacherStudentAssignment.student_id == student.id,
            )
            .first()
        )
        if assigned is None:
            raise Student360PermissionError("Access denied: student is outside your assigned teacher scope.")

    subject_rows = (
        db.query(TeacherSubjectAssignment)
        .filter(
            TeacherSubjectAssignment.teacher_user_id == current_user.id,
            TeacherSubjectAssignment.is_active.is_(True),
        )
        .all()
    )
    allowed_ids: Set[uuid.UUID] = set()
    student_grade = (student.grade or "").strip()
    student_track_str = str(student.academic_track_id) if student.academic_track_id else None

    for row in subject_rows:
        grades = [str(g).strip() for g in (row.allowed_grades or []) if str(g).strip()]
        if grades and student_grade and student_grade not in grades:
            continue
        if grades and not student_grade:
            continue
        track_ids = [str(t).strip() for t in (row.allowed_track_ids or []) if str(t).strip()]
        if track_ids and (not student_track_str or student_track_str not in track_ids):
            continue
        allowed_ids.add(row.subject_id)

    return Student360ViewerContext(
        user=current_user,
        permissions=perms,
        is_teacher_scoped=True,
        allowed_subject_ids=allowed_ids,
    )


def get_visible_tabs(viewer: Student360ViewerContext) -> List[str]:
    tabs = ["overview"]
    if viewer.can_any("plans.view", "analytics.view", "exams.view"):
        tabs.append("analytics")
    if viewer.can_any("plans.view", "exams.view", "meetings.view"):
        tabs.append("study")
    if viewer.can_any("chat.view", "qa.view_all", "qa.view_assigned", "qa.answer", "meetings.view", "radar.followups"):
        tabs.append("communication")
    if viewer.can("billing.view"):
        tabs.append("finance")
    tabs.append("timeline")
    tabs.append("management")
    return tabs


def _subject_name_map_for_allowed(db: Session, allowed_ids: Optional[Set[uuid.UUID]]) -> Optional[Set[str]]:
    if allowed_ids is None:
        return None
    if not allowed_ids:
        return set()
    rows = db.query(Subject.name).filter(Subject.id.in_(list(allowed_ids))).all()
    return {r[0] for r in rows if r[0]}


def _task_minutes(task: PlanAssignment) -> int:
    if task.is_completed and task.actual_duration_minutes and task.actual_duration_minutes > 0:
        return int(task.actual_duration_minutes)
    return int(task.recommended_duration_minutes or 0)


def _get_upcoming_student_exams(
    db: Session,
    student: User,
    viewer: Student360ViewerContext,
    limit: int = 8,
) -> List[Dict[str, Any]]:
    if not viewer.can("exams.view"):
        return []
    # Subject-scoped teachers only see assigned practice exams containing their subjects
    today = today_local(student.timezone)
    cur_now = now_utc()
    items: List[Dict[str, Any]] = []

    if not viewer.is_teacher_scoped:
        completed_session_ids = {
            r[0]
            for r in db.query(StudentExamResult.exam_session_id)
            .filter(StudentExamResult.student_id == student.id)
            .all()
        }
        direct_session_ids = {
            r[0]
            for r in db.query(ExternalExamAssignment.exam_session_id)
            .filter(ExternalExamAssignment.student_id == student.id)
            .all()
        }
        series_exam_ids = {
            r[0]
            for r in db.query(ExamSeriesAssignment.exam_id)
            .filter(ExamSeriesAssignment.student_id == student.id)
            .all()
        }
        if direct_session_ids or series_exam_ids:
            clauses = []
            if direct_session_ids:
                clauses.append(ExamSession.id.in_(list(direct_session_ids)))
            if series_exam_ids:
                clauses.append(ExamSession.exam_id.in_(list(series_exam_ids)))
            sessions = (
                db.query(ExamSession)
                .options(joinedload(ExamSession.exam))
                .filter(
                    or_(*clauses),
                    ExamSession.status == "SCHEDULED",
                    or_(
                        ExamSession.date >= today,
                        ExamSession.submission_deadline >= cur_now,
                    ),
                )
                .order_by(ExamSession.date.asc())
                .limit(limit * 2)
                .all()
            )
            for sess in sessions:
                if sess.id in completed_session_ids:
                    continue
                if student.grade and sess.grade and sess.grade != student.grade:
                    continue
                items.append(
                    {
                        "kind": "external",
                        "id": str(sess.id),
                        "title": sess.title or (sess.exam.title if sess.exam else "Exam"),
                        "date": sess.date,
                        "deadline": _as_utc(sess.submission_deadline),
                        "sort_dt": _as_utc(sess.submission_deadline) or datetime(sess.date.year, sess.date.month, sess.date.day, tzinfo=timezone.utc),
                        "url": f"/tutor/exams/sessions/{sess.id}",
                    }
                )

    # Active assigned practice exams without a completed attempt
    completed_practice_ids = {
        r[0]
        for r in db.query(StudentPracticeAttempt.practice_exam_id)
        .filter(
            StudentPracticeAttempt.student_id == student.id,
            StudentPracticeAttempt.status == "COMPLETED",
        )
        .all()
    }
    prac_rows = (
        db.query(PracticeExam)
        .join(PracticeExamAssignment, PracticeExamAssignment.practice_exam_id == PracticeExam.id)
        .filter(
            PracticeExamAssignment.student_id == student.id,
            PracticeExam.is_active.is_(True),
            or_(PracticeExam.deadline_at.is_(None), PracticeExam.deadline_at >= cur_now),
        )
        .order_by(PracticeExam.deadline_at.asc().nullslast(), PracticeExam.created_at.desc())
        .limit(limit * 2)
        .all()
    )
    allowed_subject_ids = viewer.allowed_subject_ids
    for pe in prac_rows:
        if pe.id in completed_practice_ids:
            continue
        if allowed_subject_ids is not None:
            if not allowed_subject_ids:
                continue
            has_subj = (
                db.query(PracticeExamQuestion.id)
                .filter(
                    PracticeExamQuestion.practice_exam_id == pe.id,
                    PracticeExamQuestion.subject_id.in_(list(allowed_subject_ids)),
                )
                .first()
            )
            if has_subj is None:
                continue
        ref_dt = _as_utc(pe.deadline_at) or _as_utc(pe.starts_at) or _as_utc(pe.created_at) or cur_now
        items.append(
            {
                "kind": "practice",
                "id": str(pe.id),
                "title": pe.title,
                "date": ref_dt.date(),
                "deadline": _as_utc(pe.deadline_at),
                "sort_dt": _as_utc(pe.deadline_at) or ref_dt,
                "url": f"/tutor/practice-exams/{pe.id}",
            }
        )

    items.sort(key=lambda x: x["sort_dt"])
    return items[:limit]


def _extract_scoped_exam_records(
    db: Session,
    student_id: uuid.UUID,
    viewer: Student360ViewerContext,
    *,
    subject_id: Optional[uuid.UUID] = None,
    locale: str = "fa",
    thresholds: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Load student exam points & topic mastery strictly filtered by teacher subject scope and optional subject_id."""
    eff_thresholds = thresholds or get_analytics_thresholds(db)
    weak_t = eff_thresholds["weak_threshold"]
    mastered_t = eff_thresholds["mastered_threshold"]

    allowed_ids = viewer.allowed_subject_ids
    allowed_names = _subject_name_map_for_allowed(db, allowed_ids)

    target_subject_name: Optional[str] = None
    if subject_id is not None:
        if allowed_ids is not None and subject_id not in allowed_ids:
            raise Student360PermissionError("Access denied: subject is outside your teaching scope.")
        subj_row = db.get(Subject, subject_id)
        if subj_row is not None:
            target_subject_name = subj_row.name

    def _subject_allowed(sub_id: Optional[uuid.UUID], sub_name: str) -> bool:
        if subject_id is not None:
            if sub_id is not None:
                return sub_id == subject_id
            return bool(target_subject_name and sub_name == target_subject_name)
        if allowed_ids is None:
            return True
        if sub_id is not None:
            return sub_id in allowed_ids
        return bool(allowed_names and sub_name in allowed_names)

    ext_results, prac_attempts, hist_results = _load_student_assessments(db, student_id)
    session_ids = {r.exam_session_id for r in ext_results if r.exam_session_id}
    practice_ids = {a.practice_exam_id for a in prac_attempts if a.practice_exam_id}
    sess_avgs, prac_avgs = _compute_batch_peer_averages(
        db,
        session_ids=session_ids,
        practice_exam_ids=practice_ids,
        subject_filter=target_subject_name,
    )

    points: List[Dict[str, Any]] = []
    topic_buckets: Dict[str, Dict[str, Any]] = {}

    def _bucket(name: str, sub_id_val: Optional[uuid.UUID]) -> Dict[str, Any]:
        if name not in topic_buckets:
            topic_buckets[name] = {
                "subject_id": str(sub_id_val) if sub_id_val else None,
                "subject_name": name,
                "samples": [],
                "correct": 0,
                "total": 0,
                "uses_q": False,
                "attempt_keys": set(),
            }
        return topic_buckets[name]

    # 1. External exam series results
    for res in ext_results:
        sess = res.exam_session
        if not sess:
            continue
        matched_scores: List[float] = []
        matched_names: List[str] = []

        if res.subject_results:
            for sr in res.subject_results:
                sub_name = sr.subject.name if sr.subject else "General"
                if not _subject_allowed(sr.subject_id, sub_name):
                    continue
                pct = _clamp_percent(sr.percentage)
                matched_scores.append(pct)
                matched_names.append(sub_name)
                b = _bucket(sub_name, sr.subject_id)
                b["attempt_keys"].add(f"ext-{res.id}")
                b["samples"].append(pct)
                qt = (sr.correct_answers or 0) + (sr.incorrect_answers or 0)
                if qt > 0:
                    b["correct"] += sr.correct_answers or 0
                    b["total"] += qt
                    b["uses_q"] = True
        elif res.group_results and allowed_ids is None and subject_id is None:
            for gr in res.group_results:
                gname = gr.group_title or "General"
                pct = _clamp_percent(gr.percentage)
                matched_scores.append(pct)
                matched_names.append(gname)
                b = _bucket(gname, None)
                b["attempt_keys"].add(f"ext-{res.id}")
                b["samples"].append(pct)

        if not matched_scores:
            continue
        avg_score = round(sum(matched_scores) / len(matched_scores), 1)
        peer_map = sess_avgs.get(sess.id, {})
        peer_avg = peer_map.get(target_subject_name) if (target_subject_name and allowed_ids is None) else (peer_map.get(None) if allowed_ids is None else None)
        points.append(
            {
                "id": f"ext-{res.id}",
                "date": sess.date,
                "date_iso": sess.date.isoformat(),
                "label": _format_date_label(sess.date, locale, short=True),
                "full_label": _format_date_label(sess.date, locale, short=False),
                "sort_dt": _as_utc(res.created_at) or datetime(sess.date.year, sess.date.month, sess.date.day, tzinfo=timezone.utc),
                "title": sess.title or (sess.exam.title if sess.exam else "Exam"),
                "source": "external",
                "score_percent": avg_score,
                "peer_avg": round(peer_avg, 1) if peer_avg is not None else None,
                "taraz": res.taraz if (allowed_ids is None and subject_id is None) else None,
                "subjects": sorted(set(matched_names)),
                "url": f"/tutor/exams/sessions/{sess.id}",
            }
        )

    # 2. Completed practice exam attempts
    for att in prac_attempts:
        pe = att.practice_exam
        if not pe:
            continue
        ans_map = {a.question_number: a for a in att.answers}
        q_by_sub: Dict[Tuple[Optional[uuid.UUID], str], List[PracticeExamQuestion]] = defaultdict(list)
        for q in pe.questions:
            sub_name = q.subject.name if q.subject else "General"
            if not _subject_allowed(q.subject_id, sub_name):
                continue
            q_by_sub[(q.subject_id, sub_name)].append(q)

        if not q_by_sub:
            continue

        total_c = 0
        total_w = 0
        total_q = 0
        matched_names = []
        for (sid_key, sname), qlist in q_by_sub.items():
            c_cnt = 0
            w_cnt = 0
            for q in qlist:
                ans = ans_map.get(q.question_number)
                if ans is None or ans.selected_choice is None:
                    continue
                if ans.is_correct is True or (q.correct_choice is not None and ans.selected_choice == q.correct_choice):
                    c_cnt += 1
                else:
                    w_cnt += 1
            q_len = len(qlist)
            total_c += c_cnt
            total_w += w_cnt
            total_q += q_len
            matched_names.append(sname)
            if q_len > 0:
                sub_pct = _clamp_percent(((3 * c_cnt - w_cnt) / (3 * q_len)) * 100.0)
                b = _bucket(sname, sid_key)
                b["attempt_keys"].add(f"prac-{att.id}")
                b["samples"].append(sub_pct)
                if c_cnt + w_cnt > 0:
                    b["correct"] += c_cnt
                    b["total"] += c_cnt + w_cnt
                    b["uses_q"] = True

        if allowed_ids is None and subject_id is None and att.overall_percentage is not None:
            score_pct = _clamp_percent(att.overall_percentage)
        elif total_q > 0:
            score_pct = _clamp_percent(((3 * total_c - total_w) / (3 * total_q)) * 100.0)
        else:
            continue

        att_dt = _as_utc(att.completed_at) or _as_utc(att.created_at) or now_utc()
        peer_map = prac_avgs.get(pe.id, {})
        peer_avg = peer_map.get(target_subject_name) if (target_subject_name and allowed_ids is None) else (peer_map.get(None) if allowed_ids is None else None)
        points.append(
            {
                "id": f"prac-{att.id}",
                "date": att_dt.date(),
                "date_iso": att_dt.date().isoformat(),
                "label": _format_date_label(att_dt.date(), locale, short=True),
                "full_label": _format_date_label(att_dt.date(), locale, short=False),
                "sort_dt": att_dt,
                "title": pe.title,
                "source": "practice",
                "score_percent": score_pct,
                "peer_avg": round(peer_avg, 1) if peer_avg is not None else None,
                "taraz": None,
                "subjects": sorted(set(matched_names)),
                "url": f"/tutor/practice-exams/{pe.id}",
            }
        )

    # 3. Historical exam records
    for hres in hist_results:
        matched_scores = []
        matched_names = []
        for sr in hres.subject_results:
            sub_name = (sr.subject_name or "General").strip()
            if not _subject_allowed(None, sub_name):
                continue
            pct = _clamp_percent(sr.percentage)
            matched_scores.append(pct)
            matched_names.append(sub_name)
            b = _bucket(sub_name, None)
            b["attempt_keys"].add(f"hist-{hres.id}")
            b["samples"].append(pct)

        if not matched_scores:
            continue
        avg_score = round(sum(matched_scores) / len(matched_scores), 1)
        points.append(
            {
                "id": f"hist-{hres.id}",
                "date": hres.exam_date,
                "date_iso": hres.exam_date.isoformat(),
                "label": _format_date_label(hres.exam_date, locale, short=True),
                "full_label": _format_date_label(hres.exam_date, locale, short=False),
                "sort_dt": _as_utc(hres.created_at) or datetime(hres.exam_date.year, hres.exam_date.month, hres.exam_date.day, tzinfo=timezone.utc),
                "title": hres.exam_name,
                "source": "historical",
                "score_percent": avg_score,
                "peer_avg": None,
                "taraz": hres.taraz if (allowed_ids is None and subject_id is None) else None,
                "subjects": sorted(set(matched_names)),
                "url": "/tutor/historical-exams",
            }
        )

    points.sort(key=lambda p: (p["date"], p["sort_dt"]))

    subjects_mastery: List[Dict[str, Any]] = []
    for name, b in topic_buckets.items():
        if b["samples"]:
            acc = round(sum(b["samples"]) / len(b["samples"]), 1)
        elif b["uses_q"] and b["total"] > 0:
            acc = _clamp_percent((b["correct"] / b["total"]) * 100.0)
        else:
            continue
        subjects_mastery.append(
            {
                "subject_id": b["subject_id"],
                "subject_name": name,
                "accuracy_percent": acc,
                "attempts": len(b["attempt_keys"]),
                "status": _mastery_status(acc, weak_threshold=weak_t, mastered_threshold=mastered_t),
            }
        )
    subjects_mastery.sort(key=lambda x: x["accuracy_percent"])

    return {
        "points": points,
        "subjects_mastery": subjects_mastery,
        "thresholds": eff_thresholds,
    }


def get_student_360_overview(
    db: Session,
    student: User,
    viewer: Student360ViewerContext,
    *,
    locale: str = "fa",
) -> Dict[str, Any]:
    """Assemble lightweight Overview tab payload strictly respecting RBAC & scopes."""
    student_today = today_local(student.timezone)
    effective_subjects = [
        s for s in get_student_effective_subjects(student) if viewer.allows_subject(s.id)
    ]

    # 1. Study KPIs (plans.view)
    study_kpi: Optional[Dict[str, Any]] = None
    if viewer.can("plans.view"):
        active_plan = (
            db.query(StudyPlan)
            .filter(StudyPlan.student_id == student.id, StudyPlan.status == PlanStatus.PUBLISHED)
            .first()
        )
        week_start = student_today - timedelta(days=6)
        prev_week_start = student_today - timedelta(days=13)
        prev_week_end = student_today - timedelta(days=7)

        q = db.query(PlanAssignment).options(joinedload(PlanAssignment.subject)).filter(
            PlanAssignment.student_id == student.id
        )
        if viewer.allowed_subject_ids is not None:
            if viewer.allowed_subject_ids:
                q = q.filter(PlanAssignment.subject_id.in_(list(viewer.allowed_subject_ids)))
            else:
                q = q.filter(PlanAssignment.id.is_(None))

        recent_tasks = q.filter(
            PlanAssignment.scheduled_date >= prev_week_start,
            PlanAssignment.scheduled_date <= student_today,
        ).all()

        if active_plan:
            active_tasks = q.filter(PlanAssignment.study_plan_id == active_plan.id).all()
        else:
            active_tasks = []

        today_tasks = [t for t in active_tasks if t.scheduled_date == student_today]
        if not active_plan:
            today_tasks = [t for t in recent_tasks if t.scheduled_date == student_today]
        today_total = len(today_tasks)
        today_completed = sum(1 for t in today_tasks if t.is_completed)
        today_pct = round((today_completed / today_total) * 100) if today_total > 0 else None
        today_minutes = sum(_task_minutes(t) for t in today_tasks if t.is_completed)

        cur_week_done = [t for t in recent_tasks if t.is_completed and week_start <= t.scheduled_date <= student_today]
        prev_week_done = [t for t in recent_tasks if t.is_completed and prev_week_start <= t.scheduled_date <= prev_week_end]
        weekly_minutes = sum(_task_minutes(t) for t in cur_week_done)
        prev_weekly_minutes = sum(_task_minutes(t) for t in prev_week_done)
        weekly_hours = round(weekly_minutes / 60.0, 1)
        prev_weekly_hours = round(prev_weekly_minutes / 60.0, 1)
        weekly_active_days = len({t.scheduled_date for t in cur_week_done})
        has_actual_logs = any((t.actual_duration_minutes or 0) > 0 for t in cur_week_done)

        plan_total = len(active_tasks)
        plan_completed = sum(1 for t in active_tasks if t.is_completed)
        plan_pct = round((plan_completed / plan_total) * 100) if plan_total > 0 else None

        outstanding = sorted(
            [t for t in active_tasks if not t.is_completed and t.scheduled_date <= student_today],
            key=lambda t: (t.scheduled_date, t.display_order or 0),
        )
        overdue_count = sum(1 for t in outstanding if t.scheduled_date < student_today)
        today_pending_count = sum(1 for t in outstanding if t.scheduled_date == student_today)

        study_kpi = {
            "has_active_plan": active_plan is not None,
            "active_plan_id": str(active_plan.id) if active_plan else None,
            "active_plan_title": active_plan.title if active_plan else None,
            "today_completed": today_completed,
            "today_total": today_total,
            "today_pct": today_pct,
            "today_minutes": today_minutes,
            "weekly_hours": weekly_hours,
            "prev_weekly_hours": prev_weekly_hours,
            "weekly_delta_hours": round(weekly_hours - prev_weekly_hours, 1),
            "weekly_active_days": weekly_active_days,
            "has_actual_logs": has_actual_logs,
            "plan_total": plan_total,
            "plan_completed": plan_completed,
            "plan_pct": plan_pct,
            "overdue_count": overdue_count,
            "today_pending_count": today_pending_count,
            "outstanding_total": len(outstanding),
            "outstanding_preview": outstanding[:6],
        }

    # 2. Exam KPIs (exams.view or analytics.view)
    exam_kpi: Optional[Dict[str, Any]] = None
    if viewer.can_any("exams.view", "analytics.view"):
        extracted = _extract_scoped_exam_records(db, student.id, viewer, locale=locale)
        pts = extracted["points"]
        if pts:
            latest = pts[-1]
            prev = pts[-2] if len(pts) >= 2 else None
            avg_pct = round(sum(p["score_percent"] for p in pts) / len(pts), 1)
            exam_kpi = {
                "has_data": True,
                "latest_percent": latest["score_percent"],
                "latest_title": latest["title"],
                "latest_date_label": latest["full_label"],
                "latest_source": latest["source"],
                "delta_percent": round(latest["score_percent"] - prev["score_percent"], 1) if prev else None,
                "avg_percent": avg_pct,
                "attempts_count": len(pts),
                "latest_taraz": latest["taraz"],
            }
        else:
            exam_kpi = {"has_data": False, "attempts_count": 0}

    # 3. Smart Student Radar (radar.view)
    radar_summary: Optional[Dict[str, Any]] = None
    if viewer.can("radar.view"):
        alerts = (
            db.query(RadarAlert)
            .options(joinedload(RadarAlert.subject), joinedload(RadarAlert.assigned_staff))
            .filter(
                RadarAlert.student_id == student.id,
                RadarAlert.status.in_(ACTIVE_ALERT_STATUSES),
            )
            .order_by(RadarAlert.last_detected_at.desc())
            .all()
        )
        if viewer.allowed_subject_ids is not None:
            alerts = [
                a for a in alerts
                if a.subject_id is not None and a.subject_id in viewer.allowed_subject_ids
            ]
        warnings = [a for a in alerts if a.category in ("attention", "warning", "reminder")]
        warnings.sort(key=lambda a: (PRIORITY_RANK.get(a.priority, 9), -(_as_utc(a.last_detected_at).timestamp() if a.last_detected_at else 0)))
        positives = [a for a in alerts if a.category == "positive"]
        radar_summary = {
            "warnings": warnings[:6],
            "warnings_total": len(warnings),
            "positives": positives[:4],
            "positives_total": len(positives),
            "rule_defs": RADAR_RULE_DEFS_BY_KEY,
        }

    # 4. Upcoming preview
    next_meeting = None
    if viewer.can("meetings.view"):
        upcoming_m, _ = list_student_meetings(db, student.id, tutor_id=None)
        if upcoming_m:
            next_meeting = upcoming_m[0]

    upcoming_exams = _get_upcoming_student_exams(db, student, viewer, limit=3)

    pending_reminders: List[RadarFollowup] = []
    if viewer.can("radar.followups"):
        pending_reminders = (
            db.query(RadarFollowup)
            .options(joinedload(RadarFollowup.author))
            .filter(
                RadarFollowup.student_id == student.id,
                RadarFollowup.reminder_at.is_not(None),
                RadarFollowup.is_reminder_done.is_(False),
            )
            .order_by(RadarFollowup.reminder_at.asc())
            .limit(3)
            .all()
        )

    # 5. Financial badge (billing.view only!)
    finance_badge: Optional[Dict[str, Any]] = None
    if viewer.can("billing.view"):
        invs = db.query(Invoice.status, Invoice.base_amount).filter(Invoice.student_id == student.id).all()
        open_cnt = 0
        overdue_cnt = 0
        outstanding_toman = 0
        for st_val, base_amt in invs:
            if st_val in OPEN_INVOICE_STATUSES:
                open_cnt += 1
                outstanding_toman += int(base_amt or 0)
                if st_val == InvoiceStatus.OVERDUE.value:
                    overdue_cnt += 1
        finance_badge = {
            "open_count": open_cnt,
            "overdue_count": overdue_cnt,
            "outstanding_toman": outstanding_toman,
            "billing_mode": student.billing_mode or "default",
        }

    # 6. Communication badges
    unread_chat_count: Optional[int] = None
    if viewer.can("chat.view"):
        conv = db.query(Conversation.id).filter(Conversation.student_id == student.id).first()
        if conv:
            unread_chat_count = int(
                db.query(func.count(Message.id))
                .filter(
                    Message.conversation_id == conv[0],
                    Message.sender_id == student.id,
                    Message.is_read.is_(False),
                )
                .scalar()
                or 0
            )
        else:
            unread_chat_count = 0

    open_qa_count: Optional[int] = None
    if viewer.can_any("qa.view_all", "qa.view_assigned", "qa.answer"):
        qa_q = db.query(func.count(QaQuestion.id)).filter(
            QaQuestion.student_id == student.id,
            QaQuestion.status.in_(OPEN_QA_STATUSES),
        )
        if not viewer.can("qa.view_all"):
            qa_q = qa_q.filter(QaQuestion.assigned_teacher_id == viewer.user.id)
        if viewer.allowed_subject_ids is not None:
            if viewer.allowed_subject_ids:
                qa_q = qa_q.filter(QaQuestion.subject_id.in_(list(viewer.allowed_subject_ids)))
            else:
                qa_q = qa_q.filter(QaQuestion.id.is_(None))
        open_qa_count = int(qa_q.scalar() or 0)

    return {
        "student_today": student_today,
        "effective_subjects": effective_subjects,
        "study_kpi": study_kpi,
        "exam_kpi": exam_kpi,
        "radar_summary": radar_summary,
        "next_meeting": next_meeting,
        "upcoming_exams": upcoming_exams,
        "pending_reminders": pending_reminders,
        "finance_badge": finance_badge,
        "unread_chat_count": unread_chat_count,
        "open_qa_count": open_qa_count,
    }


def get_student_360_study_data(
    db: Session,
    student: User,
    viewer: Student360ViewerContext,
) -> Optional[Dict[str, Any]]:
    """Return Study Management tab data preserving monitoring_section.html contract."""
    if not viewer.can_any("plans.view", "exams.view", "meetings.view"):
        return None

    student_today = today_local(student.timezone)
    monitoring: Optional[Dict[str, Any]] = None
    missed_tasks: List[PlanAssignment] = []
    draft_plans: List[StudyPlan] = []
    archived_only_plans: List[StudyPlan] = []

    if viewer.can("plans.view"):
        raw = get_student_monitoring_data(db, student.id, tutor_id=None)
        allowed_ids = viewer.allowed_subject_ids
        if allowed_ids is not None:
            raw["effective_subjects"] = [s for s in raw["effective_subjects"] if s.id in allowed_ids]
            raw["recent_completed"] = [t for t in raw["recent_completed"] if t.subject_id in allowed_ids]
            pdata = raw.get("active_plan_data")
            if pdata:
                all_tasks = [a for a in pdata["plan"].assignments if a.subject_id in allowed_ids]
                total_t = len(all_tasks)
                comp_t = sum(1 for a in all_tasks if a.is_completed)
                pdata["total_tasks"] = total_t
                pdata["completed_tasks"] = comp_t
                pdata["pending_tasks"] = total_t - comp_t
                pdata["completion_percentage"] = round((comp_t / total_t) * 100) if total_t > 0 else 0
                pdata["subject_breakdown"] = [
                    sb for sb in pdata["subject_breakdown"] if sb["subject"].id in allowed_ids
                ]
                exp_so_far = 0
                comp_so_far = 0
                new_daily = []
                for day in pdata["daily_progress"]:
                    d = day["date"]
                    d_tasks = [a for a in all_tasks if a.scheduled_date == d]
                    d_tot = len(d_tasks)
                    d_comp = sum(1 for a in d_tasks if a.is_completed)
                    if d <= student_today:
                        exp_so_far += d_tot
                        comp_so_far += d_comp
                    new_daily.append(
                        {
                            **day,
                            "total_tasks": d_tot,
                            "completed_tasks": d_comp,
                            "total_minutes": sum(a.recommended_duration_minutes or 0 for a in d_tasks),
                        }
                    )
                behind_cnt = max(0, exp_so_far - comp_so_far)
                pdata["daily_progress"] = new_daily
                pdata["expected_so_far"] = exp_so_far
                pdata["completed_so_far"] = comp_so_far
                pdata["behind_count"] = behind_cnt
                pdata["is_behind"] = behind_cnt > 0 and pdata["plan"].start_date <= student_today

        pdata = raw.get("active_plan_data")
        if pdata:
            missed_tasks = sorted(
                [
                    a
                    for a in pdata["plan"].assignments
                    if not a.is_completed
                    and a.scheduled_date < student_today
                    and viewer.allows_subject(a.subject_id)
                ],
                key=lambda a: (a.scheduled_date, a.display_order or 0),
            )

        for p in raw.get("archived_plans", []):
            if p.status == PlanStatus.DRAFT:
                draft_plans.append(p)
            else:
                archived_only_plans.append(p)
        monitoring = raw

    upcoming_exams = _get_upcoming_student_exams(db, student, viewer, limit=8)
    upcoming_meetings: List[TutorMeeting] = []
    if viewer.can("meetings.view"):
        upcoming_meetings, _ = list_student_meetings(db, student.id, tutor_id=None)

    return {
        "monitoring": monitoring,
        "missed_tasks": missed_tasks[:12],
        "missed_total": len(missed_tasks),
        "draft_plans": draft_plans,
        "archived_only_plans": archived_only_plans,
        "upcoming_exams": upcoming_exams,
        "upcoming_meetings": upcoming_meetings[:6],
    }


def _resolve_analytics_window(
    student_today: date,
    range_key: str,
    start_date_str: Optional[str],
    end_date_str: Optional[str],
) -> Tuple[str, date, date, Optional[date], Optional[date]]:
    key = (range_key or DEFAULT_ANALYTICS_RANGE).strip().lower()
    if key not in ALLOWED_ANALYTICS_RANGES:
        key = DEFAULT_ANALYTICS_RANGE

    if key == "custom":
        if not start_date_str or not end_date_str:
            raise Student360ValidationError("Both start_date and end_date are required for custom range.")
        try:
            p_start = date.fromisoformat(start_date_str.strip())
            p_end = date.fromisoformat(end_date_str.strip())
        except ValueError as exc:
            raise Student360ValidationError("Invalid date format. Use YYYY-MM-DD.") from exc
        if p_end < p_start:
            raise Student360ValidationError("end_date cannot be earlier than start_date.")
        span = (p_end - p_start).days + 1
        prev_end = p_start - timedelta(days=1)
        prev_start = prev_end - timedelta(days=span - 1)
        return key, p_start, p_end, prev_start, prev_end

    if key == "all":
        return key, date(2000, 1, 1), student_today, None, None

    days_map = {"7d": 7, "14d": 14, "30d": 30, "90d": 90}
    span = days_map[key]
    p_end = student_today
    p_start = student_today - timedelta(days=span - 1)
    prev_end = p_start - timedelta(days=1)
    prev_start = prev_end - timedelta(days=span - 1)
    return key, p_start, p_end, prev_start, prev_end


def get_student_360_analytics(
    db: Session,
    student: User,
    viewer: Student360ViewerContext,
    *,
    range_key: str = DEFAULT_ANALYTICS_RANGE,
    start_date_str: Optional[str] = None,
    end_date_str: Optional[str] = None,
    subject_id: Optional[uuid.UUID] = None,
    locale: str = "fa",
) -> Dict[str, Any]:
    """Compute Academic Analytics JSON payload with configurable ranges and previous-period comparisons."""
    if not viewer.can_any("plans.view", "analytics.view", "exams.view"):
        raise Student360PermissionError("Access denied: analytics permissions required.")

    if subject_id is not None and not viewer.allows_subject(subject_id):
        raise Student360PermissionError("Access denied: subject is outside your teaching scope.")

    student_today = today_local(student.timezone)
    eff_range, period_start, period_end, prev_start, prev_end = _resolve_analytics_window(
        student_today, range_key, start_date_str, end_date_str
    )
    thresholds = get_analytics_thresholds(db)

    # Available subjects strictly filtered by student scope & teacher subject scope
    subj_map: Dict[uuid.UUID, str] = {}
    for s in get_student_effective_subjects(student):
        if viewer.allows_subject(s.id):
            subj_map[s.id] = s.name
    if viewer.can("plans.view"):
        task_subjs = (
            db.query(Subject.id, Subject.name)
            .join(PlanAssignment, PlanAssignment.subject_id == Subject.id)
            .filter(PlanAssignment.student_id == student.id)
            .distinct()
            .all()
        )
        for sid, sname in task_subjs:
            if viewer.allows_subject(sid):
                subj_map[sid] = sname

    available_subjects = [
        {"id": str(sid), "name": sname}
        for sid, sname in sorted(subj_map.items(), key=lambda kv: kv[1])
    ]

    # ---- Study Analytics (plans.view) ----
    study_payload: Optional[Dict[str, Any]] = None
    if viewer.can("plans.view"):
        cal_start = student_today - timedelta(days=CONSISTENCY_CALENDAR_DAYS - 1)
        q = (
            db.query(PlanAssignment)
            .options(joinedload(PlanAssignment.subject))
            .filter(PlanAssignment.student_id == student.id)
        )
        if viewer.allowed_subject_ids is not None:
            if viewer.allowed_subject_ids:
                q = q.filter(PlanAssignment.subject_id.in_(list(viewer.allowed_subject_ids)))
            else:
                q = q.filter(PlanAssignment.id.is_(None))
        if subject_id is not None:
            q = q.filter(PlanAssignment.subject_id == subject_id)

        if eff_range != "all":
            min_fetch = min(prev_start or period_start, cal_start)
            q = q.filter(
                PlanAssignment.scheduled_date >= min_fetch,
                PlanAssignment.scheduled_date <= max(period_end, student_today),
            )
        all_tasks = q.order_by(PlanAssignment.scheduled_date.asc()).all()

        cur_tasks = [t for t in all_tasks if period_start <= t.scheduled_date <= period_end]
        prev_tasks = (
            [t for t in all_tasks if prev_start <= t.scheduled_date <= prev_end]
            if prev_start and prev_end
            else []
        )

        actual_min = sum(_task_minutes(t) for t in cur_tasks if t.is_completed)
        planned_min = sum(int(t.recommended_duration_minutes or 0) for t in cur_tasks)
        prev_actual_min = sum(_task_minutes(t) for t in prev_tasks if t.is_completed)

        total_t = len(cur_tasks)
        comp_t = sum(1 for t in cur_tasks if t.is_completed)
        comp_rate = round((comp_t / total_t) * 100.0, 1) if total_t > 0 else None

        prev_total_t = len(prev_tasks)
        prev_comp_t = sum(1 for t in prev_tasks if t.is_completed)
        prev_comp_rate = round((prev_comp_t / prev_total_t) * 100.0, 1) if prev_total_t > 0 else None

        adherence_pct = round((actual_min / planned_min) * 100.0, 1) if planned_min > 0 else None
        active_dates = sorted({t.scheduled_date for t in cur_tasks if t.is_completed})

        # Streaks calculated from 84-day history
        all_completed_dates = {t.scheduled_date for t in all_tasks if t.is_completed}
        current_streak = 0
        cursor = student_today if student_today in all_completed_dates else (student_today - timedelta(days=1))
        while cursor in all_completed_dates:
            current_streak += 1
            cursor -= timedelta(days=1)

        longest_streak = 0
        run = 0
        prev_d: Optional[date] = None
        for d in sorted(all_completed_dates):
            if prev_d is not None and (d - prev_d).days == 1:
                run += 1
            else:
                run = 1
            if run > longest_streak:
                longest_streak = run
            prev_d = d

        # Trend buckets (daily <= 35 days, weekly otherwise)
        trend_start = period_start
        if eff_range == "all":
            trend_start = cur_tasks[0].scheduled_date if cur_tasks else (student_today - timedelta(days=29))
        span_days = max(1, (period_end - trend_start).days + 1)

        by_day: Dict[date, Dict[str, int]] = defaultdict(
            lambda: {"planned": 0, "actual": 0, "completed": 0, "total": 0}
        )
        for t in cur_tasks:
            b = by_day[t.scheduled_date]
            b["planned"] += int(t.recommended_duration_minutes or 0)
            b["total"] += 1
            if t.is_completed:
                b["actual"] += _task_minutes(t)
                b["completed"] += 1

        trend: List[Dict[str, Any]] = []
        if span_days <= 35:
            d = trend_start
            while d <= period_end:
                b = by_day[d]
                trend.append(
                    {
                        "date_iso": d.isoformat(),
                        "label": _format_date_label(d, locale, short=True),
                        "planned_hours": round(b["planned"] / 60.0, 2),
                        "actual_hours": round(b["actual"] / 60.0, 2),
                        "planned_minutes": b["planned"],
                        "actual_minutes": b["actual"],
                        "completed_tasks": b["completed"],
                        "total_tasks": b["total"],
                    }
                )
                d += timedelta(days=1)
        else:
            d = trend_start
            while d <= period_end:
                w_end = min(period_end, d + timedelta(days=6))
                wp = wa = wc = wt = 0
                wd = d
                while wd <= w_end:
                    b = by_day[wd]
                    wp += b["planned"]
                    wa += b["actual"]
                    wc += b["completed"]
                    wt += b["total"]
                    wd += timedelta(days=1)
                trend.append(
                    {
                        "date_iso": d.isoformat(),
                        "label": _format_date_label(d, locale, short=True),
                        "planned_hours": round(wp / 60.0, 2),
                        "actual_hours": round(wa / 60.0, 2),
                        "planned_minutes": wp,
                        "actual_minutes": wa,
                        "completed_tasks": wc,
                        "total_tasks": wt,
                    }
                )
                d += timedelta(days=7)

        # Subject distribution
        sub_agg: Dict[uuid.UUID, Dict[str, Any]] = {}
        for t in cur_tasks:
            sid = t.subject_id
            if sid not in sub_agg:
                sub_agg[sid] = {
                    "subject_id": str(sid),
                    "subject_name": t.subject.name if t.subject else "General",
                    "planned_minutes": 0,
                    "actual_minutes": 0,
                    "completed_tasks": 0,
                    "total_tasks": 0,
                }
            sa = sub_agg[sid]
            sa["planned_minutes"] += int(t.recommended_duration_minutes or 0)
            sa["total_tasks"] += 1
            if t.is_completed:
                sa["actual_minutes"] += _task_minutes(t)
                sa["completed_tasks"] += 1

        total_dist_min = sum(v["actual_minutes"] for v in sub_agg.values()) or sum(v["planned_minutes"] for v in sub_agg.values())
        subject_distribution = []
        for v in sub_agg.values():
            basis = v["actual_minutes"] if actual_min > 0 else v["planned_minutes"]
            subject_distribution.append(
                {
                    **v,
                    "actual_hours": round(v["actual_minutes"] / 60.0, 1),
                    "planned_hours": round(v["planned_minutes"] / 60.0, 1),
                    "completion_rate": round((v["completed_tasks"] / v["total_tasks"]) * 100.0, 1) if v["total_tasks"] > 0 else 0.0,
                    "share_pct": round((basis / total_dist_min) * 100.0, 1) if total_dist_min > 0 else 0.0,
                }
            )
        subject_distribution.sort(key=lambda x: (-x["actual_minutes"], -x["planned_minutes"], x["subject_name"]))

        # Consistency calendar (84 days ending today)
        cal_by_day: Dict[date, Dict[str, int]] = defaultdict(
            lambda: {"planned": 0, "actual": 0, "completed": 0, "total": 0}
        )
        for t in all_tasks:
            if cal_start <= t.scheduled_date <= student_today:
                b = cal_by_day[t.scheduled_date]
                b["planned"] += int(t.recommended_duration_minutes or 0)
                b["total"] += 1
                if t.is_completed:
                    b["actual"] += _task_minutes(t)
                    b["completed"] += 1

        # Pad leading empty days to align Saturday-first (fa: weekday 5) or Monday-first (en: weekday 0)
        start_weekday = 5 if locale == "fa" else 0
        leading_pad = (cal_start.weekday() - start_weekday) % 7
        consistency_calendar = []
        d = cal_start
        while d <= student_today:
            b = cal_by_day[d]
            act = b["actual"]
            if act <= 0:
                lvl = 0
            elif act < 60:
                lvl = 1
            elif act < 150:
                lvl = 2
            elif act < 270:
                lvl = 3
            else:
                lvl = 4
            consistency_calendar.append(
                {
                    "date_iso": d.isoformat(),
                    "label": _format_date_label(d, locale, short=False),
                    "short_label": _format_date_label(d, locale, short=True),
                    "actual_minutes": act,
                    "planned_minutes": b["planned"],
                    "completed_tasks": b["completed"],
                    "total_tasks": b["total"],
                    "level": lvl,
                    "is_today": d == student_today,
                }
            )
            d += timedelta(days=1)

        actual_hours = round(actual_min / 60.0, 1)
        planned_hours = round(planned_min / 60.0, 1)
        prev_actual_hours = round(prev_actual_min / 60.0, 1)
        study_payload = {
            "has_data": bool(cur_tasks or prev_tasks),
            "kpis": {
                "actual_hours": actual_hours,
                "planned_hours": planned_hours,
                "prev_actual_hours": prev_actual_hours,
                "hours_delta": round(actual_hours - prev_actual_hours, 1),
                "hours_delta_pct": _safe_delta_pct(actual_hours, prev_actual_hours),
                "completed_tasks": comp_t,
                "total_tasks": total_t,
                "completion_rate": comp_rate,
                "prev_completion_rate": prev_comp_rate,
                "completion_delta_pct": (
                    round(comp_rate - prev_comp_rate, 1)
                    if comp_rate is not None and prev_comp_rate is not None
                    else None
                ),
                "adherence_pct": adherence_pct,
                "active_days": len(active_dates),
                "current_streak": current_streak,
                "longest_streak": longest_streak,
                "has_actual_logs": any((t.actual_duration_minutes or 0) > 0 for t in cur_tasks if t.is_completed),
            },
            "trend": trend,
            "subject_distribution": subject_distribution,
            "consistency_calendar": consistency_calendar,
            "consistency_leading_pad": leading_pad,
        }

    # ---- Exam Analytics (analytics.view or exams.view) ----
    exams_payload: Optional[Dict[str, Any]] = None
    if viewer.can_any("analytics.view", "exams.view"):
        extracted = _extract_scoped_exam_records(
            db, student.id, viewer, subject_id=subject_id, locale=locale, thresholds=thresholds
        )
        all_pts = extracted["points"]
        cur_pts = [p for p in all_pts if period_start <= p["date"] <= period_end]
        prev_pts = (
            [p for p in all_pts if prev_start <= p["date"] <= prev_end]
            if prev_start and prev_end
            else []
        )

        # Calculate 3-point moving average on cur_pts
        timeline = []
        for idx, p in enumerate(cur_pts):
            window = cur_pts[max(0, idx - 2) : idx + 1]
            mavg = round(sum(w["score_percent"] for w in window) / len(window), 1)
            timeline.append(
                {
                    "id": p["id"],
                    "date_iso": p["date_iso"],
                    "label": p["label"],
                    "full_label": p["full_label"],
                    "title": p["title"],
                    "source": p["source"],
                    "score_percent": p["score_percent"],
                    "moving_avg": mavg,
                    "peer_avg": p["peer_avg"],
                    "taraz": p["taraz"],
                    "subjects": p["subjects"],
                    "url": p["url"],
                }
            )

        avg_pct = round(sum(p["score_percent"] for p in cur_pts) / len(cur_pts), 1) if cur_pts else None
        prev_avg_pct = round(sum(p["score_percent"] for p in prev_pts) / len(prev_pts), 1) if prev_pts else None
        period_delta = (
            round(avg_pct - prev_avg_pct, 1)
            if avg_pct is not None and prev_avg_pct is not None
            else None
        )
        best_pct = max((p["score_percent"] for p in cur_pts), default=None)
        latest_pct = cur_pts[-1]["score_percent"] if cur_pts else None
        trend_dir = "neutral"
        if period_delta is not None:
            trend_dir = "up" if period_delta > 0 else ("down" if period_delta < 0 else "flat")
        elif len(cur_pts) >= 2:
            diff = cur_pts[-1]["score_percent"] - cur_pts[-2]["score_percent"]
            trend_dir = "up" if diff > 0 else ("down" if diff < 0 else "flat")

        mastery = extracted["subjects_mastery"]
        strengths = [m for m in reversed(mastery) if m["status"] == "mastered"]
        developing = [m for m in reversed(mastery) if m["status"] == "developing"]
        weaknesses = [m for m in mastery if m["status"] == "needs_focus"]

        exams_payload = {
            "has_data": bool(cur_pts),
            "kpis": {
                "avg_percent": avg_pct,
                "prev_avg_percent": prev_avg_pct,
                "period_delta_percent": period_delta,
                "latest_percent": latest_pct,
                "best_percent": best_pct,
                "attempts_count": len(cur_pts),
                "prev_attempts_count": len(prev_pts),
                "trend_direction": trend_dir,
            },
            "timeline": timeline,
            "subjects_mastery": mastery,
            "strengths": strengths,
            "developing": developing,
            "weaknesses": weaknesses,
            "history": list(reversed(timeline))[:20],
        }

    return {
        "range": eff_range,
        "period_start": period_start.isoformat() if eff_range != "all" else None,
        "period_end": period_end.isoformat(),
        "prev_start": prev_start.isoformat() if prev_start else None,
        "prev_end": prev_end.isoformat() if prev_end else None,
        "period_label": (
            _format_date_label(period_start, locale) + " – " + _format_date_label(period_end, locale)
            if eff_range != "all"
            else ("همه زمان‌ها" if locale == "fa" else "All Time")
        ),
        "selected_subject_id": str(subject_id) if subject_id else "",
        "available_subjects": available_subjects,
        "thresholds": thresholds,
        "study": study_payload,
        "exams": exams_payload,
    }


def get_student_360_communication(
    db: Session,
    student: User,
    viewer: Student360ViewerContext,
) -> Dict[str, Any]:
    """Load Communication tab data strictly gated by per-channel permissions."""
    if not viewer.can_any("chat.view", "qa.view_all", "qa.view_assigned", "qa.answer", "meetings.view", "radar.followups"):
        raise Student360PermissionError("Access denied: communication permissions required.")

    # Direct messages (chat.view)
    chat_data: Optional[Dict[str, Any]] = None
    if viewer.can("chat.view"):
        conv = db.query(Conversation).filter(Conversation.student_id == student.id).first()
        if conv:
            recent_msgs = (
                db.query(Message)
                .options(joinedload(Message.sender))
                .filter(Message.conversation_id == conv.id)
                .order_by(Message.created_at.desc())
                .limit(10)
                .all()
            )
            recent_msgs.reverse()
            unread = int(
                db.query(func.count(Message.id))
                .filter(
                    Message.conversation_id == conv.id,
                    Message.sender_id == student.id,
                    Message.is_read.is_(False),
                )
                .scalar()
                or 0
            )
            chat_data = {"conversation": conv, "messages": recent_msgs, "unread_count": unread}
        else:
            chat_data = {"conversation": None, "messages": [], "unread_count": 0}

    # Teacher Q&A questions
    qa_data: Optional[Dict[str, Any]] = None
    if viewer.can_any("qa.view_all", "qa.view_assigned", "qa.answer"):
        qa_q = (
            db.query(QaQuestion)
            .options(joinedload(QaQuestion.subject), joinedload(QaQuestion.assigned_teacher))
            .filter(QaQuestion.student_id == student.id)
        )
        is_admin_qa = viewer.can("qa.view_all")
        if not is_admin_qa:
            qa_q = qa_q.filter(QaQuestion.assigned_teacher_id == viewer.user.id)
        if viewer.allowed_subject_ids is not None:
            if viewer.allowed_subject_ids:
                qa_q = qa_q.filter(QaQuestion.subject_id.in_(list(viewer.allowed_subject_ids)))
            else:
                qa_q = qa_q.filter(QaQuestion.id.is_(None))
        questions = qa_q.order_by(QaQuestion.last_message_at.desc()).limit(15).all()
        qa_data = {
            "questions": questions,
            "is_admin_qa": is_admin_qa,
            "detail_prefix": "/tutor/admin/qa/questions" if is_admin_qa else "/teacher/questions",
        }

    # Meetings history (meetings.view)
    meetings_data: Optional[Dict[str, Any]] = None
    if viewer.can("meetings.view"):
        upcoming_m, previous_m = list_student_meetings(db, student.id, tutor_id=None)
        meetings_data = {"upcoming": upcoming_m, "previous": previous_m[:15]}

    # Private Staff Notes & Follow-up Reminders (radar.followups)
    notes_data: Optional[Dict[str, Any]] = None
    if viewer.can("radar.followups"):
        all_notes = (
            db.query(RadarFollowup)
            .options(joinedload(RadarFollowup.author), joinedload(RadarFollowup.alert))
            .filter(RadarFollowup.student_id == student.id)
            .order_by(RadarFollowup.created_at.desc())
            .limit(40)
            .all()
        )
        open_reminders = sorted(
            [n for n in all_notes if n.reminder_at is not None and not n.is_reminder_done],
            key=lambda n: _as_utc(n.reminder_at) or now_utc(),
        )
        notes_data = {"notes": all_notes, "open_reminders": open_reminders}

    return {
        "chat": chat_data,
        "qa": qa_data,
        "meetings": meetings_data,
        "notes": notes_data,
        "now_utc": now_utc(),
    }


def create_student_staff_note(
    db: Session,
    actor: User,
    student: User,
    *,
    note: str,
    action_type: str = "note",
    reminder_at: Optional[datetime] = None,
    ip_address: Optional[str] = None,
) -> RadarFollowup:
    """Create a private staff note or follow-up reminder using RadarFollowup (alert_id=None)."""
    if not user_has_permission(db, actor, "radar.followups"):
        raise Student360PermissionError("Permission denied: 'radar.followups' required.")
    if not can_access_student(db, actor, student.id, permission_key="radar.followups"):
        raise Student360PermissionError("Access denied: student is outside your scope.")
    clean_note = (note or "").strip()
    if not clean_note:
        raise Student360ValidationError("Note content cannot be empty.")
    if len(clean_note) > 2000:
        raise Student360ValidationError("Note content cannot exceed 2,000 characters.")
    clean_type = (action_type or "note").strip().lower()
    if clean_type not in VALID_NOTE_TYPES:
        clean_type = "note"
    if reminder_at is not None and clean_type == "note":
        clean_type = "reminder"

    entry = RadarFollowup(
        alert_id=None,
        student_id=student.id,
        author_id=actor.id,
        action_type=clean_type,
        note=clean_note,
        reminder_at=_as_utc(reminder_at) if reminder_at else None,
        is_reminder_done=False,
    )
    db.add(entry)
    db.flush()
    db.add(
        RadarAuditLog(
            actor_id=actor.id,
            action="STUDENT_360_NOTE_ADDED",
            target_type="followup",
            target_id=str(entry.id),
            details_json={
                "student_id": str(student.id),
                "action_type": clean_type,
                "has_reminder": reminder_at is not None,
            },
            ip_address=ip_address[:64] if ip_address else None,
        )
    )
    db.commit()
    db.refresh(entry)
    return entry


def toggle_student_followup_done(
    db: Session,
    actor: User,
    student_id: uuid.UUID,
    followup_id: uuid.UUID,
    *,
    ip_address: Optional[str] = None,
) -> RadarFollowup:
    if not user_has_permission(db, actor, "radar.followups"):
        raise Student360PermissionError("Permission denied: 'radar.followups' required.")
    if not can_access_student(db, actor, student_id, permission_key="radar.followups"):
        raise Student360PermissionError("Access denied: student is outside your scope.")
    fu = db.get(RadarFollowup, followup_id)
    if fu is None or fu.student_id != student_id:
        raise Student360NotFoundError("Follow-up note or reminder not found.")
    fu.is_reminder_done = not bool(fu.is_reminder_done)
    db.add(
        RadarAuditLog(
            actor_id=actor.id,
            action="STUDENT_360_REMINDER_TOGGLED",
            target_type="followup",
            target_id=str(fu.id),
            details_json={"student_id": str(student_id), "is_reminder_done": fu.is_reminder_done},
            ip_address=ip_address[:64] if ip_address else None,
        )
    )
    db.commit()
    db.refresh(fu)
    return fu


def get_student_360_finance(
    db: Session,
    student: User,
    viewer: Student360ViewerContext,
) -> Dict[str, Any]:
    """Return Financial Overview tab payload (strictly requires billing.view)."""
    if not viewer.can("billing.view"):
        raise Student360PermissionError("Permission denied: 'billing.view' required.")

    overview = get_student_billing_overview(db, student.id)
    is_billable, eff_amount, eff_due_days = resolve_student_tuition_plan(student, overview["settings"])

    total_paid_toman = 0
    outstanding_toman = 0
    overdue_toman = 0
    paid_count = 0
    overdue_count = 0
    cancelled_count = 0

    for item in overview["open_invoices"]:
        inv = item["invoice"]
        amt = int(inv.base_amount or 0)
        outstanding_toman += amt
        if inv.status == InvoiceStatus.OVERDUE.value:
            overdue_toman += amt
            overdue_count += 1

    for item in overview["history_invoices"]:
        inv = item["invoice"]
        if inv.status == InvoiceStatus.PAID.value:
            total_paid_toman += int(inv.base_amount or 0)
            paid_count += 1
        elif inv.status == InvoiceStatus.CANCELLED.value:
            cancelled_count += 1

    return {
        **overview,
        "summary": {
            "total_paid_toman": total_paid_toman,
            "outstanding_toman": outstanding_toman,
            "overdue_toman": overdue_toman,
            "paid_count": paid_count,
            "open_count": len(overview["open_invoices"]),
            "overdue_count": overdue_count,
            "cancelled_count": cancelled_count,
            "total_invoices": len(overview["open_invoices"]) + len(overview["history_invoices"]),
            "is_billable": is_billable,
            "billing_mode": student.billing_mode or "default",
            "effective_tuition_amount": eff_amount,
            "effective_due_days": eff_due_days,
        },
    }


def get_student_360_timeline(
    db: Session,
    student: User,
    viewer: Student360ViewerContext,
    *,
    category: str = "all",
    limit: int = DEFAULT_TIMELINE_LIMIT,
    locale: str = "fa",
) -> Dict[str, Any]:
    """Build unified chronological activity timeline strictly filtered by RBAC & subject scope."""
    available_categories: List[str] = []
    if viewer.can("plans.view"):
        available_categories.append("study")
    if viewer.can_any("exams.view", "analytics.view"):
        available_categories.append("exams")
    if viewer.can("meetings.view"):
        available_categories.append("meetings")
    if viewer.can_any("chat.view", "qa.view_all", "qa.view_assigned", "qa.answer"):
        available_categories.append("communication")
    if viewer.can_any("radar.view", "radar.followups"):
        available_categories.append("radar")
    if viewer.can("billing.view"):
        available_categories.append("finance")

    clean_cat = (category or "all").strip().lower()
    if clean_cat != "all" and clean_cat not in available_categories:
        return {
            "events": [],
            "selected_category": clean_cat,
            "available_categories": available_categories,
        }

    def _want(cat: str) -> bool:
        return (clean_cat == "all" or clean_cat == cat) and cat in available_categories

    events: List[Dict[str, Any]] = []
    per_cat_limit = max(10, min(limit, 30))

    # 1. Study completions
    if _want("study"):
        tq = (
            db.query(PlanAssignment)
            .options(joinedload(PlanAssignment.subject))
            .filter(
                PlanAssignment.student_id == student.id,
                PlanAssignment.is_completed.is_(True),
            )
        )
        if viewer.allowed_subject_ids is not None:
            if viewer.allowed_subject_ids:
                tq = tq.filter(PlanAssignment.subject_id.in_(list(viewer.allowed_subject_ids)))
            else:
                tq = tq.filter(PlanAssignment.id.is_(None))
        for t in tq.order_by(PlanAssignment.completed_at.desc().nullslast(), PlanAssignment.updated_at.desc()).limit(per_cat_limit).all():
            ts = _as_utc(t.completed_at) or _as_utc(t.updated_at) or now_utc()
            dur = _task_minutes(t)
            events.append(
                {
                    "category": "study",
                    "icon": "✅",
                    "title": t.title,
                    "subtitle": t.subject.name if t.subject else "",
                    "badge": format_duration_minutes(dur) if dur > 0 else "",
                    "timestamp": ts,
                    "url": f"/tutor/plans/{t.study_plan_id}",
                }
            )

    # 2. Exam submissions
    if _want("exams"):
        extracted = _extract_scoped_exam_records(db, student.id, viewer, locale=locale)
        for p in reversed(extracted["points"][-per_cat_limit:]):
            events.append(
                {
                    "category": "exams",
                    "icon": "📊",
                    "title": p["title"],
                    "subtitle": ", ".join(p["subjects"][:3]),
                    "badge": f"{p['score_percent']}%",
                    "timestamp": p["sort_dt"],
                    "url": p["url"],
                }
            )

    # 3. Meetings
    if _want("meetings"):
        meetings = (
            db.query(TutorMeeting)
            .filter(TutorMeeting.student_id == student.id)
            .order_by(TutorMeeting.start_time.desc())
            .limit(per_cat_limit)
            .all()
        )
        for m in meetings:
            m_status = m.status.value if hasattr(m.status, "value") else str(m.status)
            m_type = m.meeting_type.value if hasattr(m.meeting_type, "value") else str(m.meeting_type)
            events.append(
                {
                    "category": "meetings",
                    "icon": "🗓️",
                    "title": "Online Meeting" if m_type == "ONLINE" else "In-Person Meeting",
                    "subtitle": f"{m.duration_minutes} min",
                    "badge": m_status,
                    "timestamp": _as_utc(m.start_time) or now_utc(),
                    "url": "/tutor/calendar",
                }
            )

    # 4. Communication (Direct chat + Q&A)
    if _want("communication"):
        if viewer.can("chat.view"):
            conv = db.query(Conversation.id).filter(Conversation.student_id == student.id).first()
            if conv:
                msgs = (
                    db.query(Message)
                    .options(joinedload(Message.sender))
                    .filter(Message.conversation_id == conv[0])
                    .order_by(Message.created_at.desc())
                    .limit(12)
                    .all()
                )
                for msg in msgs:
                    preview = (msg.content or "")[:100]
                    if len(msg.content or "") > 100:
                        preview += "…"
                    elif not preview and msg.attachment_name:
                        preview = msg.attachment_name
                    events.append(
                        {
                            "category": "communication",
                            "icon": "💬",
                            "title": msg.sender.full_name if msg.sender else "Message",
                            "subtitle": preview,
                            "badge": "Chat",
                            "timestamp": _as_utc(msg.created_at) or now_utc(),
                            "url": f"/tutor/messages?student_id={student.id}",
                        }
                    )
        if viewer.can_any("qa.view_all", "qa.view_assigned", "qa.answer"):
            qa_q = (
                db.query(QaQuestion)
                .options(joinedload(QaQuestion.subject))
                .filter(QaQuestion.student_id == student.id)
            )
            is_admin_qa = viewer.can("qa.view_all")
            if not is_admin_qa:
                qa_q = qa_q.filter(QaQuestion.assigned_teacher_id == viewer.user.id)
            if viewer.allowed_subject_ids is not None:
                if viewer.allowed_subject_ids:
                    qa_q = qa_q.filter(QaQuestion.subject_id.in_(list(viewer.allowed_subject_ids)))
                else:
                    qa_q = qa_q.filter(QaQuestion.id.is_(None))
            for q_row in qa_q.order_by(QaQuestion.last_message_at.desc()).limit(12).all():
                prefix = "/tutor/admin/qa/questions" if is_admin_qa else "/teacher/questions"
                events.append(
                    {
                        "category": "communication",
                        "icon": "❓",
                        "title": q_row.title,
                        "subtitle": q_row.subject.name if q_row.subject else "",
                        "badge": q_row.status,
                        "timestamp": _as_utc(q_row.last_message_at) or now_utc(),
                        "url": f"{prefix}/{q_row.id}",
                    }
                )

    # 5. Radar alerts & private staff follow-ups
    if _want("radar"):
        if viewer.can("radar.view"):
            alerts = (
                db.query(RadarAlert)
                .options(joinedload(RadarAlert.subject))
                .filter(RadarAlert.student_id == student.id)
                .order_by(RadarAlert.last_detected_at.desc())
                .limit(12)
                .all()
            )
            if viewer.allowed_subject_ids is not None:
                alerts = [a for a in alerts if a.subject_id is not None and a.subject_id in viewer.allowed_subject_ids]
            for a in alerts:
                reason = a.reason_fa if locale == "fa" else a.reason_en
                events.append(
                    {
                        "category": "radar",
                        "icon": "🌟" if a.category == "positive" else "⚠️",
                        "title": reason,
                        "subtitle": a.subject.name if a.subject else "",
                        "badge": a.priority,
                        "timestamp": _as_utc(a.last_detected_at) or now_utc(),
                        "url": f"/tutor/radar/alerts/{a.id}",
                    }
                )
        if viewer.can("radar.followups"):
            notes = (
                db.query(RadarFollowup)
                .options(joinedload(RadarFollowup.author))
                .filter(RadarFollowup.student_id == student.id)
                .order_by(RadarFollowup.created_at.desc())
                .limit(12)
                .all()
            )
            for n in notes:
                preview = (n.note or "")[:100] + ("…" if len(n.note or "") > 100 else "")
                events.append(
                    {
                        "category": "radar",
                        "icon": "📝",
                        "title": preview,
                        "subtitle": n.author.full_name if n.author else "",
                        "badge": n.action_type,
                        "timestamp": _as_utc(n.created_at) or now_utc(),
                        "url": None,
                        "private": True,
                    }
                )

    # 6. Finance events (billing.view only!)
    if _want("finance"):
        invoices = (
            db.query(Invoice)
            .filter(Invoice.student_id == student.id)
            .order_by(Invoice.updated_at.desc())
            .limit(15)
            .all()
        )
        for inv in invoices:
            ts = _as_utc(inv.paid_at) if inv.status == InvoiceStatus.PAID.value and inv.paid_at else (_as_utc(inv.created_at) or now_utc())
            events.append(
                {
                    "category": "finance",
                    "icon": "💳",
                    "title": inv.title,
                    "subtitle": f"{int(inv.base_amount or 0):,}",
                    "badge": inv.status,
                    "timestamp": ts,
                    "url": "/tutor/billing?tab=invoices",
                }
            )

    events.sort(key=lambda e: e["timestamp"], reverse=True)
    return {
        "events": events[:limit],
        "selected_category": clean_cat,
        "available_categories": available_categories,
    }

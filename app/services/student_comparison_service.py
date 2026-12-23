"""Comprehensive Student Comparison analytics engine (مقایسه دانش‌آموزان).

Reuses existing PlanAssignment, StudentExamResult, StudentPracticeAttempt,
HistoricalExamResult, TutorMeeting, and RadarAlert records with:
- Intelligent Persian/English subject equivalence matching (no double-counting).
- Strict server-side RBAC + student/subject isolation (no financial/chat/private notes).
- Zero fabricated metrics: missing subjects/axes are always None, never 0.
- Fairness caveats when comparing mixed grades, tracks, exam sources, or sparse data.
- Deterministic, explainable comparison insights (zero external AI calls).
- Efficient batch queries designed for 200–300 users.
"""
from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload

from app.core.i18n import format_jalali
from app.core.timezone import now_utc, today_local
from app.models.comparison import (
    DEFAULT_SCORING_WEIGHTS,
    ComparisonSettings,
    SavedComparisonGroup,
    default_scoring_weights,
)
from app.models.exam import (
    ExamSession,
    HistoricalExamResult,
    StudentExamResult,
    StudentExamSubjectResult,
)
from app.models.meeting import MeetingStatus, TutorMeeting
from app.models.plan import PlanAssignment, PlanStatus, StudyPlan
from app.models.practice_exam import (
    PracticeExam,
    PracticeExamQuestion,
    StudentPracticeAttempt,
)
from app.models.qa import (
    TeacherProfile,
    TeacherStudentAssignment,
    TeacherStudentScopeMode,
    TeacherSubjectAssignment,
)
from app.models.radar import RadarAlert
from app.models.rbac import StaffAccessScope, StaffStudentAssignment
from app.models.subject import Subject
from app.models.track import AcademicTrack
from app.models.user import User, UserRole
from app.services.analytics_service import _clamp_percent
from app.services.radar_service import ACTIVE_ALERT_STATUSES
from app.services.rbac_service import get_accessible_student_ids, get_effective_permissions
from app.services.subject_matching_service import ResolvedFamily, SubjectMatcher
from app.services.teacher_service import is_teacher_user

STUDENT_COLORS: Tuple[str, ...] = (
    "#4f46e5",  # Indigo
    "#059669",  # Emerald
    "#d97706",  # Amber
    "#e11d48",  # Rose
    "#0891b2",  # Cyan
    "#7c3aed",  # Violet
)
ALLOWED_RANGES: Tuple[str, ...] = ("7d", "14d", "30d", "90d", "all", "custom")
ALLOWED_MODES: Tuple[str, ...] = (
    "overall",
    "shared_subjects",
    "all_subjects",
    "subject_deep_dive",
    "same_exam",
    "improvement",
    "workload",
)
MIN_STUDENTS = 2
MAX_STUDENTS = 6


class ComparisonError(Exception):
    pass


class ComparisonPermissionError(ComparisonError):
    pass


class ComparisonValidationError(ComparisonError):
    pass


class ComparisonNotFoundError(ComparisonError):
    pass


@dataclass(frozen=True)
class ComparisonViewerContext:
    user: User
    permissions: FrozenSet[str]
    is_teacher_scoped: bool
    accessible_student_ids: Optional[Set[uuid.UUID]]  # None means all active students
    teacher_subject_rows: Tuple[Any, ...] = ()

    def can(self, perm: str) -> bool:
        return bool(self.user.is_owner) or perm in self.permissions

    def allows_student(self, student_id: uuid.UUID) -> bool:
        if self.accessible_student_ids is None:
            return True
        return student_id in self.accessible_student_ids

    def allowed_subject_ids_for_student(self, student: User) -> Optional[Set[uuid.UUID]]:
        if not self.is_teacher_scoped:
            return None
        allowed: Set[uuid.UUID] = set()
        stu_grade = (student.grade or "").strip()
        stu_track = str(student.academic_track_id) if student.academic_track_id else None
        for row in self.teacher_subject_rows:
            grades = [str(g).strip() for g in (row.allowed_grades or []) if str(g).strip()]
            if grades and stu_grade not in grades:
                continue
            tracks = [str(t).strip() for t in (row.allowed_track_ids or []) if str(t).strip()]
            if tracks and (not stu_track or stu_track not in tracks):
                continue
            allowed.add(row.subject_id)
        return allowed


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _fmt_date(d: date, locale: str, *, short: bool = False) -> str:
    if locale == "fa":
        full = format_jalali(d)
        if short:
            parts = full.split("/")
            if len(parts) == 3:
                return f"{parts[1]}/{parts[2]}"
        return full
    return d.strftime("%b %d" if short else "%b %d, %Y")


def _safe_mean(vals: Sequence[Optional[float]]) -> Optional[float]:
    clean = [float(v) for v in vals if v is not None]
    if not clean:
        return None
    return round(sum(clean) / len(clean), 1)


def _delta(cur: Optional[float], prev: Optional[float]) -> Optional[float]:
    if cur is None or prev is None:
        return None
    return round(float(cur) - float(prev), 1)


# ---------------------------------------------------------------------------
# RBAC & Viewer Resolution
# ---------------------------------------------------------------------------

def resolve_comparison_viewer(db: Session, current_user: User) -> ComparisonViewerContext:
    perms = get_effective_permissions(db, current_user)
    if current_user.role != UserRole.TUTOR:
        raise ComparisonPermissionError("Staff privileges required.")

    if current_user.is_owner:
        return ComparisonViewerContext(
            user=current_user,
            permissions=perms,
            is_teacher_scoped=False,
            accessible_student_ids=None,
        )

    if is_teacher_user(db, current_user) and "analytics.view" not in perms:
        profile = db.get(TeacherProfile, current_user.id)
        subj_rows = tuple(
            db.query(TeacherSubjectAssignment)
            .filter(
                TeacherSubjectAssignment.teacher_user_id == current_user.id,
                TeacherSubjectAssignment.is_active.is_(True),
            )
            .all()
        )
        if profile and profile.student_scope_mode == TeacherStudentScopeMode.ASSIGNED_ONLY.value:
            assigned_ids = {
                r[0]
                for r in db.query(TeacherStudentAssignment.student_id)
                .filter(TeacherStudentAssignment.teacher_user_id == current_user.id)
                .all()
            }
            return ComparisonViewerContext(
                user=current_user,
                permissions=perms,
                is_teacher_scoped=True,
                accessible_student_ids=assigned_ids,
                teacher_subject_rows=subj_rows,
            )

        # ALL_ELIGIBLE teacher scope: students matching any active subject assignment's grade/track
        eligible_ids: Set[uuid.UUID] = set()
        if subj_rows:
            all_students = db.query(User).filter(User.role == UserRole.STUDENT).all()
            for st in all_students:
                stu_grade = (st.grade or "").strip()
                stu_track = str(st.academic_track_id) if st.academic_track_id else None
                for row in subj_rows:
                    grades = [str(g).strip() for g in (row.allowed_grades or []) if str(g).strip()]
                    if grades and stu_grade not in grades:
                        continue
                    tracks = [str(t).strip() for t in (row.allowed_track_ids or []) if str(t).strip()]
                    if tracks and (not stu_track or stu_track not in tracks):
                        continue
                    eligible_ids.add(st.id)
                    break
        return ComparisonViewerContext(
            user=current_user,
            permissions=perms,
            is_teacher_scoped=True,
            accessible_student_ids=eligible_ids,
            teacher_subject_rows=subj_rows,
        )

    if "analytics.view" not in perms:
        raise ComparisonPermissionError("Permission denied: 'analytics.view' required.")

    acc_ids = get_accessible_student_ids(db, current_user, permission_key="analytics.view")
    return ComparisonViewerContext(
        user=current_user,
        permissions=perms,
        is_teacher_scoped=False,
        accessible_student_ids=acc_ids,
    )


# ---------------------------------------------------------------------------
# Settings CRUD
# ---------------------------------------------------------------------------

def get_or_create_comparison_settings(db: Session, *, commit: bool = False) -> ComparisonSettings:
    cfg = db.get(ComparisonSettings, 1)
    if cfg is not None:
        return cfg
    cfg = ComparisonSettings(
        id=1,
        default_range_key="30d",
        default_mode="overall",
        min_exam_samples=2,
        min_study_days=5,
        min_questions_for_efficiency=20,
        meaningful_diff_score_pct=8.0,
        meaningful_diff_hours=2.0,
        meaningful_diff_completion_pct=12.0,
        weak_subject_threshold=60.0,
        strong_subject_threshold=80.0,
        enable_composite_score=False,
        scoring_weights_json=default_scoring_weights(),
    )
    db.add(cfg)
    try:
        if commit:
            db.commit()
            db.refresh(cfg)
        else:
            db.flush()
    except IntegrityError:
        db.rollback()
        cfg = db.get(ComparisonSettings, 1)
        if cfg is None:
            raise
    return cfg


def update_comparison_settings(
    db: Session,
    *,
    default_range_key: str,
    default_mode: str,
    min_exam_samples: int,
    min_study_days: int,
    min_questions_for_efficiency: int,
    meaningful_diff_score_pct: float,
    meaningful_diff_hours: float,
    meaningful_diff_completion_pct: float,
    weak_subject_threshold: float,
    strong_subject_threshold: float,
    enable_composite_score: bool,
    scoring_weights: Optional[Dict[str, float]] = None,
) -> ComparisonSettings:
    cfg = get_or_create_comparison_settings(db)
    rk = (default_range_key or "30d").strip().lower()
    if rk not in ALLOWED_RANGES or rk == "custom":
        rk = "30d"
    md = (default_mode or "overall").strip().lower()
    if md not in ALLOWED_MODES:
        md = "overall"

    weak = max(1.0, min(95.0, round(float(weak_subject_threshold), 1)))
    strong = max(weak + 1.0, min(100.0, round(float(strong_subject_threshold), 1)))

    cfg.default_range_key = rk
    cfg.default_mode = md
    cfg.min_exam_samples = max(1, min(20, int(min_exam_samples)))
    cfg.min_study_days = max(1, min(60, int(min_study_days)))
    cfg.min_questions_for_efficiency = max(5, min(500, int(min_questions_for_efficiency)))
    cfg.meaningful_diff_score_pct = max(1.0, min(50.0, round(float(meaningful_diff_score_pct), 1)))
    cfg.meaningful_diff_hours = max(0.5, min(40.0, round(float(meaningful_diff_hours), 1)))
    cfg.meaningful_diff_completion_pct = max(1.0, min(50.0, round(float(meaningful_diff_completion_pct), 1)))
    cfg.weak_subject_threshold = weak
    cfg.strong_subject_threshold = strong
    cfg.enable_composite_score = bool(enable_composite_score)

    if scoring_weights:
        cleaned: Dict[str, float] = {}
        for k in DEFAULT_SCORING_WEIGHTS:
            cleaned[k] = max(0.0, min(10.0, float(scoring_weights.get(k, DEFAULT_SCORING_WEIGHTS[k]))))
        total_w = sum(cleaned.values())
        if total_w > 0:
            cfg.scoring_weights_json = {k: round(v / total_w, 3) for k, v in cleaned.items()}

    cfg.updated_at = now_utc()
    db.commit()
    db.refresh(cfg)
    return cfg


# ---------------------------------------------------------------------------
# Student Picker & Saved Comparison Groups
# ---------------------------------------------------------------------------

def get_comparison_filter_options(
    db: Session, viewer: ComparisonViewerContext
) -> Dict[str, Any]:
    q = db.query(User).options(joinedload(User.academic_track)).filter(User.role == UserRole.STUDENT)
    if viewer.accessible_student_ids is not None:
        if not viewer.accessible_student_ids:
            return {"grades": [], "tracks": [], "advisors": [], "groups": []}
        q = q.filter(User.id.in_(list(viewer.accessible_student_ids)))
    students = q.all()

    grades = sorted({s.grade for s in students if s.grade})
    track_ids = {s.academic_track_id for s in students if s.academic_track_id}
    tracks = (
        db.query(AcademicTrack)
        .filter(AcademicTrack.id.in_(list(track_ids)))
        .order_by(AcademicTrack.name.asc())
        .all()
        if track_ids
        else []
    )
    advisors: List[User] = []
    if not viewer.is_teacher_scoped:
        adv_ids = {
            r[0] for r in db.query(StaffStudentAssignment.staff_user_id).distinct().all()
        }
        if adv_ids:
            advisors = (
                db.query(User)
                .filter(User.id.in_(list(adv_ids)), User.role == UserRole.TUTOR)
                .order_by(User.full_name.asc())
                .all()
            )

    groups = list_saved_groups(db, viewer)
    return {"grades": grades, "tracks": tracks, "advisors": advisors, "groups": groups}


def list_comparable_students(
    db: Session,
    viewer: ComparisonViewerContext,
    *,
    q: str = "",
    grade: str = "",
    track_id: Optional[uuid.UUID] = None,
    advisor_id: Optional[uuid.UUID] = None,
    status_filter: str = "all",
    group_id: Optional[uuid.UUID] = None,
    limit: int = 80,
) -> List[Dict[str, Any]]:
    query = (
        db.query(User)
        .options(joinedload(User.academic_track))
        .filter(User.role == UserRole.STUDENT)
    )
    if viewer.accessible_student_ids is not None:
        if not viewer.accessible_student_ids:
            return []
        query = query.filter(User.id.in_(list(viewer.accessible_student_ids)))

    if q and q.strip():
        pat = f"%{q.strip()}%"
        query = query.filter(or_(User.full_name.ilike(pat), User.username.ilike(pat)))
    if grade and grade.strip():
        query = query.filter(User.grade == grade.strip())
    if track_id is not None:
        query = query.filter(User.academic_track_id == track_id)
    if status_filter == "active":
        query = query.filter(User.is_active.is_(True))
    elif status_filter == "inactive":
        query = query.filter(User.is_active.is_(False))
    if advisor_id is not None and not viewer.is_teacher_scoped:
        adv_stu_ids = [
            r[0]
            for r in db.query(StaffStudentAssignment.student_id)
            .filter(StaffStudentAssignment.staff_user_id == advisor_id)
            .all()
        ]
        if not adv_stu_ids:
            return []
        query = query.filter(User.id.in_(adv_stu_ids))
    if group_id is not None:
        grp = db.get(SavedComparisonGroup, group_id)
        if grp is not None and (grp.owner_user_id == viewer.user.id or grp.is_shared or viewer.user.is_owner):
            gids = []
            for raw in grp.student_ids_json or []:
                try:
                    gids.append(uuid.UUID(str(raw)))
                except ValueError:
                    continue
            if not gids:
                return []
            query = query.filter(User.id.in_(gids))

    rows = query.order_by(User.is_active.desc(), User.full_name.asc()).limit(max(10, min(200, limit))).all()
    return [
        {
            "id": str(u.id),
            "full_name": u.full_name,
            "username": u.username,
            "grade": u.grade or "",
            "track_id": str(u.academic_track_id) if u.academic_track_id else "",
            "track_name": u.academic_track.name if u.academic_track else "",
            "is_active": bool(u.is_active),
        }
        for u in rows
    ]


def list_saved_groups(
    db: Session, viewer: ComparisonViewerContext
) -> List[Dict[str, Any]]:
    q = db.query(SavedComparisonGroup)
    if not viewer.user.is_owner:
        q = q.filter(
            or_(
                SavedComparisonGroup.owner_user_id == viewer.user.id,
                SavedComparisonGroup.is_shared.is_(True),
            )
        )
    rows = q.order_by(SavedComparisonGroup.created_at.desc()).limit(50).all()
    out: List[Dict[str, Any]] = []
    for grp in rows:
        visible_ids: List[str] = []
        for raw in grp.student_ids_json or []:
            try:
                uid = uuid.UUID(str(raw))
            except ValueError:
                continue
            if viewer.allows_student(uid):
                visible_ids.append(str(uid))
        if len(visible_ids) < MIN_STUDENTS and grp.owner_user_id != viewer.user.id and not viewer.user.is_owner:
            continue
        out.append(
            {
                "id": str(grp.id),
                "title": grp.title,
                "description": grp.description or "",
                "student_ids": visible_ids,
                "default_range_key": grp.default_range_key,
                "default_mode": grp.default_mode,
                "is_shared": bool(grp.is_shared),
                "can_delete": bool(viewer.user.is_owner or grp.owner_user_id == viewer.user.id),
            }
        )
    return out


def create_saved_group(
    db: Session,
    viewer: ComparisonViewerContext,
    *,
    title: str,
    description: Optional[str],
    student_ids: Sequence[uuid.UUID],
    default_range_key: str = "30d",
    default_mode: str = "overall",
    is_shared: bool = False,
) -> SavedComparisonGroup:
    clean_title = (title or "").strip()[:120]
    if len(clean_title) < 2:
        raise ComparisonValidationError("Group title must be at least 2 characters.")
    unique_ids = _dedupe_student_ids(student_ids)
    if not (MIN_STUDENTS <= len(unique_ids) <= MAX_STUDENTS):
        raise ComparisonValidationError(f"Select between {MIN_STUDENTS} and {MAX_STUDENTS} students.")
    for uid in unique_ids:
        if not viewer.allows_student(uid):
            raise ComparisonPermissionError("One or more selected students are outside your scope.")

    rk = default_range_key if default_range_key in ALLOWED_RANGES and default_range_key != "custom" else "30d"
    md = default_mode if default_mode in ALLOWED_MODES else "overall"
    grp = SavedComparisonGroup(
        owner_user_id=viewer.user.id,
        title=clean_title,
        description=(description or "").strip()[:400] or None,
        student_ids_json=[str(u) for u in unique_ids],
        default_range_key=rk,
        default_mode=md,
        is_shared=bool(is_shared) and not viewer.is_teacher_scoped,
    )
    db.add(grp)
    db.commit()
    db.refresh(grp)
    return grp


def delete_saved_group(
    db: Session, viewer: ComparisonViewerContext, group_id: uuid.UUID
) -> None:
    grp = db.get(SavedComparisonGroup, group_id)
    if grp is None:
        raise ComparisonNotFoundError("Saved group not found.")
    if not viewer.user.is_owner and grp.owner_user_id != viewer.user.id:
        raise ComparisonPermissionError("You can only delete your own saved comparison groups.")
    db.delete(grp)
    db.commit()


# ---------------------------------------------------------------------------
# Date Window Resolution
# ---------------------------------------------------------------------------

def _dedupe_student_ids(student_ids: Sequence[uuid.UUID]) -> List[uuid.UUID]:
    out: List[uuid.UUID] = []
    seen: Set[uuid.UUID] = set()
    for uid in student_ids:
        if uid not in seen:
            seen.add(uid)
            out.append(uid)
    return out


def _resolve_date_window(
    range_key: str,
    *,
    start_date_str: Optional[str],
    end_date_str: Optional[str],
    ref_today: date,
) -> Tuple[str, Optional[date], Optional[date], Optional[date], Optional[date], int]:
    rk = (range_key or "30d").strip().lower()
    if rk not in ALLOWED_RANGES:
        rk = "30d"

    if rk == "all":
        return "all", None, None, None, None, 0

    if rk == "custom":
        if not start_date_str or not end_date_str:
            raise ComparisonValidationError("Provide both start and end dates for a custom range.")
        try:
            s_d = date.fromisoformat(start_date_str.strip())
            e_d = date.fromisoformat(end_date_str.strip())
        except ValueError:
            raise ComparisonValidationError("Invalid date format (expected YYYY-MM-DD).")
        if e_d < s_d:
            raise ComparisonValidationError("End date must be on or after start date.")
        span = (e_d - s_d).days + 1
        prev_e = s_d - timedelta(days=1)
        prev_s = prev_e - timedelta(days=span - 1)
        return "custom", s_d, e_d, prev_s, prev_e, span

    days = {"7d": 7, "14d": 14, "30d": 30, "90d": 90}.get(rk, 30)
    e_d = ref_today
    s_d = e_d - timedelta(days=days - 1)
    prev_e = s_d - timedelta(days=1)
    prev_s = prev_e - timedelta(days=days - 1)
    return rk, s_d, e_d, prev_s, prev_e, days


def _in_window(d: date, start_d: Optional[date], end_d: Optional[date]) -> bool:
    if start_d is not None and d < start_d:
        return False
    if end_d is not None and d > end_d:
        return False
    return True


def _longest_streak(active_days: Set[date]) -> int:
    if not active_days:
        return 0
    sorted_d = sorted(active_days)
    best = 1
    cur = 1
    for i in range(1, len(sorted_d)):
        if (sorted_d[i] - sorted_d[i - 1]).days == 1:
            cur += 1
            if cur > best:
                best = cur
        else:
            cur = 1
    return best


# ---------------------------------------------------------------------------
# Core Comparison Builder
# ---------------------------------------------------------------------------

def build_student_comparison(
    db: Session,
    viewer: ComparisonViewerContext,
    student_ids: Sequence[uuid.UUID],
    *,
    range_key: Optional[str] = None,
    start_date_str: Optional[str] = None,
    end_date_str: Optional[str] = None,
    mode: Optional[str] = None,
    subject_family: Optional[str] = None,
    locale: str = "fa",
) -> Dict[str, Any]:
    cfg = get_or_create_comparison_settings(db)
    unique_ids = _dedupe_student_ids(student_ids)
    if len(unique_ids) < MIN_STUDENTS or len(unique_ids) > MAX_STUDENTS:
        raise ComparisonValidationError(
            f"Select between {MIN_STUDENTS} and {MAX_STUDENTS} distinct students to compare."
        )

    for uid in unique_ids:
        if not viewer.allows_student(uid):
            raise ComparisonPermissionError(
                "Access denied: one or more selected students are outside your scope."
            )

    students_map = {
        u.id: u
        for u in db.query(User)
        .options(joinedload(User.academic_track))
        .filter(User.id.in_(unique_ids), User.role == UserRole.STUDENT)
        .all()
    }
    students: List[User] = []
    for uid in unique_ids:
        st = students_map.get(uid)
        if st is None:
            raise ComparisonNotFoundError("One or more selected students were not found.")
        students.append(st)

    eff_mode = (mode or cfg.default_mode or "overall").strip().lower()
    if eff_mode not in ALLOWED_MODES:
        eff_mode = "overall"

    ref_today = today_local(students[0].timezone)
    eff_range, start_d, end_d, prev_start_d, prev_end_d, span_days = _resolve_date_window(
        range_key or cfg.default_range_key or "30d",
        start_date_str=start_date_str,
        end_date_str=end_date_str,
        ref_today=ref_today,
    )

    # Compile SubjectMatcher once
    matcher = SubjectMatcher.from_db(db)
    allowed_subj_by_student: Dict[uuid.UUID, Optional[Set[uuid.UUID]]] = {
        st.id: viewer.allowed_subject_ids_for_student(st) for st in students
    }

    # --- Batch load all needed data (~6 flat queries total) ---
    plan_tasks = (
        db.query(PlanAssignment)
        .join(StudyPlan, StudyPlan.id == PlanAssignment.study_plan_id)
        .options(joinedload(PlanAssignment.subject))
        .filter(
            PlanAssignment.student_id.in_(unique_ids),
            StudyPlan.status.in_((PlanStatus.PUBLISHED.value, PlanStatus.ARCHIVED.value)),
        )
        .all()
    )
    ext_results = (
        db.query(StudentExamResult)
        .options(
            joinedload(StudentExamResult.exam_session).joinedload(ExamSession.exam),
            selectinload(StudentExamResult.subject_results).joinedload(StudentExamSubjectResult.subject),
            selectinload(StudentExamResult.group_results),
        )
        .filter(StudentExamResult.student_id.in_(unique_ids))
        .all()
    )
    prac_attempts = (
        db.query(StudentPracticeAttempt)
        .options(
            joinedload(StudentPracticeAttempt.practice_exam)
            .selectinload(PracticeExam.questions)
            .joinedload(PracticeExamQuestion.subject),
            selectinload(StudentPracticeAttempt.answers),
        )
        .filter(
            StudentPracticeAttempt.student_id.in_(unique_ids),
            StudentPracticeAttempt.status == "COMPLETED",
        )
        .all()
    )
    hist_results = (
        db.query(HistoricalExamResult)
        .options(selectinload(HistoricalExamResult.subject_results))
        .filter(HistoricalExamResult.student_id.in_(unique_ids))
        .all()
    )
    meetings = (
        []
        if viewer.is_teacher_scoped
        else db.query(TutorMeeting).filter(TutorMeeting.student_id.in_(unique_ids)).all()
    )
    radar_alerts = (
        db.query(RadarAlert)
        .filter(
            RadarAlert.student_id.in_(unique_ids),
            RadarAlert.status.in_(ACTIVE_ALERT_STATUSES),
        )
        .all()
    )

    # For "all" range, compute half-split baseline date from observed records
    if eff_range == "all":
        all_dates: List[date] = [t.scheduled_date for t in plan_tasks if t.scheduled_date]
        all_dates.extend(r.exam_session.date for r in ext_results if r.exam_session and r.exam_session.date)
        all_dates.extend(
            (a.completed_at or a.started_at or a.created_at).date()
            for a in prac_attempts
            if (a.completed_at or a.started_at or a.created_at)
        )
        all_dates.extend(h.exam_date for h in hist_results if h.exam_date)
        if all_dates:
            min_d, max_d = min(all_dates), max(all_dates)
            span_days = max(1, (max_d - min_d).days + 1)
            mid_d = min_d + timedelta(days=span_days // 2)
        else:
            min_d, max_d, mid_d, span_days = ref_today, ref_today, ref_today, 1
    else:
        min_d, max_d, mid_d = start_d, end_d, None

    # Helper to test current vs previous period
    def _classify_period(d: date) -> Optional[str]:
        if eff_range == "all":
            if d >= mid_d:
                return "current"
            return "previous"
        if _in_window(d, start_d, end_d):
            return "current"
        if _in_window(d, prev_start_d, prev_end_d):
            return "previous"
        return None

    # Per-student accumulators
    family_catalog: Dict[str, ResolvedFamily] = {}
    student_study_seen_ids: Dict[uuid.UUID, Set[uuid.UUID]] = defaultdict(set)

    # family_stats[student_id][family_key] -> dict
    family_stats: Dict[uuid.UUID, Dict[str, Dict[str, Any]]] = defaultdict(dict)

    def _get_fam_bucket(sid: uuid.UUID, rf: ResolvedFamily) -> Dict[str, Any]:
        family_catalog.setdefault(rf.key, rf)
        bucket = family_stats[sid].get(rf.key)
        if bucket is None:
            bucket = {
                "study_minutes_cur": 0,
                "study_minutes_prev": 0,
                "planned_minutes_cur": 0,
                "tasks_cur": 0,
                "completed_cur": 0,
                "exam_obs_cur": [],      # collapsed: one entry per (exam_key, family_key)
                "exam_obs_prev": [],
                "correct_cur": 0,
                "incorrect_cur": 0,
                "unanswered_cur": 0,
                "original_subjects": set(),
                "exam_sources": set(),
                "match_methods": set(),
                "timeline": [],          # list of {date, pct, title, source}
            }
            family_stats[sid][rf.key] = bucket
        return bucket

    # General per-student accumulators
    per_stu_study: Dict[uuid.UUID, Dict[str, Any]] = {
        st.id: {
            "planned_cur": 0,
            "actual_cur": 0,
            "tasks_cur": 0,
            "completed_cur": 0,
            "overdue_cur": 0,
            "active_days_cur": set(),
            "weekly_minutes": defaultdict(int),
            "planned_prev": 0,
            "actual_prev": 0,
            "tasks_prev": 0,
            "completed_prev": 0,
            "active_days_prev": set(),
        }
        for st in students
    }
    per_stu_exams: Dict[uuid.UUID, Dict[str, Any]] = {
        st.id: {
            "cur_scores": [],
            "prev_scores": [],
            "correct_cur": 0,
            "incorrect_cur": 0,
            "unanswered_cur": 0,
            "sources": set(),
            "latest_date": None,
            "latest_pct": None,
            "latest_taraz": None,
            "timeline": [],  # {exam_key, date, label, title, pct, source, taraz, is_shared_exam}
        }
        for st in students
    }

    # --- 1. Aggregate PlanAssignments (deduplicated by task.id) ---
    for task in plan_tasks:
        sid = task.student_id
        if task.id in student_study_seen_ids[sid]:
            continue
        allowed_sids = allowed_subj_by_student.get(sid)
        if allowed_sids is not None and task.subject_id not in allowed_sids:
            continue
        student_study_seen_ids[sid].add(task.id)

        period = _classify_period(task.scheduled_date)
        if period is None:
            continue
        # For "all" mode, include both halves in current total so user sees full history,
        # while still computing trend between first/second half below.
        is_cur_total = period == "current" or eff_range == "all"

        planned_min = int(task.recommended_duration_minutes or 0)
        done = bool(task.is_completed)
        actual_min = (
            int(task.actual_duration_minutes)
            if done and task.actual_duration_minutes and task.actual_duration_minutes > 0
            else (planned_min if done else 0)
        )
        subj_name = task.subject.name if task.subject else "General"
        rf = matcher.resolve(task.subject_id, subj_name)
        fb = _get_fam_bucket(sid, rf)
        fb["original_subjects"].add(subj_name)
        fb["match_methods"].add(rf.match_method)

        st_acc = per_stu_study[sid]
        if period == "current":
            st_acc["planned_cur"] += planned_min
            st_acc["actual_cur"] += actual_min
            st_acc["tasks_cur"] += 1
            if done:
                st_acc["completed_cur"] += 1
                st_acc["active_days_cur"].add(task.scheduled_date)
            elif task.scheduled_date < ref_today:
                st_acc["overdue_cur"] += 1
            # Weekly bucket (ISO year-week)
            wk_start = task.scheduled_date - timedelta(days=task.scheduled_date.weekday())
            st_acc["weekly_minutes"][wk_start] += actual_min
            fb["study_minutes_cur"] += actual_min
            fb["planned_minutes_cur"] += planned_min
            fb["tasks_cur"] += 1
            if done:
                fb["completed_cur"] += 1
        elif period == "previous":
            st_acc["planned_prev"] += planned_min
            st_acc["actual_prev"] += actual_min
            st_acc["tasks_prev"] += 1
            if done:
                st_acc["completed_prev"] += 1
                st_acc["active_days_prev"].add(task.scheduled_date)
            fb["study_minutes_prev"] += actual_min
            if is_cur_total:
                # Include earlier half in total weekly chart when range="all"
                wk_start = task.scheduled_date - timedelta(days=task.scheduled_date.weekday())
                st_acc["weekly_minutes"][wk_start] += actual_min

    # --- Track shared exams (ExamSession & PracticeExam taken by >= 2 selected students) ---
    shared_exam_records: Dict[str, Dict[str, Any]] = {}

    def _register_exam_participant(
        exam_key: str,
        *,
        source: str,
        title: str,
        exam_date: date,
        student_id: uuid.UUID,
        overall_pct: Optional[float],
        taraz: Optional[int],
        correct: int,
        incorrect: int,
        unanswered: int,
        family_scores: Dict[str, float],
    ) -> None:
        rec = shared_exam_records.get(exam_key)
        if rec is None:
            rec = {
                "exam_key": exam_key,
                "source": source,
                "title": title,
                "date": exam_date,
                "participants": {},
            }
            shared_exam_records[exam_key] = rec
        rec["participants"][student_id] = {
            "score_pct": round(overall_pct, 1) if overall_pct is not None else None,
            "taraz": taraz,
            "correct": correct,
            "incorrect": incorrect,
            "unanswered": unanswered,
            "family_scores": {k: round(v, 1) for k, v in family_scores.items()},
        }

    # Helper to collapse multiple sub-subjects into ONE observation per (exam_key, family_key)
    def _record_family_exam_obs(
        sid: uuid.UUID,
        exam_key: str,
        exam_date: date,
        title: str,
        source: str,
        period: str,
        per_family_raw: Dict[str, Dict[str, Any]],
    ) -> Dict[str, float]:
        collapsed_scores: Dict[str, float] = {}
        for fkey, raw in per_family_raw.items():
            rf: ResolvedFamily = raw["rf"]
            fb = _get_fam_bucket(sid, rf)
            fb["original_subjects"].update(raw["orig_names"])
            fb["match_methods"].add(rf.match_method)
            fb["exam_sources"].add(source)
            c_cnt = raw["correct"]
            i_cnt = raw["incorrect"]
            u_cnt = raw["unanswered"]
            # Prefer question-weighted percentage if question counts exist in this exam+family
            if (c_cnt + i_cnt + u_cnt) > 0:
                score_pct = _clamp_percent(((3 * c_cnt - i_cnt) / (3 * (c_cnt + i_cnt + u_cnt))) * 100.0)
                if raw["pct_samples"] and source == "external_exam":
                    # External exams already store exact official percentages; average them per family
                    score_pct = round(sum(raw["pct_samples"]) / len(raw["pct_samples"]), 1)
            elif raw["pct_samples"]:
                score_pct = round(sum(raw["pct_samples"]) / len(raw["pct_samples"]), 1)
            else:
                continue

            collapsed_scores[fkey] = score_pct
            if period == "current":
                fb["exam_obs_cur"].append(score_pct)
                fb["correct_cur"] += c_cnt
                fb["incorrect_cur"] += i_cnt
                fb["unanswered_cur"] += u_cnt
                fb["timeline"].append(
                    {
                        "date": exam_date.isoformat(),
                        "label": _fmt_date(exam_date, locale, short=True),
                        "title": title,
                        "source": source,
                        "pct": score_pct,
                        "exam_key": exam_key,
                    }
                )
            elif period == "previous":
                fb["exam_obs_prev"].append(score_pct)
        return collapsed_scores

    # --- 2. Aggregate External Exam Results ---
    for res in ext_results:
        sess = res.exam_session
        if not sess or not sess.date:
            continue
        period = _classify_period(sess.date)
        if period is None:
            continue
        sid = res.student_id
        allowed_sids = allowed_subj_by_student.get(sid)
        exam_key = f"ext:{sess.id}"
        title = sess.title or (sess.exam.title if sess.exam else "Exam")

        per_fam: Dict[str, Dict[str, Any]] = {}
        tot_c = 0
        tot_i = 0
        tot_u = 0

        for sr in res.subject_results or []:
            if allowed_sids is not None and sr.subject_id not in allowed_sids:
                continue
            subj_name = sr.subject.name if sr.subject else "General"
            rf = matcher.resolve(sr.subject_id, subj_name)
            entry = per_fam.setdefault(
                rf.key,
                {"rf": rf, "orig_names": set(), "pct_samples": [], "correct": 0, "incorrect": 0, "unanswered": 0},
            )
            entry["orig_names"].add(subj_name)
            entry["pct_samples"].append(_clamp_percent(sr.percentage))
            entry["correct"] += int(sr.correct_answers or 0)
            entry["incorrect"] += int(sr.incorrect_answers or 0)
            tot_c += int(sr.correct_answers or 0)
            tot_i += int(sr.incorrect_answers or 0)

        if not per_fam and not (res.subject_results or []) and allowed_sids is None:
            for gr in res.group_results or []:
                gname = gr.group_title or "General"
                rf = matcher.resolve(None, gname)
                entry = per_fam.setdefault(
                    rf.key,
                    {"rf": rf, "orig_names": set(), "pct_samples": [], "correct": 0, "incorrect": 0, "unanswered": 0},
                )
                entry["orig_names"].add(gname)
                entry["pct_samples"].append(_clamp_percent(gr.percentage))

        if not per_fam:
            continue

        collapsed = _record_family_exam_obs(sid, exam_key, sess.date, title, "external_exam", period, per_fam)
        overall_pct = _safe_mean(list(collapsed.values()))
        ex_acc = per_stu_exams[sid]
        if period == "current":
            if overall_pct is not None:
                ex_acc["cur_scores"].append(overall_pct)
            ex_acc["correct_cur"] += tot_c
            ex_acc["incorrect_cur"] += tot_i
            ex_acc["unanswered_cur"] += tot_u
            ex_acc["sources"].add("external_exam")
            if ex_acc["latest_date"] is None or sess.date >= ex_acc["latest_date"]:
                ex_acc["latest_date"] = sess.date
                ex_acc["latest_pct"] = overall_pct
                ex_acc["latest_taraz"] = res.taraz
            ex_acc["timeline"].append(
                {
                    "exam_key": exam_key,
                    "date": sess.date.isoformat(),
                    "label": _fmt_date(sess.date, locale, short=True),
                    "title": title,
                    "pct": overall_pct,
                    "source": "external_exam",
                    "taraz": res.taraz,
                }
            )
            _register_exam_participant(
                exam_key,
                source="external_exam",
                title=title,
                exam_date=sess.date,
                student_id=sid,
                overall_pct=overall_pct,
                taraz=res.taraz,
                correct=tot_c,
                incorrect=tot_i,
                unanswered=tot_u,
                family_scores=collapsed,
            )
        elif period == "previous" and overall_pct is not None:
            ex_acc["prev_scores"].append(overall_pct)

    # --- 3. Aggregate Online Practice Exam Attempts ---
    for att in prac_attempts:
        pexam = att.practice_exam
        if not pexam:
            continue
        dt_val = _as_utc(att.completed_at or att.started_at or att.created_at)
        if not dt_val:
            continue
        att_date = dt_val.date()
        period = _classify_period(att_date)
        if period is None:
            continue
        sid = att.student_id
        allowed_sids = allowed_subj_by_student.get(sid)
        exam_key = f"prac:{pexam.id}"
        ans_by_q = {a.question_number: a for a in (att.answers or [])}

        per_fam: Dict[str, Dict[str, Any]] = {}
        tot_c = tot_i = tot_u = 0

        for q in pexam.questions or []:
            if allowed_sids is not None and q.subject_id not in allowed_sids:
                continue
            subj_name = q.subject.name if q.subject else "General"
            rf = matcher.resolve(q.subject_id, subj_name)
            entry = per_fam.setdefault(
                rf.key,
                {"rf": rf, "orig_names": set(), "pct_samples": [], "correct": 0, "incorrect": 0, "unanswered": 0},
            )
            entry["orig_names"].add(subj_name)
            ans = ans_by_q.get(q.question_number)
            if ans is None or ans.selected_choice is None:
                entry["unanswered"] += 1
                tot_u += 1
            elif ans.is_correct is True or (q.correct_choice is not None and ans.selected_choice == q.correct_choice):
                entry["correct"] += 1
                tot_c += 1
            else:
                entry["incorrect"] += 1
                tot_i += 1

        if not per_fam:
            continue
        collapsed = _record_family_exam_obs(sid, exam_key, att_date, pexam.title, "practice_exam", period, per_fam)
        overall_pct = (
            _clamp_percent(att.overall_percentage)
            if allowed_sids is None and att.overall_percentage is not None
            else _safe_mean(list(collapsed.values()))
        )
        ex_acc = per_stu_exams[sid]
        if period == "current":
            if overall_pct is not None:
                ex_acc["cur_scores"].append(overall_pct)
            ex_acc["correct_cur"] += tot_c
            ex_acc["incorrect_cur"] += tot_i
            ex_acc["unanswered_cur"] += tot_u
            ex_acc["sources"].add("practice_exam")
            if ex_acc["latest_date"] is None or att_date >= ex_acc["latest_date"]:
                ex_acc["latest_date"] = att_date
                ex_acc["latest_pct"] = overall_pct
            ex_acc["timeline"].append(
                {
                    "exam_key": exam_key,
                    "date": att_date.isoformat(),
                    "label": _fmt_date(att_date, locale, short=True),
                    "title": pexam.title,
                    "pct": overall_pct,
                    "source": "practice_exam",
                    "taraz": None,
                }
            )
            _register_exam_participant(
                exam_key,
                source="practice_exam",
                title=pexam.title,
                exam_date=att_date,
                student_id=sid,
                overall_pct=overall_pct,
                taraz=None,
                correct=tot_c,
                incorrect=tot_i,
                unanswered=tot_u,
                family_scores=collapsed,
            )
        elif period == "previous" and overall_pct is not None:
            ex_acc["prev_scores"].append(overall_pct)

    # --- 4. Aggregate Historical Exam Results ---
    for hr in hist_results:
        if not hr.exam_date:
            continue
        period = _classify_period(hr.exam_date)
        if period is None:
            continue
        sid = hr.student_id
        allowed_sids = allowed_subj_by_student.get(sid)
        # Map subject names allowed for teacher scoping
        allowed_names = (
            {
                r[0]
                for r in db.query(Subject.name).filter(Subject.id.in_(list(allowed_sids))).all()
            }
            if allowed_sids is not None
            else None
        )
        exam_key = f"hist:{hr.id}"
        per_fam: Dict[str, Dict[str, Any]] = {}
        for sr in hr.subject_results or []:
            sname = sr.subject_name or "General"
            if allowed_names is not None and sname not in allowed_names:
                continue
            rf = matcher.resolve(None, sname)
            entry = per_fam.setdefault(
                rf.key,
                {"rf": rf, "orig_names": set(), "pct_samples": [], "correct": 0, "incorrect": 0, "unanswered": 0},
            )
            entry["orig_names"].add(sname)
            entry["pct_samples"].append(_clamp_percent(sr.percentage))

        if not per_fam:
            continue
        collapsed = _record_family_exam_obs(sid, exam_key, hr.exam_date, hr.exam_name, "historical_exam", period, per_fam)
        overall_pct = _safe_mean(list(collapsed.values()))
        ex_acc = per_stu_exams[sid]
        if period == "current":
            if overall_pct is not None:
                ex_acc["cur_scores"].append(overall_pct)
            ex_acc["sources"].add("historical_exam")
            if ex_acc["latest_date"] is None or hr.exam_date >= ex_acc["latest_date"]:
                ex_acc["latest_date"] = hr.exam_date
                ex_acc["latest_pct"] = overall_pct
                ex_acc["latest_taraz"] = hr.taraz
            ex_acc["timeline"].append(
                {
                    "exam_key": exam_key,
                    "date": hr.exam_date.isoformat(),
                    "label": _fmt_date(hr.exam_date, locale, short=True),
                    "title": hr.exam_name,
                    "pct": overall_pct,
                    "source": "historical_exam",
                    "taraz": hr.taraz,
                }
            )
        elif period == "previous" and overall_pct is not None:
            ex_acc["prev_scores"].append(overall_pct)

    # --- 5. Attendance & Radar Risk Signals ---
    meetings_by_stu: Dict[uuid.UUID, Dict[str, int]] = {
        st.id: {"completed": 0, "absent": 0} for st in students
    }
    for m in meetings:
        m_dt = _as_utc(m.start_time)
        if not m_dt or _classify_period(m_dt.date()) != "current":
            continue
        st_val = m.status.value if hasattr(m.status, "value") else str(m.status)
        if st_val == MeetingStatus.COMPLETED.value:
            meetings_by_stu[m.student_id]["completed"] += 1
        elif st_val == MeetingStatus.STUDENT_ABSENT.value:
            meetings_by_stu[m.student_id]["absent"] += 1

    alerts_by_stu: Dict[uuid.UUID, Dict[str, int]] = {
        st.id: {"open_risk": 0, "high_risk": 0, "positive": 0} for st in students
    }
    for al in radar_alerts:
        allowed_sids = allowed_subj_by_student.get(al.student_id)
        if allowed_sids is not None and (al.subject_id is None or al.subject_id not in allowed_sids):
            continue
        if al.category == "positive":
            alerts_by_stu[al.student_id]["positive"] += 1
        else:
            alerts_by_stu[al.student_id]["open_risk"] += 1
            if al.priority in ("critical", "high"):
                alerts_by_stu[al.student_id]["high_risk"] += 1

    # --- 6. Build Shared vs Student-Specific Subject Families ---
    all_family_keys = sorted(
        family_catalog.keys(),
        key=lambda k: (family_catalog[k].label(locale)),
    )
    shared_families: List[Dict[str, Any]] = []
    student_specific_families: List[Dict[str, Any]] = []

    for fkey in all_family_keys:
        rf = family_catalog[fkey]
        present_for = []
        cells: Dict[str, Dict[str, Any]] = {}
        exam_avgs_present: List[float] = []
        for st in students:
            fb = family_stats[st.id].get(fkey)
            if fb is None:
                cells[str(st.id)] = {
                    "is_missing": True,
                    "exam_avg_pct": None,
                    "accuracy_pct": None,
                    "study_hours": None,
                    "planned_hours": None,
                    "exam_count": 0,
                    "tests_attempted": 0,
                    "improvement_delta": None,
                    "original_subjects": [],
                    "exam_sources": [],
                }
                continue
            present_for.append(st.id)
            avg_cur = _safe_mean(fb["exam_obs_cur"])
            avg_prev = _safe_mean(fb["exam_obs_prev"])
            if avg_cur is not None:
                exam_avgs_present.append(avg_cur)
            attempted = fb["correct_cur"] + fb["incorrect_cur"]
            acc_pct = round((fb["correct_cur"] / attempted) * 100.0, 1) if attempted > 0 else None
            cells[str(st.id)] = {
                "is_missing": False,
                "exam_avg_pct": avg_cur,
                "accuracy_pct": acc_pct,
                "study_hours": round(fb["study_minutes_cur"] / 60.0, 1),
                "planned_hours": round(fb["planned_minutes_cur"] / 60.0, 1),
                "exam_count": len(fb["exam_obs_cur"]),
                "tests_attempted": attempted + fb["unanswered_cur"],
                "improvement_delta": _delta(avg_cur, avg_prev),
                "original_subjects": sorted(fb["original_subjects"]),
                "exam_sources": sorted(fb["exam_sources"]),
            }

        spread = (
            round(max(exam_avgs_present) - min(exam_avgs_present), 1)
            if len(exam_avgs_present) >= 2
            else None
        )
        row_obj = {
            "key": fkey,
            "label": rf.label(locale),
            "label_fa": rf.label_fa,
            "label_en": rf.label_en,
            "is_custom_family": rf.is_custom_family,
            "present_count": len(present_for),
            "spread_pct": spread,
            "meaningful_diff": bool(spread is not None and spread >= float(cfg.meaningful_diff_score_pct)),
            "cells": cells,
        }
        if len(present_for) >= 2:
            shared_families.append(row_obj)
        else:
            student_specific_families.append(row_obj)

    # --- 7. Shared Same-Exam Comparisons ---
    same_exams: List[Dict[str, Any]] = []
    for rec in sorted(shared_exam_records.values(), key=lambda x: x["date"], reverse=True):
        if len(rec["participants"]) < 2:
            continue
        p_map = {str(sid): val for sid, val in rec["participants"].items()}
        fam_keys_in_exam = sorted(
            {fk for p in rec["participants"].values() for fk in p["family_scores"].keys()}
        )
        same_exams.append(
            {
                "exam_key": rec["exam_key"],
                "source": rec["source"],
                "title": rec["title"],
                "date": rec["date"].isoformat(),
                "date_label": _fmt_date(rec["date"], locale),
                "participant_count": len(rec["participants"]),
                "participants": p_map,
                "families": [
                    {"key": fk, "label": family_catalog[fk].label(locale) if fk in family_catalog else fk}
                    for fk in fam_keys_in_exam
                ],
            }
        )

    # --- 8. Build Per-Student Summaries ---
    student_summaries: List[Dict[str, Any]] = []
    all_exam_sources_used: Set[str] = set()
    low_confidence_names: List[str] = []
    period_days = max(1, span_days) if span_days > 0 else 1

    for idx, st in enumerate(students):
        sa = per_stu_study[st.id]
        ea = per_stu_exams[st.id]
        ma = meetings_by_stu[st.id]
        aa = alerts_by_stu[st.id]
        all_exam_sources_used.update(ea["sources"])

        total_hours = round(sa["actual_cur"] / 60.0, 1)
        planned_hours = round(sa["planned_cur"] / 60.0, 1)
        prev_hours = round(sa["actual_prev"] / 60.0, 1)
        avg_daily_hours = round(total_hours / period_days, 2)
        pva_pct = round((sa["actual_cur"] / sa["planned_cur"]) * 100.0, 1) if sa["planned_cur"] > 0 else None
        comp_rate = round((sa["completed_cur"] / sa["tasks_cur"]) * 100.0, 1) if sa["tasks_cur"] > 0 else None
        prev_comp = round((sa["completed_prev"] / sa["tasks_prev"]) * 100.0, 1) if sa["tasks_prev"] > 0 else None
        overdue_rate = round((sa["overdue_cur"] / sa["tasks_cur"]) * 100.0, 1) if sa["tasks_cur"] > 0 else None
        active_days_cnt = len(sa["active_days_cur"])
        prev_active_cnt = len(sa["active_days_prev"])
        consistency_pct = round(min(100.0, (active_days_cnt / period_days) * 100.0), 1)
        prev_consistency = round(min(100.0, (prev_active_cnt / period_days) * 100.0), 1)

        exam_avg = _safe_mean(ea["cur_scores"])
        prev_exam_avg = _safe_mean(ea["prev_scores"])
        exam_cnt = len(ea["cur_scores"])
        attempted = ea["correct_cur"] + ea["incorrect_cur"]
        total_q = attempted + ea["unanswered_cur"]
        accuracy_pct = round((ea["correct_cur"] / attempted) * 100.0, 1) if attempted > 0 else None

        # Study efficiency (minutes per question) only when reliable sample exists
        if total_q >= int(cfg.min_questions_for_efficiency) and sa["actual_cur"] > 0:
            min_per_q = round(sa["actual_cur"] / total_q, 2)
        else:
            min_per_q = None

        mt_total = ma["completed"] + ma["absent"]
        attendance_pct = round((ma["completed"] / mt_total) * 100.0, 1) if mt_total > 0 else None

        # Strengths & Weaknesses by family
        strengths: List[Dict[str, Any]] = []
        weaknesses: List[Dict[str, Any]] = []
        for fkey, fb in family_stats[st.id].items():
            f_avg = _safe_mean(fb["exam_obs_cur"])
            if f_avg is None:
                continue
            item = {
                "key": fkey,
                "label": family_catalog[fkey].label(locale),
                "score_pct": f_avg,
            }
            if f_avg >= float(cfg.strong_subject_threshold):
                strengths.append(item)
            elif f_avg < float(cfg.weak_subject_threshold):
                weaknesses.append(item)
        strengths.sort(key=lambda x: -x["score_pct"])
        weaknesses.sort(key=lambda x: x["score_pct"])

        # Data Confidence
        conf_reasons: List[str] = []
        if exam_cnt < int(cfg.min_exam_samples):
            conf_reasons.append("few_exams")
        if active_days_cnt < int(cfg.min_study_days):
            conf_reasons.append("few_study_days")
        if len(conf_reasons) == 2:
            confidence = "low"
            low_confidence_names.append(st.full_name)
        elif len(conf_reasons) == 1:
            confidence = "medium"
        else:
            confidence = "high"

        risk_level = (
            "high"
            if aa["high_risk"] > 0 or (overdue_rate is not None and overdue_rate >= 40.0)
            else ("medium" if aa["open_risk"] > 0 or (overdue_rate is not None and overdue_rate >= 20.0) else "low")
        )

        # Sort timeline chronologically
        ea["timeline"].sort(key=lambda pt: pt["date"])
        student_summaries.append(
            {
                "id": str(st.id),
                "full_name": st.full_name,
                "username": st.username,
                "grade": st.grade or "",
                "track_name": st.academic_track.name if st.academic_track else "",
                "is_active": bool(st.is_active),
                "color": STUDENT_COLORS[idx % len(STUDENT_COLORS)],
                "metrics": {
                    "total_study_hours": total_hours,
                    "avg_daily_study_hours": avg_daily_hours,
                    "planned_hours": planned_hours,
                    "actual_hours": total_hours,
                    "planned_vs_actual_pct": pva_pct,
                    "total_tasks": sa["tasks_cur"],
                    "completed_tasks": sa["completed_cur"],
                    "completion_rate_pct": comp_rate,
                    "overdue_tasks": sa["overdue_cur"],
                    "overdue_rate_pct": overdue_rate,
                    "active_days": active_days_cnt,
                    "consistency_pct": consistency_pct,
                    "longest_streak_days": _longest_streak(sa["active_days_cur"]),
                    "study_hours_delta": _delta(total_hours, prev_hours) if sa["actual_prev"] > 0 or total_hours > 0 else None,
                    "completion_delta": _delta(comp_rate, prev_comp),
                    "consistency_delta": _delta(consistency_pct, prev_consistency) if sa["active_days_prev"] else None,
                    "exam_count": exam_cnt,
                    "tests_attempted": total_q,
                    "correct_count": ea["correct_cur"],
                    "incorrect_count": ea["incorrect_cur"],
                    "unanswered_count": ea["unanswered_cur"],
                    "accuracy_pct": accuracy_pct,
                    "exam_avg_pct": exam_avg,
                    "latest_exam_pct": ea["latest_pct"],
                    "latest_taraz": ea["latest_taraz"],
                    "exam_improvement_delta": _delta(exam_avg, prev_exam_avg),
                    "exam_sources": sorted(ea["sources"]),
                    "minutes_per_question": min_per_q,
                    "meetings_completed": ma["completed"],
                    "meetings_absent": ma["absent"],
                    "attendance_rate_pct": attendance_pct,
                    "open_risk_alerts": aa["open_risk"],
                    "high_risk_alerts": aa["high_risk"],
                    "positive_signals": aa["positive"],
                    "risk_level": risk_level,
                },
                "strengths": strengths[:4],
                "weaknesses": weaknesses[:4],
                "data_confidence": confidence,
                "confidence_reasons": conf_reasons,
                "timeline": ea["timeline"],
            }
        )

    # --- 9. Fairness & Comparability Guardrails ---
    distinct_grades = {s["grade"] for s in student_summaries if s["grade"]}
    distinct_tracks = {s["track_name"] for s in student_summaries if s["track_name"]}
    mixed_grades = len(distinct_grades) > 1
    mixed_tracks = len(distinct_tracks) > 1
    mixed_sources = len(all_exam_sources_used) > 1
    ranking_suppressed = mixed_grades or mixed_tracks or bool(low_confidence_names)

    caveats: List[str] = []
    if mixed_grades:
        caveats.append(
            "دانش‌آموزان از پایه‌های تحصیلی متفاوت هستند؛ رتبه‌بندی کلی خام غیرفعال شده است."
            if locale == "fa"
            else "Students belong to different grades; raw overall ranking is suppressed."
        )
    if mixed_tracks:
        caveats.append(
            "رشته‌های تحصیلی متفاوت است؛ مقایسه دروس مشترک (با تطبیق هوشمند) دقیق‌ترین دید را می‌دهد."
            if locale == "fa"
            else "Academic tracks differ; shared subject-family comparisons provide the fairest view."
        )
    if mixed_sources:
        caveats.append(
            "نتایج از منابع آزمون مختلف (خارجی/تمرینی/سابقه) ترکیب شده‌اند؛ به بخش آزمون‌های مشترک توجه کنید."
            if locale == "fa"
            else "Scores come from mixed exam sources (external/practice/historical); check the Same-Exam view for direct parity."
        )
    if low_confidence_names:
        names_str = "، ".join(low_confidence_names) if locale == "fa" else ", ".join(low_confidence_names)
        caveats.append(
            f"داده کافی برای اطمینان بالا وجود ندارد ({names_str})."
            if locale == "fa"
            else f"Insufficient sample size for high confidence ({names_str})."
        )

    composite_scores: Dict[str, Optional[float]] = {}
    if cfg.enable_composite_score and not ranking_suppressed:
        weights = cfg.scoring_weights_json or DEFAULT_SCORING_WEIGHTS
        for s in student_summaries:
            m = s["metrics"]
            parts: List[Tuple[float, float]] = []
            if m["exam_avg_pct"] is not None:
                parts.append((float(m["exam_avg_pct"]), float(weights.get("exam_score", 0.35))))
            if m["exam_improvement_delta"] is not None:
                norm_imp = _clamp_percent(50.0 + m["exam_improvement_delta"] * 2.0)
                parts.append((norm_imp, float(weights.get("improvement", 0.25))))
            if m["completion_rate_pct"] is not None:
                parts.append((float(m["completion_rate_pct"]), float(weights.get("completion", 0.20))))
            if m["consistency_pct"] is not None:
                parts.append((float(m["consistency_pct"]), float(weights.get("consistency", 0.20))))
            total_w = sum(w for _, w in parts)
            composite_scores[s["id"]] = (
                round(sum(v * w for v, w in parts) / total_w, 1) if total_w > 0 else None
            )

    # --- 10. Subject Deep Dive Payload ---
    selected_family_key = (subject_family or "").strip()
    if not selected_family_key or selected_family_key not in family_catalog:
        if shared_families:
            selected_family_key = shared_families[0]["key"]
        elif student_specific_families:
            selected_family_key = student_specific_families[0]["key"]
        else:
            selected_family_key = ""

    deep_dive: Optional[Dict[str, Any]] = None
    if selected_family_key and selected_family_key in family_catalog:
        rf = family_catalog[selected_family_key]
        all_dates_set = sorted(
            {
                pt["date"]
                for st in students
                for pt in (family_stats[st.id].get(selected_family_key, {}).get("timeline") or [])
            }
        )
        dd_labels = [
            _fmt_date(date.fromisoformat(d_str), locale, short=True) for d_str in all_dates_set
        ]
        dd_datasets = []
        dd_rows = []
        for s in student_summaries:
            sid = uuid.UUID(s["id"])
            fb = family_stats[sid].get(selected_family_key)
            by_date: Dict[str, List[float]] = defaultdict(list)
            if fb:
                for pt in fb["timeline"]:
                    by_date[pt["date"]].append(pt["pct"])
            dd_datasets.append(
                {
                    "label": s["full_name"],
                    "color": s["color"],
                    "data": [_safe_mean(by_date[d]) if d in by_date else None for d in all_dates_set],
                }
            )
            c_cell = next(
                (r["cells"][s["id"]] for r in (shared_families + student_specific_families) if r["key"] == selected_family_key),
                None,
            )
            dd_rows.append({"student": s, "cell": c_cell})
        deep_dive = {
            "key": selected_family_key,
            "label": rf.label(locale),
            "labels": dd_labels,
            "datasets": dd_datasets,
            "rows": dd_rows,
        }

    # --- 11. Chart.js Payloads ---
    trend_dates = sorted({pt["date"] for s in student_summaries for pt in s["timeline"]})
    trend_datasets = []
    for s in student_summaries:
        by_d: Dict[str, List[float]] = defaultdict(list)
        for pt in s["timeline"]:
            if pt["pct"] is not None:
                by_d[pt["date"]].append(pt["pct"])
        trend_datasets.append(
            {
                "label": s["full_name"],
                "color": s["color"],
                "data": [_safe_mean(by_d[d]) if d in by_d else None for d in trend_dates],
            }
        )

    all_weeks = sorted({wk for sa in per_stu_study.values() for wk in sa["weekly_minutes"].keys()})
    weekly_datasets = [
        {
            "label": s["full_name"],
            "color": s["color"],
            "data": [
                round(per_stu_study[uuid.UUID(s["id"])]["weekly_minutes"].get(wk, 0) / 60.0, 1)
                for wk in all_weeks
            ],
        }
        for s in student_summaries
    ]

    radar_labels = (
        ["میانگین آزمون", "دقت پاسخ", "تکمیل برنامه", "پیوستگی مطالعه", "حضور جلسات"]
        if locale == "fa"
        else ["Exam Score", "Accuracy", "Completion", "Consistency", "Attendance"]
    )
    radar_datasets = [
        {
            "label": s["full_name"],
            "color": s["color"],
            "data": [
                s["metrics"]["exam_avg_pct"],
                s["metrics"]["accuracy_pct"],
                s["metrics"]["completion_rate_pct"],
                s["metrics"]["consistency_pct"],
                s["metrics"]["attendance_rate_pct"],
            ],
        }
        for s in student_summaries
    ]

    metric_bars = {
        key: [s["metrics"][key] for s in student_summaries]
        for key in (
            "exam_avg_pct",
            "accuracy_pct",
            "total_study_hours",
            "completion_rate_pct",
            "consistency_pct",
            "tests_attempted",
            "exam_improvement_delta",
        )
    }
    shared_bar_datasets = [
        {
            "label": s["full_name"],
            "color": s["color"],
            "data": [row["cells"][s["id"]]["exam_avg_pct"] for row in shared_families],
        }
        for s in student_summaries
    ]

    # --- 12. Deterministic Explainable Insights ---
    insights = _build_deterministic_insights(
        student_summaries=student_summaries,
        shared_families=shared_families,
        same_exams=same_exams,
        cfg=cfg,
        locale=locale,
    )

    return {
        "mode": eff_mode,
        "range_key": eff_range,
        "start_date": start_d.isoformat() if start_d else (min_d.isoformat() if min_d else ""),
        "end_date": end_d.isoformat() if end_d else (max_d.isoformat() if max_d else ""),
        "period_label": (
            f"{_fmt_date(start_d, locale)} – {_fmt_date(end_d, locale)}"
            if start_d and end_d
            else ("کل بازه زمانی" if locale == "fa" else "All time")
        ),
        "students": student_summaries,
        "shared_families": shared_families,
        "student_specific_families": student_specific_families,
        "all_families_options": [
            {"key": r["key"], "label": r["label"], "shared": r["present_count"] >= 2}
            for r in (shared_families + student_specific_families)
        ],
        "deep_dive": deep_dive,
        "same_exams": same_exams,
        "fairness": {
            "mixed_grades": mixed_grades,
            "mixed_tracks": mixed_tracks,
            "mixed_exam_sources": mixed_sources,
            "low_confidence_students": low_confidence_names,
            "ranking_suppressed": ranking_suppressed,
            "caveats": caveats,
            "enable_composite_score": bool(cfg.enable_composite_score),
            "composite_scores": composite_scores,
        },
        "charts": {
            "student_labels": [s["full_name"] for s in student_summaries],
            "student_colors": [s["color"] for s in student_summaries],
            "radar": {"labels": radar_labels, "datasets": radar_datasets},
            "trend": {
                "labels": [_fmt_date(date.fromisoformat(d), locale, short=True) for d in trend_dates],
                "datasets": trend_datasets,
            },
            "weekly_study": {
                "labels": [_fmt_date(wk, locale, short=True) for wk in all_weeks],
                "datasets": weekly_datasets,
            },
            "metric_bars": metric_bars,
            "shared_subjects_bar": {
                "labels": [r["label"] for r in shared_families],
                "datasets": shared_bar_datasets,
            },
        },
        "insights": insights,
        "thresholds": {
            "min_exam_samples": cfg.min_exam_samples,
            "min_study_days": cfg.min_study_days,
            "min_questions_for_efficiency": cfg.min_questions_for_efficiency,
            "meaningful_diff_score_pct": cfg.meaningful_diff_score_pct,
            "meaningful_diff_hours": cfg.meaningful_diff_hours,
            "meaningful_diff_completion_pct": cfg.meaningful_diff_completion_pct,
            "weak_subject_threshold": cfg.weak_subject_threshold,
            "strong_subject_threshold": cfg.strong_subject_threshold,
        },
    }


def _build_deterministic_insights(
    *,
    student_summaries: List[Dict[str, Any]],
    shared_families: List[Dict[str, Any]],
    same_exams: List[Dict[str, Any]],
    cfg: ComparisonSettings,
    locale: str,
) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    fa = locale == "fa"

    # 1. Biggest personal improver
    improvers = [
        (s, s["metrics"]["exam_improvement_delta"])
        for s in student_summaries
        if s["metrics"]["exam_improvement_delta"] is not None
    ]
    if improvers:
        top_s, top_d = max(improvers, key=lambda x: x[1])
        if top_d > 0:
            out.append(
                {
                    "kind": "improvement",
                    "tone": "positive",
                    "title": (
                        f"بیشترین رشد فردی: {top_s['full_name']} (+{top_d}%)"
                        if fa
                        else f"Top personal improver: {top_s['full_name']} (+{top_d}%)"
                    ),
                    "body": (
                        "میانگین درصد آزمون نسبت به بازه قبلی خود دانش‌آموز بیشترین پیشرفت را داشته است."
                        if fa
                        else "Largest average exam percentage gain relative to the student's own previous period."
                    ),
                    "formula": "current_exam_avg - previous_exam_avg",
                }
            )

    # 2. Study workload gap
    hours_list = [(s, s["metrics"]["total_study_hours"]) for s in student_summaries]
    if len(hours_list) >= 2:
        hi_s, hi_h = max(hours_list, key=lambda x: x[1])
        lo_s, lo_h = min(hours_list, key=lambda x: x[1])
        diff_h = round(hi_h - lo_h, 1)
        if diff_h >= float(cfg.meaningful_diff_hours):
            out.append(
                {
                    "kind": "workload",
                    "tone": "info",
                    "title": (
                        f"اختلاف معنادار حجم مطالعه: {diff_h} ساعت"
                        if fa
                        else f"Meaningful study-hour gap: {diff_h}h"
                    ),
                    "body": (
                        f"{hi_s['full_name']} ({hi_h} ساعت) بیشترین و {lo_s['full_name']} ({lo_h} ساعت) کمترین ساعت مطالعه ثبت‌شده را داشته‌اند."
                        if fa
                        else f"{hi_s['full_name']} ({hi_h}h) logged the most study time vs {lo_s['full_name']} ({lo_h}h)."
                    ),
                    "formula": "max(actual_hours) - min(actual_hours) >= meaningful_diff_hours",
                }
            )

    # 3. Completion gap
    comps = [
        (s, s["metrics"]["completion_rate_pct"])
        for s in student_summaries
        if s["metrics"]["completion_rate_pct"] is not None
    ]
    if len(comps) >= 2:
        hi_s, hi_c = max(comps, key=lambda x: x[1])
        lo_s, lo_c = min(comps, key=lambda x: x[1])
        diff_c = round(hi_c - lo_c, 1)
        if diff_c >= float(cfg.meaningful_diff_completion_pct):
            out.append(
                {
                    "kind": "completion",
                    "tone": "warning",
                    "title": (
                        f"فاصله معنادار در انجام تکالیف ({diff_c}%)"
                        if fa
                        else f"Notable completion-rate gap ({diff_c}%)"
                    ),
                    "body": (
                        f"{hi_s['full_name']} ({hi_c}%) در برابر {lo_s['full_name']} ({lo_c}%)."
                        if fa
                        else f"{hi_s['full_name']} ({hi_c}%) compared with {lo_s['full_name']} ({lo_c}%)."
                    ),
                    "formula": "completed_tasks / total_tasks * 100",
                }
            )

    # 4. Biggest shared subject spread
    spreads = [r for r in shared_families if r["meaningful_diff"] and r["spread_pct"] is not None]
    if spreads:
        top_fam = max(spreads, key=lambda x: x["spread_pct"])
        out.append(
            {
                "kind": "subject_gap",
                "tone": "info",
                "title": (
                    f"بیشترین اختلاف در درس مشترک «{top_fam['label']}» ({top_fam['spread_pct']}%)"
                    if fa
                    else f"Widest shared-subject gap in {top_fam['label']} ({top_fam['spread_pct']}%)"
                ),
                "body": (
                    "دروس معادل (مثل حسابان و ریاضی) بدون شمارش تکراری در یک خانواده مقایسه شده‌اند."
                    if fa
                    else "Equivalent subjects (e.g., calculus and mathematics) were grouped without double-counting."
                ),
                "formula": "max(family_avg) - min(family_avg) >= meaningful_diff_score_pct",
            }
        )

    # 5. Same-exam signal
    if same_exams:
        out.append(
            {
                "kind": "same_exam",
                "tone": "positive",
                "title": (
                    f"{len(same_exams)} آزمون مشترک مستقیم یافت شد"
                    if fa
                    else f"{len(same_exams)} direct shared exam(s) available"
                ),
                "body": (
                    "برای عادلانه‌ترین مقایسه، تب «آزمون مشترک» عملکرد دانش‌آموزان را روی یک آزمون واحد نشان می‌دهد."
                    if fa
                    else "Switch to the Same-Exam tab for apples-to-apples comparisons on identical assessments."
                ),
                "formula": "count(exam where participants >= 2)",
            }
        )

    # 6. Risk indicator
    risky = [s["full_name"] for s in student_summaries if s["metrics"]["risk_level"] == "high"]
    if risky:
        names = "، ".join(risky) if fa else ", ".join(risky)
        out.append(
            {
                "kind": "risk",
                "tone": "warning",
                "title": ("هشدار پیگیری" if fa else "Attention needed"),
                "body": (
                    f"نشانگر ریسک بالا یا عقب‌افتادگی تکلیف برای {names} فعال است."
                    if fa
                    else f"Elevated risk or overdue-task rate detected for {names}."
                ),
                "formula": "high_risk_alerts > 0 OR overdue_rate >= 40%",
            }
        )

    return out[:6]

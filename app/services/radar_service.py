"""Deterministic Smart Student Radar detection engine, settings, actions, and daily briefing."""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from sqlalchemy import func, or_, update
from sqlalchemy.orm import Session, joinedload

from app.core.timezone import now_utc, to_local
from app.models.exam import (
    Exam,
    ExamSession,
    StudentExamResult,
    StudentExamSubjectResult,
)
from app.models.meeting import MeetingStatus, TutorMeeting
from app.models.plan import PlanAssignment, PlanStatus, StudyPlan
from app.models.practice_exam import PracticeExam, StudentPracticeAttempt
from app.models.qa import QaQuestion, QaQuestionStatus
from app.models.radar import (
    RadarAlert,
    RadarAlertStatus,
    RadarAuditLog,
    RadarCategory,
    RadarFollowup,
    RadarPriority,
    RadarRuleConfig,
    RadarRuleOverride,
    RadarSettings,
    RadarStudentAbsence,
)
from app.models.rbac import StaffStudentAssignment
from app.models.session import UserSession
from app.models.subject import Subject
from app.models.user import User, UserRole
from app.services.notification_service import create_in_app_notification
from app.services.rbac_service import (
    can_access_student,
    get_accessible_student_ids,
    user_has_permission,
)

_logger = logging.getLogger(__name__)


class RadarError(Exception):
    """Base error for Radar operations."""


class RadarValidationError(RadarError):
    """Raised on invalid rule/settings/action input."""


class RadarPermissionError(RadarError):
    """Raised when actor lacks permission or student scope."""


class RadarNotFoundError(RadarError):
    """Raised when a requested Radar entity does not exist."""


PRIORITY_RANK: Dict[str, int] = {
    "critical": 0,
    "high": 1,
    "medium": 2,
    "low": 3,
    "positive": 4,
}

ACTIVE_ALERT_STATUSES: Tuple[str, ...] = (
    RadarAlertStatus.OPEN.value,
    RadarAlertStatus.REVIEWED.value,
    RadarAlertStatus.SNOOZED.value,
)

VALID_PRIORITIES: Tuple[str, ...] = ("critical", "high", "medium", "low", "positive")
VALID_CATEGORIES: Tuple[str, ...] = ("attention", "warning", "reminder", "positive")
VALID_STATUS_FILTERS: Tuple[str, ...] = (
    "all",
    "active",
    "open",
    "reviewed",
    "snoozed",
    "resolved",
    "auto_resolved",
    "dismissed",
)

WEEKDAY_LABELS: Tuple[Dict[str, Any], ...] = (
    {"id": 5, "fa": "شنبه", "en": "Saturday"},
    {"id": 6, "fa": "یکشنبه", "en": "Sunday"},
    {"id": 0, "fa": "دوشنبه", "en": "Monday"},
    {"id": 1, "fa": "سه‌شنبه", "en": "Tuesday"},
    {"id": 2, "fa": "چهارشنبه", "en": "Wednesday"},
    {"id": 3, "fa": "پنج‌شنبه", "en": "Thursday"},
    {"id": 4, "fa": "جمعه", "en": "Friday"},
)

UNIT_LABELS: Dict[str, Dict[str, str]] = {
    "days": {"fa": "روز", "en": "days"},
    "percent": {"fa": "درصد", "en": "%"},
    "exams": {"fa": "آزمون", "en": "exams"},
    "tasks": {"fa": "تکلیف", "en": "tasks"},
    "meetings": {"fa": "جلسه", "en": "meetings"},
    "hours": {"fa": "ساعت", "en": "hours"},
    "hours_per_day": {"fa": "ساعت/روز", "en": "hrs/day"},
}


@dataclass(frozen=True)
class RadarRuleDefinition:
    rule_key: str
    category: str
    title_fa: str
    title_en: str
    description_fa: str
    description_en: str
    threshold_value: float
    threshold_unit: str
    min_threshold: float
    max_threshold: float
    step: float
    evaluation_period_days: int
    priority: str
    min_observations: int
    respect_rest_days: bool
    supports_rest_days: bool
    notify_in_app: bool = True
    notify_external: bool = False
    repeat_interval_hours: int = 24
    cooldown_hours: int = 48


RADAR_RULE_DEFAULTS: Tuple[RadarRuleDefinition, ...] = (
    RadarRuleDefinition(
        rule_key="no_study_activity",
        category="attention",
        title_fa="بدون فعالیت مطالعاتی ثبت‌شده",
        title_en="No Recorded Study Activity",
        description_fa="دانش‌آموز در تعداد روزهای متوالی مشخص هیچ تکلیف یا فعالیتی ثبت نکرده است.",
        description_en="Student has recorded no completed study task for the configured consecutive days.",
        threshold_value=3.0,
        threshold_unit="days",
        min_threshold=1.0,
        max_threshold=60.0,
        step=1.0,
        evaluation_period_days=14,
        priority="high",
        min_observations=1,
        respect_rest_days=True,
        supports_rest_days=True,
    ),
    RadarRuleDefinition(
        rule_key="no_login",
        category="attention",
        title_fa="عدم ورود به سامانه",
        title_en="No Login Activity",
        description_fa="دانش‌آموز بیش از آستانه مشخص وارد سامانه نشده یا فعالیتی در نشست نداشته است.",
        description_en="Student has not logged in or shown active session usage beyond the threshold.",
        threshold_value=5.0,
        threshold_unit="days",
        min_threshold=1.0,
        max_threshold=90.0,
        step=1.0,
        evaluation_period_days=30,
        priority="high",
        min_observations=0,
        respect_rest_days=False,
        supports_rest_days=False,
    ),
    RadarRuleDefinition(
        rule_key="critical_completion",
        category="attention",
        title_fa="انجام بحرانی تکالیف",
        title_en="Critical Assignment Completion",
        description_fa="درصد انجام تکالیف گذشته در دوره ارزیابی کمتر از آستانه بحرانی است.",
        description_en="Completed percentage of past due assignments falls below the critical threshold.",
        threshold_value=30.0,
        threshold_unit="percent",
        min_threshold=5.0,
        max_threshold=95.0,
        step=1.0,
        evaluation_period_days=7,
        priority="critical",
        min_observations=3,
        respect_rest_days=True,
        supports_rest_days=True,
    ),
    RadarRuleDefinition(
        rule_key="low_completion",
        category="warning",
        title_fa="درصد پایین انجام تکالیف",
        title_en="Low Assignment Completion",
        description_fa="درصد انجام تکالیف گذشته پایین‌تر از آستانه هدف است (در صورت فعال‌شدن هشدار بحرانی تکرار نمی‌شود).",
        description_en="Completed percentage of past due assignments is below target (suppressed when critical triggers).",
        threshold_value=60.0,
        threshold_unit="percent",
        min_threshold=10.0,
        max_threshold=98.0,
        step=1.0,
        evaluation_period_days=7,
        priority="medium",
        min_observations=3,
        respect_rest_days=True,
        supports_rest_days=True,
    ),
    RadarRuleDefinition(
        rule_key="missing_study_reports",
        category="attention",
        title_fa="عدم ثبت گزارش مطالعه",
        title_en="Missing Study Reports",
        description_fa="تعداد روزهای اخیر دارای تکلیف برنامه‌ریزی‌شده که هیچ گزارشی در آن‌ها ثبت نشده است.",
        description_en="Consecutive recent scheduled days with no recorded study completion or duration report.",
        threshold_value=2.0,
        threshold_unit="days",
        min_threshold=1.0,
        max_threshold=30.0,
        step=1.0,
        evaluation_period_days=14,
        priority="high",
        min_observations=2,
        respect_rest_days=True,
        supports_rest_days=True,
    ),
    RadarRuleDefinition(
        rule_key="declining_exam_scores",
        category="warning",
        title_fa="افت متوالی نمرات آزمون",
        title_en="Consecutive Declining Exam Scores",
        description_fa="کاهش پیوسته نمره در آزمون‌های قابل‌مقایسه هم‌مقیاس (هرگز تراز و درصد با هم مقایسه نمی‌شوند).",
        description_en="Consecutive drop across comparable same-scale exams (taraz and % are never mixed).",
        threshold_value=3.0,
        threshold_unit="exams",
        min_threshold=2.0,
        max_threshold=10.0,
        step=1.0,
        evaluation_period_days=90,
        priority="high",
        min_observations=3,
        respect_rest_days=False,
        supports_rest_days=False,
    ),
    RadarRuleDefinition(
        rule_key="exam_score_drop",
        category="warning",
        title_fa="افت ناگهانی نمره آزمون",
        title_en="Sharp Exam Score Drop",
        description_fa="کاهش درصدی نمره یا تراز بین دو آزمون متوالی هم‌مقیاس بیش از آستانه مجاز.",
        description_en="Percentage drop between two consecutive comparable same-scale exams exceeds threshold.",
        threshold_value=10.0,
        threshold_unit="percent",
        min_threshold=2.0,
        max_threshold=80.0,
        step=1.0,
        evaluation_period_days=60,
        priority="high",
        min_observations=2,
        respect_rest_days=False,
        supports_rest_days=False,
    ),
    RadarRuleDefinition(
        rule_key="study_time_under_plan",
        category="warning",
        title_fa="زمان مطالعه کمتر از برنامه",
        title_en="Study Time Below Plan",
        description_fa="فقط روی تکالیفی که زمان واقعی آن‌ها ثبت شده، اختلاف منفی با زمان پیشنهادی را می‌سنجد.",
        description_en="Measures shortfall vs planned time using only tasks with logged actual duration.",
        threshold_value=40.0,
        threshold_unit="percent",
        min_threshold=10.0,
        max_threshold=90.0,
        step=1.0,
        evaluation_period_days=7,
        priority="medium",
        min_observations=3,
        respect_rest_days=True,
        supports_rest_days=True,
    ),
    RadarRuleDefinition(
        rule_key="overdue_assignments",
        category="warning",
        title_fa="تکالیف عقب‌افتاده",
        title_en="Overdue Assignments",
        description_fa="تعداد تکالیف انجام‌نشده با تاریخ گذشته (بدون احتساب روزهای آینده و مرخصی تأییدشده).",
        description_en="Count of uncompleted past-due assignments on published plans (excluding absences).",
        threshold_value=5.0,
        threshold_unit="tasks",
        min_threshold=1.0,
        max_threshold=50.0,
        step=1.0,
        evaluation_period_days=14,
        priority="high",
        min_observations=1,
        respect_rest_days=True,
        supports_rest_days=True,
    ),
    RadarRuleDefinition(
        rule_key="missed_meetings",
        category="attention",
        title_fa="غیبت در جلسات مشاوره",
        title_en="Missed Advising Meetings",
        description_fa="تعداد جلسات با وضعیت غیبت دانش‌آموز در دوره ارزیابی.",
        description_en="Count of meetings marked STUDENT_ABSENT within the evaluation period.",
        threshold_value=2.0,
        threshold_unit="meetings",
        min_threshold=1.0,
        max_threshold=20.0,
        step=1.0,
        evaluation_period_days=30,
        priority="high",
        min_observations=1,
        respect_rest_days=False,
        supports_rest_days=False,
    ),
    RadarRuleDefinition(
        rule_key="unanswered_qa",
        category="warning",
        title_fa="پرسش رفع اشکال بی‌پاسخ",
        title_en="Unanswered Academic Questions",
        description_fa="پرسش دانش‌آموز بیش از مدت مشخص در صف انتظار اولین پاسخ دبیر مانده است.",
        description_en="Student Q&A thread has waited longer than threshold hours without a first answer.",
        threshold_value=48.0,
        threshold_unit="hours",
        min_threshold=4.0,
        max_threshold=336.0,
        step=2.0,
        evaluation_period_days=30,
        priority="medium",
        min_observations=1,
        respect_rest_days=False,
        supports_rest_days=False,
    ),
    RadarRuleDefinition(
        rule_key="plan_expiring_soon",
        category="reminder",
        title_fa="نزدیک شدن پایان برنامه مطالعاتی",
        title_en="Study Plan Expiring Soon",
        description_fa="برنامه مطالعاتی منتشرشده به‌زودی به پایان می‌رسد و برنامه بعدی منتشر نشده است.",
        description_en="Published study plan ends soon with no successor published plan covering the next day.",
        threshold_value=2.0,
        threshold_unit="days",
        min_threshold=0.0,
        max_threshold=14.0,
        step=1.0,
        evaluation_period_days=7,
        priority="low",
        min_observations=1,
        respect_rest_days=False,
        supports_rest_days=False,
    ),
    RadarRuleDefinition(
        rule_key="no_active_plan",
        category="reminder",
        title_fa="بدون برنامه مطالعاتی فعال",
        title_en="No Active Study Plan",
        description_fa="دانش‌آموز فعال بیش از آستانه مشخص برنامه منتشرشده جاری ندارد (با رعایت دوره آشنایی دانش‌آموز جدید).",
        description_en="Active student has no published plan covering today beyond threshold (respects grace period).",
        threshold_value=1.0,
        threshold_unit="days",
        min_threshold=1.0,
        max_threshold=30.0,
        step=1.0,
        evaluation_period_days=14,
        priority="medium",
        min_observations=0,
        respect_rest_days=True,
        supports_rest_days=True,
    ),
    RadarRuleDefinition(
        rule_key="excellent_completion",
        category="positive",
        title_fa="عملکرد عالی در تکالیف",
        title_en="Excellent Assignment Completion",
        description_fa="درصد انجام تکالیف گذشته دانش‌آموز بالاتر از آستانه تشویقی است.",
        description_en="Student completed at least the configured positive percentage of past due assignments.",
        threshold_value=90.0,
        threshold_unit="percent",
        min_threshold=60.0,
        max_threshold=100.0,
        step=1.0,
        evaluation_period_days=7,
        priority="positive",
        min_observations=3,
        respect_rest_days=True,
        supports_rest_days=True,
        notify_in_app=False,
    ),
    RadarRuleDefinition(
        rule_key="excessive_daily_study",
        category="warning",
        title_fa="گزارش ساعت مطالعه غیرعادی",
        title_en="Excessive Reported Daily Study",
        description_fa="مجموع زمان واقعی مطالعه ثبت‌شده در یک روز بیش از آستانه معقول است (نیازمند بررسی صحت گزارش یا خستگی).",
        description_en="Total logged study time in a single day exceeds the configured upper limit.",
        threshold_value=14.0,
        threshold_unit="hours_per_day",
        min_threshold=6.0,
        max_threshold=24.0,
        step=0.5,
        evaluation_period_days=7,
        priority="medium",
        min_observations=1,
        respect_rest_days=False,
        supports_rest_days=False,
    ),
)

RADAR_RULE_DEFS_BY_KEY: Dict[str, RadarRuleDefinition] = {
    d.rule_key: d for d in RADAR_RULE_DEFAULTS
}


@dataclass(frozen=True)
class EffectiveRuleConfig:
    rule_key: str
    category: str
    is_enabled: bool
    threshold_value: float
    threshold_unit: str
    evaluation_period_days: int
    priority: str
    min_observations: int
    notify_in_app: bool
    notify_external: bool
    repeat_interval_hours: int
    cooldown_hours: int
    respect_rest_days: bool
    override_source: str = "global"


@dataclass(frozen=True)
class RadarEvaluationHit:
    student_id: uuid.UUID
    rule_key: str
    dedup_key: str
    category: str
    priority: str
    observed_value: float
    observed_display: str
    threshold_value: float
    threshold_unit: str
    reason_fa: str
    reason_en: str
    evidence_json: Dict[str, Any]
    subject_id: Optional[uuid.UUID] = None
    notify_in_app: bool = True
    notify_external: bool = False
    repeat_interval_hours: int = 24
    cooldown_hours: int = 48


@dataclass
class _RadarBatchSnapshot:
    now: datetime
    today: date
    settings: RadarSettings
    rest_weekdays: Set[int]
    students: List[User]
    student_map: Dict[uuid.UUID, User]
    last_login_by_student: Dict[uuid.UUID, datetime]
    published_plans_by_student: Dict[uuid.UUID, List[StudyPlan]]
    assignments_by_student: Dict[uuid.UUID, List[PlanAssignment]]
    absences_by_student: Dict[uuid.UUID, List[Tuple[date, date]]]
    missed_meetings_by_student: Dict[uuid.UUID, List[TutorMeeting]]
    unanswered_qa_by_student: Dict[uuid.UUID, List[QaQuestion]]
    external_results_by_student: Dict[uuid.UUID, List[Tuple[uuid.UUID, str, date, Optional[int], Optional[float], uuid.UUID]]]
    practice_attempts_by_student: Dict[uuid.UUID, List[Tuple[str, datetime, float, uuid.UUID]]]
    subjects_by_id: Dict[uuid.UUID, str]


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_num(value: float) -> str:
    if abs(value - round(value)) < 1e-6:
        return str(int(round(value)))
    return f"{value:.1f}"


def _format_unit_fa(unit: str) -> str:
    return UNIT_LABELS.get(unit, {}).get("fa", unit)


def _format_unit_en(unit: str) -> str:
    return UNIT_LABELS.get(unit, {}).get("en", unit)


def _record_audit(
    db: Session,
    actor: Optional[User],
    action: str,
    target_type: str,
    target_id: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
    ip_address: Optional[str] = None,
) -> None:
    db.add(
        RadarAuditLog(
            actor_id=actor.id if actor is not None else None,
            action=action[:64],
            target_type=target_type[:40],
            target_id=str(target_id)[:80] if target_id is not None else None,
            details_json=details,
            ip_address=ip_address[:64] if ip_address else None,
        )
    )


def ensure_radar_defaults(db: Session, *, commit: bool = True) -> Tuple[RadarSettings, Dict[str, RadarRuleConfig]]:
    """Idempotently initialize singleton RadarSettings and all 15 RadarRuleConfig rows."""
    changed = False
    settings_row = db.get(RadarSettings, 1)
    if settings_row is None:
        settings_row = RadarSettings(
            id=1,
            radar_enabled=True,
            evaluation_interval_minutes=30,
            default_rest_weekdays=[4],  # Friday
            new_student_grace_days=3,
            daily_briefing_enabled=True,
            briefing_hour_local=8,
            external_notifications_enabled=False,
            in_app_notifications_enabled=True,
            updated_at=now_utc(),
        )
        db.add(settings_row)
        changed = True

    existing_rules = {
        r.rule_key: r for r in db.query(RadarRuleConfig).all()
    }
    for defn in RADAR_RULE_DEFAULTS:
        if defn.rule_key not in existing_rules:
            row = RadarRuleConfig(
                rule_key=defn.rule_key,
                category=defn.category,
                is_enabled=True,
                threshold_value=defn.threshold_value,
                threshold_unit=defn.threshold_unit,
                evaluation_period_days=defn.evaluation_period_days,
                priority=defn.priority,
                min_observations=defn.min_observations,
                notify_in_app=defn.notify_in_app,
                notify_external=defn.notify_external,
                repeat_interval_hours=defn.repeat_interval_hours,
                cooldown_hours=defn.cooldown_hours,
                respect_rest_days=defn.respect_rest_days,
                applicable_grades=None,
                applicable_track_ids=None,
                excluded_student_ids=None,
                updated_at=now_utc(),
            )
            db.add(row)
            existing_rules[defn.rule_key] = row
            changed = True

    if changed:
        if commit:
            db.commit()
            db.refresh(settings_row)
        else:
            db.flush()
    return settings_row, existing_rules


def _is_date_absent(day: date, ranges: Sequence[Tuple[date, date]]) -> bool:
    for start_d, end_d in ranges:
        if start_d <= day <= end_d:
            return True
    return False


def _is_excluded_day(
    day: date,
    *,
    respect_rest_days: bool,
    rest_weekdays: Set[int],
    absences: Sequence[Tuple[date, date]],
) -> bool:
    if _is_date_absent(day, absences):
        return True
    if respect_rest_days and day.weekday() in rest_weekdays:
        return True
    return False


def resolve_effective_rule_config(
    rule: RadarRuleConfig,
    student: User,
    overrides_for_rule: Sequence[RadarRuleOverride],
) -> Optional[EffectiveRuleConfig]:
    """Resolve rule configuration for a specific student with explicit precedence:
    1. Excluded student IDs -> None (unless explicitly enabled via student override)
    2. Student-specific override
    3. Most-specific group override (grade + track > grade-only or track-only)
    4. Global rule config (honoring applicable_grades and applicable_track_ids)
    """
    student_id_str = str(student.id)
    excluded_ids = {str(x) for x in (rule.excluded_student_ids or [])}
    student_grade = (student.grade or "").strip()
    student_track_str = str(student.academic_track_id) if student.academic_track_id else ""

    student_override: Optional[RadarRuleOverride] = None
    group_both_override: Optional[RadarRuleOverride] = None
    group_grade_override: Optional[RadarRuleOverride] = None
    group_track_override: Optional[RadarRuleOverride] = None

    for ov in overrides_for_rule:
        if ov.scope_type == "student" and ov.student_id == student.id:
            student_override = ov
        elif ov.scope_type == "group":
            ov_grade = (ov.grade or "").strip()
            ov_track = str(ov.academic_track_id) if ov.academic_track_id else ""
            if ov_grade and ov_track:
                if student_grade == ov_grade and student_track_str == ov_track:
                    group_both_override = ov
            elif ov_grade and not ov_track:
                if student_grade == ov_grade:
                    group_grade_override = ov
            elif ov_track and not ov_grade:
                if student_track_str == ov_track:
                    group_track_override = ov

    # Check global exclusions/applicability unless student has explicit re-enable override
    if student_id_str in excluded_ids:
        if student_override is None or student_override.is_enabled is not True:
            return None

    if student_override is None:
        if rule.applicable_grades:
            allowed_grades = {str(g).strip() for g in rule.applicable_grades if str(g).strip()}
            if allowed_grades and student_grade not in allowed_grades:
                return None
        if rule.applicable_track_ids:
            allowed_tracks = {str(t).strip() for t in rule.applicable_track_ids if str(t).strip()}
            if allowed_tracks and student_track_str not in allowed_tracks:
                return None

    chosen_ov: Optional[RadarRuleOverride] = (
        student_override
        or group_both_override
        or group_grade_override
        or group_track_override
    )
    override_source = "global"
    if student_override is not None:
        override_source = "student"
    elif group_both_override is not None:
        override_source = "group_grade_track"
    elif group_grade_override is not None:
        override_source = "group_grade"
    elif group_track_override is not None:
        override_source = "group_track"

    is_enabled = bool(rule.is_enabled)
    threshold_value = float(rule.threshold_value)
    period_days = int(rule.evaluation_period_days)
    priority = str(rule.priority)
    min_obs = int(rule.min_observations)
    cooldown_hours = int(rule.cooldown_hours)
    respect_rest = bool(rule.respect_rest_days)

    if chosen_ov is not None:
        # Apply group overrides first, then student override on top if both exist
        chain: List[RadarRuleOverride] = []
        for candidate in (group_track_override, group_grade_override, group_both_override, student_override):
            if candidate is not None and candidate not in chain:
                chain.append(candidate)
        for ov in chain:
            if ov.is_enabled is not None:
                is_enabled = bool(ov.is_enabled)
            if ov.threshold_value is not None:
                threshold_value = float(ov.threshold_value)
            if ov.evaluation_period_days is not None:
                period_days = int(ov.evaluation_period_days)
            if ov.priority is not None:
                priority = str(ov.priority)
            if ov.min_observations is not None:
                min_obs = int(ov.min_observations)
            if ov.cooldown_hours is not None:
                cooldown_hours = int(ov.cooldown_hours)
            if ov.respect_rest_days is not None:
                respect_rest = bool(ov.respect_rest_days)

    if not is_enabled:
        return None

    return EffectiveRuleConfig(
        rule_key=rule.rule_key,
        category=rule.category,
        is_enabled=is_enabled,
        threshold_value=threshold_value,
        threshold_unit=rule.threshold_unit,
        evaluation_period_days=max(1, period_days),
        priority=priority,
        min_observations=max(0, min_obs),
        notify_in_app=bool(rule.notify_in_app),
        notify_external=bool(rule.notify_external),
        repeat_interval_hours=max(1, int(rule.repeat_interval_hours)),
        cooldown_hours=max(0, cooldown_hours),
        respect_rest_days=respect_rest,
        override_source=override_source,
    )


def _load_radar_batch_snapshot(
    db: Session,
    settings_row: RadarSettings,
    *,
    now: Optional[datetime] = None,
) -> _RadarBatchSnapshot:
    """Load all data needed to evaluate all 15 rules in a small constant number of queries."""
    cur_now = _as_utc(now) or now_utc()
    today = to_local(cur_now).date()
    rest_weekdays = {int(d) for d in (settings_row.default_rest_weekdays or []) if 0 <= int(d) <= 6}

    students = (
        db.query(User)
        .options(joinedload(User.academic_track))
        .filter(User.role == UserRole.STUDENT, User.is_active.is_(True))
        .order_by(User.full_name.asc())
        .all()
    )
    student_map = {s.id: s for s in students}
    student_ids = list(student_map.keys())

    last_login_by_student: Dict[uuid.UUID, datetime] = {}
    published_plans_by_student: Dict[uuid.UUID, List[StudyPlan]] = {}
    assignments_by_student: Dict[uuid.UUID, List[PlanAssignment]] = {}
    absences_by_student: Dict[uuid.UUID, List[Tuple[date, date]]] = {}
    missed_meetings_by_student: Dict[uuid.UUID, List[TutorMeeting]] = {}
    unanswered_qa_by_student: Dict[uuid.UUID, List[QaQuestion]] = {}
    external_results_by_student: Dict[
        uuid.UUID, List[Tuple[uuid.UUID, str, date, Optional[int], Optional[float], uuid.UUID]]
    ] = {}
    practice_attempts_by_student: Dict[
        uuid.UUID, List[Tuple[str, datetime, float, uuid.UUID]]
    ] = {}
    subjects_by_id: Dict[uuid.UUID, str] = {}

    if not student_ids:
        return _RadarBatchSnapshot(
            now=cur_now,
            today=today,
            settings=settings_row,
            rest_weekdays=rest_weekdays,
            students=[],
            student_map={},
            last_login_by_student={},
            published_plans_by_student={},
            assignments_by_student={},
            absences_by_student={},
            missed_meetings_by_student={},
            unanswered_qa_by_student={},
            external_results_by_student={},
            practice_attempts_by_student={},
            subjects_by_id={},
        )

    # 1. Last session activity / login per student
    for uid, max_created, max_seen in (
        db.query(
            UserSession.user_id,
            func.max(UserSession.created_at),
            func.max(UserSession.last_seen_at),
        )
        .filter(UserSession.user_id.in_(student_ids))
        .group_by(UserSession.user_id)
        .all()
    ):
        dt_created = _as_utc(max_created)
        dt_seen = _as_utc(max_seen)
        latest = max((d for d in (dt_created, dt_seen) if d is not None), default=None)
        if latest is not None:
            last_login_by_student[uid] = latest

    # 2. Published study plans (recent & upcoming)
    plan_cutoff = today - timedelta(days=120)
    plans = (
        db.query(StudyPlan)
        .filter(
            StudyPlan.student_id.in_(student_ids),
            StudyPlan.status == PlanStatus.PUBLISHED.value,
            StudyPlan.end_date >= plan_cutoff,
        )
        .order_by(StudyPlan.end_date.desc())
        .all()
    )
    for p in plans:
        published_plans_by_student.setdefault(p.student_id, []).append(p)

    # 3. Assignments on PUBLISHED plans (bounded to 120d lookback, excluding future beyond today for evaluations)
    assignment_cutoff = today - timedelta(days=120)
    assignments = (
        db.query(PlanAssignment)
        .join(StudyPlan, StudyPlan.id == PlanAssignment.study_plan_id)
        .filter(
            PlanAssignment.student_id.in_(student_ids),
            StudyPlan.status == PlanStatus.PUBLISHED.value,
            PlanAssignment.scheduled_date >= assignment_cutoff,
            PlanAssignment.scheduled_date <= today,
        )
        .order_by(PlanAssignment.scheduled_date.asc())
        .all()
    )
    for a in assignments:
        assignments_by_student.setdefault(a.student_id, []).append(a)

    # 4. Approved absences
    abs_cutoff = today - timedelta(days=120)
    for ab in (
        db.query(RadarStudentAbsence)
        .filter(
            RadarStudentAbsence.student_id.in_(student_ids),
            RadarStudentAbsence.end_date >= abs_cutoff,
        )
        .all()
    ):
        absences_by_student.setdefault(ab.student_id, []).append((ab.start_date, ab.end_date))

    # 5. Missed meetings
    meeting_cutoff = cur_now - timedelta(days=120)
    for mt in (
        db.query(TutorMeeting)
        .filter(
            TutorMeeting.student_id.in_(student_ids),
            TutorMeeting.status == MeetingStatus.STUDENT_ABSENT.value,
            TutorMeeting.start_time >= meeting_cutoff,
            TutorMeeting.start_time <= cur_now,
        )
        .order_by(TutorMeeting.start_time.desc())
        .all()
    ):
        missed_meetings_by_student.setdefault(mt.student_id, []).append(mt)

    # 6. Unanswered Q&A questions
    open_qa_statuses = (
        QaQuestionStatus.PENDING_ASSIGNMENT.value,
        QaQuestionStatus.NEW.value,
        QaQuestionStatus.IN_PROGRESS.value,
    )
    for qq in (
        db.query(QaQuestion)
        .filter(
            QaQuestion.student_id.in_(student_ids),
            QaQuestion.status.in_(open_qa_statuses),
            QaQuestion.first_response_at.is_(None),
        )
        .order_by(QaQuestion.created_at.asc())
        .all()
    ):
        unanswered_qa_by_student.setdefault(qq.student_id, []).append(qq)

    # 7. External exam results + average subject % per result (batch, no N+1)
    exam_cutoff = today - timedelta(days=365)
    ext_rows = (
        db.query(
            StudentExamResult.id,
            StudentExamResult.student_id,
            StudentExamResult.taraz,
            ExamSession.exam_id,
            ExamSession.date,
            Exam.title,
        )
        .join(ExamSession, ExamSession.id == StudentExamResult.exam_session_id)
        .join(Exam, Exam.id == ExamSession.exam_id)
        .filter(
            StudentExamResult.student_id.in_(student_ids),
            ExamSession.date >= exam_cutoff,
            ExamSession.date <= today,
        )
        .order_by(ExamSession.date.asc())
        .all()
    )
    ext_ids = [r[0] for r in ext_rows]
    avg_pct_by_result: Dict[uuid.UUID, float] = {}
    if ext_ids:
        for res_id, avg_pct in (
            db.query(
                StudentExamSubjectResult.student_exam_result_id,
                func.avg(StudentExamSubjectResult.percentage),
            )
            .filter(StudentExamSubjectResult.student_exam_result_id.in_(ext_ids))
            .group_by(StudentExamSubjectResult.student_exam_result_id)
            .all()
        ):
            if avg_pct is not None:
                avg_pct_by_result[res_id] = float(avg_pct)

    for res_id, sid, taraz, exam_id, sess_date, exam_title in ext_rows:
        external_results_by_student.setdefault(sid, []).append(
            (exam_id, str(exam_title or "Exam"), sess_date, taraz, avg_pct_by_result.get(res_id), res_id)
        )

    # 8. Completed practice exam attempts
    prac_cutoff = cur_now - timedelta(days=365)
    for att, title in (
        db.query(StudentPracticeAttempt, PracticeExam.title)
        .join(PracticeExam, PracticeExam.id == StudentPracticeAttempt.practice_exam_id)
        .filter(
            StudentPracticeAttempt.student_id.in_(student_ids),
            StudentPracticeAttempt.status == "COMPLETED",
            StudentPracticeAttempt.completed_at.is_not(None),
            StudentPracticeAttempt.completed_at >= prac_cutoff,
        )
        .order_by(StudentPracticeAttempt.completed_at.asc())
        .all()
    ):
        completed_dt = _as_utc(att.completed_at)
        if completed_dt is not None:
            practice_attempts_by_student.setdefault(att.student_id, []).append(
                (str(title or "Practice Exam"), completed_dt, float(att.overall_percentage), att.id)
            )

    # 9. Subject names lookup
    for sid, sname in db.query(Subject.id, Subject.name).all():
        subjects_by_id[sid] = sname

    return _RadarBatchSnapshot(
        now=cur_now,
        today=today,
        settings=settings_row,
        rest_weekdays=rest_weekdays,
        students=students,
        student_map=student_map,
        last_login_by_student=last_login_by_student,
        published_plans_by_student=published_plans_by_student,
        assignments_by_student=assignments_by_student,
        absences_by_student=absences_by_student,
        missed_meetings_by_student=missed_meetings_by_student,
        unanswered_qa_by_student=unanswered_qa_by_student,
        external_results_by_student=external_results_by_student,
        practice_attempts_by_student=practice_attempts_by_student,
        subjects_by_id=subjects_by_id,
    )


def _find_comparable_exam_sequences(
    snapshot: _RadarBatchSnapshot,
    student_id: uuid.UUID,
    period_start: date,
) -> List[Dict[str, Any]]:
    """Build comparable same-scale sequences so taraz and percentage are never mixed."""
    sequences: List[Dict[str, Any]] = []

    # Group external results by exam series id
    by_series: Dict[uuid.UUID, List[Tuple[str, date, Optional[int], Optional[float], uuid.UUID]]] = {}
    for exam_id, title, sess_date, taraz, avg_pct, res_id in snapshot.external_results_by_student.get(student_id, []):
        if sess_date >= period_start:
            by_series.setdefault(exam_id, []).append((title, sess_date, taraz, avg_pct, res_id))

    for exam_id, items in by_series.items():
        series_title = items[-1][0]
        # Prefer taraz series if at least 2 entries have taraz; otherwise use avg subject %
        taraz_points = [
            {"value": float(t), "date": d.isoformat(), "id": str(rid)}
            for _, d, t, _, rid in items
            if t is not None and t > 0
        ]
        if len(taraz_points) >= 2:
            sequences.append(
                {
                    "key": f"ext_taraz:{exam_id}",
                    "label": series_title,
                    "scale": "taraz",
                    "points": taraz_points,
                }
            )
            continue
        pct_points = [
            {"value": float(p), "date": d.isoformat(), "id": str(rid)}
            for _, d, _, p, rid in items
            if p is not None
        ]
        if len(pct_points) >= 2:
            sequences.append(
                {
                    "key": f"ext_pct:{exam_id}",
                    "label": series_title,
                    "scale": "percent",
                    "points": pct_points,
                }
            )

    # Practice exam completed attempts (all share overall_percentage scale)
    prac_points = [
        {"value": float(pct), "date": dt.date().isoformat(), "id": str(aid), "label": title}
        for title, dt, pct, aid in snapshot.practice_attempts_by_student.get(student_id, [])
        if to_local(dt).date() >= period_start
    ]
    if len(prac_points) >= 2:
        sequences.append(
            {
                "key": "practice_pct",
                "label": "Practice Exams",
                "scale": "percent",
                "points": prac_points,
            }
        )
    return sequences


def _count_non_excluded_days_since(
    start_exclusive: date,
    end_inclusive: date,
    *,
    respect_rest_days: bool,
    rest_weekdays: Set[int],
    absences: Sequence[Tuple[date, date]],
) -> int:
    if end_inclusive <= start_exclusive:
        return 0
    count = 0
    cur = start_exclusive + timedelta(days=1)
    while cur <= end_inclusive:
        if not _is_excluded_day(
            cur,
            respect_rest_days=respect_rest_days,
            rest_weekdays=rest_weekdays,
            absences=absences,
        ):
            count += 1
        cur += timedelta(days=1)
    return count


def _evaluate_snapshot(
    snapshot: _RadarBatchSnapshot,
    rules_by_key: Dict[str, RadarRuleConfig],
    overrides_by_rule: Dict[str, List[RadarRuleOverride]],
    *,
    student_ids_filter: Optional[Set[uuid.UUID]] = None,
    only_rule_key: Optional[str] = None,
) -> List[RadarEvaluationHit]:
    """Pure deterministic evaluator operating solely on the loaded batch snapshot."""
    hits: List[RadarEvaluationHit] = []
    today = snapshot.today
    cur_now = snapshot.now
    grace_days = max(0, int(snapshot.settings.new_student_grace_days or 0))
    rest_weekdays = snapshot.rest_weekdays

    def _eff(rule_key: str, student: User) -> Optional[EffectiveRuleConfig]:
        if only_rule_key and rule_key != only_rule_key:
            return None
        rule = rules_by_key.get(rule_key)
        if rule is None:
            return None
        return resolve_effective_rule_config(rule, student, overrides_by_rule.get(rule_key, ()))

    for student in snapshot.students:
        if student_ids_filter is not None and student.id not in student_ids_filter:
            continue

        created_utc = _as_utc(student.created_at) or cur_now
        enrolled_date = to_local(created_utc).date()
        days_since_enroll = (today - enrolled_date).days
        in_grace = days_since_enroll < grace_days

        absences = snapshot.absences_by_student.get(student.id, ())
        today_absent = _is_date_absent(today, absences)
        all_assignments = snapshot.assignments_by_student.get(student.id, ())
        plans = snapshot.published_plans_by_student.get(student.id, ())

        # ------------------------------------------------------------------
        # 1. no_study_activity
        # ------------------------------------------------------------------
        eff = _eff("no_study_activity", student)
        if eff and not in_grace and not today_absent:
            period_start = today - timedelta(days=eff.evaluation_period_days)
            completed_dates = [
                to_local(_as_utc(a.completed_at)).date()
                for a in all_assignments
                if a.is_completed and a.completed_at is not None
            ]
            # Also count completed practice exams as study activity
            for _, dt, _, _ in snapshot.practice_attempts_by_student.get(student.id, ()):
                completed_dates.append(to_local(dt).date())
            recent_activity_dates = [d for d in completed_dates if d >= period_start]
            if recent_activity_dates:
                last_act = max(recent_activity_dates)
                inactive_days = _count_non_excluded_days_since(
                    last_act,
                    today,
                    respect_rest_days=eff.respect_rest_days,
                    rest_weekdays=rest_weekdays,
                    absences=absences,
                )
            elif any(a.scheduled_date >= period_start and a.scheduled_date < today for a in all_assignments):
                last_act = max(period_start, enrolled_date)
                inactive_days = _count_non_excluded_days_since(
                    last_act,
                    today,
                    respect_rest_days=eff.respect_rest_days,
                    rest_weekdays=rest_weekdays,
                    absences=absences,
                )
            else:
                inactive_days = 0
                last_act = None

            if inactive_days >= eff.threshold_value:
                hits.append(
                    RadarEvaluationHit(
                        student_id=student.id,
                        rule_key=eff.rule_key,
                        dedup_key=f"{student.id}:{eff.rule_key}",
                        category=eff.category,
                        priority=eff.priority,
                        observed_value=float(inactive_days),
                        observed_display=f"{inactive_days} روز بدون فعالیت" if inactive_days else "0",
                        threshold_value=eff.threshold_value,
                        threshold_unit=eff.threshold_unit,
                        reason_fa=f"به مدت {inactive_days} روز متوالی هیچ فعالیت مطالعاتی ثبت نشده است (آستانه: {_format_num(eff.threshold_value)} روز).",
                        reason_en=f"No recorded study activity for {inactive_days} consecutive days (threshold: {_format_num(eff.threshold_value)} days).",
                        evidence_json={
                            "last_activity_date": last_act.isoformat() if last_act else None,
                            "inactive_days": inactive_days,
                            "period_days": eff.evaluation_period_days,
                        },
                        notify_in_app=eff.notify_in_app,
                        notify_external=eff.notify_external,
                        repeat_interval_hours=eff.repeat_interval_hours,
                        cooldown_hours=eff.cooldown_hours,
                    )
                )

        # ------------------------------------------------------------------
        # 2. no_login
        # ------------------------------------------------------------------
        eff = _eff("no_login", student)
        if eff and not in_grace and not today_absent:
            last_seen = snapshot.last_login_by_student.get(student.id)
            if last_seen is not None:
                days_no_login = (today - to_local(last_seen).date()).days
            else:
                days_no_login = max(0, days_since_enroll)
            if days_no_login >= eff.threshold_value:
                hits.append(
                    RadarEvaluationHit(
                        student_id=student.id,
                        rule_key=eff.rule_key,
                        dedup_key=f"{student.id}:{eff.rule_key}",
                        category=eff.category,
                        priority=eff.priority,
                        observed_value=float(days_no_login),
                        observed_display=f"{days_no_login} روز",
                        threshold_value=eff.threshold_value,
                        threshold_unit=eff.threshold_unit,
                        reason_fa=f"دانش‌آموز به مدت {days_no_login} روز وارد سامانه نشده است (آستانه: {_format_num(eff.threshold_value)} روز).",
                        reason_en=f"No login activity recorded for {days_no_login} days (threshold: {_format_num(eff.threshold_value)} days).",
                        evidence_json={
                            "last_login_at": last_seen.isoformat() if last_seen else None,
                            "days_without_login": days_no_login,
                        },
                        notify_in_app=eff.notify_in_app,
                        notify_external=eff.notify_external,
                        repeat_interval_hours=eff.repeat_interval_hours,
                        cooldown_hours=eff.cooldown_hours,
                    )
                )

        # ------------------------------------------------------------------
        # 3 & 4 & 14. Completion rules (critical_completion, low_completion, excellent_completion)
        # ------------------------------------------------------------------
        critical_triggered = False
        eff_crit = _eff("critical_completion", student)
        if eff_crit and not in_grace:
            p_start = today - timedelta(days=eff_crit.evaluation_period_days)
            eligible_tasks = [
                a
                for a in all_assignments
                if p_start <= a.scheduled_date < today
                and not _is_excluded_day(
                    a.scheduled_date,
                    respect_rest_days=eff_crit.respect_rest_days,
                    rest_weekdays=rest_weekdays,
                    absences=absences,
                )
            ]
            if len(eligible_tasks) >= max(1, eff_crit.min_observations):
                done_cnt = sum(1 for a in eligible_tasks if a.is_completed)
                pct = round((done_cnt / len(eligible_tasks)) * 100.0, 1)
                if pct < eff_crit.threshold_value:
                    critical_triggered = True
                    hits.append(
                        RadarEvaluationHit(
                            student_id=student.id,
                            rule_key=eff_crit.rule_key,
                            dedup_key=f"{student.id}:{eff_crit.rule_key}",
                            category=eff_crit.category,
                            priority=eff_crit.priority,
                            observed_value=pct,
                            observed_display=f"{_format_num(pct)}% ({done_cnt}/{len(eligible_tasks)})",
                            threshold_value=eff_crit.threshold_value,
                            threshold_unit=eff_crit.threshold_unit,
                            reason_fa=f"درصد انجام تکالیف در {eff_crit.evaluation_period_days} روز گذشته { _format_num(pct) }٪ است (زیر آستانه بحرانی {_format_num(eff_crit.threshold_value)}٪).",
                            reason_en=f"Assignment completion is {_format_num(pct)}% over the past {eff_crit.evaluation_period_days} days (below critical threshold {_format_num(eff_crit.threshold_value)}%).",
                            evidence_json={
                                "completed": done_cnt,
                                "total": len(eligible_tasks),
                                "period_days": eff_crit.evaluation_period_days,
                            },
                            notify_in_app=eff_crit.notify_in_app,
                            notify_external=eff_crit.notify_external,
                            repeat_interval_hours=eff_crit.repeat_interval_hours,
                            cooldown_hours=eff_crit.cooldown_hours,
                        )
                    )

        eff_low = _eff("low_completion", student)
        if eff_low and not in_grace and not critical_triggered:
            p_start = today - timedelta(days=eff_low.evaluation_period_days)
            eligible_tasks = [
                a
                for a in all_assignments
                if p_start <= a.scheduled_date < today
                and not _is_excluded_day(
                    a.scheduled_date,
                    respect_rest_days=eff_low.respect_rest_days,
                    rest_weekdays=rest_weekdays,
                    absences=absences,
                )
            ]
            if len(eligible_tasks) >= max(1, eff_low.min_observations):
                done_cnt = sum(1 for a in eligible_tasks if a.is_completed)
                pct = round((done_cnt / len(eligible_tasks)) * 100.0, 1)
                if pct < eff_low.threshold_value:
                    hits.append(
                        RadarEvaluationHit(
                            student_id=student.id,
                            rule_key=eff_low.rule_key,
                            dedup_key=f"{student.id}:{eff_low.rule_key}",
                            category=eff_low.category,
                            priority=eff_low.priority,
                            observed_value=pct,
                            observed_display=f"{_format_num(pct)}% ({done_cnt}/{len(eligible_tasks)})",
                            threshold_value=eff_low.threshold_value,
                            threshold_unit=eff_low.threshold_unit,
                            reason_fa=f"درصد انجام تکالیف در {eff_low.evaluation_period_days} روز گذشته {_format_num(pct)}٪ است (کمتر از {_format_num(eff_low.threshold_value)}٪).",
                            reason_en=f"Assignment completion is {_format_num(pct)}% over the past {eff_low.evaluation_period_days} days (below {_format_num(eff_low.threshold_value)}%).",
                            evidence_json={
                                "completed": done_cnt,
                                "total": len(eligible_tasks),
                                "period_days": eff_low.evaluation_period_days,
                            },
                            notify_in_app=eff_low.notify_in_app,
                            notify_external=eff_low.notify_external,
                            repeat_interval_hours=eff_low.repeat_interval_hours,
                            cooldown_hours=eff_low.cooldown_hours,
                        )
                    )

        eff_exc = _eff("excellent_completion", student)
        if eff_exc and not in_grace:
            p_start = today - timedelta(days=eff_exc.evaluation_period_days)
            eligible_tasks = [
                a
                for a in all_assignments
                if p_start <= a.scheduled_date < today
                and not _is_excluded_day(
                    a.scheduled_date,
                    respect_rest_days=eff_exc.respect_rest_days,
                    rest_weekdays=rest_weekdays,
                    absences=absences,
                )
            ]
            if len(eligible_tasks) >= max(1, eff_exc.min_observations):
                done_cnt = sum(1 for a in eligible_tasks if a.is_completed)
                pct = round((done_cnt / len(eligible_tasks)) * 100.0, 1)
                if pct >= eff_exc.threshold_value:
                    hits.append(
                        RadarEvaluationHit(
                            student_id=student.id,
                            rule_key=eff_exc.rule_key,
                            dedup_key=f"{student.id}:{eff_exc.rule_key}",
                            category=eff_exc.category,
                            priority=eff_exc.priority,
                            observed_value=pct,
                            observed_display=f"{_format_num(pct)}% ({done_cnt}/{len(eligible_tasks)})",
                            threshold_value=eff_exc.threshold_value,
                            threshold_unit=eff_exc.threshold_unit,
                            reason_fa=f"عملکرد عالی! {_format_num(pct)}٪ از تکالیف {eff_exc.evaluation_period_days} روز گذشته تکمیل شده است.",
                            reason_en=f"Excellent completion: {_format_num(pct)}% of tasks completed over the past {eff_exc.evaluation_period_days} days.",
                            evidence_json={
                                "completed": done_cnt,
                                "total": len(eligible_tasks),
                                "period_days": eff_exc.evaluation_period_days,
                            },
                            notify_in_app=eff_exc.notify_in_app,
                            notify_external=eff_exc.notify_external,
                            repeat_interval_hours=eff_exc.repeat_interval_hours,
                            cooldown_hours=eff_exc.cooldown_hours,
                        )
                    )

        # ------------------------------------------------------------------
        # 5. missing_study_reports
        # ------------------------------------------------------------------
        eff = _eff("missing_study_reports", student)
        if eff and not in_grace and not today_absent:
            p_start = today - timedelta(days=eff.evaluation_period_days)
            by_day: Dict[date, List[PlanAssignment]] = {}
            for a in all_assignments:
                if p_start <= a.scheduled_date < today:
                    if not _is_excluded_day(
                        a.scheduled_date,
                        respect_rest_days=eff.respect_rest_days,
                        rest_weekdays=rest_weekdays,
                        absences=absences,
                    ):
                        by_day.setdefault(a.scheduled_date, []).append(a)
            if len(by_day) >= eff.min_observations:
                missing_streak = 0
                missing_dates: List[str] = []
                for day in sorted(by_day.keys(), reverse=True):
                    day_tasks = by_day[day]
                    has_report = any(a.is_completed or (a.actual_duration_minutes is not None) for a in day_tasks)
                    if not has_report:
                        missing_streak += 1
                        missing_dates.append(day.isoformat())
                    else:
                        break
                if missing_streak >= eff.threshold_value:
                    hits.append(
                        RadarEvaluationHit(
                            student_id=student.id,
                            rule_key=eff.rule_key,
                            dedup_key=f"{student.id}:{eff.rule_key}",
                            category=eff.category,
                            priority=eff.priority,
                            observed_value=float(missing_streak),
                            observed_display=f"{missing_streak} روز",
                            threshold_value=eff.threshold_value,
                            threshold_unit=eff.threshold_unit,
                            reason_fa=f"در {missing_streak} روز برنامه‌ریزی‌شده اخیر هیچ گزارشی ثبت نشده است.",
                            reason_en=f"No study report submitted for {missing_streak} consecutive scheduled days.",
                            evidence_json={"missing_dates": missing_dates[:10]},
                            notify_in_app=eff.notify_in_app,
                            notify_external=eff.notify_external,
                            repeat_interval_hours=eff.repeat_interval_hours,
                            cooldown_hours=eff.cooldown_hours,
                        )
                    )

        # ------------------------------------------------------------------
        # 6. declining_exam_scores (comparable same-scale only)
        # ------------------------------------------------------------------
        eff = _eff("declining_exam_scores", student)
        if eff:
            p_start = today - timedelta(days=eff.evaluation_period_days)
            need_n = max(2, int(round(eff.threshold_value)), eff.min_observations)
            for seq in _find_comparable_exam_sequences(snapshot, student.id, p_start):
                pts = seq["points"]
                if len(pts) < need_n:
                    continue
                tail = pts[-need_n:]
                is_strictly_declining = all(
                    tail[i]["value"] < tail[i - 1]["value"] for i in range(1, len(tail))
                )
                if is_strictly_declining:
                    scale_label = "تراز" if seq["scale"] == "taraz" else "%"
                    vals_str = " → ".join(_format_num(p["value"]) for p in tail)
                    hits.append(
                        RadarEvaluationHit(
                            student_id=student.id,
                            rule_key=eff.rule_key,
                            dedup_key=f"{student.id}:{eff.rule_key}:{seq['key']}",
                            category=eff.category,
                            priority=eff.priority,
                            observed_value=float(need_n),
                            observed_display=vals_str,
                            threshold_value=eff.threshold_value,
                            threshold_unit=eff.threshold_unit,
                            reason_fa=f"افت متوالی نمره در {need_n} آزمون قابل‌مقایسه ({seq['label']} - مقیاس {scale_label}): {vals_str}.",
                            reason_en=f"Declining scores across {need_n} consecutive comparable exams ({seq['label']}): {vals_str}.",
                            evidence_json={
                                "series": seq["label"],
                                "scale": seq["scale"],
                                "points": tail,
                            },
                            notify_in_app=eff.notify_in_app,
                            notify_external=eff.notify_external,
                            repeat_interval_hours=eff.repeat_interval_hours,
                            cooldown_hours=eff.cooldown_hours,
                        )
                    )

        # ------------------------------------------------------------------
        # 7. exam_score_drop (comparable same-scale only)
        # ------------------------------------------------------------------
        eff = _eff("exam_score_drop", student)
        if eff:
            p_start = today - timedelta(days=eff.evaluation_period_days)
            for seq in _find_comparable_exam_sequences(snapshot, student.id, p_start):
                pts = seq["points"]
                if len(pts) < max(2, eff.min_observations):
                    continue
                prev_pt, last_pt = pts[-2], pts[-1]
                prev_val, last_val = prev_pt["value"], last_pt["value"]
                if seq["scale"] == "taraz":
                    if prev_val <= 0:
                        continue
                    drop_pct = round(((prev_val - last_val) / prev_val) * 100.0, 1)
                else:
                    drop_pct = round(prev_val - last_val, 1)
                if drop_pct > eff.threshold_value:
                    scale_label = "تراز" if seq["scale"] == "taraz" else "درصد"
                    hits.append(
                        RadarEvaluationHit(
                            student_id=student.id,
                            rule_key=eff.rule_key,
                            dedup_key=f"{student.id}:{eff.rule_key}:{seq['key']}",
                            category=eff.category,
                            priority=eff.priority,
                            observed_value=drop_pct,
                            observed_display=f"-{_format_num(drop_pct)}% ({_format_num(prev_val)} → {_format_num(last_val)})",
                            threshold_value=eff.threshold_value,
                            threshold_unit=eff.threshold_unit,
                            reason_fa=f"افت {_format_num(drop_pct)} درصدی در آخرین آزمون {seq['label']} (مقیاس {scale_label}: {_format_num(prev_val)} ← {_format_num(last_val)}).",
                            reason_en=f"Exam score dropped by {_format_num(drop_pct)}% in {seq['label']} ({_format_num(prev_val)} -> {_format_num(last_val)}).",
                            evidence_json={
                                "series": seq["label"],
                                "scale": seq["scale"],
                                "previous": prev_pt,
                                "latest": last_pt,
                            },
                            notify_in_app=eff.notify_in_app,
                            notify_external=eff.notify_external,
                            repeat_interval_hours=eff.repeat_interval_hours,
                            cooldown_hours=eff.cooldown_hours,
                        )
                    )

        # ------------------------------------------------------------------
        # 8. study_time_under_plan (ONLY tasks with logged actual_duration_minutes!)
        # ------------------------------------------------------------------
        eff = _eff("study_time_under_plan", student)
        if eff and not in_grace:
            p_start = today - timedelta(days=eff.evaluation_period_days)
            timed_tasks = [
                a
                for a in all_assignments
                if p_start <= a.scheduled_date < today
                and a.recommended_duration_minutes > 0
                and a.actual_duration_minutes is not None
                and not _is_excluded_day(
                    a.scheduled_date,
                    respect_rest_days=eff.respect_rest_days,
                    rest_weekdays=rest_weekdays,
                    absences=absences,
                )
            ]
            if len(timed_tasks) >= max(1, eff.min_observations):
                planned_sum = sum(a.recommended_duration_minutes for a in timed_tasks)
                actual_sum = sum(a.actual_duration_minutes or 0 for a in timed_tasks)
                if planned_sum > 0:
                    shortfall_pct = round(((planned_sum - actual_sum) / planned_sum) * 100.0, 1)
                    if shortfall_pct >= eff.threshold_value:
                        hits.append(
                            RadarEvaluationHit(
                                student_id=student.id,
                                rule_key=eff.rule_key,
                                dedup_key=f"{student.id}:{eff.rule_key}",
                                category=eff.category,
                                priority=eff.priority,
                                observed_value=shortfall_pct,
                                observed_display=f"-{_format_num(shortfall_pct)}% ({actual_sum}/{planned_sum} دقیقه)",
                                threshold_value=eff.threshold_value,
                                threshold_unit=eff.threshold_unit,
                                reason_fa=f"زمان واقعی مطالعه {_format_num(shortfall_pct)}٪ کمتر از زمان پیشنهادی است ({actual_sum} از {planned_sum} دقیقه ثبت‌شده).",
                                reason_en=f"Logged study time is {_format_num(shortfall_pct)}% below planned time ({actual_sum} vs {planned_sum} min).",
                                evidence_json={
                                    "actual_minutes": actual_sum,
                                    "planned_minutes": planned_sum,
                                    "task_count": len(timed_tasks),
                                },
                                notify_in_app=eff.notify_in_app,
                                notify_external=eff.notify_external,
                                repeat_interval_hours=eff.repeat_interval_hours,
                                cooldown_hours=eff.cooldown_hours,
                            )
                        )

        # ------------------------------------------------------------------
        # 9. overdue_assignments
        # ------------------------------------------------------------------
        eff = _eff("overdue_assignments", student)
        if eff and not in_grace:
            p_start = today - timedelta(days=eff.evaluation_period_days)
            overdue = [
                a
                for a in all_assignments
                if p_start <= a.scheduled_date < today
                and not a.is_completed
                and not _is_excluded_day(
                    a.scheduled_date,
                    respect_rest_days=eff.respect_rest_days,
                    rest_weekdays=rest_weekdays,
                    absences=absences,
                )
            ]
            if len(overdue) >= eff.threshold_value:
                hits.append(
                    RadarEvaluationHit(
                        student_id=student.id,
                        rule_key=eff.rule_key,
                        dedup_key=f"{student.id}:{eff.rule_key}",
                        category=eff.category,
                        priority=eff.priority,
                        observed_value=float(len(overdue)),
                        observed_display=f"{len(overdue)} تکلیف",
                        threshold_value=eff.threshold_value,
                        threshold_unit=eff.threshold_unit,
                        reason_fa=f"{len(overdue)} تکلیف عقب‌افتاده در {eff.evaluation_period_days} روز گذشته وجود دارد (آستانه: {_format_num(eff.threshold_value)}).",
                        reason_en=f"{len(overdue)} overdue assignments in the past {eff.evaluation_period_days} days (threshold: {_format_num(eff.threshold_value)}).",
                        evidence_json={
                            "overdue_count": len(overdue),
                            "sample_titles": [a.title for a in overdue[:5]],
                        },
                        notify_in_app=eff.notify_in_app,
                        notify_external=eff.notify_external,
                        repeat_interval_hours=eff.repeat_interval_hours,
                        cooldown_hours=eff.cooldown_hours,
                    )
                )

        # ------------------------------------------------------------------
        # 10. missed_meetings
        # ------------------------------------------------------------------
        eff = _eff("missed_meetings", student)
        if eff:
            m_cutoff = cur_now - timedelta(days=eff.evaluation_period_days)
            missed = [
                m
                for m in snapshot.missed_meetings_by_student.get(student.id, ())
                if (_as_utc(m.start_time) or cur_now) >= m_cutoff
            ]
            if len(missed) >= eff.threshold_value:
                hits.append(
                    RadarEvaluationHit(
                        student_id=student.id,
                        rule_key=eff.rule_key,
                        dedup_key=f"{student.id}:{eff.rule_key}",
                        category=eff.category,
                        priority=eff.priority,
                        observed_value=float(len(missed)),
                        observed_display=f"{len(missed)} جلسه",
                        threshold_value=eff.threshold_value,
                        threshold_unit=eff.threshold_unit,
                        reason_fa=f"{len(missed)} غیبت در جلسات مشاوره طی {eff.evaluation_period_days} روز گذشته ثبت شده است.",
                        reason_en=f"{len(missed)} missed advising meetings in the past {eff.evaluation_period_days} days.",
                        evidence_json={
                            "missed_dates": [to_local(_as_utc(m.start_time)).date().isoformat() for m in missed[:5]]
                        },
                        notify_in_app=eff.notify_in_app,
                        notify_external=eff.notify_external,
                        repeat_interval_hours=eff.repeat_interval_hours,
                        cooldown_hours=eff.cooldown_hours,
                    )
                )

        # ------------------------------------------------------------------
        # 11. unanswered_qa
        # ------------------------------------------------------------------
        eff = _eff("unanswered_qa", student)
        if eff:
            overdue_qs = []
            for qq in snapshot.unanswered_qa_by_student.get(student.id, ()):
                created = _as_utc(qq.created_at) or cur_now
                age_hours = (cur_now - created).total_seconds() / 3600.0
                if age_hours >= eff.threshold_value:
                    overdue_qs.append((qq, age_hours))
            if overdue_qs:
                oldest_q, max_age = max(overdue_qs, key=lambda x: x[1])
                subj_name = snapshot.subjects_by_id.get(oldest_q.subject_id, "")
                hits.append(
                    RadarEvaluationHit(
                        student_id=student.id,
                        rule_key=eff.rule_key,
                        dedup_key=f"{student.id}:{eff.rule_key}",
                        category=eff.category,
                        priority=eff.priority,
                        observed_value=round(max_age, 1),
                        observed_display=f"{_format_num(max_age)} ساعت ({len(overdue_qs)} پرسش)",
                        threshold_value=eff.threshold_value,
                        threshold_unit=eff.threshold_unit,
                        reason_fa=f"{len(overdue_qs)} پرسش رفع اشکال بیش از {_format_num(eff.threshold_value)} ساعت بدون پاسخ مانده است (قدیمی‌ترین: {_format_num(max_age)} ساعت).",
                        reason_en=f"{len(overdue_qs)} academic question(s) unanswered for over {_format_num(eff.threshold_value)} hours (oldest: {_format_num(max_age)} hrs).",
                        evidence_json={
                            "count": len(overdue_qs),
                            "oldest_question_id": str(oldest_q.id),
                            "oldest_title": oldest_q.title[:120],
                            "subject_name": subj_name,
                        },
                        subject_id=oldest_q.subject_id,
                        notify_in_app=eff.notify_in_app,
                        notify_external=eff.notify_external,
                        repeat_interval_hours=eff.repeat_interval_hours,
                        cooldown_hours=eff.cooldown_hours,
                    )
                )

        # ------------------------------------------------------------------
        # 12. plan_expiring_soon
        # ------------------------------------------------------------------
        eff = _eff("plan_expiring_soon", student)
        if eff:
            active_plans = [p for p in plans if p.start_date <= today <= p.end_date]
            if active_plans:
                latest_active = max(active_plans, key=lambda p: p.end_date)
                days_left = (latest_active.end_date - today).days
                has_successor = any(p.start_date <= latest_active.end_date + timedelta(days=1) <= p.end_date for p in plans if p.id != latest_active.id)
                if not has_successor and 0 <= days_left <= eff.threshold_value:
                    hits.append(
                        RadarEvaluationHit(
                            student_id=student.id,
                            rule_key=eff.rule_key,
                            dedup_key=f"{student.id}:{eff.rule_key}",
                            category=eff.category,
                            priority=eff.priority,
                            observed_value=float(days_left),
                            observed_display=f"{days_left} روز باقی‌مانده",
                            threshold_value=eff.threshold_value,
                            threshold_unit=eff.threshold_unit,
                            reason_fa=f"برنامه مطالعاتی فعلی تا {days_left} روز دیگر به پایان می‌رسد و برنامه بعدی منتشر نشده است.",
                            reason_en=f"Current study plan expires in {days_left} day(s) with no follow-up published plan.",
                            evidence_json={
                                "plan_id": str(latest_active.id),
                                "plan_title": latest_active.title,
                                "end_date": latest_active.end_date.isoformat(),
                            },
                            notify_in_app=eff.notify_in_app,
                            notify_external=eff.notify_external,
                            repeat_interval_hours=eff.repeat_interval_hours,
                            cooldown_hours=eff.cooldown_hours,
                        )
                    )

        # ------------------------------------------------------------------
        # 13. no_active_plan
        # ------------------------------------------------------------------
        eff = _eff("no_active_plan", student)
        if eff and not in_grace and not today_absent:
            has_active = any(p.start_date <= today <= p.end_date for p in plans)
            if not has_active:
                past_plans = [p for p in plans if p.end_date < today]
                if past_plans:
                    last_end = max(p.end_date for p in past_plans)
                    gap_days = _count_non_excluded_days_since(
                        last_end,
                        today,
                        respect_rest_days=eff.respect_rest_days,
                        rest_weekdays=rest_weekdays,
                        absences=absences,
                    )
                else:
                    gap_days = max(0, days_since_enroll - grace_days + 1)
                if gap_days >= eff.threshold_value:
                    hits.append(
                        RadarEvaluationHit(
                            student_id=student.id,
                            rule_key=eff.rule_key,
                            dedup_key=f"{student.id}:{eff.rule_key}",
                            category=eff.category,
                            priority=eff.priority,
                            observed_value=float(gap_days),
                            observed_display=f"{gap_days} روز بدون برنامه",
                            threshold_value=eff.threshold_value,
                            threshold_unit=eff.threshold_unit,
                            reason_fa=f"دانش‌آموز به مدت {gap_days} روز بدون برنامه مطالعاتی فعال است.",
                            reason_en=f"Student has had no active published study plan for {gap_days} day(s).",
                            evidence_json={
                                "last_plan_end_date": max((p.end_date for p in past_plans), default=None).isoformat()
                                if past_plans
                                else None,
                                "gap_days": gap_days,
                            },
                            notify_in_app=eff.notify_in_app,
                            notify_external=eff.notify_external,
                            repeat_interval_hours=eff.repeat_interval_hours,
                            cooldown_hours=eff.cooldown_hours,
                        )
                    )

        # ------------------------------------------------------------------
        # 15. excessive_daily_study
        # ------------------------------------------------------------------
        eff = _eff("excessive_daily_study", student)
        if eff:
            p_start = today - timedelta(days=eff.evaluation_period_days)
            minutes_by_day: Dict[date, int] = {}
            for a in all_assignments:
                if a.actual_duration_minutes is not None and p_start <= a.scheduled_date <= today:
                    minutes_by_day[a.scheduled_date] = minutes_by_day.get(a.scheduled_date, 0) + int(a.actual_duration_minutes)
            max_day = max(minutes_by_day.items(), key=lambda x: x[1], default=None)
            if max_day is not None:
                day_d, total_mins = max_day
                hours = round(total_mins / 60.0, 1)
                if hours > eff.threshold_value:
                    hits.append(
                        RadarEvaluationHit(
                            student_id=student.id,
                            rule_key=eff.rule_key,
                            dedup_key=f"{student.id}:{eff.rule_key}",
                            category=eff.category,
                            priority=eff.priority,
                            observed_value=hours,
                            observed_display=f"{_format_num(hours)} ساعت/روز",
                            threshold_value=eff.threshold_value,
                            threshold_unit=eff.threshold_unit,
                            reason_fa=f"در تاریخ {day_d.isoformat()} مجموع {_format_num(hours)} ساعت مطالعه گزارش شده است (بیش از آستانه {_format_num(eff.threshold_value)} ساعت).",
                            reason_en=f"Reported {_format_num(hours)} hours of study on {day_d.isoformat()} (exceeds {_format_num(eff.threshold_value)} hrs/day).",
                            evidence_json={"date": day_d.isoformat(), "total_minutes": total_mins, "hours": hours},
                            notify_in_app=eff.notify_in_app,
                            notify_external=eff.notify_external,
                            repeat_interval_hours=eff.repeat_interval_hours,
                            cooldown_hours=eff.cooldown_hours,
                        )
                    )

    return hits


def _get_radar_notification_recipients(db: Session, student_id: uuid.UUID) -> List[User]:
    """Return active staff with radar.view who have scope access to `student_id`."""
    staff = (
        db.query(User)
        .filter(User.role == UserRole.TUTOR, User.is_active.is_(True))
        .all()
    )
    out: List[User] = []
    for u in staff:
        if u.is_owner or (user_has_permission(db, u, "radar.view") and can_access_student(db, u, student_id, permission_key="radar.view")):
            out.append(u)
    return out


def _safe_send_radar_telegram(
    db: Session,
    *,
    user: User,
    event_type: str,
    idempotency_key: str,
    title_fa: str,
    summary_fa: str,
    target_path: str = "/tutor/radar",
) -> None:
    if not user.is_active or not user.telegram_chat_id:
        return
    try:
        from app.services.telegram_service import send_radar_telegram_notification

        send_radar_telegram_notification(
            db,
            user=user,
            event_type=event_type,
            idempotency_key=idempotency_key,
            title_fa=title_fa,
            summary_fa=summary_fa,
            target_path=target_path,
        )
    except Exception as exc:
        _logger.debug("Radar Telegram notification skipped (%s).", type(exc).__name__)


def run_radar_evaluation(
    db: Session,
    *,
    now: Optional[datetime] = None,
    dispatch_notifications: bool = True,
) -> Dict[str, int]:
    """Execute idempotent batch evaluation across all active students."""
    settings_row, rules_by_key = ensure_radar_defaults(db, commit=True)
    if not settings_row.radar_enabled:
        return {"evaluated_students": 0, "created": 0, "updated": 0, "auto_resolved": 0, "skipped_cooldown": 0}

    cur_now = _as_utc(now) or now_utc()
    all_overrides = db.query(RadarRuleOverride).all()
    overrides_by_rule: Dict[str, List[RadarRuleOverride]] = {}
    for ov in all_overrides:
        overrides_by_rule.setdefault(ov.rule_key, []).append(ov)

    snapshot = _load_radar_batch_snapshot(db, settings_row, now=cur_now)
    hits = _evaluate_snapshot(snapshot, rules_by_key, overrides_by_rule)
    hits_by_dedup: Dict[str, RadarEvaluationHit] = {h.dedup_key: h for h in hits}

    # Fetch all active alerts + recent resolved/dismissed alerts for cooldown checks
    active_alerts = (
        db.query(RadarAlert)
        .filter(RadarAlert.status.in_(ACTIVE_ALERT_STATUSES))
        .all()
    )
    active_by_dedup: Dict[str, RadarAlert] = {}
    for al in active_alerts:
        active_by_dedup[al.dedup_key] = al

    cooldown_cutoff = cur_now - timedelta(days=30)
    recent_closed_rows = (
        db.query(RadarAlert.dedup_key, RadarAlert.resolved_at, RadarAlert.status)
        .filter(
            RadarAlert.status.in_((RadarAlertStatus.RESOLVED.value, RadarAlertStatus.DISMISSED.value)),
            RadarAlert.resolved_at.is_not(None),
            RadarAlert.resolved_at >= cooldown_cutoff,
        )
        .order_by(RadarAlert.resolved_at.desc())
        .all()
    )
    last_closed_by_dedup: Dict[str, datetime] = {}
    for dk, res_at, _ in recent_closed_rows:
        if dk not in last_closed_by_dedup and res_at is not None:
            last_closed_by_dedup[dk] = _as_utc(res_at) or cur_now

    # Cache advisor assignments for auto-assigning new alerts if an advisor is assigned
    advisor_by_student: Dict[uuid.UUID, uuid.UUID] = {}
    if snapshot.students:
        for sid, staff_id in (
            db.query(StaffStudentAssignment.student_id, StaffStudentAssignment.staff_user_id)
            .filter(StaffStudentAssignment.student_id.in_([s.id for s in snapshot.students]))
            .all()
        ):
            advisor_by_student.setdefault(sid, staff_id)

    created_count = 0
    updated_count = 0
    auto_resolved_count = 0
    skipped_cooldown = 0
    to_notify: List[Tuple[RadarAlert, RadarEvaluationHit, bool]] = []

    for dedup_key, hit in hits_by_dedup.items():
        existing = active_by_dedup.get(dedup_key)
        if existing is not None:
            existing.observed_value = hit.observed_value
            existing.observed_display = hit.observed_display
            existing.threshold_value = hit.threshold_value
            existing.threshold_unit = hit.threshold_unit
            existing.category = hit.category
            existing.priority = hit.priority
            existing.reason_fa = hit.reason_fa
            existing.reason_en = hit.reason_en
            existing.evidence_json = hit.evidence_json
            existing.subject_id = hit.subject_id
            existing.last_detected_at = cur_now
            existing.occurrence_count = int(existing.occurrence_count or 1) + 1
            if existing.status == RadarAlertStatus.SNOOZED.value:
                sn_until = _as_utc(existing.snoozed_until)
                if sn_until is not None and sn_until <= cur_now:
                    existing.status = RadarAlertStatus.OPEN.value
                    existing.snoozed_until = None
            existing.updated_at = cur_now
            updated_count += 1
            if (
                existing.status == RadarAlertStatus.OPEN.value
                and hit.notify_in_app
                and (
                    existing.last_notified_at is None
                    or (cur_now - (_as_utc(existing.last_notified_at) or cur_now)).total_seconds()
                    >= hit.repeat_interval_hours * 3600
                )
            ):
                to_notify.append((existing, hit, False))
            continue

        # Respect cooldown after manual resolve/dismiss
        closed_at = last_closed_by_dedup.get(dedup_key)
        if closed_at is not None and hit.cooldown_hours > 0:
            elapsed_h = (cur_now - closed_at).total_seconds() / 3600.0
            if elapsed_h < hit.cooldown_hours:
                skipped_cooldown += 1
                continue

        new_alert = RadarAlert(
            student_id=hit.student_id,
            rule_key=hit.rule_key,
            dedup_key=hit.dedup_key,
            subject_id=hit.subject_id,
            category=hit.category,
            priority=hit.priority,
            status=RadarAlertStatus.OPEN.value,
            observed_value=hit.observed_value,
            observed_display=hit.observed_display,
            threshold_value=hit.threshold_value,
            threshold_unit=hit.threshold_unit,
            reason_fa=hit.reason_fa,
            reason_en=hit.reason_en,
            evidence_json=hit.evidence_json,
            assigned_staff_id=advisor_by_student.get(hit.student_id),
            first_detected_at=cur_now,
            last_detected_at=cur_now,
            occurrence_count=1,
            created_at=cur_now,
            updated_at=cur_now,
        )
        db.add(new_alert)
        created_count += 1
        to_notify.append((new_alert, hit, True))

    # Auto-resolve active alerts whose condition no longer triggers
    for dedup_key, existing in active_by_dedup.items():
        if dedup_key not in hits_by_dedup:
            existing.status = RadarAlertStatus.AUTO_RESOLVED.value
            existing.resolved_at = cur_now
            existing.resolution_note = "Condition cleared automatically."
            existing.is_improved_resolution = existing.category != RadarCategory.POSITIVE.value
            existing.snoozed_until = None
            existing.updated_at = cur_now
            auto_resolved_count += 1

    settings_row.last_evaluated_at = cur_now
    settings_row.updated_at = cur_now
    db.flush()

    if dispatch_notifications and to_notify:
        in_app_global = bool(settings_row.in_app_notifications_enabled)
        ext_global = bool(settings_row.external_notifications_enabled)
        recipients_cache: Dict[uuid.UUID, List[User]] = {}
        for alert, hit, is_new in to_notify:
            if not (in_app_global and hit.notify_in_app) and not (ext_global and hit.notify_external):
                continue
            if alert.student_id not in recipients_cache:
                recipients_cache[alert.student_id] = _get_radar_notification_recipients(db, alert.student_id)
            student = snapshot.student_map.get(alert.student_id)
            stu_name = student.full_name if student else "Student"
            rule_def = RADAR_RULE_DEFS_BY_KEY.get(alert.rule_key)
            title_fa = rule_def.title_fa if rule_def else "هشدار رادار هوشمند"
            link = f"/tutor/radar/alerts/{alert.id}"
            for recip in recipients_cache[alert.student_id]:
                if in_app_global and hit.notify_in_app:
                    create_in_app_notification(
                        db,
                        user_id=recip.id,
                        category="radar",
                        event_type="radar_alert" if is_new else "radar_reminder",
                        title=f"رادار: {title_fa}",
                        body=f"{stu_name} — {alert.observed_display}",
                        link_url=link,
                        commit=False,
                    )
                if ext_global and hit.notify_external:
                    _safe_send_radar_telegram(
                        db,
                        user=recip,
                        event_type="radar_alert",
                        idempotency_key=f"radar:{alert.id}:{cur_now.date().isoformat()}:{recip.id}",
                        title_fa=title_fa,
                        summary_fa=f"یک هشدار جدید ({alert.priority}) در رادار هوشمند ثبت شد.",
                        target_path=link,
                    )
            alert.last_notified_at = cur_now

    db.commit()
    return {
        "evaluated_students": len(snapshot.students),
        "created": created_count,
        "updated": updated_count,
        "auto_resolved": auto_resolved_count,
        "skipped_cooldown": skipped_cooldown,
    }


def preview_rule_impact(
    db: Session,
    rule_key: str,
    proposed_params: Dict[str, Any],
    *,
    actor: User,
) -> Dict[str, Any]:
    """Preview how many students would be affected by a rule change without mutating DB."""
    if not user_has_permission(db, actor, "radar.manage_rules"):
        raise RadarPermissionError("Permission denied.")
    settings_row, rules_by_key = ensure_radar_defaults(db, commit=True)
    rule = rules_by_key.get(rule_key)
    if rule is None:
        raise RadarNotFoundError(f"Unknown radar rule: {rule_key}")

    accessible = get_accessible_student_ids(db, actor, permission_key="radar.manage_rules")
    all_overrides = db.query(RadarRuleOverride).filter(RadarRuleOverride.rule_key == rule_key).all()
    overrides_by_rule = {rule_key: all_overrides}
    snapshot = _load_radar_batch_snapshot(db, settings_row)

    current_hits = _evaluate_snapshot(
        snapshot,
        rules_by_key,
        overrides_by_rule,
        student_ids_filter=accessible,
        only_rule_key=rule_key,
    )
    current_students = {h.student_id for h in current_hits}

    # Build detached ephemeral clone of rule config with proposed changes
    cloned_rule = RadarRuleConfig(
        rule_key=rule.rule_key,
        category=rule.category,
        is_enabled=bool(proposed_params.get("is_enabled", rule.is_enabled)),
        threshold_value=float(proposed_params.get("threshold_value", rule.threshold_value)),
        threshold_unit=rule.threshold_unit,
        evaluation_period_days=max(1, min(365, int(proposed_params.get("evaluation_period_days", rule.evaluation_period_days)))),
        priority=str(proposed_params.get("priority", rule.priority)) if str(proposed_params.get("priority", rule.priority)) in VALID_PRIORITIES else rule.priority,
        min_observations=max(0, min(100, int(proposed_params.get("min_observations", rule.min_observations)))),
        notify_in_app=bool(proposed_params.get("notify_in_app", rule.notify_in_app)),
        notify_external=bool(proposed_params.get("notify_external", rule.notify_external)),
        repeat_interval_hours=rule.repeat_interval_hours,
        cooldown_hours=rule.cooldown_hours,
        respect_rest_days=bool(proposed_params.get("respect_rest_days", rule.respect_rest_days)),
        applicable_grades=proposed_params.get("applicable_grades", rule.applicable_grades),
        applicable_track_ids=proposed_params.get("applicable_track_ids", rule.applicable_track_ids),
        excluded_student_ids=proposed_params.get("excluded_student_ids", rule.excluded_student_ids),
    )
    proposed_hits = _evaluate_snapshot(
        snapshot,
        {rule_key: cloned_rule},
        overrides_by_rule,
        student_ids_filter=accessible,
        only_rule_key=rule_key,
    )
    proposed_students = {h.student_id for h in proposed_hits}
    newly_affected = proposed_students - current_students
    would_resolve = current_students - proposed_students

    sample = [
        {
            "id": str(h.student_id),
            "name": snapshot.student_map[h.student_id].full_name,
            "observed": h.observed_display,
        }
        for h in proposed_hits[:8]
        if h.student_id in snapshot.student_map
    ]
    return {
        "rule_key": rule_key,
        "current_count": len(current_students),
        "affected_count": len(proposed_students),
        "newly_affected_count": len(newly_affected),
        "would_resolve_count": len(would_resolve),
        "sample_students": sample,
    }


# ---------------------------------------------------------------------------
# Configuration & Admin CRUD
# ---------------------------------------------------------------------------

def update_radar_global_settings(
    db: Session,
    actor: User,
    *,
    radar_enabled: bool,
    evaluation_interval_minutes: int,
    default_rest_weekdays: Sequence[int],
    new_student_grace_days: int,
    daily_briefing_enabled: bool,
    briefing_hour_local: int,
    in_app_notifications_enabled: bool,
    external_notifications_enabled: bool,
    ip_address: Optional[str] = None,
) -> RadarSettings:
    if not user_has_permission(db, actor, "radar.manage_rules"):
        raise RadarPermissionError("Permission denied.")
    interval = max(5, min(1440, int(evaluation_interval_minutes)))
    grace = max(0, min(60, int(new_student_grace_days)))
    briefing_hour = max(0, min(23, int(briefing_hour_local)))
    rest_days = sorted({int(d) for d in default_rest_weekdays if 0 <= int(d) <= 6})

    settings_row, _ = ensure_radar_defaults(db, commit=False)
    settings_row.radar_enabled = bool(radar_enabled)
    settings_row.evaluation_interval_minutes = interval
    settings_row.default_rest_weekdays = rest_days
    settings_row.new_student_grace_days = grace
    settings_row.daily_briefing_enabled = bool(daily_briefing_enabled)
    settings_row.briefing_hour_local = briefing_hour
    settings_row.in_app_notifications_enabled = bool(in_app_notifications_enabled)
    settings_row.external_notifications_enabled = bool(external_notifications_enabled)
    settings_row.updated_at = now_utc()
    _record_audit(
        db,
        actor,
        "RADAR_GLOBAL_SETTINGS_UPDATED",
        "settings",
        "1",
        {
            "radar_enabled": settings_row.radar_enabled,
            "interval_minutes": interval,
            "rest_weekdays": rest_days,
            "grace_days": grace,
            "daily_briefing_enabled": settings_row.daily_briefing_enabled,
            "briefing_hour_local": briefing_hour,
            "in_app_notifications_enabled": settings_row.in_app_notifications_enabled,
            "external_notifications_enabled": settings_row.external_notifications_enabled,
        },
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(settings_row)
    return settings_row


def update_radar_rule_config(
    db: Session,
    actor: User,
    rule_key: str,
    *,
    is_enabled: bool,
    threshold_value: float,
    evaluation_period_days: int,
    priority: str,
    min_observations: int,
    notify_in_app: bool,
    notify_external: bool,
    repeat_interval_hours: int,
    cooldown_hours: int,
    respect_rest_days: bool,
    applicable_grades: Optional[Sequence[str]] = None,
    applicable_track_ids: Optional[Sequence[str]] = None,
    excluded_student_ids: Optional[Sequence[str]] = None,
    ip_address: Optional[str] = None,
) -> RadarRuleConfig:
    if not user_has_permission(db, actor, "radar.manage_rules"):
        raise RadarPermissionError("Permission denied.")
    defn = RADAR_RULE_DEFS_BY_KEY.get(rule_key)
    if defn is None:
        raise RadarNotFoundError(f"Unknown radar rule: {rule_key}")
    if priority not in VALID_PRIORITIES:
        raise RadarValidationError("Invalid priority level.")

    val = float(threshold_value)
    if val < defn.min_threshold or val > defn.max_threshold:
        raise RadarValidationError(
            f"Threshold for {defn.rule_key} must be between {defn.min_threshold} and {defn.max_threshold}."
        )
    period = max(1, min(365, int(evaluation_period_days)))
    min_obs = max(0, min(100, int(min_observations)))
    repeat_h = max(1, min(720, int(repeat_interval_hours)))
    cooldown_h = max(0, min(720, int(cooldown_hours)))

    _, rules = ensure_radar_defaults(db, commit=False)
    rec = rules[rule_key]
    rec.is_enabled = bool(is_enabled)
    rec.threshold_value = val
    rec.evaluation_period_days = period
    rec.priority = priority
    rec.min_observations = min_obs
    rec.notify_in_app = bool(notify_in_app)
    rec.notify_external = bool(notify_external)
    rec.repeat_interval_hours = repeat_h
    rec.cooldown_hours = cooldown_h
    rec.respect_rest_days = bool(respect_rest_days) if defn.supports_rest_days else False
    rec.applicable_grades = [str(g).strip() for g in (applicable_grades or []) if str(g).strip()] or None
    rec.applicable_track_ids = [str(t).strip() for t in (applicable_track_ids or []) if str(t).strip()] or None
    rec.excluded_student_ids = [str(s).strip() for s in (excluded_student_ids or []) if str(s).strip()] or None
    rec.updated_by_id = actor.id
    rec.updated_at = now_utc()
    _record_audit(
        db,
        actor,
        "RADAR_RULE_UPDATED",
        "rule",
        rule_key,
        {
            "is_enabled": rec.is_enabled,
            "threshold_value": rec.threshold_value,
            "evaluation_period_days": rec.evaluation_period_days,
            "priority": rec.priority,
            "min_observations": rec.min_observations,
            "cooldown_hours": rec.cooldown_hours,
        },
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(rec)
    return rec


def reset_radar_rule_to_default(
    db: Session,
    actor: User,
    rule_key: str,
    *,
    ip_address: Optional[str] = None,
) -> RadarRuleConfig:
    if not user_has_permission(db, actor, "radar.manage_rules"):
        raise RadarPermissionError("Permission denied.")
    defn = RADAR_RULE_DEFS_BY_KEY.get(rule_key)
    if defn is None:
        raise RadarNotFoundError(f"Unknown radar rule: {rule_key}")
    _, rules = ensure_radar_defaults(db, commit=False)
    rec = rules[rule_key]
    rec.is_enabled = True
    rec.threshold_value = defn.threshold_value
    rec.threshold_unit = defn.threshold_unit
    rec.evaluation_period_days = defn.evaluation_period_days
    rec.priority = defn.priority
    rec.min_observations = defn.min_observations
    rec.notify_in_app = defn.notify_in_app
    rec.notify_external = defn.notify_external
    rec.repeat_interval_hours = defn.repeat_interval_hours
    rec.cooldown_hours = defn.cooldown_hours
    rec.respect_rest_days = defn.respect_rest_days
    rec.applicable_grades = None
    rec.applicable_track_ids = None
    rec.excluded_student_ids = None
    rec.updated_by_id = actor.id
    rec.updated_at = now_utc()
    _record_audit(db, actor, "RADAR_RULE_RESET", "rule", rule_key, ip_address=ip_address)
    db.commit()
    db.refresh(rec)
    return rec


def reset_all_radar_rules(
    db: Session,
    actor: User,
    *,
    ip_address: Optional[str] = None,
) -> None:
    if not user_has_permission(db, actor, "radar.manage_rules"):
        raise RadarPermissionError("Permission denied.")
    settings_row, rules = ensure_radar_defaults(db, commit=False)
    settings_row.radar_enabled = True
    settings_row.evaluation_interval_minutes = 30
    settings_row.default_rest_weekdays = [4]
    settings_row.new_student_grace_days = 3
    settings_row.daily_briefing_enabled = True
    settings_row.briefing_hour_local = 8
    settings_row.in_app_notifications_enabled = True
    settings_row.external_notifications_enabled = False
    settings_row.updated_at = now_utc()
    for defn in RADAR_RULE_DEFAULTS:
        rec = rules[defn.rule_key]
        rec.is_enabled = True
        rec.threshold_value = defn.threshold_value
        rec.threshold_unit = defn.threshold_unit
        rec.evaluation_period_days = defn.evaluation_period_days
        rec.priority = defn.priority
        rec.min_observations = defn.min_observations
        rec.notify_in_app = defn.notify_in_app
        rec.notify_external = defn.notify_external
        rec.repeat_interval_hours = defn.repeat_interval_hours
        rec.cooldown_hours = defn.cooldown_hours
        rec.respect_rest_days = defn.respect_rest_days
        rec.applicable_grades = None
        rec.applicable_track_ids = None
        rec.excluded_student_ids = None
        rec.updated_by_id = actor.id
        rec.updated_at = now_utc()
    db.query(RadarRuleOverride).delete(synchronize_session=False)
    _record_audit(db, actor, "RADAR_RESET_ALL", "settings", "1", ip_address=ip_address)
    db.commit()


def create_radar_override(
    db: Session,
    actor: User,
    *,
    rule_key: str,
    scope_type: str,
    student_id: Optional[uuid.UUID] = None,
    grade: Optional[str] = None,
    academic_track_id: Optional[uuid.UUID] = None,
    is_enabled: Optional[bool] = None,
    threshold_value: Optional[float] = None,
    evaluation_period_days: Optional[int] = None,
    priority: Optional[str] = None,
    min_observations: Optional[int] = None,
    cooldown_hours: Optional[int] = None,
    respect_rest_days: Optional[bool] = None,
    note: Optional[str] = None,
    ip_address: Optional[str] = None,
) -> RadarRuleOverride:
    if not user_has_permission(db, actor, "radar.manage_rules"):
        raise RadarPermissionError("Permission denied.")
    if rule_key not in RADAR_RULE_DEFS_BY_KEY:
        raise RadarNotFoundError(f"Unknown radar rule: {rule_key}")
    if scope_type not in ("student", "group"):
        raise RadarValidationError("Invalid override scope type.")
    if scope_type == "student" and student_id is None:
        raise RadarValidationError("Student must be selected for a student override.")
    if scope_type == "group" and not (grade or academic_track_id):
        raise RadarValidationError("Select a grade and/or track for a group override.")
    if priority is not None and priority not in VALID_PRIORITIES:
        raise RadarValidationError("Invalid priority level.")

    ov = RadarRuleOverride(
        rule_key=rule_key,
        scope_type=scope_type,
        student_id=student_id if scope_type == "student" else None,
        grade=(grade or "").strip() or None if scope_type == "group" else None,
        academic_track_id=academic_track_id if scope_type == "group" else None,
        is_enabled=is_enabled,
        threshold_value=threshold_value,
        evaluation_period_days=evaluation_period_days,
        priority=priority,
        min_observations=min_observations,
        cooldown_hours=cooldown_hours,
        respect_rest_days=respect_rest_days,
        note=(note or "").strip()[:255] or None,
        created_by_id=actor.id,
    )
    db.add(ov)
    db.flush()
    _record_audit(
        db,
        actor,
        "RADAR_OVERRIDE_CREATED",
        "override",
        str(ov.id),
        {"rule_key": rule_key, "scope_type": scope_type, "threshold_value": threshold_value, "is_enabled": is_enabled},
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(ov)
    return ov


def delete_radar_override(
    db: Session,
    actor: User,
    override_id: uuid.UUID,
    *,
    ip_address: Optional[str] = None,
) -> None:
    if not user_has_permission(db, actor, "radar.manage_rules"):
        raise RadarPermissionError("Permission denied.")
    ov = db.get(RadarRuleOverride, override_id)
    if ov is None:
        raise RadarNotFoundError("Override not found.")
    _record_audit(db, actor, "RADAR_OVERRIDE_DELETED", "override", str(override_id), {"rule_key": ov.rule_key}, ip_address=ip_address)
    db.delete(ov)
    db.commit()


def create_student_absence(
    db: Session,
    actor: User,
    *,
    student_id: uuid.UUID,
    start_date: date,
    end_date: date,
    reason: Optional[str] = None,
    ip_address: Optional[str] = None,
) -> RadarStudentAbsence:
    if not user_has_permission(db, actor, "radar.manage_rules"):
        raise RadarPermissionError("Permission denied.")
    if end_date < start_date:
        raise RadarValidationError("End date must be on or after start date.")
    student = db.get(User, student_id)
    if student is None or student.role != UserRole.STUDENT:
        raise RadarNotFoundError("Student not found.")
    ab = RadarStudentAbsence(
        student_id=student_id,
        start_date=start_date,
        end_date=end_date,
        reason=(reason or "").strip()[:255] or None,
        created_by_id=actor.id,
    )
    db.add(ab)
    db.flush()
    _record_audit(
        db,
        actor,
        "RADAR_ABSENCE_CREATED",
        "absence",
        str(ab.id),
        {"student_id": str(student_id), "start_date": start_date.isoformat(), "end_date": end_date.isoformat()},
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(ab)
    return ab


def delete_student_absence(
    db: Session,
    actor: User,
    absence_id: uuid.UUID,
    *,
    ip_address: Optional[str] = None,
) -> None:
    if not user_has_permission(db, actor, "radar.manage_rules"):
        raise RadarPermissionError("Permission denied.")
    ab = db.get(RadarStudentAbsence, absence_id)
    if ab is None:
        raise RadarNotFoundError("Absence record not found.")
    _record_audit(db, actor, "RADAR_ABSENCE_DELETED", "absence", str(absence_id), ip_address=ip_address)
    db.delete(ab)
    db.commit()


# ---------------------------------------------------------------------------
# Advisor Actions (RBAC & student-scope enforced)
# ---------------------------------------------------------------------------

def get_alert_for_user(db: Session, actor: User, alert_id: uuid.UUID, *, action: str = "radar.view") -> RadarAlert:
    if not user_has_permission(db, actor, "radar.view"):
        raise RadarPermissionError("Permission denied.")
    alert = (
        db.query(RadarAlert)
        .options(
            joinedload(RadarAlert.student).joinedload(User.academic_track),
            joinedload(RadarAlert.subject),
            joinedload(RadarAlert.assigned_staff),
            joinedload(RadarAlert.resolved_by),
            joinedload(RadarAlert.followups).joinedload(RadarFollowup.author),
        )
        .filter(RadarAlert.id == alert_id)
        .first()
    )
    if alert is None:
        raise RadarNotFoundError("Alert not found.")
    if not can_access_student(db, actor, alert.student_id, permission_key="radar.view") or (
        action != "radar.view" and not can_access_student(db, actor, alert.student_id, permission_key=action)
    ):
        raise RadarPermissionError("You do not have access to this student.")
    return alert


def update_alert_status(
    db: Session,
    actor: User,
    alert_id: uuid.UUID,
    *,
    new_status: str,
    note: Optional[str] = None,
    ip_address: Optional[str] = None,
) -> RadarAlert:
    if not user_has_permission(db, actor, "radar.resolve"):
        raise RadarPermissionError("Permission denied.")
    allowed = ("open", "reviewed", "resolved", "dismissed")
    if new_status not in allowed:
        raise RadarValidationError("Invalid status transition.")
    alert = get_alert_for_user(db, actor, alert_id, action="radar.resolve")
    cur_now = now_utc()
    old_status = alert.status
    alert.status = new_status
    if new_status in ("resolved", "dismissed"):
        alert.resolved_at = cur_now
        alert.resolved_by_id = actor.id
        alert.resolution_note = (note or "").strip()[:400] or None
        alert.snoozed_until = None
    elif new_status == "open":
        alert.resolved_at = None
        alert.resolved_by_id = None
        alert.snoozed_until = None
    alert.updated_at = cur_now

    if note and note.strip():
        db.add(
            RadarFollowup(
                alert_id=alert.id,
                student_id=alert.student_id,
                author_id=actor.id,
                action_type=f"status_{new_status}",
                note=note.strip()[:2000],
            )
        )
    _record_audit(
        db,
        actor,
        "RADAR_ALERT_STATUS_UPDATED",
        "alert",
        str(alert.id),
        {"from": old_status, "to": new_status},
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(alert)
    return alert


def snooze_alert(
    db: Session,
    actor: User,
    alert_id: uuid.UUID,
    *,
    hours: int,
    note: Optional[str] = None,
    ip_address: Optional[str] = None,
) -> RadarAlert:
    if not user_has_permission(db, actor, "radar.resolve"):
        raise RadarPermissionError("Permission denied.")
    safe_hours = max(1, min(24 * 60, int(hours)))
    alert = get_alert_for_user(db, actor, alert_id, action="radar.resolve")
    cur_now = now_utc()
    alert.status = RadarAlertStatus.SNOOZED.value
    alert.snoozed_until = cur_now + timedelta(hours=safe_hours)
    alert.updated_at = cur_now
    if note and note.strip():
        db.add(
            RadarFollowup(
                alert_id=alert.id,
                student_id=alert.student_id,
                author_id=actor.id,
                action_type="snoozed",
                note=note.strip()[:2000],
            )
        )
    _record_audit(
        db,
        actor,
        "RADAR_ALERT_SNOOZED",
        "alert",
        str(alert.id),
        {"hours": safe_hours, "snoozed_until": alert.snoozed_until.isoformat()},
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(alert)
    return alert


def assign_alert_followup(
    db: Session,
    actor: User,
    alert_id: uuid.UUID,
    *,
    assigned_staff_id: Optional[uuid.UUID],
    followup_due_at: Optional[datetime] = None,
    ip_address: Optional[str] = None,
) -> RadarAlert:
    if not user_has_permission(db, actor, "radar.followups"):
        raise RadarPermissionError("Permission denied.")
    alert = get_alert_for_user(db, actor, alert_id, action="radar.followups")
    if assigned_staff_id is not None:
        staff = db.get(User, assigned_staff_id)
        if staff is None or staff.role != UserRole.TUTOR or not staff.is_active:
            raise RadarValidationError("Invalid advisor account.")
        if not (staff.is_owner or user_has_permission(db, staff, "radar.view")):
            raise RadarValidationError("Assigned staff member does not have Radar access.")
    alert.assigned_staff_id = assigned_staff_id
    alert.followup_due_at = _as_utc(followup_due_at) if followup_due_at else None
    alert.updated_at = now_utc()
    _record_audit(
        db,
        actor,
        "RADAR_ALERT_ASSIGNED",
        "alert",
        str(alert.id),
        {
            "assigned_staff_id": str(assigned_staff_id) if assigned_staff_id else None,
            "followup_due_at": alert.followup_due_at.isoformat() if alert.followup_due_at else None,
        },
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(alert)
    return alert


def add_followup_note(
    db: Session,
    actor: User,
    alert_id: uuid.UUID,
    *,
    note: str,
    reminder_at: Optional[datetime] = None,
    ip_address: Optional[str] = None,
) -> RadarFollowup:
    if not user_has_permission(db, actor, "radar.followups"):
        raise RadarPermissionError("Permission denied.")
    clean_note = (note or "").strip()
    if not clean_note:
        raise RadarValidationError("Follow-up note cannot be empty.")
    alert = get_alert_for_user(db, actor, alert_id, action="radar.followups")
    fu = RadarFollowup(
        alert_id=alert.id,
        student_id=alert.student_id,
        author_id=actor.id,
        action_type="reminder" if reminder_at else "note",
        note=clean_note[:2000],
        reminder_at=_as_utc(reminder_at) if reminder_at else None,
        is_reminder_done=False,
    )
    db.add(fu)
    if reminder_at and alert.followup_due_at is None:
        alert.followup_due_at = _as_utc(reminder_at)
    db.flush()
    _record_audit(
        db,
        actor,
        "RADAR_FOLLOWUP_ADDED",
        "followup",
        str(fu.id),
        {"alert_id": str(alert.id), "has_reminder": reminder_at is not None},
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(fu)
    return fu


def complete_followup_reminder(
    db: Session,
    actor: User,
    followup_id: uuid.UUID,
    *,
    ip_address: Optional[str] = None,
) -> RadarFollowup:
    if not user_has_permission(db, actor, "radar.followups"):
        raise RadarPermissionError("Permission denied.")
    fu = db.get(RadarFollowup, followup_id)
    if fu is None:
        raise RadarNotFoundError("Follow-up reminder not found.")
    if not can_access_student(db, actor, fu.student_id, permission_key="radar.followups"):
        raise RadarPermissionError("You do not have access to this student.")
    fu.is_reminder_done = True
    _record_audit(db, actor, "RADAR_REMINDER_COMPLETED", "followup", str(fu.id), ip_address=ip_address)
    db.commit()
    db.refresh(fu)
    return fu


# ---------------------------------------------------------------------------
# Scoped Dashboard, List, Daily Briefing & History Queries
# ---------------------------------------------------------------------------

def get_radar_dashboard_summary(db: Session, actor: User) -> Dict[str, Any]:
    ensure_radar_defaults(db, commit=True)
    accessible = get_accessible_student_ids(db, actor, permission_key="radar.view")
    if accessible is not None and len(accessible) == 0:
        return {
            "immediate_attention": 0,
            "important_warnings": 0,
            "upcoming_reminders": 0,
            "positive_achievements": 0,
            "newly_detected_24h": 0,
            "overdue_followups": 0,
            "improved_7d": 0,
            "total_active": 0,
            "last_evaluated_at": None,
        }

    cur_now = now_utc()
    cutoff_24h = cur_now - timedelta(hours=24)
    cutoff_7d = cur_now - timedelta(days=7)

    base = db.query(RadarAlert)
    if accessible is not None:
        base = base.filter(RadarAlert.student_id.in_(accessible))

    active_q = base.filter(RadarAlert.status.in_((RadarAlertStatus.OPEN.value, RadarAlertStatus.REVIEWED.value)))
    immediate = int(active_q.filter(RadarAlert.category == RadarCategory.ATTENTION.value).count() or 0)
    warnings = int(active_q.filter(RadarAlert.category == RadarCategory.WARNING.value).count() or 0)
    reminders = int(active_q.filter(RadarAlert.category == RadarCategory.REMINDER.value).count() or 0)
    positive = int(active_q.filter(RadarAlert.category == RadarCategory.POSITIVE.value).count() or 0)
    newly_24h = int(active_q.filter(RadarAlert.first_detected_at >= cutoff_24h).count() or 0)
    overdue_fu = int(
        active_q.filter(
            RadarAlert.followup_due_at.is_not(None),
            RadarAlert.followup_due_at < cur_now,
        ).count()
        or 0
    )
    improved_7d = int(
        base.filter(
            RadarAlert.status == RadarAlertStatus.AUTO_RESOLVED.value,
            RadarAlert.is_improved_resolution.is_(True),
            RadarAlert.resolved_at.is_not(None),
            RadarAlert.resolved_at >= cutoff_7d,
        ).count()
        or 0
    )
    settings_row = db.get(RadarSettings, 1)
    return {
        "immediate_attention": immediate,
        "important_warnings": warnings,
        "upcoming_reminders": reminders,
        "positive_achievements": positive,
        "newly_detected_24h": newly_24h,
        "overdue_followups": overdue_fu,
        "improved_7d": improved_7d,
        "total_active": immediate + warnings + reminders,
        "last_evaluated_at": settings_row.last_evaluated_at if settings_row else None,
    }


def list_radar_alerts(
    db: Session,
    actor: User,
    *,
    tab: str = "all",
    search: str = "",
    grade: str = "",
    advisor_id: Optional[uuid.UUID] = None,
    subject_id: Optional[uuid.UUID] = None,
    category: str = "",
    priority: str = "",
    status_filter: str = "active",
    sort: str = "priority",
    page: int = 1,
    per_page: int = 20,
) -> Dict[str, Any]:
    accessible = get_accessible_student_ids(db, actor, permission_key="radar.view")
    safe_page = max(1, int(page or 1))
    safe_per_page = max(5, min(100, int(per_page or 20)))

    if accessible is not None and len(accessible) == 0:
        return {"items": [], "total": 0, "page": 1, "per_page": safe_per_page, "total_pages": 1}

    query = (
        db.query(RadarAlert)
        .join(User, User.id == RadarAlert.student_id)
        .options(
            joinedload(RadarAlert.student).joinedload(User.academic_track),
            joinedload(RadarAlert.subject),
            joinedload(RadarAlert.assigned_staff),
        )
    )
    if accessible is not None:
        query = query.filter(RadarAlert.student_id.in_(accessible))

    cur_now = now_utc()
    if tab == "attention":
        query = query.filter(RadarAlert.category == "attention", RadarAlert.status.in_(ACTIVE_ALERT_STATUSES))
    elif tab == "warnings":
        query = query.filter(RadarAlert.category == "warning", RadarAlert.status.in_(ACTIVE_ALERT_STATUSES))
    elif tab == "reminders":
        query = query.filter(RadarAlert.category == "reminder", RadarAlert.status.in_(ACTIVE_ALERT_STATUSES))
    elif tab == "positive":
        query = query.filter(RadarAlert.category == "positive", RadarAlert.status.in_(ACTIVE_ALERT_STATUSES))
    elif tab == "new":
        query = query.filter(
            RadarAlert.first_detected_at >= cur_now - timedelta(hours=24),
            RadarAlert.status.in_(ACTIVE_ALERT_STATUSES),
        )
    elif tab == "overdue":
        query = query.filter(
            RadarAlert.status.in_(ACTIVE_ALERT_STATUSES),
            RadarAlert.followup_due_at.is_not(None),
            RadarAlert.followup_due_at < cur_now,
        )
    elif tab == "improved":
        query = query.filter(
            RadarAlert.status == RadarAlertStatus.AUTO_RESOLVED.value,
            RadarAlert.is_improved_resolution.is_(True),
        )
    else:
        if status_filter == "active":
            query = query.filter(RadarAlert.status.in_(ACTIVE_ALERT_STATUSES))
        elif status_filter in ("open", "reviewed", "snoozed", "resolved", "auto_resolved", "dismissed"):
            query = query.filter(RadarAlert.status == status_filter)

    clean_search = (search or "").strip()
    if clean_search:
        pat = f"%{clean_search}%"
        query = query.filter(
            or_(
                User.full_name.ilike(pat),
                User.username.ilike(pat),
                RadarAlert.reason_fa.ilike(pat),
                RadarAlert.reason_en.ilike(pat),
            )
        )
    if grade and grade.strip():
        query = query.filter(User.grade == grade.strip())
    if advisor_id is not None:
        query = query.filter(RadarAlert.assigned_staff_id == advisor_id)
    if subject_id is not None:
        query = query.filter(RadarAlert.subject_id == subject_id)
    if category in VALID_CATEGORIES:
        query = query.filter(RadarAlert.category == category)
    if priority in VALID_PRIORITIES:
        query = query.filter(RadarAlert.priority == priority)

    total = int(query.count() or 0)
    total_pages = max(1, (total + safe_per_page - 1) // safe_per_page)
    safe_page = min(safe_page, total_pages)

    if sort == "newest":
        query = query.order_by(RadarAlert.first_detected_at.desc())
    elif sort == "student":
        query = query.order_by(User.full_name.asc(), RadarAlert.last_detected_at.desc())
    elif sort == "due":
        query = query.order_by(RadarAlert.followup_due_at.asc().nullslast(), RadarAlert.last_detected_at.desc())
    else:
        # Priority order done cleanly in Python for consistent cross-DB behavior
        all_rows = query.order_by(RadarAlert.last_detected_at.desc()).all()
        all_rows.sort(key=lambda a: (PRIORITY_RANK.get(a.priority, 9), -(_as_utc(a.last_detected_at).timestamp() if a.last_detected_at else 0)))
        start = (safe_page - 1) * safe_per_page
        return {
            "items": all_rows[start : start + safe_per_page],
            "total": total,
            "page": safe_page,
            "per_page": safe_per_page,
            "total_pages": total_pages,
        }

    items = query.offset((safe_page - 1) * safe_per_page).limit(safe_per_page).all()
    return {
        "items": items,
        "total": total,
        "page": safe_page,
        "per_page": safe_per_page,
        "total_pages": total_pages,
    }


def get_daily_briefing(
    db: Session,
    actor: User,
    *,
    target_date: Optional[date] = None,
) -> Dict[str, Any]:
    ensure_radar_defaults(db, commit=True)
    cur_now = now_utc()
    today = target_date or to_local(cur_now).date()
    accessible = get_accessible_student_ids(db, actor, permission_key="radar.view")

    if accessible is not None and len(accessible) == 0:
        return {
            "date": today,
            "attention_today": [],
            "new_concerns": [],
            "recurring_concerns": [],
            "expiring_plans": [],
            "overdue_followups": [],
            "improved_students": [],
        }

    base = db.query(RadarAlert).options(joinedload(RadarAlert.student), joinedload(RadarAlert.assigned_staff))
    if accessible is not None:
        base = base.filter(RadarAlert.student_id.in_(accessible))

    active = (
        base.filter(RadarAlert.status.in_((RadarAlertStatus.OPEN.value, RadarAlertStatus.REVIEWED.value)))
        .order_by(RadarAlert.last_detected_at.desc())
        .all()
    )
    cutoff_24h = cur_now - timedelta(hours=24)
    cutoff_7d = cur_now - timedelta(days=7)

    attention_today = [a for a in active if a.category == "attention" or a.priority in ("critical", "high")]
    attention_today.sort(key=lambda a: PRIORITY_RANK.get(a.priority, 9))
    new_concerns = [a for a in active if a.category != "positive" and (_as_utc(a.first_detected_at) or cur_now) >= cutoff_24h]
    recurring_concerns = [a for a in active if a.category != "positive" and int(a.occurrence_count or 1) >= 2 and (_as_utc(a.first_detected_at) or cur_now) < cutoff_24h]
    expiring_plans = [a for a in active if a.rule_key in ("plan_expiring_soon", "no_active_plan")]
    overdue_followups = [
        a for a in active if a.followup_due_at is not None and (_as_utc(a.followup_due_at) or cur_now) < cur_now
    ]
    improved_students = (
        base.filter(
            RadarAlert.status == RadarAlertStatus.AUTO_RESOLVED.value,
            RadarAlert.is_improved_resolution.is_(True),
            RadarAlert.resolved_at.is_not(None),
            RadarAlert.resolved_at >= cutoff_7d,
        )
        .order_by(RadarAlert.resolved_at.desc())
        .limit(20)
        .all()
    )
    return {
        "date": today,
        "attention_today": attention_today[:20],
        "new_concerns": new_concerns[:20],
        "recurring_concerns": recurring_concerns[:20],
        "expiring_plans": expiring_plans[:20],
        "overdue_followups": overdue_followups[:20],
        "improved_students": improved_students,
    }


def list_radar_history_and_audit(
    db: Session,
    actor: User,
    *,
    student_id: Optional[uuid.UUID] = None,
    page: int = 1,
    per_page: int = 25,
) -> Dict[str, Any]:
    if not user_has_permission(db, actor, "radar.history"):
        raise RadarPermissionError("Permission denied.")
    accessible = get_accessible_student_ids(db, actor, permission_key="radar.history")
    if student_id is not None and not can_access_student(db, actor, student_id, permission_key="radar.history"):
        raise RadarPermissionError("You do not have access to this student.")

    safe_page = max(1, int(page or 1))
    safe_per_page = max(5, min(100, int(per_page or 25)))

    alert_q = (
        db.query(RadarAlert)
        .options(joinedload(RadarAlert.student), joinedload(RadarAlert.resolved_by))
        .filter(
            RadarAlert.status.in_(
                (
                    RadarAlertStatus.RESOLVED.value,
                    RadarAlertStatus.AUTO_RESOLVED.value,
                    RadarAlertStatus.DISMISSED.value,
                )
            )
        )
    )
    if accessible is not None:
        alert_q = alert_q.filter(RadarAlert.student_id.in_(accessible))
    if student_id is not None:
        alert_q = alert_q.filter(RadarAlert.student_id == student_id)

    total = int(alert_q.count() or 0)
    total_pages = max(1, (total + safe_per_page - 1) // safe_per_page)
    safe_page = min(safe_page, total_pages)
    alerts = (
        alert_q.order_by(RadarAlert.resolved_at.desc().nullslast(), RadarAlert.updated_at.desc())
        .offset((safe_page - 1) * safe_per_page)
        .limit(safe_per_page)
        .all()
    )

    followups_q = (
        db.query(RadarFollowup)
        .options(joinedload(RadarFollowup.student), joinedload(RadarFollowup.author))
        .order_by(RadarFollowup.created_at.desc())
    )
    if accessible is not None:
        followups_q = followups_q.filter(RadarFollowup.student_id.in_(accessible))
    if student_id is not None:
        followups_q = followups_q.filter(RadarFollowup.student_id == student_id)
    followups = followups_q.limit(30).all()

    audits: List[RadarAuditLog] = []
    if actor.is_owner or user_has_permission(db, actor, "radar.manage_rules") or user_has_permission(db, actor, "audit.view"):
        audits = (
            db.query(RadarAuditLog)
            .options(joinedload(RadarAuditLog.actor))
            .order_by(RadarAuditLog.created_at.desc())
            .limit(40)
            .all()
        )

    return {
        "alerts": alerts,
        "followups": followups,
        "audits": audits,
        "total": total,
        "page": safe_page,
        "total_pages": total_pages,
    }


def run_radar_scheduler_tick(db: Session, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Multi-worker safe periodic tick for evaluation and daily briefing notifications."""
    settings_row, _ = ensure_radar_defaults(db, commit=True)
    if not settings_row.radar_enabled:
        return {"ran_evaluation": False, "ran_briefing": False}

    cur_now = _as_utc(now) or now_utc()
    interval_cutoff = cur_now - timedelta(minutes=max(5, int(settings_row.evaluation_interval_minutes)))
    result: Dict[str, Any] = {"ran_evaluation": False, "ran_briefing": False}

    # Atomic claim for evaluation across concurrent workers
    claim = db.execute(
        update(RadarSettings)
        .where(
            RadarSettings.id == 1,
            or_(
                RadarSettings.last_evaluated_at.is_(None),
                RadarSettings.last_evaluated_at <= interval_cutoff,
            ),
        )
        .values(last_evaluated_at=cur_now, updated_at=cur_now)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    if claim.rowcount and claim.rowcount > 0:
        stats = run_radar_evaluation(db, now=cur_now, dispatch_notifications=True)
        result["ran_evaluation"] = True
        result["stats"] = stats

    # Atomic claim for daily briefing once per local day after briefing_hour_local
    local_now = to_local(cur_now)
    if settings_row.daily_briefing_enabled and local_now.hour >= int(settings_row.briefing_hour_local):
        today_loc = local_now.date()
        brief_claim = db.execute(
            update(RadarSettings)
            .where(
                RadarSettings.id == 1,
                or_(
                    RadarSettings.last_briefing_date_local.is_(None),
                    RadarSettings.last_briefing_date_local < today_loc,
                ),
            )
            .values(last_briefing_date_local=today_loc, updated_at=cur_now)
            .execution_options(synchronize_session=False)
        )
        db.commit()
        if brief_claim.rowcount and brief_claim.rowcount > 0:
            db.refresh(settings_row)
            result["ran_briefing"] = True
            _dispatch_daily_briefing_notifications(db, settings_row, today_loc)

    return result


def _dispatch_daily_briefing_notifications(
    db: Session,
    settings_row: RadarSettings,
    today_loc: date,
) -> None:
    if not settings_row.in_app_notifications_enabled and not settings_row.external_notifications_enabled:
        return
    staff = (
        db.query(User)
        .filter(User.role == UserRole.TUTOR, User.is_active.is_(True))
        .all()
    )
    for member in staff:
        if not (member.is_owner or user_has_permission(db, member, "radar.view")):
            continue
        summary = get_radar_dashboard_summary(db, member)
        if summary["immediate_attention"] == 0 and summary["important_warnings"] == 0 and summary["overdue_followups"] == 0:
            continue
        body_fa = (
            f"نیاز به توجه: {summary['immediate_attention']} | "
            f"هشدار: {summary['important_warnings']} | "
            f"پیگیری معوق: {summary['overdue_followups']} | "
            f"بهبودیافته: {summary['improved_7d']}"
        )
        if settings_row.in_app_notifications_enabled:
            create_in_app_notification(
                db,
                user_id=member.id,
                category="radar",
                event_type="radar_daily_briefing",
                title="گزارش روزانه رادار هوشمند دانش‌آموزان",
                body=body_fa,
                link_url="/tutor/radar/briefing",
                commit=False,
            )
        if settings_row.external_notifications_enabled:
            _safe_send_radar_telegram(
                db,
                user=member,
                event_type="radar_daily_briefing",
                idempotency_key=f"radar_briefing:{today_loc.isoformat()}:{member.id}",
                title_fa="گزارش روزانه رادار هوشمند دانش‌آموزان",
                summary_fa=body_fa,
                target_path="/tutor/radar/briefing",
            )
    db.commit()

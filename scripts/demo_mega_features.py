"""Mega demo generators for newer domains: Teachers/Q&A, Smart Radar, Billing, Exam Analysis, Comparison & Bugs."""
from __future__ import annotations

import random
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.timezone import today_local
from app.models.billing import (
    BillingSettings,
    IncomingPaymentSms,
    Invoice,
    InvoiceStatus,
    PaymentMethod,
    SmsTransactionType,
)
from app.models.bug_report import (
    BugAuditLog,
    BugReport,
    BugReportComment,
    BugReportStatus,
    BugSeverity,
    ErrorGroup,
    ErrorGroupStatus,
    ErrorOccurrence,
    ErrorSource,
)
from app.models.comparison import SavedComparisonGroup
from app.models.exam import StudentExamResult, StudentExamSubjectResult
from app.models.exam_analysis import ExamQuestionAnalysis
from app.models.practice_exam import PracticeExamQuestion, StudentPracticeAnswer, StudentPracticeAttempt
from app.models.qa import (
    InAppNotification,
    QaAnswerTemplate,
    QaAuditLog,
    QaBookmark,
    QaMessage,
    QaQuestion,
    QaQuestionStatus,
    QaSettings,
    TeacherProfile,
    TeacherStudentScopeMode,
    TeacherSubjectAssignment,
)
from app.models.radar import (
    RadarAlert,
    RadarAlertStatus,
    RadarAuditLog,
    RadarCategory,
    RadarFollowup,
    RadarPriority,
    RadarRuleOverride,
    RadarStudentAbsence,
)
from app.models.user import User
from app.models.workspace_ux import CommandPaletteItem
from app.services.bug_reporting_service import get_or_create_bug_settings
from app.services.radar_service import ensure_radar_defaults
from app.services.student_comparison_service import get_or_create_comparison_settings
from scripts.demo_mega_common import (
    DEMO_TAG_MARKER,
    DEMO_TITLE_PREFIX,
    MegaStats,
    ScaleConfig,
    batched_insert,
    deterministic_uuid,
)
from scripts.demo_mega_curriculum import ResourceCatalog, StudentProfile
from scripts.demo_mega_org import OrgDemoContext


def generate_teachers_and_qa(
    db: Session,
    scale: ScaleConfig,
    rng: random.Random,
    stats: MegaStats,
    org_ctx: OrgDemoContext,
    profiles: list[StudentProfile],
    catalog: ResourceCatalog,
) -> None:
    """Create TeacherProfiles, subject assignments, templates, Q&A threads, bookmarks & notifications."""
    now = datetime.now(timezone.utc)
    if db.get(QaSettings, 1) is None:
        db.add(
            QaSettings(
                id=1,
                qa_enabled=True,
                daily_question_limit_per_student=5,
                max_open_questions_per_student=5,
                max_attachment_size_mb=10,
                allowed_attachment_types=["image", "pdf", "voice"],
                auto_assignment_enabled=True,
                expected_response_hours=24,
                allow_student_reopen=True,
                reopen_window_days=7,
                ratings_enabled=True,
                disabled_subject_ids=[],
            )
        )
        db.flush()

    def _sid(name: str) -> uuid.UUID | None:
        s = catalog.subjects_by_name.get(name)
        return s.id if s else None

    teacher_specs = [
        ("teacher_global", "دبیر عمومی فیزیک و شیمی (همه تیم‌ها)", TeacherStudentScopeMode.ALL_ELIGIBLE.value, 25, ["فیزیک", "شیمی"]),
        ("tch_bio", "دبیر تخصصی زیست تیم تجربی", TeacherStudentScopeMode.ALL_ELIGIBLE.value, 20, ["زیستشناسی"]),
        ("tch_math", "دبیر تخصصی ریاضی و هندسه تیم ریاضی", TeacherStudentScopeMode.ALL_ELIGIBLE.value, 20, ["حسابان", "هندسه", "آمار و احتمال و گسسته", "ریاضی"]),
        ("tch_hum", "دبیر تخصصی گروه علوم انسانی", TeacherStudentScopeMode.ALL_ELIGIBLE.value, 18, ["علوم و فنون ادبی", "فلسفه و منطق", "عربی تخصصی", "جامعه‌شناسی و روان‌شناسی", "ریاضی و آمار انسانی", "اقتصاد و تاریخ"]),
        ("tch_shared_phys", "دبیر مشترک فیزیک (مالک + تجربی + ریاضی)", TeacherStudentScopeMode.ASSIGNED_ONLY.value, 16, ["فیزیک"]),
    ]

    t_prof_rows: list[dict[str, Any]] = []
    t_subj_rows: list[dict[str, Any]] = []
    tpl_rows: list[dict[str, Any]] = []

    teacher_by_subj_and_team: dict[tuple[str, str], list[User]] = {}
    for tkey, bio, scope_mode, cap, subj_names in teacher_specs:
        t_user = org_ctx.teachers_by_key.get(tkey)
        if t_user is None:
            continue
        t_prof_rows.append(
            {
                "user_id": t_user.id,
                "bio": f"{bio} {DEMO_TAG_MARKER}",
                "avatar_path": None,
                "avatar_mime": None,
                "student_scope_mode": scope_mode,
                "is_available": True,
                "daily_capacity": cap,
                "created_at": now - timedelta(days=250),
                "updated_at": now - timedelta(days=10),
            }
        )
        for sname in subj_names:
            sid = _sid(sname)
            if sid is None:
                continue
            t_subj_rows.append(
                {
                    "id": deterministic_uuid(rng),
                    "teacher_user_id": t_user.id,
                    "subject_id": sid,
                    "allowed_grades": None,
                    "allowed_track_ids": None,
                    "is_active": True,
                    "created_at": now - timedelta(days=240),
                    "updated_at": now - timedelta(days=10),
                }
            )
            tpl_rows.append(
                {
                    "id": deterministic_uuid(rng),
                    "teacher_user_id": t_user.id,
                    "subject_id": sid,
                    "title": f"راهنمای سریع حل {sname}",
                    "content": f"برای حل این تیپ سوال در درس {sname} ابتدا داده‌های مسئله را دسته‌بندی کنید و سپس فرمول مرتبط را بنویسید. {DEMO_TAG_MARKER}",
                    "created_at": now - timedelta(days=120),
                    "updated_at": now - timedelta(days=10),
                }
            )
            # Track which advisor teams this teacher serves
            served_teams = {
                "teacher_global": ["owner", "adv_senior", "adv_math", "adv_hum", "adv_base10"],
                "tch_bio": ["adv_senior"],
                "tch_math": ["adv_math"],
                "tch_hum": ["adv_hum"],
                "tch_shared_phys": ["owner", "adv_senior", "adv_math"],
            }[tkey]
            for akey in served_teams:
                teacher_by_subj_and_team.setdefault((sname, akey), []).append(t_user)

    batched_insert(db, TeacherProfile, t_prof_rows, stats=stats)
    batched_insert(db, TeacherSubjectAssignment, t_subj_rows, stats=stats)
    batched_insert(db, QaAnswerTemplate, tpl_rows, stats=stats)
    db.flush()

    adv_id_to_key = {u.id: k for k, u in org_ctx.advisors_by_key.items()}
    non_empty = [sp for sp in profiles if sp.persona_tag != "mega_empty" and sp.user.is_active]
    if not non_empty:
        return

    q_titles = [
        "اشکال در تحلیل علامت مشتق دوم",
        "تفاوت فرایند هم‌دما و بی‌دررو در نمودار P-V",
        "روش سریع محاسبه مول در واکنش‌های چندمرحله‌ای",
        "نکته ترکیبی درباره تنظیم اسمزی و نفرون‌ها",
        "ابهام در تشخیص آرایه کنایه و استعاره",
        "سوال درباره تشابه مثلث‌ها در دایره",
        "روش حل تست‌های احتمال شرطی با نمودار درختی",
        "تفسیر گزاره‌های شرطی در منطق",
    ]
    statuses = [
        QaQuestionStatus.PENDING_ASSIGNMENT.value,
        QaQuestionStatus.NEW.value,
        QaQuestionStatus.IN_PROGRESS.value,
        QaQuestionStatus.WAITING_STUDENT.value,
        QaQuestionStatus.ANSWERED.value,
        QaQuestionStatus.RESOLVED.value,
        QaQuestionStatus.CLOSED.value,
    ]
    target_q_count = min(max(35, scale.total_students // 4), len(non_empty))
    sample_students = rng.sample(non_empty, k=target_q_count)

    q_rows: list[dict[str, Any]] = []
    msg_rows: list[dict[str, Any]] = []
    bm_rows: list[dict[str, Any]] = []
    audit_rows: list[dict[str, Any]] = []
    notif_rows: list[dict[str, Any]] = []

    for idx, sp in enumerate(sample_students):
        stu = sp.user
        adv = org_ctx.advisor_by_student_id.get(stu.id, org_ctx.owner)
        adv_key = adv_id_to_key.get(adv.id, "owner")
        eff_subjs = [catalog.subjects_by_id[sid] for sid in sp.effective_subject_ids if sid in catalog.subjects_by_id]
        subj = rng.choice(eff_subjs) if eff_subjs else next(iter(catalog.subjects_by_name.values()))
        candidates = teacher_by_subj_and_team.get((subj.name, adv_key), [])

        st = statuses[idx % len(statuses)]
        if st == QaQuestionStatus.PENDING_ASSIGNMENT.value or not candidates:
            assigned_teacher = None
            st = QaQuestionStatus.PENDING_ASSIGNMENT.value
        else:
            assigned_teacher = rng.choice(candidates)

        q_id = deterministic_uuid(rng)
        created_at = now - timedelta(days=rng.randint(1, 45), hours=rng.randint(0, 12))
        first_resp = (
            created_at + timedelta(hours=rng.randint(2, 18))
            if assigned_teacher and st in (QaQuestionStatus.IN_PROGRESS.value, QaQuestionStatus.WAITING_STUDENT.value, QaQuestionStatus.ANSWERED.value, QaQuestionStatus.RESOLVED.value, QaQuestionStatus.CLOSED.value)
            else None
        )
        resolved_at = (
            first_resp + timedelta(hours=rng.randint(4, 24))
            if first_resp and st in (QaQuestionStatus.RESOLVED.value, QaQuestionStatus.CLOSED.value)
            else None
        )
        closed_at = resolved_at + timedelta(hours=6) if resolved_at and st == QaQuestionStatus.CLOSED.value else None
        last_msg_at = closed_at or resolved_at or first_resp or created_at
        rating = rng.randint(3, 5) if st in (QaQuestionStatus.RESOLVED.value, QaQuestionStatus.CLOSED.value) and idx % 2 == 0 else None

        q_rows.append(
            {
                "id": q_id,
                "student_id": stu.id,
                "subject_id": subj.id,
                "assigned_teacher_id": assigned_teacher.id if assigned_teacher else None,
                "assignment_mode": "auto",
                "title": f"{DEMO_TITLE_PREFIX} {q_titles[idx % len(q_titles)]}",
                "status": st,
                "reference_type": None,
                "reference_assignment_id": None,
                "reference_book_id": None,
                "reference_chapter_id": None,
                "reference_practice_exam_id": None,
                "reference_question_number": rng.randint(5, 42),
                "reference_label_snapshot": f"{subj.name} - تست {rng.randint(5, 42)}",
                "student_unread_count": 1 if st == QaQuestionStatus.ANSWERED.value else 0,
                "teacher_unread_count": 1 if st == QaQuestionStatus.NEW.value else 0,
                "first_assigned_at": (created_at + timedelta(minutes=5)) if assigned_teacher else None,
                "first_response_at": first_resp,
                "last_message_at": last_msg_at,
                "resolved_at": resolved_at,
                "closed_at": closed_at,
                "overdue_notified_at": None,
                "reopened_count": 0,
                "rating": rating,
                "rating_comment": "پاسخ بسیار واضح و کامل بود." if rating else None,
                "rated_at": (resolved_at + timedelta(hours=2)) if rating and resolved_at else None,
                "version": 1,
                "created_at": created_at,
                "updated_at": last_msg_at,
            }
        )
        msg_rows.append(
            {
                "id": deterministic_uuid(rng),
                "question_id": q_id,
                "sender_id": stu.id,
                "sender_role_label": "student",
                "content": f"سلام استاد، در این قسمت از درس {subj.name} بین دو گزینه شک دارم، لطفاً راهنمایی بفرمایید.",
                "is_clarification_request": False,
                "is_hidden_by_moderation": False,
                "moderation_reason": None,
                "moderated_by_id": None,
                "moderated_at": None,
                "edited_at": None,
                "created_at": created_at,
            }
        )
        if first_resp and assigned_teacher:
            msg_rows.append(
                {
                    "id": deterministic_uuid(rng),
                    "question_id": q_id,
                    "sender_id": assigned_teacher.id,
                    "sender_role_label": "teacher",
                    "content": f"سلام، کلید حل این سوال توجه به شرط اولیه است؛ در درس {subj.name} این نکته معمولاً به شکل دام تستی می‌آید.",
                    "is_clarification_request": st == QaQuestionStatus.WAITING_STUDENT.value,
                    "is_hidden_by_moderation": False,
                    "moderation_reason": None,
                    "moderated_by_id": None,
                    "moderated_at": None,
                    "edited_at": None,
                    "created_at": first_resp,
                }
            )
            if idx % 5 == 0:
                bm_rows.append(
                    {
                        "user_id": assigned_teacher.id,
                        "question_id": q_id,
                        "note": "سوال پرتکرار برای مرور",
                        "created_at": first_resp,
                    }
                )
        if idx < 12:
            audit_rows.append(
                {
                    "id": deterministic_uuid(rng),
                    "question_id": q_id,
                    "actor_id": assigned_teacher.id if assigned_teacher else stu.id,
                    "action": "QUESTION_CREATED" if not assigned_teacher else "TEACHER_ASSIGNED",
                    "details": {"demo": True, "status": st},
                    "created_at": created_at,
                }
            )
        if assigned_teacher and st == QaQuestionStatus.NEW.value:
            notif_rows.append(
                {
                    "id": deterministic_uuid(rng),
                    "user_id": assigned_teacher.id,
                    "category": "qa",
                    "event_type": "qa_new_question",
                    "title": f"سوال جدید در {subj.name}",
                    "body": f"{stu.full_name} یک سوال جدید ثبت کرده است. {DEMO_TAG_MARKER}",
                    "link_url": f"/teacher/questions/{q_id}",
                    "is_read": False,
                    "read_at": None,
                    "created_at": created_at,
                }
            )
        elif st == QaQuestionStatus.ANSWERED.value:
            notif_rows.append(
                {
                    "id": deterministic_uuid(rng),
                    "user_id": stu.id,
                    "category": "qa",
                    "event_type": "qa_answered",
                    "title": f"پاسخ جدید برای سوال {subj.name}",
                    "body": f"دبیر پاسخ سوال شما را ارسال کرد. {DEMO_TAG_MARKER}",
                    "link_url": f"/student/qa/{q_id}",
                    "is_read": False,
                    "read_at": None,
                    "created_at": last_msg_at,
                }
            )

    batched_insert(db, QaQuestion, q_rows, stats=stats)
    batched_insert(db, QaMessage, msg_rows, stats=stats)
    batched_insert(db, QaBookmark, bm_rows, stats=stats)
    batched_insert(db, QaAuditLog, audit_rows, stats=stats)
    batched_insert(db, InAppNotification, notif_rows, stats=stats)
    db.flush()


def generate_smart_radar(
    db: Session,
    scale: ScaleConfig,
    rng: random.Random,
    stats: MegaStats,
    org_ctx: OrgDemoContext,
    profiles: list[StudentProfile],
) -> None:
    """Seed Radar defaults and realistic alerts, followups, absences, overrides & audit logs."""
    ensure_radar_defaults(db, commit=False)
    now = datetime.now(timezone.utc)
    today = today_local("Asia/Tehran")
    non_empty = [sp for sp in profiles if sp.persona_tag != "mega_empty"]
    if not non_empty:
        return

    alert_specs = [
        ("no_study_activity", RadarCategory.ATTENTION.value, RadarPriority.CRITICAL.value, 5.0, "۵ روز", 3.0, "days", "۵ روز فعالیت مطالعاتی ثبت نشده است", "No recorded study activity for 5 days"),
        ("low_completion", RadarCategory.WARNING.value, RadarPriority.HIGH.value, 42.0, "۴۲٪", 60.0, "percent", "درصد انجام تکالیف هفته اخیر ۴۲٪ بوده است", "Completion rate dropped to 42%"),
        ("critical_completion", RadarCategory.ATTENTION.value, RadarPriority.CRITICAL.value, 18.0, "۱۸٪", 30.0, "percent", "انجام بحرانی تکالیف (۱۸٪)", "Critical assignment completion (18%)"),
        ("declining_exam_scores", RadarCategory.WARNING.value, RadarPriority.HIGH.value, 11.5, "۱۱.۵٪ افت", 8.0, "percent", "روند نزولی تراز در ۲ آزمون اخیر", "Declining trend across recent 2 exams"),
        ("plan_expiring_soon", RadarCategory.REMINDER.value, RadarPriority.MEDIUM.value, 1.0, "۱ روز", 2.0, "days", "برنامه مطالعاتی جاری فردا به پایان می‌رسد", "Current study plan expires tomorrow"),
        ("overdue_assignments", RadarCategory.WARNING.value, RadarPriority.MEDIUM.value, 6.0, "۶ تکلیف", 4.0, "tasks", "۶ تکلیف عقب‌افتاده نیاز به پیگیری دارد", "6 overdue tasks need follow-up"),
        ("excellent_completion", RadarCategory.POSITIVE.value, RadarPriority.POSITIVE.value, 96.0, "۹۶٪", 90.0, "percent", "عملکرد فوق‌العاده در تکالیف هفته اخیر", "Excellent weekly completion (96%)"),
    ]
    all_statuses = [
        RadarAlertStatus.OPEN.value,
        RadarAlertStatus.OPEN.value,
        RadarAlertStatus.REVIEWED.value,
        RadarAlertStatus.SNOOZED.value,
        RadarAlertStatus.RESOLVED.value,
        RadarAlertStatus.AUTO_RESOLVED.value,
        RadarAlertStatus.DISMISSED.value,
    ]

    sample_n = min(max(30, scale.total_students // 3), len(non_empty))
    selected = rng.sample(non_empty, k=sample_n)

    alert_rows: list[dict[str, Any]] = []
    followup_rows: list[dict[str, Any]] = []
    absence_rows: list[dict[str, Any]] = []
    override_rows: list[dict[str, Any]] = []
    audit_rows: list[dict[str, Any]] = []

    for idx, sp in enumerate(selected):
        stu = sp.user
        adv = org_ctx.advisor_by_student_id.get(stu.id, org_ctx.owner)
        if sp.archetype == "top":
            rk, cat, pri, obs, obs_disp, thresh, unit, r_fa, r_en = alert_specs[-1]
        else:
            rk, cat, pri, obs, obs_disp, thresh, unit, r_fa, r_en = alert_specs[idx % (len(alert_specs) - 1)]

        st = all_statuses[idx % len(all_statuses)]
        a_id = deterministic_uuid(rng)
        detected = now - timedelta(days=rng.randint(0, 12), hours=rng.randint(1, 10))
        resolved_at = detected + timedelta(hours=rng.randint(6, 48)) if st in (RadarAlertStatus.RESOLVED.value, RadarAlertStatus.AUTO_RESOLVED.value, RadarAlertStatus.DISMISSED.value) else None

        alert_rows.append(
            {
                "id": a_id,
                "student_id": stu.id,
                "rule_key": rk,
                "dedup_key": f"demo:{rk}:{stu.id}:{idx}",
                "subject_id": None,
                "category": cat,
                "priority": pri,
                "status": st,
                "observed_value": obs,
                "observed_display": obs_disp,
                "threshold_value": thresh,
                "threshold_unit": unit,
                "reason_fa": f"{DEMO_TITLE_PREFIX} {r_fa}",
                "reason_en": f"{r_en} {DEMO_TAG_MARKER}",
                "evidence_json": {"demo": True, "sample_window_days": 7},
                "assigned_staff_id": adv.id,
                "followup_due_at": (now + timedelta(days=2)) if st in (RadarAlertStatus.OPEN.value, RadarAlertStatus.REVIEWED.value) else None,
                "snoozed_until": (now + timedelta(days=3)) if st == RadarAlertStatus.SNOOZED.value else None,
                "first_detected_at": detected,
                "last_detected_at": detected + timedelta(hours=4),
                "last_notified_at": detected,
                "occurrence_count": rng.randint(1, 3),
                "resolved_at": resolved_at,
                "resolved_by_id": adv.id if st == RadarAlertStatus.RESOLVED.value else None,
                "resolution_note": "پیگیری تلفنی انجام شد و برنامه اصلاح گردید." if st == RadarAlertStatus.RESOLVED.value else None,
                "is_improved_resolution": st == RadarAlertStatus.AUTO_RESOLVED.value,
                "created_at": detected,
                "updated_at": resolved_at or detected,
            }
        )
        if idx % 2 == 0:
            followup_rows.append(
                {
                    "id": deterministic_uuid(rng),
                    "alert_id": a_id,
                    "student_id": stu.id,
                    "author_id": adv.id,
                    "action_type": "call" if idx % 4 == 0 else "note",
                    "note": f"تماس/پیگیری با دانش‌آموز انجام شد؛ مقرر شد گزارش مطالعه تا فردا ارسال شود. {DEMO_TAG_MARKER}",
                    "reminder_at": now + timedelta(days=1) if idx % 4 == 0 else None,
                    "is_reminder_done": st == RadarAlertStatus.RESOLVED.value,
                    "created_at": detected + timedelta(hours=3),
                }
            )
        if idx < 6:
            absence_rows.append(
                {
                    "id": deterministic_uuid(rng),
                    "student_id": stu.id,
                    "start_date": today - timedelta(days=2),
                    "end_date": today + timedelta(days=3),
                    "reason": f"مسافرت خانوادگی / امتحانات مدرسه {DEMO_TAG_MARKER}",
                    "created_by_id": adv.id,
                    "created_at": now - timedelta(days=3),
                }
            )
        if idx < 4:
            override_rows.append(
                {
                    "id": deterministic_uuid(rng),
                    "rule_key": "low_completion",
                    "scope_type": "student",
                    "student_id": stu.id,
                    "grade": None,
                    "academic_track_id": None,
                    "is_enabled": True,
                    "threshold_value": 50.0,
                    "evaluation_period_days": 14,
                    "priority": "medium",
                    "min_observations": 2,
                    "cooldown_hours": 48,
                    "respect_rest_days": True,
                    "note": f"تنظیم اختصاصی دوره امتحانات {DEMO_TAG_MARKER}",
                    "created_by_id": adv.id,
                    "created_at": now - timedelta(days=10),
                    "updated_at": now - timedelta(days=10),
                }
            )

    audit_rows.append(
        {
            "id": deterministic_uuid(rng),
            "actor_id": org_ctx.owner.id,
            "action": "RADAR_DEMO_EVALUATED",
            "target_type": "system",
            "target_id": "radar",
            "details_json": {"alerts_created": len(alert_rows), "demo": True},
            "ip_address": "127.0.0.1",
            "created_at": now - timedelta(hours=1),
        }
    )

    batched_insert(db, RadarAlert, alert_rows, stats=stats)
    batched_insert(db, RadarFollowup, followup_rows, stats=stats)
    batched_insert(db, RadarStudentAbsence, absence_rows, stats=stats)
    batched_insert(db, RadarRuleOverride, override_rows, stats=stats)
    batched_insert(db, RadarAuditLog, audit_rows, stats=stats)
    db.flush()


def generate_billing_and_invoices(
    db: Session,
    scale: ScaleConfig,
    rng: random.Random,
    stats: MegaStats,
    org_ctx: OrgDemoContext,
    profiles: list[StudentProfile],
) -> None:
    """Generate billing settings (if missing), invoices & bank SMS records honoring all DB constraints."""
    if db.get(BillingSettings, 1) is None:
        db.add(BillingSettings(id=1))
        db.flush()

    now = datetime.now(timezone.utc)
    today = today_local("Asia/Tehran")
    non_empty = [sp for sp in profiles if sp.persona_tag != "mega_empty"]
    if not non_empty:
        return

    # Track already-used open payable_amounts to guarantee zero collision with real DB rows.
    used_open_payables: set[int] = {
        int(val)
        for val in db.execute(
            select(Invoice.payable_amount).where(
                Invoice.status.in_([InvoiceStatus.PENDING.value, InvoiceStatus.OVERDUE.value])
            )
        ).scalars().all()
    }

    def _next_unique_payable(base_amt: int) -> tuple[int, int]:
        for _ in range(200):
            off = rng.randint(101, 999)
            if off % 10 == 0:
                continue
            payable = (base_amt * 10) + off
            if payable not in used_open_payables:
                used_open_payables.add(payable)
                return off, payable
        return 0, base_amt

    invoice_rows: list[dict[str, Any]] = []
    sms_rows: list[dict[str, Any]] = []
    pair_updates: list[tuple[uuid.UUID, uuid.UUID]] = []

    target_students = non_empty[: min(len(non_empty), max(40, scale.total_students // 2))]
    for idx, sp in enumerate(target_students):
        stu = sp.user
        base_amt = rng.choice([500_000, 750_000, 900_000, 1_200_000])
        months_back = 2 if idx < 25 else 1
        for m_i in range(months_back):
            inv_id = deterministic_uuid(rng)
            start_d = today - timedelta(days=30 * (m_i + 1))
            if m_i >= 1:
                st = InvoiceStatus.PAID.value
                due_d = start_d + timedelta(days=14)
                off = 0
                payable = base_amt
                paid_at = datetime.combine(due_d - timedelta(days=rng.randint(1, 5)), datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=11)
                method = rng.choice([PaymentMethod.MANUAL_TUTOR.value, PaymentMethod.SMS_AUTO.value, PaymentMethod.ZIBAL.value])
            else:
                r = idx % 10
                if r in (0, 1, 2, 3, 4):
                    st = InvoiceStatus.PAID.value
                    due_d = today - timedelta(days=rng.randint(1, 12))
                    off, payable = 0, base_amt
                    paid_at = now - timedelta(days=rng.randint(1, 10))
                    method = rng.choice([PaymentMethod.MANUAL_TUTOR.value, PaymentMethod.SMS_AUTO.value, PaymentMethod.ZIBAL.value])
                elif r in (5, 6, 7):
                    st = InvoiceStatus.PENDING.value
                    due_d = today + timedelta(days=rng.randint(4, 15))
                    off, payable = _next_unique_payable(base_amt)
                    paid_at = None
                    method = None
                elif r == 8:
                    st = InvoiceStatus.OVERDUE.value
                    due_d = today - timedelta(days=rng.randint(3, 18))
                    off, payable = _next_unique_payable(base_amt)
                    paid_at = None
                    method = None
                else:
                    st = InvoiceStatus.CANCELLED.value
                    due_d = today - timedelta(days=5)
                    off, payable = 0, base_amt
                    paid_at = None
                    method = None

            invoice_rows.append(
                {
                    "id": inv_id,
                    "student_id": stu.id,
                    "title": f"{DEMO_TITLE_PREFIX} شهریه دوره {'جاری' if m_i == 0 else 'ماه گذشته'}",
                    "base_amount": base_amt,
                    "unique_offset": off,
                    "payable_amount": payable,
                    "start_date": start_d,
                    "due_date": due_d,
                    "status": st,
                    "paid_at": paid_at,
                    "payment_method": method,
                    "zibal_track_id": None,
                    "zibal_ref_number": f"DM{inv_id.hex[:10].upper()}" if method == PaymentMethod.ZIBAL.value else None,
                    "zibal_card_number": "6037-99**-****-1234" if method == PaymentMethod.ZIBAL.value else None,
                    "matched_sms_id": None,
                    "notes": f"فاکتور آزمایشی {DEMO_TAG_MARKER}",
                    "created_at": now - timedelta(days=30 * (m_i + 1)),
                    "updated_at": paid_at or now,
                }
            )
            if method == PaymentMethod.SMS_AUTO.value and paid_at is not None:
                sms_id = deterministic_uuid(rng)
                sms_rows.append(
                    {
                        "id": sms_id,
                        "external_id": f"demo_sms_{sms_id.hex[:10]}",
                        "sender": "BankMellat",
                        "bank_name": "بانک ملت",
                        "raw_text": f"واریز {payable * 10:,} ریال به حساب شما {DEMO_TAG_MARKER}",
                        "reported_amount_rials": payable * 10,
                        "parsed_amount_toman": payable,
                        "transaction_type": SmsTransactionType.DEPOSIT.value,
                        "matched_invoice_id": inv_id,
                        "idempotency_hash": f"demo_hash_{sms_id.hex}",
                        "sms_timestamp": paid_at,
                        "is_test": True,
                        "raw_payload": {"demo": True},
                        "received_at": paid_at,
                    }
                )
                pair_updates.append((inv_id, sms_id))

    # 3 unmatched bank SMS messages for reconciliation testing
    for i in range(3):
        sms_id = deterministic_uuid(rng)
        amt_toman = rng.choice([450_000, 620_000, 810_000])
        tx_type = SmsTransactionType.WITHDRAWAL.value if i == 2 else SmsTransactionType.DEPOSIT.value
        sms_rows.append(
            {
                "id": sms_id,
                "external_id": f"demo_unmatched_{i}",
                "sender": "BluBank",
                "bank_name": "بلوبانک",
                "raw_text": f"{'برداشت' if i == 2 else 'واریز'} {amt_toman * 10:,} ریال {DEMO_TAG_MARKER}",
                "reported_amount_rials": amt_toman * 10,
                "parsed_amount_toman": amt_toman,
                "transaction_type": tx_type,
                "matched_invoice_id": None,
                "idempotency_hash": f"demo_unmatched_{sms_id.hex}",
                "sms_timestamp": now - timedelta(days=i + 1),
                "is_test": True,
                "raw_payload": {"demo": True, "unmatched": True},
                "received_at": now - timedelta(days=i + 1),
            }
        )

    batched_insert(db, Invoice, invoice_rows, stats=stats)
    batched_insert(db, IncomingPaymentSms, sms_rows, stats=stats)
    db.flush()
    for inv_id, sms_id in pair_updates:
        inv_obj = db.get(Invoice, inv_id)
        if inv_obj is not None:
            inv_obj.matched_sms_id = sms_id
    db.flush()


def generate_exam_question_analyses(
    db: Session,
    rng: random.Random,
    stats: MegaStats,
    profiles: list[StudentProfile],
    catalog: ResourceCatalog,
) -> None:
    """Create realistic per-question mistake analyses from actual generated demo exam attempts."""
    now = datetime.now(timezone.utc)
    demo_stu_ids = [sp.user.id for sp in profiles if sp.persona_tag != "mega_empty"]
    if not demo_stu_ids:
        return

    tag_pool = ["careless", "forgot_formula", "trap_choice", "time_shortage", "relearn_needed"]
    notes_pool = [
        "در خواندن شرط صورت سوال عجله کردم.",
        "فرمول تبدیل واحد را فراموش کرده بودم.",
        "بین گزینه ۲ و ۳ گیر کردم و روی دام طراح رفتم.",
        "زمان تمام شد و نتوانستم بررسی نهایی کنم.",
        "این مبحث نیاز به مرور مجدد از کتاب درسی دارد.",
    ]

    analysis_rows: list[dict[str, Any]] = []
    # 1. From actual wrong/unanswered practice answers on COMPLETED attempts
    attempts = (
        db.execute(
            select(StudentPracticeAttempt.id, StudentPracticeAttempt.student_id, StudentPracticeAttempt.practice_exam_id)
            .where(
                StudentPracticeAttempt.student_id.in_(demo_stu_ids[:80]),
                StudentPracticeAttempt.status == "COMPLETED",
            )
            .limit(40)
        ).all()
    )
    seen_pa_keys: set[tuple[uuid.UUID, int]] = set()
    for att_id, stu_id, p_exam_id in attempts:
        wrong_ans = db.execute(
            select(StudentPracticeAnswer.question_number, StudentPracticeAnswer.is_correct)
            .where(
                StudentPracticeAnswer.attempt_id == att_id,
                (StudentPracticeAnswer.is_correct.is_(False)) | (StudentPracticeAnswer.is_correct.is_(None)),
            )
            .limit(5)
        ).all()
        if not wrong_ans:
            continue
        q_subjs = dict(
            db.execute(
                select(PracticeExamQuestion.question_number, PracticeExamQuestion.subject_id)
                .where(PracticeExamQuestion.practice_exam_id == p_exam_id)
            ).all()
        )
        for q_num, is_corr in wrong_ans:
            if (att_id, q_num) in seen_pa_keys:
                continue
            seen_pa_keys.add((att_id, q_num))
            sid = q_subjs.get(q_num)
            sname = catalog.subjects_by_id[sid].name if sid and sid in catalog.subjects_by_id else "عمومی"
            analysis_rows.append(
                {
                    "id": deterministic_uuid(rng),
                    "student_id": stu_id,
                    "practice_attempt_id": att_id,
                    "exam_result_id": None,
                    "historical_exam_result_id": None,
                    "question_number": q_num,
                    "subject_id": sid,
                    "subject_name": sname,
                    "question_status": "unanswered" if is_corr is None else "wrong",
                    "mistake_tags": rng.sample(tag_pool, k=rng.randint(1, 2)),
                    "note": rng.choice(notes_pool),
                    "is_mastered": rng.random() < 0.35,
                    "elapsed_seconds": rng.randint(35, 220),
                    "created_at": now - timedelta(days=rng.randint(1, 40)),
                    "updated_at": now - timedelta(days=rng.randint(0, 10)),
                }
            )

    # 2. Sample external exam result mistake entries
    ext_results = (
        db.execute(
            select(StudentExamResult.id, StudentExamResult.student_id)
            .where(StudentExamResult.student_id.in_(demo_stu_ids[:40]))
            .limit(20)
        ).all()
    )
    seen_ext: set[tuple[uuid.UUID, str, int]] = set()
    for res_id, stu_id in ext_results:
        sub_res = db.execute(
            select(StudentExamSubjectResult.subject_id)
            .where(StudentExamSubjectResult.student_exam_result_id == res_id)
            .limit(2)
        ).scalars().all()
        for sid in sub_res:
            sname = catalog.subjects_by_id[sid].name if sid and sid in catalog.subjects_by_id else "عمومی"
            q_num = rng.randint(1, 30)
            key = (res_id, sname, q_num)
            if key in seen_ext:
                continue
            seen_ext.add(key)
            analysis_rows.append(
                {
                    "id": deterministic_uuid(rng),
                    "student_id": stu_id,
                    "practice_attempt_id": None,
                    "exam_result_id": res_id,
                    "historical_exam_result_id": None,
                    "question_number": q_num,
                    "subject_id": sid,
                    "subject_name": sname,
                    "question_status": rng.choice(["wrong", "unanswered"]),
                    "mistake_tags": rng.sample(tag_pool, k=1),
                    "note": rng.choice(notes_pool),
                    "is_mastered": rng.random() < 0.3,
                    "elapsed_seconds": rng.randint(45, 190),
                    "created_at": now - timedelta(days=rng.randint(2, 50)),
                    "updated_at": now - timedelta(days=rng.randint(0, 12)),
                }
            )

    batched_insert(db, ExamQuestionAnalysis, analysis_rows, stats=stats)
    db.flush()


def generate_comparison_and_ux(
    db: Session,
    rng: random.Random,
    stats: MegaStats,
    org_ctx: OrgDemoContext,
) -> None:
    """Seed ComparisonSettings, team-scoped SavedComparisonGroups & CommandPaletteItems."""
    get_or_create_comparison_settings(db, commit=False)
    now = datetime.now(timezone.utc)

    group_rows: list[dict[str, Any]] = []
    for akey, label in (
        ("owner", "مقایسه تیم مستقیم مالک"),
        ("adv_senior", "مقایسه نفرات برتر تیم تجربی"),
        ("adv_math", "مقایسه روند پیشرفت تیم ریاضی"),
        ("adv_hum", "مقایسه گروه علوم انسانی"),
    ):
        adv = org_ctx.advisors_by_key.get(akey)
        if adv is None:
            continue
        team_students = org_ctx.students_by_advisor_id.get(adv.id, [])
        if len(team_students) < 2:
            continue
        chosen = [str(s.id) for s in team_students[: min(4, len(team_students))]]
        group_rows.append(
            {
                "id": deterministic_uuid(rng),
                "owner_user_id": adv.id,
                "title": f"{DEMO_TITLE_PREFIX} {label}",
                "description": f"گروه مقایسه ذخیره‌شده {DEMO_TAG_MARKER}",
                "student_ids_json": chosen,
                "default_range_key": "30d",
                "default_mode": "overall",
                "is_shared": False,
                "created_at": now - timedelta(days=15),
                "updated_at": now - timedelta(days=3),
            }
        )
    batched_insert(db, SavedComparisonGroup, group_rows, stats=stats)

    cmd_rows: list[dict[str, Any]] = []
    quick_links = [
        ("page:org_chart", "page", "چارت سازمانی و تیم‌ها", "Org Chart", "/tutor/admin/org-chart", "🏛️", True),
        ("page:radar", "page", "رادار هوشمند دانش‌آموزان", "Smart Radar", "/tutor/radar", "📡", True),
        ("page:billing", "page", "شهریه و صورتحساب‌ها", "Billing", "/tutor/billing", "💳", False),
    ]
    for skey in ("admin", "adv_senior", "adv_math", "adv_hum"):
        staff = org_ctx.staff_by_key.get(skey)
        if staff is None:
            continue
        for item_key, item_type, title, sub, url, icon, fav in quick_links:
            cmd_rows.append(
                {
                    "id": deterministic_uuid(rng),
                    "user_id": staff.id,
                    "item_key": item_key,
                    "item_type": item_type,
                    "title": title,
                    "subtitle": sub,
                    "url": url,
                    "icon": icon,
                    "is_favorite": fav,
                    "use_count": rng.randint(2, 14),
                    "last_used_at": now - timedelta(hours=rng.randint(1, 72)),
                }
            )
    batched_insert(db, CommandPaletteItem, cmd_rows, stats=stats)
    db.flush()


def generate_bug_reporting_demo(
    db: Session,
    rng: random.Random,
    stats: MegaStats,
    org_ctx: OrgDemoContext,
    profiles: list[StudentProfile],
) -> None:
    """Seed sanitized demo error groups, occurrences, manual bug reports, comments & audit logs."""
    get_or_create_bug_settings(db, commit=False)
    now = datetime.now(timezone.utc)
    dev = org_ctx.staff_by_key.get("developer") or org_ctx.owner
    non_empty = [sp.user for sp in profiles if sp.persona_tag != "mega_empty"]
    if not non_empty:
        return

    err_specs = [
        ("backend_exception", "TimeoutError", "Database timeout on cohort export", "/tutor/analytics", BugSeverity.CRITICAL.value, ErrorGroupStatus.OPEN.value),
        ("http_5xx", "KeyError", "Missing optional track key in summary card", "/tutor/students/{id}", BugSeverity.HIGH.value, ErrorGroupStatus.INVESTIGATING.value),
        ("frontend_js", "TypeError", "Cannot read properties of null on chart resize", "/tutor/admin/org-chart", BugSeverity.MEDIUM.value, ErrorGroupStatus.OPEN.value),
        ("htmx_api", "HTTPError", "HTMX swap returned 502 on slow network", "/tutor/plans", BugSeverity.HIGH.value, ErrorGroupStatus.REGRESSED.value),
        ("websocket", "ConnectionReset", "Chat WebSocket disconnected unexpectedly", "/ws/chat", BugSeverity.MEDIUM.value, ErrorGroupStatus.RESOLVED.value),
        ("frontend_promise", "AbortError", "Unawaited fetch rejected during rapid tab switch", "/student/dashboard", BugSeverity.LOW.value, ErrorGroupStatus.IGNORED.value),
    ]
    err_group_rows: list[dict[str, Any]] = []
    err_occ_rows: list[dict[str, Any]] = []
    err_comment_rows: list[dict[str, Any]] = []
    created_group_ids: list[tuple[uuid.UUID, str]] = []

    for idx, (src, exc_t, title, route, sev, st) in enumerate(err_specs):
        gid = deterministic_uuid(rng)
        latest_ref = f"DMERR{idx + 1:04d}0"
        occ_cnt = rng.randint(2, 5)
        first_seen = now - timedelta(days=rng.randint(5, 25))
        last_seen = now - timedelta(hours=rng.randint(1, 36))
        err_group_rows.append(
            {
                "id": gid,
                "fingerprint": f"demo_fp_{idx + 1:02d}_{gid.hex[:16]}",
                "source": src,
                "exception_type": exc_t,
                "title": f"{DEMO_TITLE_PREFIX} {title}",
                "route_template": route,
                "severity": sev,
                "status": st,
                "merged_into_id": None,
                "assigned_to_id": dev.id,
                "first_seen_at": first_seen,
                "last_seen_at": last_seen,
                "resolved_at": last_seen if st == ErrorGroupStatus.RESOLVED.value else None,
                "resolved_by_id": dev.id if st == ErrorGroupStatus.RESOLVED.value else None,
                "resolved_release": "0.9.4" if st == ErrorGroupStatus.RESOLVED.value else None,
                "regression_count": 1 if st == ErrorGroupStatus.REGRESSED.value else 0,
                "occurrence_count": occ_cnt,
                "affected_user_hashes": [f"demo_uh_{k}" for k in range(occ_cnt)],
                "affected_users_count": occ_cnt,
                "latest_release": "0.9.5",
                "latest_reference_id": latest_ref,
                "last_notified_at": last_seen,
                "last_notified_count": occ_cnt,
                "created_at": first_seen,
                "updated_at": last_seen,
            }
        )
        created_group_ids.append((gid, latest_ref))
        for j in range(occ_cnt):
            occ_ref = latest_ref if j == 0 else f"DMERR{idx + 1:04d}{j}"
            err_occ_rows.append(
                {
                    "id": deterministic_uuid(rng),
                    "reference_id": occ_ref,
                    "group_id": gid,
                    "source": src,
                    "exception_type": exc_t,
                    "route_template": route,
                    "http_method": "GET",
                    "http_status": 500 if src in ("backend_exception", "http_5xx") else None,
                    "release_version": "0.9.5",
                    "user_pseudo_hash": f"demo_uh_{j}",
                    "user_role_label": "TUTOR" if j % 2 == 0 else "STUDENT",
                    "stack_frames_json": [{"file": "app/demo.py", "line": 42 + idx, "func": "handler"}],
                    "context_json": {"demo": True, "browser": "Chrome"},
                    "occurred_at": last_seen - timedelta(hours=j * 6),
                }
            )
        if idx < 3:
            err_comment_rows.append(
                {
                    "id": deterministic_uuid(rng),
                    "report_id": None,
                    "error_group_id": gid,
                    "author_id": dev.id,
                    "author_role_label": "DEVELOPER",
                    "is_internal": True,
                    "body": f"در حال بررسی لاگ‌های دمو برای رفع این خطا هستیم. {DEMO_TAG_MARKER}",
                    "created_at": last_seen + timedelta(minutes=30),
                }
            )

    report_specs = [
        ("ui_bug", "تداخل جزئی دکمه‌های نوار ابزار در موبایل", BugSeverity.LOW.value, BugReportStatus.OPEN.value),
        ("study_plan", "کندی بارگذاری برنامه ۲ هفته‌ای", BugSeverity.MEDIUM.value, BugReportStatus.IN_PROGRESS.value),
        ("exam_issue", "عدم نمایش لحظه‌ای نمودار تراز بعد از ثبت", BugSeverity.HIGH.value, BugReportStatus.NEEDS_INFO.value),
        ("chat_qa", "تاخیر در دریافت اعلان پاسخ دبیر", BugSeverity.MEDIUM.value, BugReportStatus.RESOLVED.value),
        ("billing_issue", "نمایش نادرست مبلغ با پسوند یکتا در صفحه چاپی", BugSeverity.HIGH.value, BugReportStatus.CONFIRMED.value),
        ("performance", "کندی باز شدن چارت سازمانی در زوم پایین", BugSeverity.MEDIUM.value, BugReportStatus.OPEN.value),
    ]
    report_rows: list[dict[str, Any]] = []
    report_comment_rows: list[dict[str, Any]] = []
    for idx, (cat, title, sev, st) in enumerate(report_specs):
        rep_id = deterministic_uuid(rng)
        reporter = non_empty[idx % len(non_empty)]
        linked_gid, linked_ref = created_group_ids[idx % len(created_group_ids)]
        created_at = now - timedelta(days=rng.randint(1, 18))
        report_rows.append(
            {
                "id": rep_id,
                "reference_id": f"DMBUG{idx + 1:05d}",
                "reporter_id": reporter.id,
                "reporter_role_label": "STUDENT",
                "category": cat,
                "title": f"{DEMO_TITLE_PREFIX} {title}",
                "description": f"گزارش آزمایشی کاربر برای بررسی در مرکز توسعه‌دهندگان. {DEMO_TAG_MARKER}",
                "reproduction_steps": "۱. وارد صفحه شوید\n۲. عملیات مربوطه را انجام دهید",
                "severity": sev,
                "status": st,
                "assigned_to_id": dev.id,
                "linked_error_group_id": linked_gid if idx % 2 == 0 else None,
                "linked_error_reference_id": linked_ref if idx % 2 == 0 else None,
                "context_json": {"demo": True, "locale": "fa"},
                "reporter_confirmed_at": now - timedelta(days=1) if st == BugReportStatus.CONFIRMED.value else None,
                "resolved_at": now - timedelta(days=2) if st in (BugReportStatus.RESOLVED.value, BugReportStatus.CONFIRMED.value) else None,
                "resolved_by_id": dev.id if st in (BugReportStatus.RESOLVED.value, BugReportStatus.CONFIRMED.value) else None,
                "created_at": created_at,
                "updated_at": created_at + timedelta(hours=4),
            }
        )
        if idx in (1, 2, 3):
            report_comment_rows.append(
                {
                    "id": deterministic_uuid(rng),
                    "report_id": rep_id,
                    "error_group_id": None,
                    "author_id": dev.id,
                    "author_role_label": "DEVELOPER",
                    "is_internal": False,
                    "body": f"ممنون از گزارش شما؛ بررسی شد و در نسخه بعدی برطرف می‌شود. {DEMO_TAG_MARKER}",
                    "created_at": created_at + timedelta(hours=3),
                }
            )

    bug_audit_rows = [
        {
            "id": deterministic_uuid(rng),
            "actor_id": dev.id,
            "action": "ERROR_GROUP_TRIAGED",
            "target_type": "error_group",
            "target_id": str(created_group_ids[0][0]),
            "details_json": {"demo": True, "status": "open"},
            "ip_address": "127.0.0.1",
            "created_at": now - timedelta(hours=5),
        }
    ]

    batched_insert(db, ErrorGroup, err_group_rows, stats=stats)
    batched_insert(db, ErrorOccurrence, err_occ_rows, stats=stats)
    batched_insert(db, BugReport, report_rows, stats=stats)
    batched_insert(db, BugReportComment, err_comment_rows + report_comment_rows, stats=stats)
    batched_insert(db, BugAuditLog, bug_audit_rows, stats=stats)
    db.flush()

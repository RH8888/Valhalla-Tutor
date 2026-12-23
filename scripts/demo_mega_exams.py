"""External exams, historical exams, and practice exams + attempts generator for mega demo."""
from __future__ import annotations

import json
import random
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.core.exam_seal import seal_answer_keys
from app.core.timezone import today_local
from app.models.exam import (
    Exam,
    ExamAuditLog,
    ExamGradeTrackConfig,
    ExamReportingGroup,
    ExamReportingGroupSubject,
    ExamSeriesAssignment,
    ExamSession,
    ExamSessionAudit,
    ExamSubjectConfiguration,
    ExamTrackConfiguration,
    ExternalExamAssignment,
    HistoricalExamResult,
    HistoricalExamSubjectResult,
    StudentExamGroupResult,
    StudentExamResult,
    StudentExamSubjectResult,
)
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
from app.models.user import User
from scripts.demo_mega_common import (
    DEMO_TITLE_PREFIX,
    MegaStats,
    ScaleConfig,
    batched_insert,
    deterministic_uuid,
    write_mega_pdf,
)
from scripts.demo_mega_curriculum import GRADES, ResourceCatalog, StudentProfile
from scripts.demo_pdf import create_minimal_pdf_bytes


def _archetype_base_pct(sp: StudentProfile, progress_ratio: float, rng: random.Random) -> float:
    if sp.archetype == "top":
        return max(62.0, min(97.0, 82.0 + rng.uniform(-6.0, 11.0)))
    if sp.archetype == "improving":
        return max(30.0, min(90.0, 44.0 + 32.0 * progress_ratio + rng.uniform(-5.0, 6.0)))
    if sp.archetype == "inconsistent":
        return max(15.0, min(80.0, 48.0 + rng.uniform(-18.0, 18.0)))
    return max(12.0, min(65.0, 36.0 + rng.uniform(-10.0, 12.0)))


def _pct_to_rank(pct: float, rng: random.Random) -> int:
    if pct >= 80.0:
        return rng.randint(2, 45)
    if pct >= 65.0:
        return rng.randint(46, 180)
    if pct >= 45.0:
        return rng.randint(181, 650)
    return rng.randint(651, 2400)


def _pct_to_taraz(pct: float) -> int:
    return int(max(3200, min(8600, 3800 + pct * 44)))


def generate_external_and_historical_exams(
    db: Session,
    scale: ScaleConfig,
    rng: random.Random,
    stats: MegaStats,
    tutor: User,
    profiles: list[StudentProfile],
    catalog: ResourceCatalog,
) -> None:
    """Generate external exam series, sessions, configs, results, PDFs, audits, and historical exams."""
    today = today_local("Asia/Tehran")
    now = datetime.now(timezone.utc)

    series_specs = [
        {
            "key": "ghalamchi",
            "title": f"{DEMO_TITLE_PREFIX} آزمون‌های دوره‌ای قلم‌چی",
            "desc": "آزمون‌های برنامه‌ای دوهفته‌یک‌بار قلم‌چی با کارنامه تراز و دروس",
            "interval": 2,
            "weekday": 4,  # Friday
            "has_groups": True,
            "is_archived": False,
        },
        {
            "key": "maz",
            "title": f"{DEMO_TITLE_PREFIX} آزمون‌های آزمایشی ماز",
            "desc": "آزمون‌های شبیه‌ساز زیست و تحلیلی ماز",
            "interval": 2,
            "weekday": 3,  # Thursday
            "has_groups": True,
            "is_archived": False,
        },
        {
            "key": "gozine2",
            "title": f"{DEMO_TITLE_PREFIX} آزمون‌های مبحثی گزینه‌دو",
            "desc": "آزمون‌های سنجش عملکرد تک‌درس بدون گروه گزارشی",
            "interval": 3,
            "weekday": 4,
            "has_groups": False,  # Exercises subject-only fallback breakdown!
            "is_archived": False,
        },
        {
            "key": "sanjesh",
            "title": f"{DEMO_TITLE_PREFIX} آزمون‌های جامع سنجش",
            "desc": "آزمون‌های هماهنگ کشوری سنجش برای پایه‌های دهم تا دوازدهم",
            "interval": 4,
            "weekday": 4,
            "has_groups": True,
            "is_archived": False,
        },
        {
            "key": "archived_summer",
            "title": f"{DEMO_TITLE_PREFIX} آزمون جمع‌بندی تابستان (آرشیو)",
            "desc": "دوره آزمایشی تابستانه آرشیو شده",
            "interval": 2,
            "weekday": 4,
            "has_groups": True,
            "is_archived": True,
        },
    ]

    exam_rows: list[dict[str, Any]] = []
    gtc_rows: list[dict[str, Any]] = []
    rg_rows: list[dict[str, Any]] = []
    rgs_rows: list[dict[str, Any]] = []
    series_assign_rows: list[dict[str, Any]] = []
    session_rows: list[dict[str, Any]] = []
    tc_rows: list[dict[str, Any]] = []
    sc_rows: list[dict[str, Any]] = []
    session_audit_rows: list[dict[str, Any]] = []
    ext_assign_rows: list[dict[str, Any]] = []
    result_rows: list[dict[str, Any]] = []
    sub_result_rows: list[dict[str, Any]] = []
    grp_result_rows: list[dict[str, Any]] = []
    exam_audit_rows: list[dict[str, Any]] = []

    # Cache minimal PDF bytes once per series to keep disk & generation super fast
    cached_report_pdf = create_minimal_pdf_bytes("Valhalla Demo Report Card", "External Exam Result")
    cached_hist_pdf = create_minimal_pdf_bytes("Valhalla Historical Report Card", "Past Academic Year")

    # Reporting group definitions per track
    track_list = list(catalog.tracks_by_key.values())
    series_gtc_groups: dict[uuid.UUID, dict[uuid.UUID, list[tuple[uuid.UUID, str, list[uuid.UUID]]]]] = {}

    non_empty_profiles = [sp for sp in profiles if sp.persona_tag != "mega_empty"]
    series_student_map: dict[uuid.UUID, list[StudentProfile]] = {}

    for s_idx, spec in enumerate(series_specs):
        exam_id = deterministic_uuid(rng)
        created = now - timedelta(days=380)
        first_d = today - timedelta(days=330 + s_idx * 3)
        last_d = today + timedelta(days=60) if not spec["is_archived"] else today - timedelta(days=200)

        exam_rows.append(
            {
                "id": exam_id,
                "title": spec["title"][:150],
                "description": spec["desc"][:500],
                "is_active": not spec["is_archived"],
                "first_exam_date": first_d,
                "last_exam_date": last_d,
                "recurrence_interval_weeks": spec["interval"],
                "recurrence_weekday": spec["weekday"],
                "submission_days_after_exam": 2,
                "is_archived": spec["is_archived"],
                "created_at": created,
                "updated_at": created,
            }
        )

        exam_audit_rows.append(
            {
                "id": deterministic_uuid(rng),
                "actor_id": tutor.id,
                "entity_type": "SERIES",
                "entity_id": exam_id,
                "exam_id": exam_id,
                "action": "CREATED",
                "previous_value": None,
                "new_value": json.dumps({"title": spec["title"]}),
                "reason": "راه‌اندازی سری آزمون",
                "created_at": created,
            }
        )

        series_gtc_groups[exam_id] = {}
        for grade in GRADES:
            for trk in track_list:
                gtc_id = deterministic_uuid(rng)
                gtc_rows.append(
                    {
                        "id": gtc_id,
                        "exam_id": exam_id,
                        "grade": grade,
                        "track_id": trk.id,
                        "created_at": created,
                        "updated_at": created,
                    }
                )
                if spec["has_groups"]:
                    sub_ids = catalog.track_subject_ids[trk.id]
                    half = max(1, len(sub_ids) // 2)
                    grp_defs = [
                        ("دروس تخصصی پایه و تحلیلی", sub_ids[:half]),
                        ("دروس تکمیلی و عمومی", sub_ids[half:] if sub_ids[half:] else sub_ids[:1]),
                    ]
                    if trk.id not in series_gtc_groups[exam_id]:
                        series_gtc_groups[exam_id][trk.id] = []
                    for g_order, (g_title, g_sids) in enumerate(grp_defs, start=1):
                        rg_id = deterministic_uuid(rng)
                        rg_rows.append(
                            {
                                "id": rg_id,
                                "exam_session_id": None,
                                "exam_grade_track_config_id": gtc_id,
                                "title": g_title[:100],
                                "order_index": g_order,
                                "created_at": created,
                            }
                        )
                        for g_sid in g_sids:
                            rgs_rows.append({"group_id": rg_id, "subject_id": g_sid})
                        if grade == "12":
                            series_gtc_groups[exam_id][trk.id].append((rg_id, g_title, list(g_sids)))

        # Assign students to series
        assigned: list[StudentProfile] = []
        for sp_idx, sp in enumerate(non_empty_profiles):
            if spec["is_archived"]:
                if sp.user.grade in ("11", "12") and sp_idx % 4 == 0:
                    assigned.append(sp)
            elif sp.persona_tag == "mega_top":
                assigned.append(sp)
            elif (sp_idx + s_idx) % 4 != 3:  # ~75% of students per active series
                assigned.append(sp)

        series_student_map[exam_id] = assigned
        for sp in assigned:
            series_assign_rows.append(
                {
                    "id": deterministic_uuid(rng),
                    "exam_id": exam_id,
                    "student_id": sp.user.id,
                    "created_at": created,
                }
            )

        # Build sessions for this series
        n_sessions = 4 if spec["is_archived"] else scale.sessions_per_series
        used_dates: set[date] = set()
        past_target = max(3, n_sessions - 3)
        step_days = max(7, spec["interval"] * 7)

        for seq in range(1, n_sessions + 1):
            if spec["is_archived"]:
                s_date = today - timedelta(days=320 - seq * 14)
            elif seq <= past_target:
                s_date = today - timedelta(days=(past_target - seq + 1) * step_days)
            else:
                s_date = today + timedelta(days=(seq - past_target) * step_days)

            while s_date in used_dates:
                s_date += timedelta(days=1)
            used_dates.add(s_date)

            sess_id = deterministic_uuid(rng)
            is_future = s_date > today
            is_skipped = (not spec["is_archived"]) and (seq == 4)
            is_cancelled = (not spec["is_archived"]) and (seq == 7)
            is_restored = (not spec["is_archived"]) and (seq == 9)
            is_manual = (not spec["is_archived"]) and (seq == past_target)
            is_completed_legacy = (not spec["is_archived"]) and (seq == 1)

            if is_skipped:
                sess_status = "SKIPPED"
                skip_reason = "تعطیلی رسمی / همزمانی با امتحانات مدرسه"
            elif is_cancelled:
                sess_status = "CANCELLED"
                skip_reason = "لغو مرحله به دلیل تغییر برنامه آزمون"
            elif is_completed_legacy:
                sess_status = "COMPLETED"
                skip_reason = None
            else:
                sess_status = "SCHEDULED"
                skip_reason = None

            deadline_dt = datetime.combine(s_date + timedelta(days=2), time(20, 30), tzinfo=timezone.utc)
            sess_title = f"مرحله {seq} - {spec['title'].replace(DEMO_TITLE_PREFIX, '').strip()}"
            if is_manual:
                sess_title += " (جبرانی)"

            session_rows.append(
                {
                    "id": sess_id,
                    "exam_id": exam_id,
                    "date": s_date,
                    "title": sess_title[:200],
                    "grade": None,
                    "status": sess_status,
                    "skip_reason": skip_reason,
                    "is_manually_added": is_manual,
                    "sequence_order": seq,
                    "submission_deadline": deadline_dt,
                    "allow_late_submission": True,
                    "created_at": created,
                    "updated_at": created,
                }
            )

            # Session audits for lifecycle states
            if is_skipped:
                session_audit_rows.append(
                    {
                        "id": deterministic_uuid(rng),
                        "exam_session_id": sess_id,
                        "actor_id": tutor.id,
                        "action": "SKIPPED",
                        "reason": skip_reason,
                        "created_at": datetime.combine(s_date - timedelta(days=2), time(12, 0), tzinfo=timezone.utc),
                    }
                )
            elif is_cancelled:
                session_audit_rows.append(
                    {
                        "id": deterministic_uuid(rng),
                        "exam_session_id": sess_id,
                        "actor_id": tutor.id,
                        "action": "CANCELLED",
                        "reason": skip_reason,
                        "created_at": datetime.combine(s_date - timedelta(days=3), time(12, 0), tzinfo=timezone.utc),
                    }
                )
            elif is_restored:
                session_audit_rows.append(
                    {
                        "id": deterministic_uuid(rng),
                        "exam_session_id": sess_id,
                        "actor_id": tutor.id,
                        "action": "SKIPPED",
                        "reason": "احتمال تعویق آزمون",
                        "created_at": datetime.combine(s_date - timedelta(days=5), time(10, 0), tzinfo=timezone.utc),
                    }
                )
                session_audit_rows.append(
                    {
                        "id": deterministic_uuid(rng),
                        "exam_session_id": sess_id,
                        "actor_id": tutor.id,
                        "action": "RESTORED",
                        "reason": "تایید برگزاری آزمون طبق برنامه",
                        "created_at": datetime.combine(s_date - timedelta(days=2), time(14, 0), tzinfo=timezone.utc),
                    }
                )
            elif is_manual:
                session_audit_rows.append(
                    {
                        "id": deterministic_uuid(rng),
                        "exam_session_id": sess_id,
                        "actor_id": tutor.id,
                        "action": "MANUAL_ADDED",
                        "reason": "مرحله جبرانی اضافه شده توسط مشاور",
                        "created_at": datetime.combine(s_date - timedelta(days=4), time(9, 0), tzinfo=timezone.utc),
                    }
                )

            # Track & subject configs for session
            for trk in track_list:
                tc_id = deterministic_uuid(rng)
                tc_rows.append(
                    {
                        "id": tc_id,
                        "exam_session_id": sess_id,
                        "track_id": trk.id,
                        "created_at": created,
                    }
                )
                for sid in catalog.track_subject_ids[trk.id]:
                    sc_rows.append(
                        {
                            "id": deterministic_uuid(rng),
                            "exam_track_config_id": tc_id,
                            "subject_id": sid,
                            "created_at": created,
                        }
                    )

            # Assign session to series students
            for sp in assigned:
                ext_assign_rows.append(
                    {
                        "id": deterministic_uuid(rng),
                        "exam_session_id": sess_id,
                        "student_id": sp.user.id,
                        "created_at": created,
                    }
                )

            # Generate student results for held past sessions
            if is_future or is_skipped or is_cancelled:
                continue

            prog_ratio = seq / max(1, past_target)
            for sp_idx, sp in enumerate(assigned):
                # ~15% missing submissions (never missing for mega_top)
                if sp.persona_tag != "mega_top" and rng.random() < 0.15:
                    continue

                student = sp.user
                trk_id = student.academic_track_id
                trk_obj = catalog.tracks_by_id.get(trk_id) if trk_id else None
                base_pct = _archetype_base_pct(sp, prog_ratio, rng)

                # Subject-only vs full exam results:
                # Series without groups (گزینه‌دو) OR ~15% of other results omit group results
                include_group_results = bool(spec["has_groups"] and (sp_idx % 7 != 0))
                rank = _pct_to_rank(base_pct, rng) if (include_group_results or rng.random() < 0.5) else None
                taraz = _pct_to_taraz(base_pct)
                is_late = (sp.archetype == "inconsistent" and rng.random() < 0.35)
                is_reviewed = (sp.archetype == "top" or rng.random() < 0.65)
                is_corrected = (sp_idx % 19 == 0)

                submitted_at = datetime.combine(
                    s_date + timedelta(days=3 if is_late else 1),
                    time(rng.randint(10, 19), rng.randint(0, 59)),
                    tzinfo=timezone.utc,
                )
                reviewed_at = submitted_at + timedelta(hours=rng.randint(4, 36)) if is_reviewed else None

                rel_pdf, orig_pdf = write_mega_pdf(
                    subfolder="report_cards",
                    filename_prefix=f"rc_{student.username}_{sess_id.hex[:6]}",
                    title=f"Report Card - {student.username}",
                    subtitle=f"Session {seq} Rank {rank or '-'}",
                    stats=stats,
                    rng=rng,
                    cached_bytes=cached_report_pdf,
                )

                res_id = deterministic_uuid(rng)
                notes_txt = (
                    f"تراز کل: {taraz} | {'کارنامه تک‌درس' if not include_group_results else 'کارنامه کامل ترازدار'}"
                )
                result_rows.append(
                    {
                        "id": res_id,
                        "student_id": student.id,
                        "exam_session_id": sess_id,
                        "taraz": taraz,
                        "notes": notes_txt[:500],
                        "report_card_file_path": rel_pdf,
                        "report_card_file_name": orig_pdf,
                        "grade": student.grade,
                        "academic_track_id": trk_id,
                        "config_snapshot": json.dumps(
                            {"grade": student.grade, "track": trk_obj.name if trk_obj else ""}
                        ),
                        "is_reviewed": is_reviewed,
                        "reviewed_by_id": tutor.id if is_reviewed else None,
                        "reviewed_at": reviewed_at,
                        "is_late": is_late,
                        "is_tutor_corrected": is_corrected,
                        "created_at": submitted_at,
                        "updated_at": reviewed_at or submitted_at,
                    }
                )

                sub_ids = catalog.track_subject_ids.get(trk_id, sp.effective_subject_ids)
                sub_pcts: dict[uuid.UUID, float] = {}
                for sid in sub_ids:
                    s_pct = round(max(0.0, min(99.0, base_pct + rng.uniform(-11.0, 11.0))), 1)
                    sub_pcts[sid] = s_pct
                    total_q = 30
                    correct = int(round((s_pct / 100.0) * total_q))
                    incorrect = max(0, min(total_q - correct, int(round((100.0 - s_pct) * 0.08))))
                    sub_result_rows.append(
                        {
                            "id": deterministic_uuid(rng),
                            "student_exam_result_id": res_id,
                            "subject_id": sid,
                            "correct_answers": correct,
                            "incorrect_answers": incorrect,
                            "percentage": s_pct,
                            "created_at": submitted_at,
                            "updated_at": submitted_at,
                        }
                    )

                if include_group_results and trk_id and trk_id in series_gtc_groups[exam_id]:
                    for rg_id, g_title, g_sids in series_gtc_groups[exam_id][trk_id]:
                        g_scores = [sub_pcts[sid] for sid in g_sids if sid in sub_pcts]
                        g_avg = round(sum(g_scores) / len(g_scores), 1) if g_scores else round(base_pct, 1)
                        sub_names = "، ".join(catalog.subjects_by_id[sid].name for sid in g_sids if sid in catalog.subjects_by_id)
                        grp_result_rows.append(
                            {
                                "id": deterministic_uuid(rng),
                                "student_exam_result_id": res_id,
                                "reporting_group_id": None,
                                "group_title": g_title[:100],
                                "percentage": g_avg,
                                "included_subject_names": sub_names[:255],
                                "created_at": submitted_at,
                            }
                        )

                if sp_idx < 8 or is_corrected:
                    exam_audit_rows.append(
                        {
                            "id": deterministic_uuid(rng),
                            "actor_id": tutor.id if is_corrected else student.id,
                            "entity_type": "StudentExamResult",
                            "entity_id": res_id,
                            "exam_id": exam_id,
                            "action": "TUTOR_CORRECTED" if is_corrected else "SUBMIT_RESULT",
                            "previous_value": None,
                            "new_value": json.dumps({"rank": rank, "reviewed": is_reviewed}),
                            "reason": None,
                            "created_at": reviewed_at or submitted_at,
                        }
                    )

    # Historical exams for grades 11 and 12
    hist_rows: list[dict[str, Any]] = []
    hist_sub_rows: list[dict[str, Any]] = []
    for sp in non_empty_profiles:
        student = sp.user
        if student.grade not in ("11", "12"):
            continue
        past_grades = ["10"] if student.grade == "11" else ["10", "11"]
        for g_idx, past_g in enumerate(past_grades):
            exam_date = today - timedelta(days=390 - g_idx * 150 + rng.randint(0, 30))
            base_pct = _archetype_base_pct(sp, 0.5, rng)
            rank = _pct_to_rank(base_pct, rng)
            hist_id = deterministic_uuid(rng)
            rel_pdf, orig_pdf = write_mega_pdf(
                subfolder="report_cards",
                filename_prefix=f"hist_{student.username}_{past_g}",
                title=f"Historical Exam Grade {past_g}",
                subtitle=f"Student {student.username} Rank {rank}",
                stats=stats,
                rng=rng,
                cached_bytes=cached_hist_pdf,
            )
            created_h = datetime.combine(exam_date + timedelta(days=3), time(12, 0), tzinfo=timezone.utc)
            hist_rows.append(
                {
                    "id": hist_id,
                    "student_id": student.id,
                    "exam_name": f"{DEMO_TITLE_PREFIX} کنکور آزمایشی جامع پایه {past_g}"[:150],
                    "exam_date": exam_date,
                    "grade": past_g,
                    "academic_track_id": student.academic_track_id,
                    "taraz": _pct_to_taraz(base_pct),
                    "notes": f"سوابق تحصیلی و آزمونی پایه {past_g} - تراز {_pct_to_taraz(base_pct)}",
                    "report_card_file_path": rel_pdf,
                    "report_card_file_name": orig_pdf,
                    "created_at": created_h,
                    "updated_at": created_h,
                }
            )
            sub_ids = sp.effective_subject_ids[:5]
            for sid in sub_ids:
                sub_name = catalog.subjects_by_id[sid].name
                hist_sub_rows.append(
                    {
                        "id": deterministic_uuid(rng),
                        "historical_exam_result_id": hist_id,
                        "subject_name": sub_name[:100],
                        "percentage": round(max(10.0, min(97.0, base_pct + rng.uniform(-9.0, 9.0))), 1),
                        "created_at": created_h,
                    }
                )

    batched_insert(db, Exam, exam_rows, stats=stats)
    batched_insert(db, ExamGradeTrackConfig, gtc_rows, stats=stats)
    batched_insert(db, ExamReportingGroup, rg_rows, stats=stats)
    batched_insert(db, ExamReportingGroupSubject, rgs_rows, stats=stats)
    batched_insert(db, ExamSeriesAssignment, series_assign_rows, stats=stats)
    batched_insert(db, ExamSession, session_rows, stats=stats)
    batched_insert(db, ExamTrackConfiguration, tc_rows, stats=stats)
    batched_insert(db, ExamSubjectConfiguration, sc_rows, stats=stats)
    batched_insert(db, ExamSessionAudit, session_audit_rows, stats=stats)
    batched_insert(db, ExternalExamAssignment, ext_assign_rows, stats=stats)
    batched_insert(db, StudentExamResult, result_rows, stats=stats)
    batched_insert(db, StudentExamSubjectResult, sub_result_rows, stats=stats)
    batched_insert(db, StudentExamGroupResult, grp_result_rows, stats=stats)
    batched_insert(db, ExamAuditLog, exam_audit_rows, stats=stats)
    batched_insert(db, HistoricalExamResult, hist_rows, stats=stats)
    batched_insert(db, HistoricalExamSubjectResult, hist_sub_rows, stats=stats)
    db.flush()


def generate_practice_exams_and_attempts(
    db: Session,
    scale: ScaleConfig,
    rng: random.Random,
    stats: MegaStats,
    profiles: list[StudentProfile],
    catalog: ResourceCatalog,
) -> None:
    """Generate practice exams, booklets, questions, assignments, and varied attempts + answers."""
    now = datetime.now(timezone.utc)
    cached_booklet_pdf = create_minimal_pdf_bytes("Valhalla Practice Booklet", "Questions 1-40")
    cached_solution_pdf = create_minimal_pdf_bytes("Valhalla Practice Solutions", "Answer Explanations")

    track_list = list(catalog.tracks_by_key.values())
    students_by_gt: dict[tuple[str, uuid.UUID], list[StudentProfile]] = {}
    for sp in profiles:
        if sp.persona_tag == "mega_empty":
            continue
        key = (sp.user.grade or "11", sp.user.academic_track_id)
        students_by_gt.setdefault(key, []).append(sp)

    pe_rows: list[dict[str, Any]] = []
    booklet_rows: list[dict[str, Any]] = []
    rg_rows: list[dict[str, Any]] = []
    q_rows: list[dict[str, Any]] = []
    pa_rows: list[dict[str, Any]] = []
    attempt_rows: list[dict[str, Any]] = []
    b_attempt_rows: list[dict[str, Any]] = []
    ans_rows: list[dict[str, Any]] = []

    pe_specs: list[dict[str, Any]] = []
    # Guarantee two dedicated exams for mega_active_exam (Grade 12 Math)
    math_trk = catalog.tracks_by_key["math"]
    pe_specs.append(
        {
            "title": f"{DEMO_TITLE_PREFIX} آزمون تمرینی ویژه پایه ۱۲ ریاضی (در حال برگزاری)",
            "grade": "12",
            "track": math_trk,
            "q_count": 30,
            "n_booklets": 2,
            "is_timed": True,
            "allow_retake": False,
            "allow_resume": True,
            "is_sealed": False,
            "force_active_persona": True,
        }
    )
    pe_specs.append(
        {
            "title": f"{DEMO_TITLE_PREFIX} آزمون سرعتی حسابان و فیزیک ۱۲ (چندباره)",
            "grade": "12",
            "track": math_trk,
            "q_count": 20,
            "n_booklets": 1,
            "is_timed": True,
            "allow_retake": True,
            "allow_resume": True,
            "is_sealed": False,
            "force_retake_persona": True,
        }
    )

    for idx in range(max(0, scale.practice_exams_count - len(pe_specs))):
        trk = track_list[idx % len(track_list)]
        grade = GRADES[(idx // len(track_list)) % len(GRADES)]
        q_count = rng.choice([10, 15, 20, 30, 40])
        n_booklets = 2 if q_count >= 24 else 1
        is_sealed = idx < 2  # Two sealed exams across the dataset
        allow_retake = (not is_sealed) and (idx % 3 == 0)
        allow_resume = (idx % 2 == 0)
        is_timed = (idx % 5 != 4) or is_sealed
        grade_fa = {"10": "دهم", "11": "یازدهم", "12": "دوازدهم"}[grade]
        pe_specs.append(
            {
                "title": f"{DEMO_TITLE_PREFIX} آزمون تمرینی {trk.name} {grade_fa} #{idx + 1}",
                "grade": grade,
                "track": trk,
                "q_count": q_count,
                "n_booklets": n_booklets,
                "is_timed": is_timed,
                "allow_retake": allow_retake,
                "allow_resume": allow_resume,
                "is_sealed": is_sealed,
            }
        )

    for e_idx, spec in enumerate(pe_specs):
        exam_id = deterministic_uuid(rng)
        trk = spec["track"]
        q_count = spec["q_count"]
        created = now - timedelta(days=rng.randint(30, 280))
        starts_at = created + timedelta(days=1) if spec["is_sealed"] else None
        deadline_at = starts_at + timedelta(hours=4) if spec["is_sealed"] else (now + timedelta(days=14) if e_idx % 4 == 0 else None)

        has_solution = (not spec["is_sealed"]) and (e_idx % 2 == 0)
        sol_path, sol_name = (None, None)
        if has_solution:
            sol_path, sol_name = write_mega_pdf(
                subfolder="practice_solutions",
                filename_prefix=f"sol_{exam_id.hex[:6]}",
                title=f"Solution Booklet {e_idx + 1}",
                subtitle=spec["grade"],
                stats=stats,
                rng=rng,
                cached_bytes=cached_solution_pdf,
            )

        # Build questions and answer key
        sub_ids = catalog.track_subject_ids[trk.id]
        rg1_id = deterministic_uuid(rng)
        rg2_id = deterministic_uuid(rng)
        rg_rows.append(
            {
                "id": rg1_id,
                "practice_exam_id": exam_id,
                "title": "بخش اول دروس تخصصی",
                "created_at": created,
            }
        )
        rg_rows.append(
            {
                "id": rg2_id,
                "practice_exam_id": exam_id,
                "title": "بخش دوم علوم و عمومی",
                "created_at": created,
            }
        )

        answer_key: dict[int, int] = {}
        mid_q = q_count // 2
        for q_num in range(1, q_count + 1):
            correct_ch = rng.randint(1, 4)
            answer_key[q_num] = correct_ch
            sid = sub_ids[(q_num - 1) % len(sub_ids)]
            rg_id = rg1_id if q_num <= mid_q else rg2_id
            q_rows.append(
                {
                    "id": deterministic_uuid(rng),
                    "practice_exam_id": exam_id,
                    "question_number": q_num,
                    "correct_choice": correct_ch,
                    "subject_id": sid,
                    "reporting_group_id": rg_id,
                }
            )

        sealed_payload = None
        results_processed_at = None
        if spec["is_sealed"]:
            sealed_payload = seal_answer_keys(exam_id, answer_key, "MegaSealKey2026!")
            results_processed_at = deadline_at + timedelta(minutes=35) if deadline_at else None

        pe_rows.append(
            {
                "id": exam_id,
                "title": spec["title"][:150],
                "description": f"آزمون تمرینی استاندارد ({q_count} سوال) ویژه پایه {spec['grade']} رشته {trk.name}",
                "grade": spec["grade"],
                "academic_track_id": trk.id,
                "is_timed": spec["is_timed"],
                "is_active": True,
                "allow_retake": spec["allow_retake"],
                "allow_resume": spec["allow_resume"],
                "is_sealed_exam": spec["is_sealed"],
                "starts_at": starts_at,
                "deadline_at": deadline_at,
                "sealed_answer_key": sealed_payload,
                "results_processed_at": results_processed_at,
                "failed_unlock_attempts": 0,
                "unlock_locked_until": None,
                "solution_pdf_path": sol_path,
                "solution_pdf_name": sol_name,
                "created_at": created,
                "updated_at": created,
            }
        )

        # Booklets
        exam_booklets: list[dict[str, Any]] = []
        if spec["n_booklets"] == 1:
            b_path, b_name = write_mega_pdf(
                subfolder="practice_booklets",
                filename_prefix=f"bk_{exam_id.hex[:6]}_1",
                title=f"Practice Booklet 1",
                subtitle=f"Q 1-{q_count}",
                stats=stats,
                rng=rng,
                cached_bytes=cached_booklet_pdf,
            )
            b1 = {
                "id": deterministic_uuid(rng),
                "practice_exam_id": exam_id,
                "order_index": 1,
                "title": "دفترچه جامع سوالات",
                "pdf_file_path": b_path,
                "pdf_file_name": b_name,
                "question_start": 1,
                "question_end": q_count,
                "duration_minutes": max(15, q_count * 2) if spec["is_timed"] else None,
                "created_at": created,
            }
            booklet_rows.append(b1)
            exam_booklets.append(b1)
        else:
            b1_path, b1_name = write_mega_pdf(
                subfolder="practice_booklets",
                filename_prefix=f"bk_{exam_id.hex[:6]}_1",
                title="Practice Booklet 1",
                subtitle=f"Q 1-{mid_q}",
                stats=stats,
                rng=rng,
                cached_bytes=cached_booklet_pdf,
            )
            b2_path, b2_name = write_mega_pdf(
                subfolder="practice_booklets",
                filename_prefix=f"bk_{exam_id.hex[:6]}_2",
                title="Practice Booklet 2",
                subtitle=f"Q {mid_q + 1}-{q_count}",
                stats=stats,
                rng=rng,
                cached_bytes=cached_booklet_pdf,
            )
            b1 = {
                "id": deterministic_uuid(rng),
                "practice_exam_id": exam_id,
                "order_index": 1,
                "title": "دفترچه اول (تخصصی ۱)",
                "pdf_file_path": b1_path,
                "pdf_file_name": b1_name,
                "question_start": 1,
                "question_end": mid_q,
                "duration_minutes": max(15, mid_q * 2) if spec["is_timed"] else None,
                "created_at": created,
            }
            b2 = {
                "id": deterministic_uuid(rng),
                "practice_exam_id": exam_id,
                "order_index": 2,
                "title": "دفترچه دوم (تخصصی ۲)",
                "pdf_file_path": b2_path,
                "pdf_file_name": b2_name,
                "question_start": mid_q + 1,
                "question_end": q_count,
                "duration_minutes": max(15, (q_count - mid_q) * 2) if spec["is_timed"] else None,
                "created_at": created,
            }
            booklet_rows.extend([b1, b2])
            exam_booklets.extend([b1, b2])

        # Assignments & Attempts
        eligible = students_by_gt.get((spec["grade"], trk.id), [])
        for s_idx, sp in enumerate(eligible):
            student = sp.user
            pa_rows.append(
                {
                    "id": deterministic_uuid(rng),
                    "practice_exam_id": exam_id,
                    "student_id": student.id,
                    "created_at": created,
                }
            )

            # Decide how many attempts to create for this student
            if spec.get("force_active_persona"):
                if sp.persona_tag == "mega_active_exam":
                    attempt_modes = ["in_progress"]
                elif rng.random() < 0.65:
                    attempt_modes = ["completed_manual"]
                else:
                    continue
            elif spec.get("force_retake_persona"):
                if sp.persona_tag == "mega_active_exam":
                    attempt_modes = ["completed_manual", "completed_manual"]
                elif rng.random() < 0.70:
                    attempt_modes = ["completed_manual"]
                else:
                    continue
            else:
                if sp.persona_tag != "mega_top" and rng.random() > 0.70:
                    continue
                if spec["allow_retake"] and rng.random() < 0.25:
                    attempt_modes = ["completed_expired", "completed_manual"]
                elif (not spec["is_sealed"]) and s_idx == len(eligible) - 1 and e_idx % 4 == 1:
                    attempt_modes = ["in_progress"]
                elif rng.random() < 0.20:
                    attempt_modes = ["completed_expired"]
                else:
                    attempt_modes = ["completed_manual"]

            for a_idx, mode in enumerate(attempt_modes):
                attempt_id = deterministic_uuid(rng)
                is_in_progress = mode == "in_progress"
                is_expired = mode == "completed_expired"
                started_at = (
                    now - timedelta(minutes=12)
                    if is_in_progress
                    else created + timedelta(days=2 + a_idx * 4, hours=rng.randint(8, 18))
                )
                if started_at > now:
                    started_at = now - timedelta(hours=6)

                total_dur = sum((b["duration_minutes"] or 25) for b in exam_booklets)
                if is_in_progress:
                    completed_at = None
                elif is_expired:
                    completed_at = started_at + timedelta(minutes=total_dur)
                else:
                    completed_at = started_at + timedelta(minutes=max(10, int(total_dur * rng.uniform(0.65, 0.95))))

                # Archetype accuracy (+ slight boost on retakes)
                if sp.archetype == "top":
                    acc_prob = min(0.92, 0.80 + a_idx * 0.06)
                    blank_prob = 0.10
                elif sp.archetype == "improving":
                    acc_prob = min(0.85, 0.58 + a_idx * 0.10)
                    blank_prob = 0.18
                else:
                    acc_prob = 0.42
                    blank_prob = 0.24

                total_corr = 0
                total_inc = 0
                total_blank = 0

                b_offset_min = 0
                for b_idx, bk in enumerate(exam_booklets):
                    if is_in_progress and b_idx > 0:
                        # Booklet 2 not opened yet
                        break

                    bk_dur = bk["duration_minutes"] or 30
                    b_start = started_at + timedelta(minutes=b_offset_min)
                    b_exp = b_start + timedelta(minutes=bk_dur) if spec["is_timed"] else None
                    b_locked = not is_in_progress
                    b_locked_at = (b_exp if is_expired and b_exp else completed_at) if b_locked else None
                    b_offset_min += bk_dur

                    ba_id = deterministic_uuid(rng)
                    b_attempt_rows.append(
                        {
                            "id": ba_id,
                            "attempt_id": attempt_id,
                            "booklet_id": bk["id"],
                            "started_at": b_start,
                            "expires_at": b_exp,
                            "is_locked": b_locked,
                            "locked_at": b_locked_at,
                        }
                    )

                    q_start = bk["question_start"]
                    q_end = bk["question_end"]
                    cutoff_q = q_start + max(3, (q_end - q_start) // 2) if is_in_progress else q_end

                    for q_num in range(q_start, q_end + 1):
                        if is_in_progress and q_num > cutoff_q:
                            # Unreached questions in active attempt
                            continue

                        corr_choice = answer_key[q_num]
                        r_val = rng.random()
                        if r_val < blank_prob:
                            sel_choice = None
                            is_corr = None
                            total_blank += 1
                        elif r_val < blank_prob + (1.0 - blank_prob) * acc_prob:
                            sel_choice = corr_choice
                            is_corr = True
                            total_corr += 1
                        else:
                            sel_choice = ((corr_choice + rng.randint(0, 2)) % 4) + 1
                            is_corr = False
                            total_inc += 1

                        ans_ts = b_start + timedelta(minutes=max(1, q_num - q_start + 1))
                        ans_rows.append(
                            {
                                "id": deterministic_uuid(rng),
                                "attempt_id": attempt_id,
                                "booklet_attempt_id": ba_id,
                                "question_number": q_num,
                                "selected_choice": sel_choice,
                                "is_correct": is_corr,
                                "created_at": ans_ts,
                                "updated_at": ans_ts,
                            }
                        )

                if is_in_progress:
                    overall_pct = 0.0
                    # Unanswered questions in unreached part still exist conceptually; keep 0 during IN_PROGRESS
                else:
                    overall_pct = round(((3 * total_corr - total_inc) / (3 * q_count)) * 100.0, 2)

                viewed_at = (completed_at + timedelta(hours=2)) if (completed_at and rng.random() < 0.75) else None
                attempt_rows.append(
                    {
                        "id": attempt_id,
                        "student_id": student.id,
                        "practice_exam_id": exam_id,
                        "is_timed": spec["is_timed"],
                        "status": "IN_PROGRESS" if is_in_progress else "COMPLETED",
                        "started_at": started_at,
                        "completed_at": completed_at,
                        "result_viewed_at": viewed_at,
                        "active_session_id": None,
                        "multi_device_attempts": 0,
                        "last_multi_device_at": None,
                        "total_correct": total_corr,
                        "total_incorrect": total_inc,
                        "total_unanswered": total_blank,
                        "overall_percentage": overall_pct,
                        "created_at": started_at,
                        "updated_at": completed_at or started_at,
                    }
                )

    batched_insert(db, PracticeExam, pe_rows, stats=stats)
    batched_insert(db, PracticeExamBooklet, booklet_rows, stats=stats)
    batched_insert(db, PracticeExamReportingGroup, rg_rows, stats=stats)
    batched_insert(db, PracticeExamQuestion, q_rows, stats=stats)
    batched_insert(db, PracticeExamAssignment, pa_rows, stats=stats)
    batched_insert(db, StudentPracticeAttempt, attempt_rows, stats=stats)
    batched_insert(db, StudentPracticeBookletAttempt, b_attempt_rows, stats=stats)
    batched_insert(db, StudentPracticeAnswer, ans_rows, stats=stats)
    db.flush()

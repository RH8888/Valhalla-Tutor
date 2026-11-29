"""Study plans, assignments, and completion audit logs generator for mega demo."""
from __future__ import annotations

import random
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.core.timezone import today_local
from app.models.plan import CompletionAuditAction, CompletionAuditLog, PlanAssignment, PlanStatus, StudyPlan, TaskType
from app.models.user import User
from scripts.demo_mega_common import DEMO_TITLE_PREFIX, MegaStats, ScaleConfig, batched_insert, deterministic_uuid
from scripts.demo_mega_curriculum import ResourceCatalog, StudentProfile

CUSTOM_TASK_TITLES = [
    "مرور نکات مهم و خلاصه‌نویسی",
    "تحلیل تست‌های علامت‌دار هفته گذشته",
    "حل آزمون زمان‌دار مبحثی",
    "تورق سریع جزوه و فرمول‌ها",
    "رفع اشکال و بررسی اشتباهات متداول",
    "آمادگی برای آزمون آزمایشی پیش‌رو",
]


def _most_recent_saturday(ref: date) -> date:
    # Python weekday: Mon=0 .. Sat=5, Sun=6
    days_since_sat = (ref.weekday() - 5) % 7
    return ref - timedelta(days=days_since_sat)


def _build_resource_lookup(catalog: ResourceCatalog) -> tuple[dict, dict]:
    """Index books and courses by (subject_id, grade) with subject_id fallback."""
    books_by_sub_grade: dict[tuple[uuid.UUID, str], list[dict[str, Any]]] = {}
    books_by_sub: dict[uuid.UUID, list[dict[str, Any]]] = {}
    for b in catalog.books:
        books_by_sub_grade.setdefault((b["subject_id"], b["grade"]), []).append(b)
        books_by_sub.setdefault(b["subject_id"], []).append(b)

    courses_by_sub_grade: dict[tuple[uuid.UUID, str], list[dict[str, Any]]] = {}
    courses_by_sub: dict[uuid.UUID, list[dict[str, Any]]] = {}
    for c in catalog.courses:
        courses_by_sub_grade.setdefault((c["subject_id"], c["grade"]), []).append(c)
        courses_by_sub.setdefault(c["subject_id"], []).append(c)

    return (books_by_sub_grade, books_by_sub), (courses_by_sub_grade, courses_by_sub)


def generate_plans_and_assignments(
    db: Session,
    scale: ScaleConfig,
    rng: random.Random,
    stats: MegaStats,
    tutor: User,
    profiles: list[StudentProfile],
    catalog: ResourceCatalog,
) -> None:
    """Generate archived, published, and draft study plans with dense assignments and completion audits."""
    today = today_local("Asia/Tehran")
    current_sat = _most_recent_saturday(today)

    (books_sg, books_s), (courses_sg, courses_s) = _build_resource_lookup(catalog)

    plan_rows: list[dict[str, Any]] = []
    assignment_rows: list[dict[str, Any]] = []
    audit_rows: list[dict[str, Any]] = []

    for p_idx, sp in enumerate(profiles):
        if sp.persona_tag == "mega_empty":
            continue

        student = sp.user
        grade = student.grade or "11"
        sub_ids = sp.effective_subject_ids or list(catalog.subjects_by_id.keys())

        if sp.archetype == "inactive":
            n_archived = max(2, scale.archived_plans_per_student // 2)
            has_published = False
            has_draft = False
        elif sp.persona_tag == "mega_top":
            n_archived = max(12, scale.archived_plans_per_student)
            has_published = True
            has_draft = True
        else:
            n_archived = scale.archived_plans_per_student
            has_published = True
            has_draft = (rng.random() < scale.draft_plan_ratio)

        # Spread archived plans evenly over the last ~50 weeks (350 days)
        week_offsets = sorted(
            rng.sample(range(2, 50), k=min(n_archived, 48)),
            reverse=True,
        )
        plans_to_build: list[tuple[str, date, date, str, float]] = []
        for idx_w, weeks_ago in enumerate(week_offsets):
            start_d = current_sat - timedelta(weeks=weeks_ago)
            duration_days = 14 if idx_w % 3 == 0 else 7
            end_d = min(current_sat - timedelta(days=1), start_d + timedelta(days=duration_days - 1))
            if end_d < start_d:
                end_d = start_d
            progress_ratio = (idx_w + 1) / max(1, len(week_offsets))
            plans_to_build.append(
                (
                    f"{DEMO_TITLE_PREFIX} برنامه مطالعاتی هفته {len(week_offsets) - idx_w}"[:150],
                    start_d,
                    end_d,
                    PlanStatus.ARCHIVED.value,
                    progress_ratio,
                )
            )

        if has_published:
            pub_end = current_sat + timedelta(days=6)
            plans_to_build.append(
                (
                    f"{DEMO_TITLE_PREFIX} برنامه فعال هفته جاری"[:150],
                    current_sat,
                    pub_end,
                    PlanStatus.PUBLISHED.value,
                    1.0,
                )
            )

        if has_draft:
            next_sat = current_sat + timedelta(days=7)
            plans_to_build.append(
                (
                    f"{DEMO_TITLE_PREFIX} پیش‌نویس برنامه هفته آینده"[:150],
                    next_sat,
                    next_sat + timedelta(days=6),
                    PlanStatus.DRAFT.value,
                    1.0,
                )
            )

        for plan_title, start_d, end_d, status_val, prog_ratio in plans_to_build:
            plan_id = deterministic_uuid(rng)
            plan_created = datetime.combine(start_d - timedelta(days=1), time(10, 0), tzinfo=timezone.utc)
            plan_rows.append(
                {
                    "id": plan_id,
                    "student_id": student.id,
                    "tutor_id": tutor.id,
                    "title": plan_title,
                    "start_date": start_d,
                    "end_date": end_d,
                    "status": status_val,
                    "created_at": plan_created,
                    "updated_at": plan_created,
                }
            )

            # Determine completion probability for past days in this plan
            if sp.archetype == "top":
                comp_prob = 0.92
            elif sp.archetype == "improving":
                comp_prob = 0.52 + 0.36 * prog_ratio
            elif sp.archetype == "inconsistent":
                comp_prob = 0.48
            else:
                comp_prob = 0.42

            total_days = (end_d - start_d).days + 1
            tasks_per_day = 3 if total_days <= 7 else 2
            # Keep total assignments per plan around 18-26
            for day_off in range(total_days):
                sched_d = start_d + timedelta(days=day_off)
                n_tasks = tasks_per_day if day_off % 2 == 0 else max(2, tasks_per_day - 1)
                if sp.persona_tag == "mega_top":
                    n_tasks = 4 if day_off % 2 == 0 else 3

                chosen_subs = [sub_ids[(day_off + t_i + p_idx) % len(sub_ids)] for t_i in range(n_tasks)]
                for order_i, sid in enumerate(chosen_subs, start=1):
                    sub_obj = catalog.subjects_by_id[sid]
                    roll = rng.random()
                    # Choose task type (TEST ~50%, VIDEO ~30%, CUSTOM ~20%)
                    if roll < 0.50:
                        t_type = TaskType.TEST.value
                    elif roll < 0.80:
                        t_type = TaskType.VIDEO.value
                    else:
                        t_type = TaskType.CUSTOM.value

                    book_id = None
                    book_ch_id = None
                    test_start = None
                    test_end = None
                    test_cnt = None
                    book_snap = None
                    book_ch_snap = None

                    course_id = None
                    course_ch_id = None
                    vid_start = None
                    vid_end = None
                    vid_cnt = None
                    course_snap = None
                    course_ch_snap = None

                    rec_dur = rng.choice([30, 45, 60, 75, 90, 105])
                    est_dur = None
                    is_est = False

                    if t_type == TaskType.TEST.value:
                        pool = books_sg.get((sid, grade)) or books_s.get(sid) or catalog.books
                        book = pool[rng.randrange(len(pool))]
                        chapters = catalog.book_chapters_by_book[book["id"]]
                        ch = chapters[rng.randrange(len(chapters))]
                        max_t = ch["test_count"]
                        t_start = rng.randint(1, max(1, max_t - 25))
                        span = rng.randint(15, min(40, max_t - t_start + 1))
                        t_end = min(max_t, t_start + span - 1)
                        book_id = book["id"]
                        book_ch_id = ch["id"]
                        test_start = t_start
                        test_end = t_end
                        test_cnt = t_end - t_start + 1
                        book_snap = book["title"][:200]
                        book_ch_snap = ch["title"][:200]
                        title_str = f"{book['title']}: {ch['title']} (تست {t_start}-{t_end})"[:200]
                        if rng.random() < 0.45:
                            is_est = True
                            est_dur = max(15, int(test_cnt * 1.8))
                    elif t_type == TaskType.VIDEO.value:
                        pool = courses_sg.get((sid, grade)) or courses_s.get(sid) or catalog.courses
                        course = pool[rng.randrange(len(pool))]
                        chapters = catalog.course_chapters_by_course[course["id"]]
                        ch = chapters[rng.randrange(len(chapters))]
                        max_v = ch["video_count"]
                        v_start = rng.randint(1, max(1, max_v - 2))
                        v_end = min(max_v, v_start + rng.randint(1, 3) - 1)
                        course_id = course["id"]
                        course_ch_id = ch["id"]
                        vid_start = v_start
                        vid_end = v_end
                        vid_cnt = v_end - v_start + 1
                        course_snap = f"{course['teacher_name']} - {course['name']}"[:200]
                        course_ch_snap = ch["name"][:200]
                        title_str = f"{course['teacher_name']}: {ch['name']} (جلسه {v_start}-{v_end})"[:200]
                        if rng.random() < 0.40:
                            is_est = True
                            est_dur = vid_cnt * 35
                    else:
                        c_title = CUSTOM_TASK_TITLES[(day_off + order_i) % len(CUSTOM_TASK_TITLES)]
                        title_str = f"{c_title} - {sub_obj.name}"[:200]

                    assign_id = deterministic_uuid(rng)
                    is_past_or_today = sched_d <= today and status_val != PlanStatus.DRAFT.value

                    is_completed = False
                    completed_at = None
                    actual_dur = None

                    if is_past_or_today:
                        did_complete = rng.random() < comp_prob
                        if did_complete:
                            is_completed = True
                            comp_hour = rng.randint(11, 19)  # UTC ~ 14:30-22:30 Tehran
                            comp_min = rng.randint(0, 59)
                            completed_at = datetime.combine(sched_d, time(comp_hour, comp_min), tzinfo=timezone.utc)
                            variance = rng.uniform(0.80, 1.30)
                            actual_dur = max(10, int(rec_dur * variance))

                            audit_rows.append(
                                {
                                    "id": deterministic_uuid(rng),
                                    "assignment_id": assign_id,
                                    "student_id": student.id,
                                    "performed_by_id": student.id,
                                    "action": CompletionAuditAction.COMPLETED.value,
                                    "recorded_completed_at": completed_at,
                                    "actual_duration_minutes": actual_dur,
                                    "note": None,
                                    "created_at": completed_at,
                                }
                            )

                            # Occasional undo or tutor reset to exercise audit logs
                            if sp.archetype in ("inconsistent", "improving") and rng.random() < 0.06:
                                undo_at = completed_at + timedelta(minutes=18)
                                undo_action = (
                                    CompletionAuditAction.STUDENT_UNDO.value
                                    if rng.random() < 0.75
                                    else CompletionAuditAction.RESET.value
                                )
                                actor = student.id if undo_action == CompletionAuditAction.STUDENT_UNDO.value else tutor.id
                                audit_rows.append(
                                    {
                                        "id": deterministic_uuid(rng),
                                        "assignment_id": assign_id,
                                        "student_id": student.id,
                                        "performed_by_id": actor,
                                        "action": undo_action,
                                        "recorded_completed_at": completed_at,
                                        "actual_duration_minutes": actual_dur,
                                        "note": "بازگردانی وضعیت تکلیف" if actor == student.id else "اصلاح توسط مشاور",
                                        "created_at": undo_at,
                                    }
                                )
                                if rng.random() < 0.5:
                                    # Left undone
                                    is_completed = False
                                    completed_at = None
                                    actual_dur = None
                                else:
                                    # Re-completed later
                                    re_comp = undo_at + timedelta(hours=2)
                                    completed_at = re_comp
                                    actual_dur = max(10, actual_dur + 5)
                                    audit_rows.append(
                                        {
                                            "id": deterministic_uuid(rng),
                                            "assignment_id": assign_id,
                                            "student_id": student.id,
                                            "performed_by_id": student.id,
                                            "action": CompletionAuditAction.COMPLETED.value,
                                            "recorded_completed_at": re_comp,
                                            "actual_duration_minutes": actual_dur,
                                            "note": None,
                                            "created_at": re_comp,
                                        }
                                    )

                    assignment_rows.append(
                        {
                            "id": assign_id,
                            "study_plan_id": plan_id,
                            "student_id": student.id,
                            "subject_id": sid,
                            "task_type": t_type,
                            "scheduled_date": sched_d,
                            "display_order": order_i,
                            "title": title_str,
                            "description": f"تکلیف برنامه‌ریزی‌شده {sub_obj.name}",
                            "recommended_duration_minutes": rec_dur,
                            "estimated_duration_minutes": est_dur,
                            "is_estimated": is_est,
                            "course_id": course_id,
                            "course_chapter_id": course_ch_id,
                            "video_start_num": vid_start,
                            "video_end_num": vid_end,
                            "video_count": vid_cnt,
                            "course_name_snapshot": course_snap,
                            "course_chapter_name_snapshot": course_ch_snap,
                            "book_id": book_id,
                            "book_chapter_id": book_ch_id,
                            "test_start_num": test_start,
                            "test_end_num": test_end,
                            "test_count": test_cnt,
                            "book_title_snapshot": book_snap,
                            "book_chapter_title_snapshot": book_ch_snap,
                            "is_completed": is_completed,
                            "completed_at": completed_at,
                            "actual_duration_minutes": actual_dur,
                            "created_at": plan_created,
                            "updated_at": completed_at or plan_created,
                        }
                    )

    batched_insert(db, StudyPlan, plan_rows, stats=stats)
    batched_insert(db, PlanAssignment, assignment_rows, stats=stats)
    batched_insert(db, CompletionAuditLog, audit_rows, stats=stats)
    db.flush()

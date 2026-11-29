"""Meetings, scheduler proposals, and messaging conversations generator for mega demo."""
from __future__ import annotations

import json
import random
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.core.timezone import get_timezone, today_local, to_utc
from app.models.meeting import (
    MeetingReminder,
    MeetingRescheduleHistory,
    MeetingStatus,
    MeetingType,
    ProposalStatus,
    TutorMeeting,
    WeeklyScheduleItem,
    WeeklyScheduleProposal,
)
from app.models.message import Conversation, Message
from app.models.user import User
from app.services.scheduler_service import get_default_daily_availability, get_target_week_start
from scripts.demo_mega_common import DEMO_TITLE_PREFIX, MegaStats, ScaleConfig, batched_insert, deterministic_uuid
from scripts.demo_mega_curriculum import StudentProfile

MEETING_NOTES_POOL = [
    "بررسی روند مطالعه هفتگی و تحلیل تراز آزمون اخیر",
    "تنظیم برنامه فشرده برای رفع اشکال مباحث پایه",
    "ارزیابی عملکرد تست‌زنی و مدیریت زمان در آزمون",
    "مشاوره انتخاب منابع تکمیلی و برنامه‌ریزی ماه آینده",
    "پیگیری تکالیف عقب‌افتاده و اصلاح ساعت مطالعه",
    "جمع‌بندی مباحث نیم‌سال اول و مرور نکات کلیدی",
]

RESCHEDULE_REASONS = [
    "تداخل با کلاس مدرسه دانش‌آموز",
    "درخواست جابجایی ساعت توسط دانش‌آموز",
    "تغییر برنامه آزمون آزمایشی آخر هفته",
    "جابجایی از طریق زمان‌بندی هوشمند",
]

STUDENT_MSG_POOL = [
    "سلام استاد، خسته نباشید. برنامه این هفته رو کامل انجام دادم فقط در تست‌های فصل سوم کمی کند بودم.",
    "سلام استاد، برای آزمون جمعه چند تا مبحث رو هنوز مرور نکردم، پیشنهادتون چیه؟",
    "استاد ببخشید ساعت جلسه هفتگی رو میشه نیم ساعت جابجا کنیم؟",
    "کارنامه آزمون رو بارگذاری کردم، درصد فیزیکم نسبت به مرحله قبل خیلی بهتر شده.",
    "سلام استاد، توی درس شیمی بخش استوکیومتری به مشکل خوردم، نیاز به تمرین بیشتر دارم.",
    "ممنون از راهنماییتون، روش مرور تورق خیلی کمک کرد.",
    "استاد آزمون تمرینی جدید رو باز کردم، تا امشب تمومش می‌کنم.",
    "سلام، امروز به خاطر امتحان مدرسه فقط تونستم دو تا از تکالیف رو بزنم، فردا جبران می‌کنم.",
]

TUTOR_MSG_POOL = [
    "سلام عزیز، عالیه! برای سرعت عمل بیشتر حتماً تست‌های زمان‌دار ۱۰تایی بزن.",
    "سلام، نگران نباش؛ اولویت رو بذار روی مباحث پرتکرار و آزمون‌دار.",
    "حتماً، ساعت جلسه رو برات تنظیم می‌کنم و توی تقویم ثبت میشه.",
    "آفرین به پشتکارت! نمودار پیشرفتت توی کارنامه خیلی امیدوارکننده‌ست.",
    "برای استوکیومتری فصل مربوطه رو از کتاب خیلی سبز دوباره مرور کن و ۵۰ تست بزن.",
    "خواهش می‌کنم، همین روند منظم رو ادامه بده تا نتیجه عالی بگیری.",
    "موفق باشی، بعد از ثبت پاسخ‌ها تحلیل خطاهات رو هم بنویس.",
    "موردی نیست، تکالیف باقی‌مونده رو توی برنامه فردا تقسیم می‌کنیم.",
]


def _most_recent_saturday(ref: date) -> date:
    days_since_sat = (ref.weekday() - 5) % 7
    return ref - timedelta(days=days_since_sat)


def generate_meetings_and_scheduler(
    db: Session,
    scale: ScaleConfig,
    rng: random.Random,
    stats: MegaStats,
    tutor: User,
    profiles: list[StudentProfile],
) -> None:
    """Generate non-overlapping TutorMeetings, reschedule history, reminders, and scheduler proposals."""
    tz_name = tutor.timezone or "Asia/Tehran"
    tz = get_timezone(tz_name)
    now = datetime.now(timezone.utc)
    today = today_local(tz_name)

    non_empty = [sp for sp in profiles if sp.persona_tag != "mega_empty"]
    if not non_empty:
        return

    # Candidate daily local start hours (each slot 45 min, spaced 1 hour apart: 09:00..20:00 -> 12 non-overlapping slots/day)
    candidate_hours = list(range(9, 21))
    start_date = today - timedelta(days=180)
    end_date = today + timedelta(days=28)
    total_days = (end_date - start_date).days + 1

    # Build a pool of (date, hour) slots and sample without overlap
    all_slots: list[tuple[date, int]] = []
    for d_off in range(total_days):
        d = start_date + timedelta(days=d_off)
        for h in candidate_hours:
            all_slots.append((d, h))

    rng.shuffle(all_slots)
    target_count = min(scale.total_meetings_target, len(all_slots))
    selected_slots = sorted(all_slots[:target_count], key=lambda x: (x[0], x[1]))

    meeting_rows: list[dict[str, Any]] = []
    resched_rows: list[dict[str, Any]] = []
    reminder_rows: list[dict[str, Any]] = []

    # Group created meetings by week Saturday so we can attach APPROVED WeeklyScheduleProposals
    meetings_by_week: dict[date, list[dict[str, Any]]] = {}

    mega_top_sp = next((sp for sp in non_empty if sp.persona_tag == "mega_top"), None)

    for idx, (m_date, m_hour) in enumerate(selected_slots):
        if mega_top_sp and idx % 18 == 0:
            sp = mega_top_sp
        else:
            sp = non_empty[idx % len(non_empty)]
            if sp.archetype == "inactive" and m_date >= today - timedelta(days=30):
                sp = non_empty[(idx + 3) % len(non_empty)]

        dur = rng.choice([30, 45, 45, 60])
        local_start = datetime.combine(m_date, time(m_hour, 0), tzinfo=tz)
        local_end = local_start + timedelta(minutes=dur)
        utc_start = to_utc(local_start)
        utc_end = to_utc(local_end)

        is_future = utc_start >= now
        if is_future:
            status = MeetingStatus.CANCELLED.value if rng.random() < 0.08 else MeetingStatus.SCHEDULED.value
        else:
            r = rng.random()
            if r < 0.82:
                status = MeetingStatus.COMPLETED.value
            elif r < 0.92:
                status = MeetingStatus.CANCELLED.value
            else:
                status = MeetingStatus.STUDENT_ABSENT.value

        m_type = MeetingType.ONLINE.value if rng.random() < 0.75 else MeetingType.OFFLINE.value
        m_id = deterministic_uuid(rng)
        m_url = f"https://meet.valhalla.test/room/{m_id.hex[:8]}" if m_type == MeetingType.ONLINE.value else None
        m_loc = f"دفتر آموزشگاه - اتاق {rng.randint(1, 5)}" if m_type == MeetingType.OFFLINE.value else None
        rem_min = rng.choice([15, 30]) if rng.random() < 0.85 else None
        created_at = utc_start - timedelta(days=rng.randint(2, 10))
        notif_sent = created_at + timedelta(minutes=2) if status != MeetingStatus.CANCELLED.value else None

        m_row = {
            "id": m_id,
            "tutor_id": tutor.id,
            "student_id": sp.user.id,
            "start_time": utc_start,
            "end_time": utc_end,
            "duration_minutes": dur,
            "meeting_type": m_type,
            "meeting_url": m_url,
            "location": m_loc,
            "notes": f"{DEMO_TITLE_PREFIX} {MEETING_NOTES_POOL[idx % len(MEETING_NOTES_POOL)]}",
            "status": status,
            "reminder_minutes": rem_min,
            "notification_sent_at": notif_sent,
            "created_at": created_at,
            "updated_at": created_at,
        }
        meeting_rows.append(m_row)

        week_sat = _most_recent_saturday(m_date)
        meetings_by_week.setdefault(week_sat, []).append(
            {**m_row, "_local_date": m_date, "_local_hhmm": f"{m_hour:02d}:00"}
        )

        # Reschedule history for ~12% of meetings
        if rng.random() < 0.12:
            prev_start = utc_start - timedelta(hours=rng.choice([2, 3, 24]))
            prev_dur = dur
            resched_rows.append(
                {
                    "id": deterministic_uuid(rng),
                    "meeting_id": m_id,
                    "previous_start_time": prev_start,
                    "previous_end_time": prev_start + timedelta(minutes=prev_dur),
                    "previous_duration_minutes": prev_dur,
                    "new_start_time": utc_start,
                    "new_end_time": utc_end,
                    "new_duration_minutes": dur,
                    "reason": RESCHEDULE_REASONS[idx % len(RESCHEDULE_REASONS)],
                    "created_at": utc_start - timedelta(days=1),
                }
            )

        # Reminders
        if rem_min is not None:
            sched_for = utc_start - timedelta(minutes=rem_min)
            is_cancelled = status == MeetingStatus.CANCELLED.value
            is_past_rem = sched_for < now
            reminder_rows.append(
                {
                    "id": deterministic_uuid(rng),
                    "meeting_id": m_id,
                    "tutor_id": tutor.id,
                    "scheduled_for": sched_for,
                    "triggered_at": sched_for if (is_past_rem and not is_cancelled) else None,
                    "is_dismissed": is_past_rem and not is_cancelled,
                    "dismissed_at": (sched_for + timedelta(minutes=5)) if (is_past_rem and not is_cancelled) else None,
                    "is_cancelled": is_cancelled,
                    "created_at": created_at,
                    "updated_at": created_at,
                }
            )

    # WeeklyScheduleProposals (Approved historical, 1 Discarded, 1 Draft for next week)
    proposal_rows: list[dict[str, Any]] = []
    proposal_item_rows: list[dict[str, Any]] = []

    past_weeks = sorted([w for w in meetings_by_week.keys() if w < today], reverse=True)[:8]
    for w_idx, week_sat in enumerate(past_weeks):
        p_id = deterministic_uuid(rng)
        p_created = datetime.combine(week_sat - timedelta(days=2), time(11, 0), tzinfo=timezone.utc)
        avail = get_default_daily_availability(
            default_start="14:00",
            default_end="21:00",
            friday_start="09:00",
            friday_end="13:00",
            friday_mode="none" if w_idx % 3 == 0 else "custom",
        )
        proposal_rows.append(
            {
                "id": p_id,
                "tutor_id": tutor.id,
                "target_week_start": week_sat,
                "status": ProposalStatus.APPROVED.value,
                "avail_start_time_str": "14:00",
                "avail_end_time_str": "21:00",
                "daily_availability_json": json.dumps(avail),
                "created_at": p_created,
                "updated_at": p_created,
            }
        )
        for m in meetings_by_week[week_sat][:20]:
            proposal_item_rows.append(
                {
                    "id": deterministic_uuid(rng),
                    "proposal_id": p_id,
                    "student_id": m["student_id"],
                    "scheduled_date": m["_local_date"],
                    "start_time_str": m["_local_hhmm"],
                    "duration_minutes": m["duration_minutes"],
                    "meeting_type": m["meeting_type"],
                    "meeting_url": m["meeting_url"],
                    "location": m["location"],
                    "notes": m["notes"],
                    "preference_source": "Learned from completed sessions",
                    "is_manually_adjusted": rng.random() < 0.15,
                    "meeting_id": m["id"],
                    "created_at": p_created,
                }
            )

    # 1 Discarded + 1 Draft proposal for upcoming week
    next_sat = get_target_week_start(reference_date=today, tz_name=tz_name)
    for p_status in (ProposalStatus.DISCARDED.value, ProposalStatus.DRAFT.value):
        p_id = deterministic_uuid(rng)
        avail = get_default_daily_availability()
        proposal_rows.append(
            {
                "id": p_id,
                "tutor_id": tutor.id,
                "target_week_start": next_sat,
                "status": p_status,
                "avail_start_time_str": "14:00",
                "avail_end_time_str": "21:00",
                "daily_availability_json": json.dumps(avail),
                "created_at": now - timedelta(hours=3 if p_status == ProposalStatus.DRAFT.value else 24),
                "updated_at": now,
            }
        )
        sample_students = non_empty[: min(14, len(non_empty))]
        for idx_s, sp in enumerate(sample_students):
            d_off = idx_s % 6
            s_hour = 14 + (idx_s // 6) * 2
            proposal_item_rows.append(
                {
                    "id": deterministic_uuid(rng),
                    "proposal_id": p_id,
                    "student_id": sp.user.id,
                    "scheduled_date": next_sat + timedelta(days=d_off),
                    "start_time_str": f"{s_hour:02d}:00",
                    "duration_minutes": 45,
                    "meeting_type": MeetingType.ONLINE.value,
                    "meeting_url": f"https://meet.valhalla.test/draft/{idx_s + 1}",
                    "location": None,
                    "notes": f"{DEMO_TITLE_PREFIX} جلسه هفتگی پیشنهادی",
                    "preference_source": "Manually adjusted by tutor" if idx_s % 4 == 0 else "Learned preference",
                    "is_manually_adjusted": (idx_s % 4 == 0),
                    "meeting_id": None,
                    "created_at": now,
                }
            )

    batched_insert(db, TutorMeeting, meeting_rows, stats=stats)
    batched_insert(db, MeetingRescheduleHistory, resched_rows, stats=stats)
    batched_insert(db, MeetingReminder, reminder_rows, stats=stats)
    batched_insert(db, WeeklyScheduleProposal, proposal_rows, stats=stats)
    batched_insert(db, WeeklyScheduleItem, proposal_item_rows, stats=stats)
    db.flush()


def generate_conversations_and_messages(
    db: Session,
    scale: ScaleConfig,
    rng: random.Random,
    stats: MegaStats,
    tutor: User,
    profiles: list[StudentProfile],
) -> None:
    """Generate conversations for ~80% of students plus heavy 50-80 message threads."""
    now = datetime.now(timezone.utc)
    non_empty = [sp for sp in profiles if sp.persona_tag != "mega_empty"]
    if not non_empty:
        return

    # Always include mega_heavy_chat, mega_top, mega_active_exam in conversations
    must_include = [sp for sp in non_empty if sp.persona_tag in ("mega_heavy_chat", "mega_top", "mega_active_exam")]
    others = [sp for sp in non_empty if sp not in must_include]
    rng.shuffle(others)

    target_conv_count = max(len(must_include), int(len(non_empty) * 0.80))
    conv_students = must_include + others[: max(0, target_conv_count - len(must_include))]

    # Select heavy chat threads (always starting with mega_heavy_chat)
    heavy_set: set[uuid.UUID] = set()
    for sp in conv_students:
        if sp.persona_tag == "mega_heavy_chat":
            heavy_set.add(sp.user.id)
    for sp in conv_students:
        if len(heavy_set) >= scale.heavy_chat_threads:
            break
        heavy_set.add(sp.user.id)

    conv_rows: list[dict[str, Any]] = []
    msg_rows: list[dict[str, Any]] = []

    for c_idx, sp in enumerate(conv_students):
        student = sp.user
        is_heavy = student.id in heavy_set
        if sp.persona_tag == "mega_heavy_chat":
            msg_count = 76
            span_days = 240
        elif is_heavy:
            msg_count = rng.randint(52, 80)
            span_days = rng.randint(150, 320)
        else:
            msg_count = rng.randint(5, 20)
            span_days = rng.randint(14, 150)

        conv_id = deterministic_uuid(rng)
        conv_start = now - timedelta(days=span_days)
        unread_tail = rng.randint(1, 3) if (c_idx % 3 == 0 or sp.persona_tag == "mega_heavy_chat") else 0

        last_msg_at = conv_start
        for m_idx in range(msg_count):
            frac = (m_idx + 1) / (msg_count + 0.5)
            msg_ts = conv_start + timedelta(seconds=int(span_days * 86400 * frac))
            if msg_ts >= now:
                msg_ts = now - timedelta(minutes=(msg_count - m_idx) * 3)
            last_msg_at = msg_ts

            is_from_student = (m_idx % 2 == 0)
            if m_idx >= msg_count - unread_tail:
                # Keep trailing unread messages from student to test tutor unread badge!
                is_from_student = True
                is_read = False
                read_at = None
            else:
                is_read = True
                read_at = msg_ts + timedelta(minutes=rng.randint(5, 180))

            sender_id = student.id if is_from_student else tutor.id
            pool = STUDENT_MSG_POOL if is_from_student else TUTOR_MSG_POOL
            base_text = pool[(m_idx + c_idx) % len(pool)]
            content = f"{base_text} ({m_idx + 1})" if is_heavy else base_text

            msg_rows.append(
                {
                    "id": deterministic_uuid(rng),
                    "conversation_id": conv_id,
                    "sender_id": sender_id,
                    "content": content[:5000],
                    "is_read": is_read,
                    "read_at": read_at,
                    "created_at": msg_ts,
                }
            )

        conv_rows.append(
            {
                "id": conv_id,
                "student_id": student.id,
                "tutor_id": tutor.id,
                "last_message_at": last_msg_at,
                "created_at": conv_start,
                "updated_at": last_msg_at,
            }
        )

    batched_insert(db, Conversation, conv_rows, stats=stats)
    batched_insert(db, Message, msg_rows, stats=stats)
    db.flush()

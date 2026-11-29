"""Curriculum, books, video courses, tutor resolution, and student generation for mega demo."""
from __future__ import annotations

import random
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import hash_password
from app.core.timezone import now_utc
from app.models.book import Book, BookChapter
from app.models.course import Course, CourseChapter
from app.models.subject import Subject, SubjectGrade
from app.models.track import AcademicTrack, student_custom_subjects, track_subjects
from app.models.user import User, UserRole
from scripts.demo_mega_common import (
    DEFAULT_DEMO_PASSWORD,
    DEMO_EMAIL_DOMAIN,
    DEMO_TAG_MARKER,
    DEMO_TITLE_PREFIX,
    PERSIAN_FIRST_NAMES,
    PERSIAN_LAST_NAMES,
    MegaStats,
    ScaleConfig,
    batched_insert,
    deterministic_uuid,
)

GRADES = ["10", "11", "12"]

TRACK_DEFS = [
    {
        "key": "math",
        "name": "ریاضی",
        "alt_names": ["ریاضی فیزیک", "ریاضی"],
        "description": "رشته علوم ریاضی و فنی",
        "is_default": True,
        "subjects": ["حسابان", "هندسه", "آمار و احتمال و گسسته", "فیزیک", "شیمی", "عمومی"],
        "weight": 0.35,
    },
    {
        "key": "exp",
        "name": "تجربی",
        "alt_names": ["علوم تجربی", "تجربی"],
        "description": "رشته علوم تجربی",
        "is_default": True,
        "subjects": ["زیستشناسی", "فیزیک", "شیمی", "ریاضی", "عمومی"],
        "weight": 0.45,
    },
    {
        "key": "hum",
        "name": "علوم انسانی",
        "alt_names": ["علوم انسانی", "انسانی"],
        "description": "رشته علوم انسانی",
        "is_default": False,
        "subjects": [
            "علوم و فنون ادبی",
            "فلسفه و منطق",
            "عربی تخصصی",
            "جامعه‌شناسی و روان‌شناسی",
            "ریاضی و آمار انسانی",
            "اقتصاد و تاریخ",
            "عمومی",
        ],
        "weight": 0.20,
    },
]

BOOK_PUBLISHERS = [
    "خیلی سبز",
    "گاج IQ",
    "گاج میکرو",
    "نشر الگو",
    "مهروماه",
    "مبتکران",
    "مشاوران آموزش",
    "فرمول بیست گاج",
    "ماجراهای من و درسام",
]

BOOK_LEVELS = ["جامع", "تست پیشرفته", "آموزش و تست", "نردبام", "موج آزمون", "فصل به فصل"]

SUBJECT_CHAPTER_TEMPLATES: dict[str, list[str]] = {
    "حسابان": ["تابع و نمودار", "مثلثات پیشرفته", "حد و پیوستگی", "مشتق و کاربرد آن", "معادلات و نامعادلات", "توابع نمایی و لگاریتمی"],
    "هندسه": ["ترسیم‌های هندسی", "قضیه تالس و تشابه", "دایره و زاویه‌ها", "مقاطع مخروطی", "بردارها در فضا", "ماتریس و تبدیلات"],
    "آمار و احتمال و گسسته": ["آشنایی با مبانی شمارش", "احتمال شرطی", "آمار توصیفی", "نظریه اعداد", "گراف و ترکیبیات", "استدلال ریاضی"],
    "فیزیک": ["اندازه‌گیری و ویژگی‌های ماده", "کار و انرژی", "الکتریسیته ساکن", "مدارهای جریان مستقیم", "مغناطیس و القا", "حرکت و دینامیک"],
    "شیمی": ["ساختار اتم و جدول تناوبی", "استوکیومتری و واکنش‌ها", "ترمودینامیک و سینتیک", "محلول‌ها و غلظت", "اسید و باز", "الکتروشیمی"],
    "زیستشناسی": ["گوارش و جذب مواد", "تبادلات گازی و گردش مواد", "تنظیم عصبی و حواس", "تقسیم یاخته و ژنتیک", "تنفس سلولی و فتوسنتز", "زیست‌فناوری و رفتار"],
    "ریاضی": ["مجموعه‌ها و الگوها", "معادله و تابع درجه دوم", "توابع نمایی و لگاریتم", "مثلثات", "حد و مشتق", "هندسه تحلیلی و احتمال"],
    "عمومی": ["ادبیات فارسی و آرایه", "زبان انگلیسی و درک مطلب", "عربی قواعد و ترجمه", "دین و زندگی آیات و مفاهیم", "هویت اجتماعی و نگارش"],
    "علوم و فنون ادبی": ["تاریخ ادبیات ایران", "عروض و قافیه", "آرایه‌های ادبی بیان", "بدیع معنوی و لفظی", "سبک‌شناسی شعر و نثر"],
    "فلسفه و منطق": ["چیستی منطق و الفاظ", "تعریف و قضایا", "قیاس و برهان", "آغاز فلسفه و هستی‌شناسی", "معرفت‌شناسی و نفس"],
    "عربی تخصصی": ["قواعد منصوبات", "اسلوب شرط و استفهام", "اعلال و صرف پیشرفته", "ترجمه و تعریب کنکور", "درک مطلب عربی"],
    "جامعه‌شناسی و روان‌شناسی": ["هویت فردی و اجتماعی", "فرهنگ و تحولات جهانی", "حافظه و یادگیری", "انگیزش و هیجان", "تفکر و حل مسئله"],
    "ریاضی و آمار انسانی": ["معادلات خطی و درجه دوم", "آشنایی با منطق و مجموعه‌ها", "آمار و شاخص‌های مرکزی", "احتمال پایه", "دنباله‌ها و الگوها"],
    "اقتصاد و تاریخ": ["تولید، بازار و قیمت", "اقتصاد کلان و تورم", "تاریخ ایران باستان", "تاریخ ایران دوره اسلامی", "تحولات معاصر جهان"],
}

COURSE_INSTRUCTORS: dict[str, list[str]] = {
    "حسابان": ["استاد آریان حیدری", "استاد معین کرمی", "استاد سامان سلامیان"],
    "هندسه": ["استاد جلالی", "استاد مسعودی", "استاد بهرام‌پور"],
    "آمار و احتمال و گسسته": ["استاد علی مقدم", "استاد سهیل امینی"],
    "فیزیک": ["استاد مهدی یحیوی", "استاد بابک سادات", "استاد میرحسینی"],
    "شیمی": ["استاد بهمن بازرگان", "استاد فرهمندنیا", "استاد مصلایی"],
    "زیستشناسی": ["استاد حنیف عظیمی", "استاد عمارلو", "استاد فرهمندنیا"],
    "ریاضی": ["استاد آریان حیدری", "استاد معین کرمی", "استاد کرمی‌نیا"],
    "عمومی": ["استاد یکتا", "استاد واعظی", "استاد شهاب اناری"],
    "علوم و فنون ادبی": ["استاد شاهین‌زاد", "استاد توکلی"],
    "فلسفه و منطق": ["استاد عمار تاجبخش", "استاد کاظم‌پور"],
    "عربی تخصصی": ["استاد واعظی", "استاد فلاح"],
    "جامعه‌شناسی و روان‌شناسی": ["استاد ابراهیمی", "استاد رادمنش"],
    "ریاضی و آمار انسانی": ["استاد عزیزخانی", "استاد یوسفی"],
    "اقتصاد و تاریخ": ["استاد راد", "استاد پناهی"],
}


@dataclass
class StudentProfile:
    user: User
    archetype: str  # "top", "improving", "inconsistent", "inactive"
    track_key: str
    effective_subject_ids: list[uuid.UUID]
    persona_tag: str | None = None


@dataclass
class ResourceCatalog:
    tracks_by_key: dict[str, AcademicTrack]
    tracks_by_id: dict[uuid.UUID, AcademicTrack]
    subjects_by_name: dict[str, Subject]
    subjects_by_id: dict[uuid.UUID, Subject]
    track_subject_ids: dict[uuid.UUID, list[uuid.UUID]]
    books: list[dict[str, Any]]
    book_chapters_by_book: dict[uuid.UUID, list[dict[str, Any]]]
    courses: list[dict[str, Any]]
    course_chapters_by_course: dict[uuid.UUID, list[dict[str, Any]]]


def resolve_or_create_tutor(db: Session, stats: MegaStats, rng: random.Random) -> tuple[User, bool]:
    """Return existing active tutor untouched, or create a demo tutor if none exists."""
    existing_tutor = db.query(User).filter(User.role == UserRole.TUTOR, User.is_active.is_(True)).first()
    if existing_tutor:
        return existing_tutor, False

    any_tutor = db.query(User).filter(User.role == UserRole.TUTOR).first()
    if any_tutor:
        return any_tutor, False

    now = now_utc()
    tutor = User(
        id=deterministic_uuid(rng),
        username="demo_headtutor",
        email=f"demo_headtutor@{DEMO_EMAIL_DOMAIN}",
        hashed_password=hash_password(DEFAULT_DEMO_PASSWORD),
        role=UserRole.TUTOR,
        full_name="مشاور ارشد والهالا (دمو)",
        timezone="Asia/Tehran",
        is_active=True,
        created_at=now - timedelta(days=400),
        updated_at=now,
    )
    db.add(tutor)
    db.flush()
    stats.add("users", 1)
    return tutor, True


def ensure_curriculum(db: Session, stats: MegaStats) -> tuple[dict[str, AcademicTrack], dict[str, Subject]]:
    """Ensure all 3 tracks and their subjects exist; tag newly created rows cleanly."""
    subjects_by_name: dict[str, Subject] = {}
    all_subject_names: list[str] = []
    for tdef in TRACK_DEFS:
        for sname in tdef["subjects"]:
            if sname not in all_subject_names:
                all_subject_names.append(sname)

    created_subjects = 0
    for sname in all_subject_names:
        sub = db.query(Subject).filter(Subject.name == sname).first()
        if not sub:
            sub = Subject(
                name=sname,
                description=f"درس {sname} {DEMO_TAG_MARKER}",
            )
            for g in GRADES:
                sub.grades_rel.append(SubjectGrade(subject_id=sub.id, grade=g))
            db.add(sub)
            db.flush()
            created_subjects += 1
        elif not sub.grades_rel:
            for g in GRADES:
                sub.grades_rel.append(SubjectGrade(subject_id=sub.id, grade=g))
            db.flush()
        subjects_by_name[sname] = sub

    stats.add("subjects", created_subjects)

    tracks_by_key: dict[str, AcademicTrack] = {}
    created_tracks = 0
    for tdef in TRACK_DEFS:
        trk = None
        for candidate in tdef["alt_names"]:
            trk = db.query(AcademicTrack).filter(AcademicTrack.name == candidate).first()
            if trk:
                break
        if not trk:
            trk = AcademicTrack(
                name=tdef["name"],
                description=f"{tdef['description']} {DEMO_TAG_MARKER}",
                is_default=tdef["is_default"],
                subjects=[subjects_by_name[s] for s in tdef["subjects"]],
            )
            db.add(trk)
            db.flush()
            created_tracks += 1
        else:
            # Ensure track has all expected subjects linked without touching track metadata
            existing_sub_ids = {s.id for s in trk.subjects}
            for sname in tdef["subjects"]:
                sub = subjects_by_name[sname]
                if sub.id not in existing_sub_ids:
                    db.execute(
                        track_subjects.insert().values(
                            track_id=trk.id,
                            subject_id=sub.id,
                            created_at=now_utc(),
                        )
                    )
            db.flush()
            db.refresh(trk)
        tracks_by_key[tdef["key"]] = trk

    stats.add("tracks", created_tracks)
    return tracks_by_key, subjects_by_name


def generate_books_and_courses(
    db: Session,
    scale: ScaleConfig,
    rng: random.Random,
    stats: MegaStats,
    tracks_by_key: dict[str, AcademicTrack],
    subjects_by_name: dict[str, Subject],
) -> ResourceCatalog:
    """Batch-create books, book chapters, video courses, and course chapters."""
    now = now_utc()
    subjects_by_id = {s.id: s for s in subjects_by_name.values()}
    tracks_by_id = {t.id: t for t in tracks_by_key.values()}
    track_subject_ids: dict[uuid.UUID, list[uuid.UUID]] = {}
    for tdef in TRACK_DEFS:
        trk = tracks_by_key[tdef["key"]]
        track_subject_ids[trk.id] = [subjects_by_name[sn].id for sn in tdef["subjects"]]

    # Build (subject, track_or_None) pairs so every subject+grade+track has coverage
    subject_track_pairs: list[tuple[Subject, AcademicTrack | None]] = []
    for tdef in TRACK_DEFS:
        trk = tracks_by_key[tdef["key"]]
        for sname in tdef["subjects"]:
            sub = subjects_by_name[sname]
            # Shared subjects like عمومی/فیزیک/شیمی can be trackless or track-specific
            if sname in ("فیزیک", "شیمی", "عمومی") and rng.random() < 0.4:
                subject_track_pairs.append((sub, None))
            else:
                subject_track_pairs.append((sub, trk))

    book_rows: list[dict[str, Any]] = []
    book_chapter_rows: list[dict[str, Any]] = []
    book_chapters_by_book: dict[uuid.UUID, list[dict[str, Any]]] = {}

    for i in range(scale.books_count):
        sub, trk = subject_track_pairs[i % len(subject_track_pairs)]
        grade = GRADES[i % len(GRADES)]
        pub = BOOK_PUBLISHERS[(i + rng.randint(0, 3)) % len(BOOK_PUBLISHERS)]
        lvl = BOOK_LEVELS[(i // len(GRADES)) % len(BOOK_LEVELS)]
        grade_fa = {"10": "دهم", "11": "یازدهم", "12": "دوازدهم"}[grade]
        title = f"{DEMO_TITLE_PREFIX} {sub.name} {grade_fa} {lvl} - {pub} ({i + 1})"[:150]
        book_id = deterministic_uuid(rng)
        created = now - timedelta(days=rng.randint(180, 360))
        b_row = {
            "id": book_id,
            "subject_id": sub.id,
            "title": title,
            "grade": grade,
            "academic_track_id": trk.id if trk else None,
            "description": f"منبع مطالعاتی و تست {pub} ویژه پایه {grade_fa}",
            "created_at": created,
            "updated_at": created,
        }
        book_rows.append(b_row)

        templates = SUBJECT_CHAPTER_TEMPLATES.get(sub.name, ["فصل اول", "فصل دوم", "فصل سوم", "فصل چهارم", "فصل پنجم"])
        n_chapters = rng.randint(4, min(7, max(4, len(templates))))
        ch_list: list[dict[str, Any]] = []
        for order_idx in range(1, n_chapters + 1):
            ch_name = templates[(order_idx - 1) % len(templates)]
            test_cnt = rng.randint(45, 175)
            ch_row = {
                "id": deterministic_uuid(rng),
                "book_id": book_id,
                "title": f"فصل {order_idx}: {ch_name}"[:150],
                "test_count": test_cnt,
                "description": f"تست‌های طبقه‌بندی شده مبحث {ch_name}",
                "display_order": order_idx,
                "created_at": created,
                "updated_at": created,
            }
            book_chapter_rows.append(ch_row)
            ch_list.append(ch_row)
        book_chapters_by_book[book_id] = ch_list

    course_rows: list[dict[str, Any]] = []
    course_chapter_rows: list[dict[str, Any]] = []
    course_chapters_by_course: dict[uuid.UUID, list[dict[str, Any]]] = {}

    for i in range(scale.courses_count):
        sub, trk = subject_track_pairs[(i * 3) % len(subject_track_pairs)]
        grade = GRADES[(i + 1) % len(GRADES)]
        instructors = COURSE_INSTRUCTORS.get(sub.name, ["استاد دمو"])
        teacher = instructors[i % len(instructors)]
        grade_fa = {"10": "دهم", "11": "یازدهم", "12": "دوازدهم"}[grade]
        cname = f"{DEMO_TITLE_PREFIX} دوره سالیانه {sub.name} {grade_fa} ({i + 1})"[:150]
        course_id = deterministic_uuid(rng)
        created = now - timedelta(days=rng.randint(180, 360))
        c_row = {
            "id": course_id,
            "subject_id": sub.id,
            "teacher_name": teacher[:100],
            "name": cname,
            "grade": grade,
            "academic_track_id": trk.id if trk else None,
            "description": f"کلاس آنلاین و تدریس خط‌به‌خط {sub.name} | لینک: https://lms.valhalla.test/c/{i + 1}",
            "created_at": created,
            "updated_at": created,
        }
        course_rows.append(c_row)

        templates = SUBJECT_CHAPTER_TEMPLATES.get(sub.name, ["بخش اول", "بخش دوم", "بخش سوم", "بخش چهارم", "بخش پنجم"])
        n_chapters = rng.randint(4, min(7, max(4, len(templates))))
        cch_list: list[dict[str, Any]] = []
        for order_idx in range(1, n_chapters + 1):
            ch_name = templates[(order_idx - 1) % len(templates)]
            vid_cnt = rng.randint(4, 14)
            dur_hours = round(vid_cnt * rng.uniform(0.6, 1.2), 1)
            cch_row = {
                "id": deterministic_uuid(rng),
                "course_id": course_id,
                "name": f"بخش {order_idx}: {ch_name}"[:150],
                "video_count": vid_cnt,
                "description": f"{vid_cnt} جلسه آموزشی ({dur_hours} ساعت) | https://lms.valhalla.test/c/{i + 1}/ch/{order_idx}",
                "display_order": order_idx,
                "created_at": created,
                "updated_at": created,
            }
            course_chapter_rows.append(cch_row)
            cch_list.append(cch_row)
        course_chapters_by_course[course_id] = cch_list

    batched_insert(db, Book, book_rows, stats=stats)
    batched_insert(db, BookChapter, book_chapter_rows, stats=stats)
    batched_insert(db, Course, course_rows, stats=stats)
    batched_insert(db, CourseChapter, course_chapter_rows, stats=stats)
    db.flush()

    return ResourceCatalog(
        tracks_by_key=tracks_by_key,
        tracks_by_id=tracks_by_id,
        subjects_by_name=subjects_by_name,
        subjects_by_id=subjects_by_id,
        track_subject_ids=track_subject_ids,
        books=book_rows,
        book_chapters_by_book=book_chapters_by_book,
        courses=course_rows,
        course_chapters_by_course=course_chapters_by_course,
    )


def generate_students(
    db: Session,
    scale: ScaleConfig,
    rng: random.Random,
    stats: MegaStats,
    catalog: ResourceCatalog,
) -> list[StudentProfile]:
    """Generate students + 4 mandatory edge-case personas with ONE shared Argon2id hash."""
    now = now_utc()
    hashed_pwd = hash_password(DEFAULT_DEMO_PASSWORD)

    personas = [
        {
            "username": "mega_top",
            "full_name": "کیانوش فرهادی (رتبه برتر)",
            "grade": "12",
            "track_key": "exp",
            "archetype": "top",
            "is_active": True,
            "persona_tag": "mega_top",
        },
        {
            "username": "mega_heavy_chat",
            "full_name": "پارسا شریفی (چت پرتعداد)",
            "grade": "11",
            "track_key": "math",
            "archetype": "improving",
            "is_active": True,
            "persona_tag": "mega_heavy_chat",
        },
        {
            "username": "mega_empty",
            "full_name": "نیما دانش‌پژوه (ثبت‌نام جدید)",
            "grade": "10",
            "track_key": "hum",
            "archetype": "top",
            "is_active": True,
            "persona_tag": "mega_empty",
        },
        {
            "username": "mega_active_exam",
            "full_name": "الناز رادمهر (آزمون فعال)",
            "grade": "12",
            "track_key": "math",
            "archetype": "improving",
            "is_active": True,
            "persona_tag": "mega_active_exam",
        },
    ]

    track_keys = [t["key"] for t in TRACK_DEFS]
    track_weights = [t["weight"] for t in TRACK_DEFS]
    archetypes = ["top", "improving", "inconsistent", "inactive"]
    archetype_weights = [0.20, 0.30, 0.35, 0.15]

    regular_count = max(0, scale.total_students - len(personas))
    specs: list[dict[str, Any]] = list(personas)

    for idx in range(regular_count):
        t_key = rng.choices(track_keys, weights=track_weights, k=1)[0]
        grade = GRADES[idx % len(GRADES)]
        arch = rng.choices(archetypes, weights=archetype_weights, k=1)[0]
        first = PERSIAN_FIRST_NAMES[(idx + rng.randint(0, 15)) % len(PERSIAN_FIRST_NAMES)]
        last = PERSIAN_LAST_NAMES[(idx * 7 + rng.randint(0, 11)) % len(PERSIAN_LAST_NAMES)]
        specs.append(
            {
                "username": f"mega_{t_key}_{grade}_{idx + 1:03d}",
                "full_name": f"{first} {last}",
                "grade": grade,
                "track_key": t_key,
                "archetype": arch,
                "is_active": arch != "inactive",
                "persona_tag": None,
            }
        )

    user_rows: list[dict[str, Any]] = []
    custom_sub_rows: list[dict[str, Any]] = []
    profiles_meta: list[tuple[uuid.UUID, dict[str, Any], list[uuid.UUID]]] = []

    all_subject_ids = list(catalog.subjects_by_id.keys())

    for idx, sp in enumerate(specs):
        uid = deterministic_uuid(rng)
        trk = catalog.tracks_by_key[sp["track_key"]]
        base_sub_ids = list(catalog.track_subject_ids[trk.id])

        # Customize subjects for ~10% of non-persona active students
        is_customized = False
        eff_sub_ids = base_sub_ids
        if sp["persona_tag"] is None and sp["is_active"] and idx % 10 == 3 and len(base_sub_ids) >= 4:
            is_customized = True
            eff_sub_ids = base_sub_ids[:-1]
            extra_candidates = [sid for sid in all_subject_ids if sid not in eff_sub_ids]
            if extra_candidates:
                eff_sub_ids.append(rng.choice(extra_candidates))
            for sid in eff_sub_ids:
                custom_sub_rows.append(
                    {
                        "student_id": uid,
                        "subject_id": sid,
                        "created_at": now - timedelta(days=200),
                    }
                )

        created_days_ago = 3 if sp["persona_tag"] == "mega_empty" else rng.randint(180, 380)
        created = now - timedelta(days=created_days_ago)
        user_rows.append(
            {
                "id": uid,
                "username": sp["username"],
                "email": f"{sp['username']}@{DEMO_EMAIL_DOMAIN}",
                "hashed_password": hashed_pwd,
                "role": UserRole.STUDENT.value,
                "full_name": sp["full_name"][:100],
                "timezone": "Asia/Tehran",
                "is_active": sp["is_active"],
                "academic_track_id": trk.id,
                "is_subjects_customized": is_customized,
                "grade": sp["grade"],
                "created_at": created,
                "updated_at": now,
            }
        )
        profiles_meta.append((uid, sp, eff_sub_ids))

    batched_insert(db, User, user_rows, stats=stats)
    batched_insert(db, student_custom_subjects, custom_sub_rows, stats=stats, table_label="student_custom_subjects")
    db.flush()

    # Load User ORM instances in one query (preserving order)
    uid_list = [m[0] for m in profiles_meta]
    users_by_id: dict[uuid.UUID, User] = {}
    for start in range(0, len(uid_list), 500):
        chunk_ids = uid_list[start : start + 500]
        for u in db.execute(select(User).where(User.id.in_(chunk_ids))).scalars().all():
            users_by_id[u.id] = u

    profiles: list[StudentProfile] = []
    for uid, sp, eff_sub_ids in profiles_meta:
        profiles.append(
            StudentProfile(
                user=users_by_id[uid],
                archetype=sp["archetype"],
                track_key=sp["track_key"],
                effective_subject_ids=eff_sub_ids,
                persona_tag=sp["persona_tag"],
            )
        )
    return profiles

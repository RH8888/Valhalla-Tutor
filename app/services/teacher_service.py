"""Domain service for subject-based Teacher profiles, eligibility, workload, and assignment."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from fastapi import UploadFile
from sqlalchemy import func, or_
from sqlalchemy.orm import Session, joinedload

from app.core.storage import delete_stored_file, save_teacher_avatar
from app.core.timezone import now_utc, today_local
from app.models.qa import (
    QaQuestion,
    QaQuestionStatus,
    QaSettings,
    TeacherProfile,
    TeacherStudentAssignment,
    TeacherStudentScopeMode,
    TeacherSubjectAssignment,
)
from app.models.rbac import Role, StaffUserRole
from app.models.subject import Subject
from app.models.track import AcademicTrack
from app.models.user import User, UserRole
from app.services.academic_service import SUPPORTED_GRADES
from app.services.auth_service import get_online_user_ids

OPEN_QA_STATUSES = (
    QaQuestionStatus.PENDING_ASSIGNMENT.value,
    QaQuestionStatus.NEW.value,
    QaQuestionStatus.IN_PROGRESS.value,
    QaQuestionStatus.WAITING_STUDENT.value,
    QaQuestionStatus.ANSWERED.value,
)
UNANSWERED_QA_STATUSES = (
    QaQuestionStatus.NEW.value,
    QaQuestionStatus.PENDING_ASSIGNMENT.value,
)
ACTIVE_TEACHER_LOAD_STATUSES = (
    QaQuestionStatus.NEW.value,
    QaQuestionStatus.IN_PROGRESS.value,
    QaQuestionStatus.WAITING_STUDENT.value,
)


class TeacherError(Exception):
    """Base exception for teacher management."""


class TeacherNotFoundError(TeacherError):
    pass


class TeacherValidationError(TeacherError):
    pass


class TeacherPermissionError(TeacherError):
    pass


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _today_start_utc(tz_name: str = "Asia/Tehran") -> datetime:
    from zoneinfo import ZoneInfo

    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc
    local_today = today_local(tz_name)
    start_local = datetime(local_today.year, local_today.month, local_today.day, tzinfo=tz)
    return start_local.astimezone(timezone.utc)


def _clean_grades(raw: Optional[Iterable[Any]]) -> Optional[List[str]]:
    if not raw:
        return None
    out: List[str] = []
    for item in raw:
        g = str(item or "").strip()
        if g.lower() in ("konkur", "graduate"):
            g = "Konkur"
        if g in SUPPORTED_GRADES and g not in out:
            out.append(g)
    return out or None


def _clean_uuid_strs(raw: Optional[Iterable[Any]]) -> Optional[List[str]]:
    if not raw:
        return None
    out: List[str] = []
    for item in raw:
        try:
            s = str(uuid.UUID(str(item).strip()))
            if s not in out:
                out.append(s)
        except (TypeError, ValueError):
            continue
    return out or None


def _parse_capacity(raw: Any) -> Optional[int]:
    if raw is None or str(raw).strip() == "":
        return None
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        raise TeacherValidationError("Daily capacity must be a positive integer.")
    if val < 1 or val > 500:
        raise TeacherValidationError("Daily capacity must be between 1 and 500.")
    return val


def validate_and_normalize_teacher_config(
    db: Session,
    config: Dict[str, Any],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Validate teacher configuration before embedding in a VPS approval payload."""
    bio = (config.get("bio") or "").strip()[:1000] or None
    scope_mode = str(config.get("student_scope_mode") or TeacherStudentScopeMode.ALL_ELIGIBLE.value).strip().lower()
    if scope_mode not in {m.value for m in TeacherStudentScopeMode}:
        raise TeacherValidationError("Invalid teacher student_scope_mode.")

    is_available = bool(config.get("is_available", True))
    daily_capacity = _parse_capacity(config.get("daily_capacity"))

    raw_subjects = config.get("subjects") or []
    norm_subjects: List[Dict[str, Any]] = []
    seen_sids: Set[str] = set()
    subject_names: List[str] = []

    valid_track_ids = {str(t.id) for t in db.query(AcademicTrack.id).all()}

    for entry in raw_subjects:
        raw_sid = entry.get("subject_id") if isinstance(entry, dict) else entry
        try:
            sid = uuid.UUID(str(raw_sid).strip())
        except (TypeError, ValueError):
            continue
        if str(sid) in seen_sids:
            continue
        subj = db.get(Subject, sid)
        if subj is None:
            raise TeacherValidationError(f"Subject '{sid}' does not exist.")
        seen_sids.add(str(sid))
        grades = _clean_grades(entry.get("allowed_grades") if isinstance(entry, dict) else None)
        tracks_raw = _clean_uuid_strs(entry.get("allowed_track_ids") if isinstance(entry, dict) else None)
        tracks = [t for t in (tracks_raw or []) if t in valid_track_ids] or None
        norm_subjects.append(
            {
                "subject_id": str(sid),
                "allowed_grades": grades or [],
                "allowed_track_ids": tracks or [],
                "is_active": bool(entry.get("is_active", True)) if isinstance(entry, dict) else True,
            }
        )
        subject_names.append(subj.name)

    assigned_student_ids: List[str] = []
    for raw_st in (config.get("assigned_student_ids") or []):
        try:
            uid = uuid.UUID(str(raw_st).strip())
        except (TypeError, ValueError):
            continue
        stu = db.query(User).filter(User.id == uid, User.role == UserRole.STUDENT).first()
        if stu is not None and str(uid) not in assigned_student_ids:
            assigned_student_ids.append(str(uid))

    normalized = {
        "bio": bio,
        "student_scope_mode": scope_mode,
        "is_available": is_available,
        "daily_capacity": daily_capacity,
        "subjects": sorted(norm_subjects, key=lambda x: x["subject_id"]),
        "assigned_student_ids": sorted(assigned_student_ids),
    }
    summary = {
        "is_teacher": True,
        "teacher_subjects": subject_names,
        "teacher_student_scope_mode": scope_mode,
        "teacher_is_available": is_available,
        "teacher_daily_capacity": daily_capacity,
        "teacher_assigned_student_count": len(assigned_student_ids),
    }
    return normalized, summary


def apply_teacher_config_on_create(
    db: Session,
    teacher_user: User,
    teacher_config: Dict[str, Any],
    *,
    actor_id: Optional[uuid.UUID] = None,
) -> TeacherProfile:
    """Persist teacher profile, subject assignments, and student restrictions inside an active transaction."""
    profile = db.get(TeacherProfile, teacher_user.id)
    if profile is None:
        profile = TeacherProfile(user_id=teacher_user.id)
        db.add(profile)
    profile.bio = (teacher_config.get("bio") or "").strip()[:1000] or None
    profile.student_scope_mode = str(
        teacher_config.get("student_scope_mode") or TeacherStudentScopeMode.ALL_ELIGIBLE.value
    )
    profile.is_available = bool(teacher_config.get("is_available", True))
    profile.daily_capacity = _parse_capacity(teacher_config.get("daily_capacity"))
    db.flush()

    for entry in teacher_config.get("subjects") or []:
        sid = uuid.UUID(str(entry["subject_id"]))
        db.add(
            TeacherSubjectAssignment(
                teacher_user_id=teacher_user.id,
                subject_id=sid,
                allowed_grades=_clean_grades(entry.get("allowed_grades")),
                allowed_track_ids=_clean_uuid_strs(entry.get("allowed_track_ids")),
                is_active=bool(entry.get("is_active", True)),
            )
        )

    for raw_st in teacher_config.get("assigned_student_ids") or []:
        sid = uuid.UUID(str(raw_st))
        db.add(
            TeacherStudentAssignment(
                teacher_user_id=teacher_user.id,
                student_id=sid,
                assigned_by_id=actor_id,
            )
        )
    db.flush()
    return profile


def get_or_create_teacher_profile(db: Session, user_id: uuid.UUID, *, commit: bool = False) -> TeacherProfile:
    profile = db.get(TeacherProfile, user_id)
    if profile is None:
        profile = TeacherProfile(
            user_id=user_id,
            student_scope_mode=TeacherStudentScopeMode.ALL_ELIGIBLE.value,
            is_available=True,
        )
        db.add(profile)
        if commit:
            db.commit()
            db.refresh(profile)
        else:
            db.flush()
    return profile


def _get_teacher_user_ids(db: Session) -> Set[uuid.UUID]:
    """Return staff UUIDs who have a TeacherProfile, the built-in `teacher` role, or `qa.answer` permission."""
    from app.models.rbac import RolePermission

    profile_ids = {r[0] for r in db.query(TeacherProfile.user_id).all()}
    role_ids = {
        r[0]
        for r in db.query(StaffUserRole.user_id)
        .join(Role, Role.id == StaffUserRole.role_id)
        .filter(Role.slug == "teacher")
        .all()
    }
    perm_ids = {
        r[0]
        for r in db.query(StaffUserRole.user_id)
        .join(RolePermission, RolePermission.role_id == StaffUserRole.role_id)
        .filter(RolePermission.permission_key.in_(("qa.answer", "qa.view_assigned")))
        .all()
    }
    return profile_ids | role_ids | perm_ids


def is_teacher_user(db: Session, user: Optional[User]) -> bool:
    if user is None or user.role != UserRole.TUTOR:
        return False
    if db.get(TeacherProfile, user.id) is not None:
        return True
    from app.services.rbac_service import user_has_any_permission

    return user_has_any_permission(db, user, ("qa.answer", "qa.view_assigned"))


def get_teacher_detail(db: Session, teacher_id: uuid.UUID) -> Optional[Dict[str, Any]]:
    user = db.query(User).filter(User.id == teacher_id, User.role == UserRole.TUTOR).first()
    if user is None:
        return None
    profile = db.get(TeacherProfile, user.id)
    subject_rows = (
        db.query(TeacherSubjectAssignment)
        .options(joinedload(TeacherSubjectAssignment.subject))
        .filter(TeacherSubjectAssignment.teacher_user_id == user.id)
        .all()
    )
    student_ids = {
        r[0]
        for r in db.query(TeacherStudentAssignment.student_id)
        .filter(TeacherStudentAssignment.teacher_user_id == user.id)
        .all()
    }
    from app.services.rbac_service import get_effective_permissions, get_user_roles

    stats = _compute_teachers_stats_map(db, [user.id]).get(user.id, _empty_teacher_stats())
    return {
        "user": user,
        "profile": profile,
        "roles": get_user_roles(db, user.id),
        "effective_permissions": sorted(get_effective_permissions(db, user)),
        "subject_assignments": subject_rows,
        "assigned_student_ids": student_ids,
        "stats": stats,
        "is_online": user.id in get_online_user_ids(db, [user.id]),
    }


def _empty_teacher_stats() -> Dict[str, Any]:
    return {
        "today_assigned": 0,
        "open_count": 0,
        "unanswered_count": 0,
        "waiting_student_count": 0,
        "overdue_count": 0,
        "resolved_count": 0,
        "total_assigned": 0,
        "avg_response_hours": None,
        "avg_rating": None,
        "rating_count": 0,
        "last_assigned_at": None,
    }


def _compute_teachers_stats_map(
    db: Session,
    teacher_ids: Sequence[uuid.UUID],
) -> Dict[uuid.UUID, Dict[str, Any]]:
    stats_map: Dict[uuid.UUID, Dict[str, Any]] = {tid: _empty_teacher_stats() for tid in teacher_ids}
    if not teacher_ids:
        return stats_map

    qa_cfg = db.get(QaSettings, 1)
    sla_hours = int(qa_cfg.expected_response_hours) if qa_cfg else 24
    cutoff = now_utc() - timedelta(hours=sla_hours)
    today_utc = _today_start_utc()

    rows = (
        db.query(
            QaQuestion.assigned_teacher_id,
            QaQuestion.status,
            QaQuestion.first_assigned_at,
            QaQuestion.first_response_at,
            QaQuestion.rating,
            QaQuestion.created_at,
        )
        .filter(QaQuestion.assigned_teacher_id.in_(list(teacher_ids)))
        .all()
    )
    resp_durations: Dict[uuid.UUID, List[float]] = {tid: [] for tid in teacher_ids}
    ratings: Dict[uuid.UUID, List[int]] = {tid: [] for tid in teacher_ids}

    for tid, st, assigned_at, first_resp, rating, created_at in rows:
        if tid not in stats_map:
            continue
        s = stats_map[tid]
        s["total_assigned"] += 1
        assigned_utc = _as_utc(assigned_at) or _as_utc(created_at)
        if assigned_utc is not None:
            if s["last_assigned_at"] is None or assigned_utc > s["last_assigned_at"]:
                s["last_assigned_at"] = assigned_utc
            if assigned_utc >= today_utc:
                s["today_assigned"] += 1
        if st in OPEN_QA_STATUSES:
            s["open_count"] += 1
        if st in UNANSWERED_QA_STATUSES:
            s["unanswered_count"] += 1
            if assigned_utc is not None and assigned_utc <= cutoff and first_resp is None:
                s["overdue_count"] += 1
        if st == QaQuestionStatus.WAITING_STUDENT.value:
            s["waiting_student_count"] += 1
        if st in (QaQuestionStatus.RESOLVED.value, QaQuestionStatus.CLOSED.value):
            s["resolved_count"] += 1
        if first_resp is not None and assigned_utc is not None:
            delta_h = max(0.0, (_as_utc(first_resp) - assigned_utc).total_seconds() / 3600.0)
            resp_durations[tid].append(delta_h)
        if rating is not None:
            ratings[tid].append(int(rating))

    for tid, s in stats_map.items():
        durs = resp_durations[tid]
        if durs:
            s["avg_response_hours"] = round(sum(durs) / len(durs), 1)
        rs = ratings[tid]
        if rs:
            s["avg_rating"] = round(sum(rs) / len(rs), 2)
            s["rating_count"] = len(rs)
    return stats_map


def list_teachers_with_stats(
    db: Session,
    *,
    search: str = "",
    subject_id: Optional[uuid.UUID] = None,
    grade: str = "",
    status_filter: str = "all",
    availability_filter: str = "all",
    page: int = 1,
    per_page: int = 20,
) -> Dict[str, Any]:
    teacher_ids = _get_teacher_user_ids(db)
    pending_q_count = int(
        db.query(func.count(QaQuestion.id))
        .filter(QaQuestion.status == QaQuestionStatus.PENDING_ASSIGNMENT.value)
        .scalar()
        or 0
    )
    total_unanswered = int(
        db.query(func.count(QaQuestion.id))
        .filter(QaQuestion.status.in_(UNANSWERED_QA_STATUSES))
        .scalar()
        or 0
    )

    if not teacher_ids:
        return {
            "items": [],
            "total": 0,
            "page": 1,
            "per_page": per_page,
            "total_pages": 1,
            "kpis": {
                "total_teachers": 0,
                "active_teachers": 0,
                "available_teachers": 0,
                "total_unanswered": total_unanswered,
                "pending_assignment": pending_q_count,
            },
        }

    all_users = (
        db.query(User)
        .filter(User.id.in_(list(teacher_ids)), User.role == UserRole.TUTOR)
        .order_by(User.full_name.asc(), User.username.asc())
        .all()
    )
    profiles_map = {
        p.user_id: p
        for p in db.query(TeacherProfile).filter(TeacherProfile.user_id.in_(list(teacher_ids))).all()
    }
    subj_rows = (
        db.query(TeacherSubjectAssignment)
        .options(joinedload(TeacherSubjectAssignment.subject))
        .filter(TeacherSubjectAssignment.teacher_user_id.in_(list(teacher_ids)))
        .all()
    )
    subjs_by_teacher: Dict[uuid.UUID, List[TeacherSubjectAssignment]] = {}
    for row in subj_rows:
        subjs_by_teacher.setdefault(row.teacher_user_id, []).append(row)

    stu_counts_raw = (
        db.query(TeacherStudentAssignment.teacher_user_id, func.count(TeacherStudentAssignment.student_id))
        .filter(TeacherStudentAssignment.teacher_user_id.in_(list(teacher_ids)))
        .group_by(TeacherStudentAssignment.teacher_user_id)
        .all()
    )
    stu_counts = {tid: int(c or 0) for tid, c in stu_counts_raw}

    # Global KPIs across all teacher accounts
    active_teachers = sum(1 for u in all_users if u.is_active)
    available_teachers = sum(
        1
        for u in all_users
        if u.is_active and (profiles_map.get(u.id) is None or profiles_map[u.id].is_available)
    )

    # Apply filters
    q_clean = (search or "").strip().lower()
    st_clean = (status_filter or "all").strip().lower()
    av_clean = (availability_filter or "all").strip().lower()
    gr_clean = (grade or "").strip()

    filtered_users: List[User] = []
    for u in all_users:
        prof = profiles_map.get(u.id)
        t_subjs = subjs_by_teacher.get(u.id, [])
        if q_clean:
            hay = f"{u.full_name} {u.username} {u.email or ''} {prof.bio if prof and prof.bio else ''}".lower()
            if q_clean not in hay:
                continue
        if st_clean == "active" and not u.is_active:
            continue
        if st_clean == "suspended" and u.is_active:
            continue
        is_avail = bool(prof.is_available) if prof else True
        if av_clean == "available" and not (u.is_active and is_avail):
            continue
        if av_clean == "unavailable" and is_avail:
            continue
        if subject_id is not None:
            if not any(sa.subject_id == subject_id and sa.is_active for sa in t_subjs):
                continue
        if gr_clean:
            matched_grade = False
            for sa in t_subjs:
                if not sa.is_active:
                    continue
                if not sa.allowed_grades or gr_clean in sa.allowed_grades:
                    matched_grade = True
                    break
            if not matched_grade:
                continue
        filtered_users.append(u)

    total = len(filtered_users)
    safe_per = max(5, min(100, int(per_page or 20)))
    total_pages = max(1, (total + safe_per - 1) // safe_per)
    safe_page = max(1, min(int(page or 1), total_pages))
    page_users = filtered_users[(safe_page - 1) * safe_per : safe_page * safe_per]

    page_ids = [u.id for u in page_users]
    stats_map = _compute_teachers_stats_map(db, page_ids)
    online_ids = get_online_user_ids(db, page_ids)

    items = [
        {
            "user": u,
            "profile": profiles_map.get(u.id),
            "subjects": [sa for sa in subjs_by_teacher.get(u.id, []) if sa.is_active],
            "assigned_student_count": stu_counts.get(u.id, 0),
            "stats": stats_map.get(u.id, _empty_teacher_stats()),
            "is_online": u.id in online_ids,
        }
        for u in page_users
    ]
    return {
        "items": items,
        "total": total,
        "page": safe_page,
        "per_page": safe_per,
        "total_pages": total_pages,
        "kpis": {
            "total_teachers": len(all_users),
            "active_teachers": active_teachers,
            "available_teachers": available_teachers,
            "total_unanswered": total_unanswered,
            "pending_assignment": pending_q_count,
        },
    }


def update_teacher_profile(
    db: Session,
    actor: User,
    teacher_id: uuid.UUID,
    *,
    full_name: Optional[str] = None,
    email: Optional[str] = None,
    bio: Optional[str] = None,
    avatar_upload: Optional[UploadFile] = None,
    remove_avatar: bool = False,
    ip_address: Optional[str] = None,
) -> TeacherProfile:
    from app.services.rbac_service import log_rbac_audit

    user = db.query(User).filter(User.id == teacher_id, User.role == UserRole.TUTOR).first()
    if user is None:
        raise TeacherNotFoundError("Teacher account not found.")
    profile = get_or_create_teacher_profile(db, user.id)

    changed: Dict[str, Any] = {}
    if full_name is not None:
        clean_name = full_name.strip()
        if not clean_name:
            raise TeacherValidationError("Full name cannot be empty.")
        user.full_name = clean_name[:100]
        changed["full_name"] = user.full_name
    if email is not None:
        clean_email = email.strip().lower() or None
        if clean_email:
            clash = (
                db.query(User)
                .filter(func.lower(User.email) == clean_email, User.id != user.id)
                .first()
            )
            if clash:
                raise TeacherValidationError(f"Email '{clean_email}' is already in use.")
        user.email = clean_email
        changed["email"] = clean_email
    if bio is not None:
        profile.bio = bio.strip()[:1000] or None
        changed["bio_updated"] = True

    old_avatar = profile.avatar_path
    if remove_avatar and old_avatar:
        profile.avatar_path = None
        profile.avatar_mime = None
        changed["avatar_removed"] = True
    if avatar_upload is not None and getattr(avatar_upload, "filename", None):
        rel_path, mime = save_teacher_avatar(avatar_upload)
        profile.avatar_path = rel_path
        profile.avatar_mime = mime
        changed["avatar_updated"] = True
    else:
        old_avatar = None

    log_rbac_audit(
        db,
        action="TEACHER_PROFILE_UPDATED",
        actor_id=actor.id,
        target_user_id=user.id,
        details=changed,
        ip_address=ip_address,
    )
    db.commit()
    if old_avatar and old_avatar != profile.avatar_path:
        delete_stored_file(old_avatar)
    db.refresh(profile)
    return profile


def update_teacher_subjects(
    db: Session,
    actor: User,
    teacher_id: uuid.UUID,
    subject_configs: List[Dict[str, Any]],
    *,
    ip_address: Optional[str] = None,
) -> Dict[str, Any]:
    """Replace subject/grade/track eligibility rows and return affected open question count."""
    from app.services.rbac_service import log_rbac_audit

    user = db.query(User).filter(User.id == teacher_id, User.role == UserRole.TUTOR).first()
    if user is None:
        raise TeacherNotFoundError("Teacher account not found.")
    get_or_create_teacher_profile(db, user.id)

    valid_track_ids = {str(t.id) for t in db.query(AcademicTrack.id).all()}
    existing_rows = (
        db.query(TeacherSubjectAssignment)
        .filter(TeacherSubjectAssignment.teacher_user_id == user.id)
        .all()
    )
    existing_sids = {r.subject_id for r in existing_rows}

    new_entries: Dict[uuid.UUID, Dict[str, Any]] = {}
    for entry in subject_configs:
        try:
            sid = uuid.UUID(str(entry.get("subject_id", "")).strip())
        except (TypeError, ValueError):
            continue
        if db.get(Subject, sid) is None:
            continue
        grades = _clean_grades(entry.get("allowed_grades"))
        tracks_raw = _clean_uuid_strs(entry.get("allowed_track_ids"))
        tracks = [t for t in (tracks_raw or []) if t in valid_track_ids] or None
        new_entries[sid] = {
            "allowed_grades": grades,
            "allowed_track_ids": tracks,
            "is_active": bool(entry.get("is_active", True)),
        }

    for row in existing_rows:
        if row.subject_id in new_entries:
            cfg = new_entries.pop(row.subject_id)
            row.allowed_grades = cfg["allowed_grades"]
            row.allowed_track_ids = cfg["allowed_track_ids"]
            row.is_active = cfg["is_active"]
        else:
            db.delete(row)

    for sid, cfg in new_entries.items():
        db.add(
            TeacherSubjectAssignment(
                teacher_user_id=user.id,
                subject_id=sid,
                allowed_grades=cfg["allowed_grades"],
                allowed_track_ids=cfg["allowed_track_ids"],
                is_active=cfg["is_active"],
            )
        )
    db.flush()

    final_active_sids = {
        r.subject_id
        for r in db.query(TeacherSubjectAssignment)
        .filter(
            TeacherSubjectAssignment.teacher_user_id == user.id,
            TeacherSubjectAssignment.is_active.is_(True),
        )
        .all()
    }
    removed_sids = existing_sids - final_active_sids
    affected_open_count = 0
    if removed_sids:
        affected_open_count = int(
            db.query(func.count(QaQuestion.id))
            .filter(
                QaQuestion.assigned_teacher_id == user.id,
                QaQuestion.subject_id.in_(list(removed_sids)),
                QaQuestion.status.in_(OPEN_QA_STATUSES),
            )
            .scalar()
            or 0
        )

    log_rbac_audit(
        db,
        action="TEACHER_SUBJECTS_UPDATED",
        actor_id=actor.id,
        target_user_id=user.id,
        details={
            "active_subject_count": len(final_active_sids),
            "removed_subject_ids": sorted(str(s) for s in removed_sids),
            "affected_open_questions": affected_open_count,
        },
        ip_address=ip_address,
    )
    db.commit()
    return {"active_subject_count": len(final_active_sids), "affected_open_questions": affected_open_count}


def update_teacher_student_scope(
    db: Session,
    actor: User,
    teacher_id: uuid.UUID,
    *,
    student_scope_mode: str,
    student_ids: Iterable[uuid.UUID] = (),
    ip_address: Optional[str] = None,
) -> TeacherProfile:
    from app.services.rbac_service import log_rbac_audit

    user = db.query(User).filter(User.id == teacher_id, User.role == UserRole.TUTOR).first()
    if user is None:
        raise TeacherNotFoundError("Teacher account not found.")
    clean_mode = (student_scope_mode or "").strip().lower()
    if clean_mode not in {m.value for m in TeacherStudentScopeMode}:
        raise TeacherValidationError("Invalid student scope mode.")

    profile = get_or_create_teacher_profile(db, user.id)
    profile.student_scope_mode = clean_mode

    valid_sids = {
        r[0]
        for r in db.query(User.id)
        .filter(User.id.in_(list(set(student_ids))), User.role == UserRole.STUDENT)
        .all()
    } if student_ids else set()

    db.query(TeacherStudentAssignment).filter(
        TeacherStudentAssignment.teacher_user_id == user.id
    ).delete(synchronize_session=False)
    for sid in valid_sids:
        db.add(
            TeacherStudentAssignment(
                teacher_user_id=user.id,
                student_id=sid,
                assigned_by_id=actor.id,
            )
        )

    log_rbac_audit(
        db,
        action="TEACHER_STUDENTS_UPDATED",
        actor_id=actor.id,
        target_user_id=user.id,
        details={"student_scope_mode": clean_mode, "assigned_student_count": len(valid_sids)},
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(profile)
    return profile


def update_teacher_availability(
    db: Session,
    actor: User,
    teacher_id: uuid.UUID,
    *,
    is_available: bool,
    daily_capacity: Any = None,
    update_capacity: bool = True,
    ip_address: Optional[str] = None,
) -> TeacherProfile:
    from app.services.rbac_service import log_rbac_audit, user_has_permission

    is_self = actor.id == teacher_id
    if is_self:
        if not (actor.is_owner or user_has_permission(db, actor, "qa.manage_availability") or user_has_permission(db, actor, "teachers.edit")):
            raise TeacherPermissionError("Permission denied to update availability.")
    else:
        if not (actor.is_owner or user_has_permission(db, actor, "teachers.edit")):
            raise TeacherPermissionError("Permission denied to update another teacher's availability.")

    user = db.query(User).filter(User.id == teacher_id, User.role == UserRole.TUTOR).first()
    if user is None:
        raise TeacherNotFoundError("Teacher account not found.")
    profile = get_or_create_teacher_profile(db, user.id)
    profile.is_available = bool(is_available)
    if update_capacity:
        profile.daily_capacity = _parse_capacity(daily_capacity)

    log_rbac_audit(
        db,
        action="TEACHER_AVAILABILITY_UPDATED",
        actor_id=actor.id,
        target_user_id=user.id,
        details={
            "is_available": profile.is_available,
            "daily_capacity": profile.daily_capacity,
            "self_update": is_self,
        },
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(profile)
    return profile


def find_eligible_teachers(
    db: Session,
    *,
    student: User,
    subject_id: uuid.UUID,
    require_available: bool = True,
    respect_capacity: bool = True,
    exclude_teacher_ids: Optional[Set[uuid.UUID]] = None,
) -> List[Dict[str, Any]]:
    """Return eligible teachers for `(student, subject_id)` along with workload metrics.

    Every eligibility check is enforced strictly server-side:
    - active `TUTOR` staff account holding `qa.answer`
    - active `TeacherSubjectAssignment` for `subject_id`
    - student's `grade` matches `allowed_grades` (if non-empty)
    - student's `academic_track_id` matches `allowed_track_ids` (if non-empty)
    - `student_scope_mode == 'all_eligible'` OR student is in `teacher_student_assignments`
    - if `require_available`: `TeacherProfile.is_available == True`
    - if `respect_capacity`: `daily_capacity is None` OR `today_assigned < daily_capacity`
    """
    from app.services.org_relationship_service import get_active_relationship_grants
    from app.services.rbac_service import can_perform_on_student, get_base_role_permissions

    subject_rows = (
        db.query(TeacherSubjectAssignment)
        .filter(
            TeacherSubjectAssignment.subject_id == subject_id,
            TeacherSubjectAssignment.is_active.is_(True),
        )
        .all()
    )
    if not subject_rows:
        return []

    candidate_ids = [r.teacher_user_id for r in subject_rows]
    if exclude_teacher_ids:
        candidate_ids = [cid for cid in candidate_ids if cid not in exclude_teacher_ids]
    if not candidate_ids:
        return []

    users = {
        u.id: u
        for u in db.query(User)
        .filter(User.id.in_(candidate_ids), User.role == UserRole.TUTOR, User.is_active.is_(True))
        .all()
    }
    profiles = {
        p.user_id: p
        for p in db.query(TeacherProfile).filter(TeacherProfile.user_id.in_(candidate_ids)).all()
    }
    assigned_teacher_ids = {
        r[0]
        for r in db.query(TeacherStudentAssignment.teacher_user_id)
        .filter(
            TeacherStudentAssignment.teacher_user_id.in_(candidate_ids),
            TeacherStudentAssignment.student_id == student.id,
        )
        .all()
    }
    stats_map = _compute_teachers_stats_map(db, candidate_ids)
    subj_map = {r.teacher_user_id: r for r in subject_rows}

    stu_grade = (student.grade or "").strip()
    stu_track = str(student.academic_track_id) if student.academic_track_id else ""

    eligible: List[Dict[str, Any]] = []
    for tid in candidate_ids:
        user = users.get(tid)
        if user is None:
            continue
        if "qa.answer" not in get_base_role_permissions(db, user) and not can_perform_on_student(
            db, user, "qa.answer", student.id, subject_id=subject_id
        ):
            continue
        prof = profiles.get(tid)
        if prof is None:
            continue
        sa = subj_map[tid]
        if sa.allowed_grades and (not stu_grade or stu_grade not in sa.allowed_grades):
            continue
        if sa.allowed_track_ids and (not stu_track or stu_track not in sa.allowed_track_ids):
            continue
        # Restrict teachers linked via active advisor_teacher org relationships to those teams
        # (plus any explicit TeacherStudentAssignment overrides).
        teacher_rel_grants = [
            g for g in get_active_relationship_grants(db, user)
            if g.relationship_type == "advisor_teacher"
        ]
        if teacher_rel_grants:
            allowed_by_team = any(
                "qa.answer" in g.permissions
                and student.id in g.student_ids
                and (g.allowed_subject_ids is None or subject_id in g.allowed_subject_ids)
                for g in teacher_rel_grants
            )
            if not allowed_by_team and tid not in assigned_teacher_ids:
                continue
        elif prof.student_scope_mode == TeacherStudentScopeMode.ASSIGNED_ONLY.value:
            if tid not in assigned_teacher_ids:
                continue
        if require_available and not prof.is_available:
            continue
        st = stats_map.get(tid, _empty_teacher_stats())
        if respect_capacity and prof.daily_capacity is not None:
            if st["today_assigned"] >= prof.daily_capacity:
                continue
        eligible.append(
            {
                "user": user,
                "profile": prof,
                "stats": st,
                "active_load": st["open_count"],
                "today_assigned": st["today_assigned"],
                "last_assigned_at": st["last_assigned_at"],
            }
        )

    # Fair, deterministic ordering: least active load -> fewest assigned today -> oldest last assignment -> UUID
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    eligible.sort(
        key=lambda item: (
            item["active_load"],
            item["today_assigned"],
            item["last_assigned_at"] or epoch,
            str(item["user"].id),
        )
    )
    return eligible


def pick_auto_assigned_teacher(
    db: Session,
    *,
    student: User,
    subject_id: uuid.UUID,
    exclude_teacher_ids: Optional[Set[uuid.UUID]] = None,
) -> Optional[User]:
    """Select the fairest eligible, available, under-capacity teacher deterministically."""
    candidates = find_eligible_teachers(
        db,
        student=student,
        subject_id=subject_id,
        require_available=True,
        respect_capacity=True,
        exclude_teacher_ids=exclude_teacher_ids,
    )
    if not candidates:
        return None
    return candidates[0]["user"]

"""Service layer for the Visual Organization Chart & Organizational Management Workspace.

Critical Security Invariant:
    Organizational relationships (reporting manager, department headship, memberships,
    positions, and temporary delegations) NEVER grant RBAC permissions, widen access
    scopes, or expose student records. Authoritative access control stays strictly in
    `rbac_service` and `vps_approval_service`.
"""
from __future__ import annotations

import re
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.core.timezone import now_utc
from app.models.org_chart import (
    OrgAuditLog,
    OrgDelegation,
    OrgDepartment,
    OrgMembership,
    OrgPosition,
    OrgSettings,
    OrgStaffProfile,
)
from app.models.qa import (
    QaQuestion,
    QaQuestionStatus,
    TeacherProfile,
    TeacherStudentAssignment,
    TeacherSubjectAssignment,
)
from app.models.rbac import (
    AccessScopeType,
    ApprovalRequestStatus,
    Role,
    StaffAccessScope,
    StaffApprovalRequest,
    StaffUserRole,
)
from app.models.subject import Subject
from app.models.user import User, UserRole
from app.services.rbac_service import (
    get_accessible_student_ids,
    get_assigned_student_ids,
    get_effective_permissions,
    active_assignments,
    user_has_permission,
)
from app.services.vps_approval_service import (
    does_student_assignment_require_approval,
    format_ssh_approval_command,
    request_expand_staff_students_approval,
)

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class OrgError(Exception):
    """Base organizational chart error."""


class OrgValidationError(OrgError):
    """Maps to HTTP 400."""


class OrgNotFoundError(OrgError):
    """Maps to HTTP 404."""


class OrgPermissionError(OrgError):
    """Maps to HTTP 403."""


class OrgConflictError(OrgError):
    """Maps to HTTP 409 (optimistic concurrency conflict)."""


# ---------------------------------------------------------------------------
# Constants & Helpers
# ---------------------------------------------------------------------------

VALID_VIEW_MODES = ("hierarchy", "departments", "workload", "subjects", "students", "permissions")
VALID_LAYOUTS = ("canvas", "tree", "list")
VALID_EMPLOYMENT_STATUSES = ("active", "on_leave", "acting", "external")
_OPEN_QA_STATUSES = (
    QaQuestionStatus.PENDING_ASSIGNMENT.value,
    QaQuestionStatus.NEW.value,
    QaQuestionStatus.IN_PROGRESS.value,
    QaQuestionStatus.WAITING_STUDENT.value,
)
_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _slugify(raw: str, fallback_prefix: str = "dept") -> str:
    cleaned = _SLUG_CLEAN_RE.sub("-", (raw or "").strip().lower()).strip("-")
    if not cleaned:
        cleaned = f"{fallback_prefix}-{uuid.uuid4().hex[:6]}"
    return cleaned[:72]


def _unique_department_slug(db: Session, base: str, exclude_id: Optional[uuid.UUID] = None) -> str:
    slug = _slugify(base)
    candidate = slug
    n = 2
    while True:
        q = db.query(OrgDepartment.id).filter(OrgDepartment.slug == candidate)
        if exclude_id is not None:
            q = q.filter(OrgDepartment.id != exclude_id)
        if q.first() is None:
            return candidate
        candidate = f"{slug[:66]}-{n}"
        n += 1


def _clean_color(raw: Optional[str]) -> str:
    val = (raw or "#6366f1").strip()
    return val if _COLOR_RE.match(val) else "#6366f1"


def _parse_iso_dt(raw: Optional[str], field: str) -> datetime:
    if not raw or not str(raw).strip():
        raise OrgValidationError(f"{field} is required.")
    s = str(raw).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as exc:
        raise OrgValidationError(f"Invalid datetime format for {field}.") from exc
    return _as_utc(dt) or now_utc()


def _parse_uuid(raw: Any, field: str = "id") -> Optional[uuid.UUID]:
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return raw if isinstance(raw, uuid.UUID) else uuid.UUID(str(raw).strip())
    except ValueError as exc:
        raise OrgValidationError(f"Invalid UUID for {field}.") from exc


def log_org_audit(
    db: Session,
    *,
    actor_id: Optional[uuid.UUID],
    action: str,
    entity_type: str,
    entity_id: Optional[str] = None,
    target_user_id: Optional[uuid.UUID] = None,
    summary: str = "",
    before_json: Optional[Dict[str, Any]] = None,
    after_json: Optional[Dict[str, Any]] = None,
    ip_address: Optional[str] = None,
) -> OrgAuditLog:
    entry = OrgAuditLog(
        actor_id=actor_id,
        action=action[:64],
        entity_type=entity_type[:32],
        entity_id=(str(entity_id)[:64] if entity_id else None),
        target_user_id=target_user_id,
        summary=(summary or "")[:300],
        before_json=before_json,
        after_json=after_json,
        ip_address=(ip_address[:64] if ip_address else None),
    )
    db.add(entry)
    db.flush()
    return entry


# ---------------------------------------------------------------------------
# Settings & Optimistic Locking
# ---------------------------------------------------------------------------


def get_org_settings(db: Session) -> OrgSettings:
    cfg = db.query(OrgSettings).filter(OrgSettings.id == 1).first()
    if cfg is None:
        cfg = OrgSettings(id=1, structure_version=1)
        db.add(cfg)
        db.commit()
        db.refresh(cfg)
    return cfg


def _bump_structure_version(
    db: Session,
    *,
    expected_structure_version: Optional[int] = None,
) -> OrgSettings:
    cfg = db.query(OrgSettings).populate_existing().with_for_update().filter_by(id=1).first()
    if cfg is None:
        cfg = OrgSettings(id=1, structure_version=1)
        db.add(cfg)
    if expected_structure_version is not None and int(cfg.structure_version) != int(expected_structure_version):
        raise OrgConflictError(
            "Organization structure was modified by another user. Please refresh and try again."
        )
    cfg.structure_version = int(cfg.structure_version or 1) + 1
    db.flush()
    return cfg


def _check_entity_version(entity_version: int, expected_version: Optional[int], label: str) -> None:
    if expected_version is not None and int(entity_version) != int(expected_version):
        raise OrgConflictError(
            f"{label} was modified by another user. Please refresh and try again."
        )


def serialize_org_settings(cfg: OrgSettings) -> Dict[str, Any]:
    return {
        "default_view_mode": cfg.default_view_mode,
        "default_layout": cfg.default_layout,
        "advisor_student_warn_threshold": int(cfg.advisor_student_warn_threshold),
        "advisor_student_overload_threshold": int(cfg.advisor_student_overload_threshold),
        "teacher_open_qa_warn_threshold": int(cfg.teacher_open_qa_warn_threshold),
        "teacher_open_qa_overload_threshold": int(cfg.teacher_open_qa_overload_threshold),
        "max_direct_reports_warn": int(cfg.max_direct_reports_warn),
        "show_archived_by_default": bool(cfg.show_archived_by_default),
        "show_student_counts_on_cards": bool(cfg.show_student_counts_on_cards),
        "show_workload_bars_on_cards": bool(cfg.show_workload_bars_on_cards),
        "compact_cards": bool(cfg.compact_cards),
        "structure_version": int(cfg.structure_version or 1),
        "updated_at": _as_utc(cfg.updated_at).isoformat() if cfg.updated_at else None,
    }


def update_org_settings(
    db: Session,
    actor: User,
    data: Dict[str, Any],
    *,
    ip_address: Optional[str] = None,
) -> OrgSettings:
    cfg = get_org_settings(db)
    before = serialize_org_settings(cfg)
    cfg = _bump_structure_version(db, expected_structure_version=data.get("expected_structure_version"))

    def _pos_int(key: str, current: int, lo: int = 1, hi: int = 500) -> int:
        if key not in data or data[key] is None:
            return current
        try:
            v = int(data[key])
        except (TypeError, ValueError) as exc:
            raise OrgValidationError(f"{key} must be an integer.") from exc
        if v < lo or v > hi:
            raise OrgValidationError(f"{key} must be between {lo} and {hi}.")
        return v

    adv_warn = _pos_int("advisor_student_warn_threshold", cfg.advisor_student_warn_threshold, 1, 500)
    adv_over = _pos_int("advisor_student_overload_threshold", cfg.advisor_student_overload_threshold, 1, 1000)
    if adv_over < adv_warn:
        raise OrgValidationError("Advisor overload threshold must be >= warning threshold.")

    qa_warn = _pos_int("teacher_open_qa_warn_threshold", cfg.teacher_open_qa_warn_threshold, 1, 500)
    qa_over = _pos_int("teacher_open_qa_overload_threshold", cfg.teacher_open_qa_overload_threshold, 1, 1000)
    if qa_over < qa_warn:
        raise OrgValidationError("Teacher open Q&A overload threshold must be >= warning threshold.")

    max_rep = _pos_int("max_direct_reports_warn", cfg.max_direct_reports_warn, 1, 100)

    view_mode = str(data.get("default_view_mode") or cfg.default_view_mode).strip()
    if view_mode not in VALID_VIEW_MODES:
        raise OrgValidationError("Invalid default view mode.")
    layout = str(data.get("default_layout") or cfg.default_layout).strip()
    if layout not in VALID_LAYOUTS:
        raise OrgValidationError("Invalid default layout.")

    cfg.default_view_mode = view_mode
    cfg.default_layout = layout
    cfg.advisor_student_warn_threshold = adv_warn
    cfg.advisor_student_overload_threshold = adv_over
    cfg.teacher_open_qa_warn_threshold = qa_warn
    cfg.teacher_open_qa_overload_threshold = qa_over
    cfg.max_direct_reports_warn = max_rep
    for bkey in (
        "show_archived_by_default",
        "show_student_counts_on_cards",
        "show_workload_bars_on_cards",
        "compact_cards",
    ):
        if bkey in data and data[bkey] is not None:
            setattr(cfg, bkey, bool(data[bkey]))
    cfg.updated_by_id = actor.id

    log_org_audit(
        db,
        actor_id=actor.id,
        action="ORG_SETTINGS_UPDATED",
        entity_type="settings",
        entity_id="1",
        summary="Updated organization chart defaults and workload thresholds",
        before_json=before,
        after_json=serialize_org_settings(cfg),
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(cfg)
    return cfg


# ---------------------------------------------------------------------------
# Cycle Checks & Delegation Expiration
# ---------------------------------------------------------------------------


def _expire_stale_delegations(db: Session) -> int:
    now = now_utc()
    stale = (
        db.query(OrgDelegation)
        .filter(OrgDelegation.status == "active", OrgDelegation.expires_at <= now)
        .all()
    )
    if not stale:
        return 0
    for d in stale:
        d.status = "expired"
    db.commit()
    return len(stale)


def _assert_no_department_cycle(
    db: Session,
    dept_id: Optional[uuid.UUID],
    new_parent_id: Optional[uuid.UUID],
) -> None:
    if new_parent_id is None:
        return
    if dept_id is not None and new_parent_id == dept_id:
        raise OrgValidationError("A department cannot be its own parent.")
    parent_map = {
        row[0]: row[1]
        for row in db.query(OrgDepartment.id, OrgDepartment.parent_department_id).all()
    }
    if new_parent_id not in parent_map:
        raise OrgValidationError("Parent department not found.")
    visited: Set[uuid.UUID] = set()
    cur: Optional[uuid.UUID] = new_parent_id
    while cur is not None:
        if dept_id is not None and cur == dept_id:
            raise OrgValidationError("Circular department hierarchy is not allowed.")
        if cur in visited:
            raise OrgValidationError("Circular department hierarchy detected.")
        visited.add(cur)
        cur = parent_map.get(cur)


def _assert_no_position_cycle(
    db: Session,
    pos_id: Optional[uuid.UUID],
    new_reports_to_id: Optional[uuid.UUID],
) -> None:
    if new_reports_to_id is None:
        return
    if pos_id is not None and new_reports_to_id == pos_id:
        raise OrgValidationError("A position cannot report to itself.")
    parent_map = {
        row[0]: row[1]
        for row in db.query(OrgPosition.id, OrgPosition.reports_to_position_id).all()
    }
    if new_reports_to_id not in parent_map:
        raise OrgValidationError("Target reporting position not found.")
    visited: Set[uuid.UUID] = set()
    cur: Optional[uuid.UUID] = new_reports_to_id
    while cur is not None:
        if pos_id is not None and cur == pos_id:
            raise OrgValidationError("Circular position reporting relationship is not allowed.")
        if cur in visited:
            raise OrgValidationError("Circular position reporting relationship detected.")
        visited.add(cur)
        cur = parent_map.get(cur)


def _assert_no_manager_cycle(
    db: Session,
    staff_user: User,
    new_manager_id: Optional[uuid.UUID],
) -> Optional[User]:
    if new_manager_id is None:
        return None
    if staff_user.is_owner:
        raise OrgPermissionError("Owner is the protected organizational root and cannot report to another manager.")
    if new_manager_id == staff_user.id:
        raise OrgValidationError("An employee cannot be their own manager.")
    mgr = db.query(User).filter(User.id == new_manager_id, User.role == UserRole.TUTOR).first()
    if mgr is None:
        raise OrgValidationError("Selected manager must be an existing staff member.")
    if not mgr.is_active:
        raise OrgValidationError("Cannot assign an inactive staff member as manager.")

    mgr_map = {
        row[0]: row[1]
        for row in db.query(OrgStaffProfile.user_id, OrgStaffProfile.manager_user_id).all()
    }
    visited: Set[uuid.UUID] = set()
    cur: Optional[uuid.UUID] = new_manager_id
    while cur is not None:
        if cur == staff_user.id:
            raise OrgValidationError("Circular reporting relationship is not allowed.")
        if cur in visited:
            raise OrgValidationError("Circular reporting relationship detected.")
        visited.add(cur)
        cur = mgr_map.get(cur)
    return mgr


def _get_or_create_profile(db: Session, user_id: uuid.UUID) -> OrgStaffProfile:
    prof = db.query(OrgStaffProfile).populate_existing().with_for_update().filter(OrgStaffProfile.user_id == user_id).first()
    if prof is None:
        prof = OrgStaffProfile(user_id=user_id, employment_status="active", version=1)
        db.add(prof)
        db.flush()
    return prof


def _get_staff_user(db: Session, user_id: uuid.UUID) -> User:
    u = db.query(User).filter(User.id == user_id, User.role == UserRole.TUTOR).first()
    if u is None:
        raise OrgNotFoundError("Staff member not found.")
    return u


def _collect_direct_report_subtree(user_id: uuid.UUID, children_map: Dict[uuid.UUID, List[uuid.UUID]]) -> Set[uuid.UUID]:
    out: Set[uuid.UUID] = set()
    stack = list(children_map.get(user_id, ()))
    while stack:
        cur = stack.pop()
        if cur in out or cur == user_id:
            continue
        out.add(cur)
        stack.extend(children_map.get(cur, ()))
    return out


# ---------------------------------------------------------------------------
# Batched Chart Payload & Management Intelligence
# ---------------------------------------------------------------------------


def _viewer_caps(db: Session, viewer: User) -> Dict[str, bool]:
    perms = get_effective_permissions(db, viewer)
    is_owner = bool(viewer.is_owner)

    def _has(p: str) -> bool:
        return is_owner or p in perms

    return {
        "can_view": _has("org.view"),
        "can_manage": _has("org.manage"),
        "can_transfer": _has("org.transfer"),
        "can_export": _has("org.export"),
        "can_configure": _has("org.configure"),
        "can_manage_relationships": is_owner or _has("org.relationships"),
        "can_view_students": _has("students.view"),
        "can_assign_students": _has("students.assign_staff"),
        "can_view_roles": _has("roles.view"),
        "can_view_staff": _has("staff.view"),
        "can_view_teachers": _has("teachers.view"),
        "can_view_approvals": is_owner or any(p in perms for p in ("staff.view", "staff.edit", "roles.manage", "audit.view")),
    }


def _compute_workload_status(
    student_count: int,
    student_cap: int,
    student_warn: int,
    qa_count: int,
    qa_cap: int,
    qa_warn: int,
    is_teacher_only: bool,
) -> Tuple[str, int]:
    stu_pct = round((student_count / student_cap) * 100) if student_cap > 0 else 0
    qa_pct = round((qa_count / qa_cap) * 100) if qa_cap > 0 else 0
    if is_teacher_only:
        load_pct = qa_pct
        if qa_count >= qa_cap:
            return "overloaded", load_pct
        if qa_count >= qa_warn:
            return "warning", load_pct
        return "normal", load_pct
    load_pct = max(stu_pct, qa_pct)
    if student_count >= student_cap or qa_count >= qa_cap:
        return "overloaded", load_pct
    if student_count >= student_warn or qa_count >= qa_warn:
        return "warning", load_pct
    return "normal", load_pct


def build_org_chart_payload(
    db: Session,
    viewer: User,
    *,
    include_archived: bool = False,
) -> Dict[str, Any]:
    """Assemble the complete permission-filtered org chart dataset in batched queries."""
    from app.services.org_relationship_service import _tables_ready, expire_stale_relationships, ensure_default_relationship_templates

    _expire_stale_delegations(db)
    if _tables_ready(db):
        ensure_default_relationship_templates(db)
        expire_stale_relationships(db, commit=True)
    cfg = get_org_settings(db)
    caps = _viewer_caps(db, viewer)

    # Accessible students for server-side redaction
    accessible_student_ids: Optional[Set[uuid.UUID]] = None
    if caps["can_view_students"]:
        accessible_student_ids = get_accessible_student_ids(db, viewer, permission_key="students.view")
    else:
        accessible_student_ids = set()

    # Core tables (batched)
    staff_users: List[User] = (
        db.query(User)
        .filter(User.role == UserRole.TUTOR)
        .order_by(User.is_owner.desc(), User.full_name.asc())
        .all()
    )
    staff_by_id = {u.id: u for u in staff_users}
    owner_user = next((u for u in staff_users if u.is_owner), None)

    all_departments_map = {d.id: d for d in db.query(OrgDepartment).order_by(
        OrgDepartment.sort_order, OrgDepartment.name
    )}
    departments = [d for d in all_departments_map.values() if include_archived or not d.is_archived]
    all_positions_map = {p.id: p for p in db.query(OrgPosition).order_by(
        OrgPosition.sort_order, OrgPosition.title
    )}
    positions = [p for p in all_positions_map.values() if include_archived or not p.is_archived]

    profiles = {p.user_id: p for p in db.query(OrgStaffProfile).all()}
    memberships = db.query(OrgMembership).all()
    memberships_by_user: Dict[uuid.UUID, List[OrgMembership]] = defaultdict(list)
    members_by_dept: Dict[uuid.UUID, Set[uuid.UUID]] = defaultdict(set)
    filled_by_pos: Dict[uuid.UUID, List[uuid.UUID]] = defaultdict(list)
    for m in memberships:
        memberships_by_user[m.user_id].append(m)
        if m.department_id in all_departments_map:
            members_by_dept[m.department_id].add(m.user_id)
        if m.position_id is not None and m.user_id in staff_by_id and staff_by_id[m.user_id].is_active:
            filled_by_pos[m.position_id].append(m.user_id)

    now = now_utc()
    active_delegations = (
        db.query(OrgDelegation)
        .filter(OrgDelegation.status == "active", OrgDelegation.expires_at > now)
        .order_by(OrgDelegation.expires_at.asc())
        .all()
    )

    # RBAC roles & scopes (batched)
    roles_by_user: Dict[uuid.UUID, List[Role]] = defaultdict(list)
    for sr in (
        db.query(StaffUserRole)
        .options(joinedload(StaffUserRole.role).joinedload(Role.role_permissions))
        .all()
    ):
        if sr.role is not None:
            roles_by_user[sr.user_id].append(sr.role)

    scopes_by_user: Dict[uuid.UUID, StaffAccessScope] = {
        sc.user_id: sc for sc in db.query(StaffAccessScope).all()
    }

    # Authoritative student assignments (batched)
    all_students: List[User] = (
        db.query(User)
        .filter(User.role == UserRole.STUDENT, User.is_active.is_(True))
        .order_by(User.full_name.asc())
        .all()
    )
    students_by_id = {s.id: s for s in all_students}

    advisor_students_map: Dict[uuid.UUID, List[uuid.UUID]] = defaultdict(list)
    assigned_student_global: Set[uuid.UUID] = set()
    for ssa in active_assignments(db):
        if ssa.student_id in students_by_id:
            advisor_students_map[ssa.staff_user_id].append(ssa.student_id)
            assigned_student_global.add(ssa.student_id)

    teacher_students_map: Dict[uuid.UUID, List[uuid.UUID]] = defaultdict(list)
    for tsa in db.query(TeacherStudentAssignment).all():
        if tsa.student_id in students_by_id:
            teacher_students_map[tsa.teacher_user_id].append(tsa.student_id)

    # Authoritative teacher profiles, subjects & open Q&A counts (batched)
    teacher_profiles = {tp.user_id: tp for tp in db.query(TeacherProfile).all()}
    teacher_subjects_map: Dict[uuid.UUID, List[Dict[str, Any]]] = defaultdict(list)
    subjects_catalog: Dict[uuid.UUID, Dict[str, Any]] = {}
    for sub_assign in (
        db.query(TeacherSubjectAssignment)
        .options(joinedload(TeacherSubjectAssignment.subject))
        .filter(TeacherSubjectAssignment.is_active.is_(True))
        .all()
    ):
        if sub_assign.subject is None:
            continue
        subjects_catalog[sub_assign.subject_id] = {
            "id": str(sub_assign.subject_id),
            "name": sub_assign.subject.name,
        }
        teacher_subjects_map[sub_assign.teacher_user_id].append(
            {
                "id": str(sub_assign.subject_id),
                "name": sub_assign.subject.name,
                "allowed_grades": sub_assign.allowed_grades or [],
                "allowed_track_ids": sub_assign.allowed_track_ids or [],
            }
        )

    open_qa_counts: Dict[uuid.UUID, int] = {
        uid: int(cnt)
        for uid, cnt in (
            db.query(QaQuestion.assigned_teacher_id, func.count(QaQuestion.id))
            .filter(
                QaQuestion.assigned_teacher_id.isnot(None),
                QaQuestion.status.in_(_OPEN_QA_STATUSES),
            )
            .group_by(QaQuestion.assigned_teacher_id)
            .all()
        )
    }

    pending_approvals_count = (
        db.query(func.count(StaffApprovalRequest.id))
        .filter(StaffApprovalRequest.status == ApprovalRequestStatus.PENDING.value)
        .scalar()
        or 0
    )

    # Direct reports map (effective root: owner if unassigned)
    direct_reports_map: Dict[uuid.UUID, List[uuid.UUID]] = defaultdict(list)
    effective_manager_map: Dict[uuid.UUID, Optional[uuid.UUID]] = {}
    for u in staff_users:
        if u.is_owner:
            effective_manager_map[u.id] = None
            continue
        prof = profiles.get(u.id)
        explicit_mgr = prof.manager_user_id if prof else None
        if explicit_mgr and explicit_mgr in staff_by_id and explicit_mgr != u.id:
            effective_manager_map[u.id] = explicit_mgr
            direct_reports_map[explicit_mgr].append(u.id)
        elif owner_user is not None:
            effective_manager_map[u.id] = owner_user.id
            direct_reports_map[owner_user.id].append(u.id)
        else:
            effective_manager_map[u.id] = None

    # Build serialized staff cards
    extensions = _build_relationship_extensions(db, viewer, caps, staff_by_id, advisor_students_map)
    team_permissions = extensions.pop("team_permissions", {})
    teams = {team["advisor_user_id"]: team for team in extensions["teams"]}
    staff_nodes: List[Dict[str, Any]] = []
    overloaded_staff: List[Dict[str, Any]] = []
    warning_staff: List[Dict[str, Any]] = []
    inconsistencies: List[Dict[str, Any]] = []

    for u in staff_users:
        prof = profiles.get(u.id)
        tp = teacher_profiles.get(u.id)
        user_roles = roles_by_user.get(u.id, [])
        role_slugs = [r.slug for r in user_roles]
        role_names = [r.name for r in user_roles]
        user_mems = memberships_by_user.get(u.id, [])
        primary_mem = next((m for m in user_mems if m.is_primary), user_mems[0] if user_mems else None)
        primary_dept_id = (prof.primary_department_id if prof and prof.primary_department_id else None) or (
            primary_mem.department_id if primary_mem else None
        )
        primary_pos = all_positions_map.get(primary_mem.position_id) if primary_mem and primary_mem.position_id else None
        explicit_mgr_id = prof.manager_user_id if prof else None

        # Combined distinct student count (authoritative counts are non-PII totals)
        adv_sids = advisor_students_map.get(u.id, [])
        tch_sids = teacher_students_map.get(u.id, [])
        distinct_sids = list(dict.fromkeys(adv_sids + tch_sids))
        student_count = len(distinct_sids)

        # Redact individual student identities based on viewer scope
        visible_sids = [
            sid
            for sid in distinct_sids
            if caps["can_view_students"]
            and (accessible_student_ids is None or sid in accessible_student_ids)
        ]
        student_items = [
            {
                "id": str(sid),
                "full_name": students_by_id[sid].full_name,
                "grade": students_by_id[sid].grade or "",
            }
            for sid in visible_sids[:40]
        ]

        # Effective permissions (strictly redacted unless viewer has roles.view)
        if caps["can_view_roles"]:
            eff_perms = sorted(get_effective_permissions(db, u) if u.is_owner else (
                {rp.permission_key for r in user_roles for rp in r.role_permissions}
                | team_permissions.get(str(u.id), set())
            )) if u.is_active else []
            sc = scopes_by_user.get(u.id)
            scope_summary = sc.scope_type if sc else AccessScopeType.NONE.value
            perms_redacted = False
        else:
            eff_perms = []
            scope_summary = None
            perms_redacted = True

        team = teams.get(str(u.id), {})
        # Workload metrics
        adv_cap = (
            prof.max_student_capacity
            if prof and prof.max_student_capacity is not None
            else (
                primary_pos.max_student_capacity
                if primary_pos and primary_pos.max_student_capacity is not None
                else int(team.get("advisor_student_overload_override") or cfg.advisor_student_overload_threshold)
            )
        )
        qa_cap = (
            tp.daily_capacity
            if tp and tp.daily_capacity is not None
            else int(cfg.teacher_open_qa_overload_threshold)
        )
        qa_open = open_qa_counts.get(u.id, 0)
        is_teacher_only = (tp is not None or bool(teacher_subjects_map.get(u.id))) and not adv_sids and (
            "teacher" in role_slugs and not any(s in role_slugs for s in ("academic_advisor", "assistant_advisor", "general_admin", "owner"))
        )
        wl_status, load_pct = _compute_workload_status(
            student_count,
            max(1, adv_cap),
            int(team.get("advisor_student_warn_override") or cfg.advisor_student_warn_threshold),
            qa_open,
            max(1, qa_cap),
            int(cfg.teacher_open_qa_warn_threshold),
            is_teacher_only,
        )
        alloc_total = sum(int(m.allocation_pct or 0) for m in user_mems)
        dr_count = len(direct_reports_map.get(u.id, []))

        node_dept_ids = list(dict.fromkeys(
            ([str(primary_dept_id)] if primary_dept_id else [])
            + [str(m.department_id) for m in user_mems if m.department_id in all_departments_map]
        ))

        mem_payload = []
        for m in user_mems:
            d_obj = all_departments_map.get(m.department_id)
            p_obj = all_positions_map.get(m.position_id) if m.position_id else None
            if d_obj is None:
                continue
            mem_payload.append(
                {
                    "id": str(m.id),
                    "department_id": str(m.department_id),
                    "department_name": d_obj.name,
                    "department_name_en": d_obj.name_en or d_obj.name,
                    "department_color": d_obj.color,
                    "position_id": str(m.position_id) if m.position_id else None,
                    "position_title": p_obj.title if p_obj else None,
                    "responsibility_label": m.responsibility_label or "",
                    "allocation_pct": int(m.allocation_pct or 0),
                    "is_primary": bool(m.is_primary),
                }
            )

        primary_dept = all_departments_map.get(primary_dept_id) if primary_dept_id else None
        card = {
            "id": str(u.id),
            "username": u.username,
            "full_name": u.full_name,
            "is_owner": bool(u.is_owner),
            "is_active": bool(u.is_active),
            "employment_status": (prof.employment_status if prof else "active") if u.is_active else "suspended",
            "job_title": (prof.job_title if prof and prof.job_title else (primary_pos.title if primary_pos else ("مالک سازمان" if u.is_owner else ""))),
            "job_title_en": (prof.job_title_en if prof and prof.job_title_en else (primary_pos.title_en or primary_pos.title if primary_pos else ("Organization Owner" if u.is_owner else ""))),
            "manager_user_id": str(explicit_mgr_id) if explicit_mgr_id else None,
            "effective_manager_id": str(effective_manager_map[u.id]) if effective_manager_map[u.id] else None,
            "is_implicit_root_link": (not u.is_owner and explicit_mgr_id is None and owner_user is not None),
            "primary_department_id": str(primary_dept_id) if primary_dept_id else None,
            "primary_department_name": primary_dept.name if primary_dept else None,
            "primary_department_name_en": (primary_dept.name_en or primary_dept.name) if primary_dept else None,
            "primary_department_color": primary_dept.color if primary_dept else ("#f59e0b" if u.is_owner else "#64748b"),
            "department_ids": node_dept_ids,
            "memberships": mem_payload,
            "roles": [{"slug": r.slug, "name": r.name} for r in user_roles],
            "role_slugs": role_slugs,
            "role_names": role_names,
            "access_scope": scope_summary,
            "effective_permissions": eff_perms,
            "effective_permission_count": len(eff_perms) if not perms_redacted else None,
            "permissions_redacted": perms_redacted,
            "student_count": student_count,
            "advisor_student_count": len(adv_sids),
            "advisor_students": [
                {"id": str(sid), "full_name": students_by_id[sid].full_name, "grade": students_by_id[sid].grade or ""}
                for sid in adv_sids
            ] if caps["can_manage_relationships"] else [],
            "teacher_student_count": len(tch_sids),
            "visible_student_count": len(visible_sids),
            "students_redacted": not caps["can_view_students"],
            "students": student_items,
            "teacher_subjects": teacher_subjects_map.get(u.id, []),
            "is_teacher": tp is not None or bool(teacher_subjects_map.get(u.id)),
            "teacher_available": bool(tp.is_available) if tp else None,
            "direct_reports_count": dr_count,
            "workload": {
                "student_count": student_count,
                "student_capacity": adv_cap,
                "open_qa_count": qa_open,
                "qa_capacity": qa_cap,
                "allocation_total_pct": alloc_total,
                "load_pct": load_pct,
                "status": wl_status,
            },
            "version": int(prof.version) if prof else 1,
            "sort_order": int(prof.sort_order) if prof else 0,
        }
        staff_nodes.append(card)

        # Management intelligence
        if u.is_active and wl_status == "overloaded":
            overloaded_staff.append(
                {
                    "user_id": str(u.id),
                    "full_name": u.full_name,
                    "load_pct": load_pct,
                    "student_count": student_count,
                    "student_capacity": adv_cap,
                    "open_qa_count": qa_open,
                    "qa_capacity": qa_cap,
                }
            )
        elif u.is_active and wl_status == "warning":
            warning_staff.append(
                {
                    "user_id": str(u.id),
                    "full_name": u.full_name,
                    "load_pct": load_pct,
                    "student_count": student_count,
                    "student_capacity": adv_cap,
                    "open_qa_count": qa_open,
                    "qa_capacity": qa_cap,
                }
            )

        if not u.is_active and (student_count > 0 or dr_count > 0):
            inconsistencies.append(
                {
                    "code": "inactive_with_load",
                    "severity": "high",
                    "user_id": str(u.id),
                    "label": u.full_name,
                    "detail": f"{student_count} students, {dr_count} direct reports",
                }
            )
        if u.is_active and not u.is_owner and explicit_mgr_id is None and len(staff_users) > 1:
            inconsistencies.append(
                {
                    "code": "missing_manager",
                    "severity": "low",
                    "user_id": str(u.id),
                    "label": u.full_name,
                    "detail": "No explicit reporting manager assigned (displayed under Owner)",
                }
            )
        if u.is_active and not u.is_owner and not primary_dept_id:
            inconsistencies.append(
                {
                    "code": "missing_department",
                    "severity": "low",
                    "user_id": str(u.id),
                    "label": u.full_name,
                    "detail": "Not assigned to any department",
                }
            )
        if u.is_active and alloc_total > 100:
            inconsistencies.append(
                {
                    "code": "over_allocated",
                    "severity": "medium",
                    "user_id": str(u.id),
                    "label": u.full_name,
                    "detail": f"{alloc_total}% total allocation",
                }
            )
        if u.is_active and dr_count > int(cfg.max_direct_reports_warn):
            inconsistencies.append(
                {
                    "code": "high_span_of_control",
                    "severity": "medium",
                    "user_id": str(u.id),
                    "label": u.full_name,
                    "detail": f"{dr_count} direct reports (limit: {cfg.max_direct_reports_warn})",
                }
            )

    # Departments serialized + headless check
    dept_payload: List[Dict[str, Any]] = []
    vacant_positions: List[Dict[str, Any]] = []
    for d in departments:
        head_u = staff_by_id.get(d.head_user_id) if d.head_user_id else None
        member_ids = set(members_by_dept.get(d.id, set()))
        for u_id, prof in profiles.items():
            if prof.primary_department_id == d.id:
                member_ids.add(u_id)
        dept_payload.append(
            {
                "id": str(d.id),
                "name": d.name,
                "name_en": d.name_en or d.name,
                "slug": d.slug,
                "code": d.code or "",
                "color": d.color,
                "icon": d.icon,
                "description": d.description,
                "parent_department_id": str(d.parent_department_id) if d.parent_department_id else None,
                "head_user_id": str(d.head_user_id) if d.head_user_id else None,
                "head_name": head_u.full_name if head_u else None,
                "member_count": len(member_ids),
                "sort_order": int(d.sort_order),
                "is_archived": bool(d.is_archived),
                "version": int(d.version),
            }
        )
        if not d.is_archived and d.head_user_id is None:
            vacant_positions.append(
                {
                    "kind": "department_head",
                    "id": str(d.id),
                    "title": d.name,
                    "title_en": d.name_en or d.name,
                    "department_id": str(d.id),
                    "department_name": d.name,
                    "target_headcount": 1,
                    "filled_count": 0,
                }
            )
        elif not d.is_archived and head_u is not None and not head_u.is_active:
            inconsistencies.append(
                {
                    "code": "inactive_dept_head",
                    "severity": "high",
                    "user_id": str(head_u.id),
                    "department_id": str(d.id),
                    "label": d.name,
                    "detail": f"Head {head_u.full_name} is inactive",
                }
            )

    pos_payload: List[Dict[str, Any]] = []
    for p in positions:
        dept = all_departments_map.get(p.department_id)
        filled = len(set(filled_by_pos.get(p.id, [])))
        pos_payload.append(
            {
                "id": str(p.id),
                "title": p.title,
                "title_en": p.title_en or p.title,
                "department_id": str(p.department_id),
                "department_name": dept.name if dept else "",
                "reports_to_position_id": str(p.reports_to_position_id) if p.reports_to_position_id else None,
                "is_management": bool(p.is_management),
                "target_headcount": int(p.target_headcount),
                "filled_count": filled,
                "max_student_capacity": p.max_student_capacity,
                "sort_order": int(p.sort_order),
                "is_archived": bool(p.is_archived),
                "version": int(p.version),
            }
        )
        if not p.is_archived and p.target_headcount > filled:
            vacant_positions.append(
                {
                    "kind": "management_position" if p.is_management else "position",
                    "id": str(p.id),
                    "title": p.title,
                    "title_en": p.title_en or p.title,
                    "department_id": str(p.department_id),
                    "department_name": dept.name if dept else "",
                    "target_headcount": int(p.target_headcount),
                    "filled_count": filled,
                }
            )

    # Delegations
    soon_cutoff = now + timedelta(hours=48)
    delegations_payload: List[Dict[str, Any]] = []
    for dlg in active_delegations:
        d_from = staff_by_id.get(dlg.delegator_user_id)
        d_to = staff_by_id.get(dlg.delegate_user_id)
        d_dept = all_departments_map.get(dlg.department_id) if dlg.department_id else None
        exp = _as_utc(dlg.expires_at)
        expiring_soon = bool(exp and exp <= soon_cutoff)
        delegations_payload.append(
            {
                "id": str(dlg.id),
                "delegator_user_id": str(dlg.delegator_user_id),
                "delegator_name": d_from.full_name if d_from else "",
                "delegate_user_id": str(dlg.delegate_user_id),
                "delegate_name": d_to.full_name if d_to else "",
                "department_id": str(dlg.department_id) if dlg.department_id else None,
                "department_name": d_dept.name if d_dept else None,
                "title": dlg.title,
                "reason": dlg.reason or "",
                "starts_at": _as_utc(dlg.starts_at).isoformat() if dlg.starts_at else None,
                "expires_at": exp.isoformat() if exp else None,
                "status": dlg.status,
                "expiring_soon": expiring_soon,
            }
        )
        if expiring_soon:
            inconsistencies.append(
                {
                    "code": "delegation_expiring_soon",
                    "severity": "low",
                    "user_id": str(dlg.delegate_user_id),
                    "label": dlg.title,
                    "detail": f"{d_from.full_name if d_from else ''} -> {d_to.full_name if d_to else ''}",
                }
            )

    # Unassigned students (total count always useful; identities strictly permission-filtered!)
    unassigned_all = [s for s in all_students if s.id not in assigned_student_global]
    if caps["can_view_students"]:
        unassigned_visible = [
            {
                "id": str(s.id),
                "full_name": s.full_name,
                "username": s.username,
                "grade": s.grade or "",
            }
            for s in unassigned_all
            if accessible_student_ids is None or s.id in accessible_student_ids
        ]
    else:
        unassigned_visible = []

    return {
        "structure_version": int(cfg.structure_version or 1),
        "settings": serialize_org_settings(cfg),
        "viewer": caps,
        "owner_id": str(owner_user.id) if owner_user else None,
        "departments": dept_payload,
        "positions": pos_payload,
        "staff": staff_nodes,
        "delegations": delegations_payload,
        "subjects": sorted(subjects_catalog.values(), key=lambda x: x["name"]),
        "summary": {
            "total_staff": len(staff_users),
            "active_staff": sum(1 for u in staff_users if u.is_active),
            "total_departments": sum(1 for d in departments if not d.is_archived),
            "total_positions": sum(1 for p in positions if not p.is_archived),
            "total_students": len(all_students),
            "unassigned_student_count": len(unassigned_all) if (caps["can_view_students"] and accessible_student_ids is None) else len(unassigned_visible),
            "overloaded_count": len(overloaded_staff),
            "vacant_count": len(vacant_positions),
            "inconsistency_count": len(inconsistencies),
            "active_delegation_count": len(delegations_payload),
            "pending_approvals_count": int(pending_approvals_count),
        },
        "intelligence": {
            "overloaded_staff": overloaded_staff,
            "warning_staff": warning_staff,
            "unassigned_students": unassigned_visible[:200],
            "unassigned_students_redacted": not caps["can_view_students"],
            "vacant_positions": vacant_positions,
            "inconsistencies": inconsistencies,
            "pending_approvals_count": int(pending_approvals_count),
        },
        **extensions,
    }


def _build_relationship_extensions(
    db: Session,
    viewer: User,
    caps: Dict[str, bool],
    staff_by_id: Dict[uuid.UUID, User],
    advisor_students_map: Dict[uuid.UUID, List[uuid.UUID]],
) -> Dict[str, Any]:
    from app.core.permissions import get_permissions_grouped_by_domain
    from app.models.org_chart import OrgNodePosition, OrgRelationship, OrgRelationshipTemplate, OrgTeam
    from app.services.org_relationship_service import (
        TEAM_PERMISSIONS, _apply_team_and_readonly_filters, _tables_ready, serialize_template,
        serialize_relationship,
        serialize_team,
    )

    if not _tables_ready(db):
        return {"teams": [], "relationships": [], "templates": [], "node_positions": {}, "permissions_catalog": {}}
    teams_rows = db.query(OrgTeam).all()
    rel_rows = (
        db.query(OrgRelationship)
        .filter(OrgRelationship.status.in_(("active", "pending_vps", "suspended")))
        .order_by(OrgRelationship.created_at.desc())
        .all()
    )
    pos_rows = db.query(OrgNodePosition).all()
    templates_list = [serialize_template(t) for t in db.query(OrgRelationshipTemplate).order_by(
        OrgRelationshipTemplate.is_system.desc(), OrgRelationshipTemplate.name
    )]
    team_by_advisor = {t.advisor_user_id: t for t in teams_rows}
    team_permissions = defaultdict(set)
    now = now_utc()
    team_names = {t.id: t.name for t in teams_rows}
    all_user_names = {u.id: u.full_name for u in staff_by_id.values()}
    # Include student names for advisor_student edge labels only when authorized
    if caps["can_manage_relationships"]:
        stu_ids = {r.target_user_id for r in rel_rows if r.relationship_type == "advisor_student"}
        if stu_ids:
            for su in db.query(User.id, User.full_name).filter(User.id.in_(stu_ids)).all():
                all_user_names[su.id] = su.full_name

    members_by_team: Dict[uuid.UUID, Set[uuid.UUID]] = defaultdict(set)
    for r in rel_rows:
        if r.relationship_type != "advisor_student" and r.status == "active" and _as_utc(r.starts_at) <= now:
            members_by_team[r.team_id].add(r.target_user_id)
            if caps["can_view_roles"]:
                team_permissions[str(r.target_user_id)].update(_apply_team_and_readonly_filters(
                    r.permission_keys, read_only=r.read_only, team=team_by_advisor.get(r.source_user_id)
                ))

    teams_payload = [
        serialize_team(
            t,
            advisor_name=all_user_names.get(t.advisor_user_id, ""),
            student_count=len(advisor_students_map.get(t.advisor_user_id, [])),
            member_count=len(members_by_team.get(t.id, set())),
        )
        for t in teams_rows
    ]
    rels_payload = []
    for r in rel_rows:
        if not caps["can_manage_relationships"] and (
            r.status != "active" or r.relationship_type == "advisor_student" or _as_utc(r.starts_at) > now
        ):
            continue
        item = serialize_relationship(r, user_names=all_user_names, team_names=team_names)
        if not caps["can_manage_relationships"]:
            for key in ("notes", "pending_approval_id", "selected_student_ids", "permission_keys"):
                item.pop(key)
        rels_payload.append(item)
    if not caps["can_manage_relationships"]:
        for item in teams_payload:
            item.pop("operational_notes")
    node_pos_map = {
        p.node_key: {"x": float(p.pos_x), "y": float(p.pos_y), "is_pinned": bool(p.is_pinned)}
        for p in pos_rows
    }
    perms_catalog: Dict[str, List[Dict[str, str]]] = {}
    if caps["can_manage_relationships"]:
        for dom, defs in get_permissions_grouped_by_domain().items():
            filtered = [d for d in defs if d.key in TEAM_PERMISSIONS]
            if filtered:
                perms_catalog[dom] = [{"key": d.key, "label": d.label} for d in filtered]

    return {
        "teams": teams_payload,
        "team_permissions": team_permissions,
        "relationships": rels_payload,
        "templates": templates_list,
        "node_positions": node_pos_map,
        "permissions_catalog": perms_catalog,
    }


def get_staff_org_detail(
    db: Session,
    viewer: User,
    target_user_id: uuid.UUID,
) -> Dict[str, Any]:
    """Return full drawer detail for one staff member, strictly redacted to viewer permissions."""
    payload = build_org_chart_payload(db, viewer, include_archived=True)
    staff_map = {s["id"]: s for s in payload["staff"]}
    node = staff_map.get(str(target_user_id))
    if node is None:
        raise OrgNotFoundError("Staff member not found.")
    caps = payload["viewer"]

    direct_reports = [
        {
            "id": s["id"],
            "full_name": s["full_name"],
            "job_title": s["job_title"],
            "is_active": s["is_active"],
            "student_count": s["student_count"],
        }
        for s in payload["staff"]
        if s["effective_manager_id"] == str(target_user_id)
    ]
    manager = staff_map.get(node["effective_manager_id"]) if node["effective_manager_id"] else None
    prof = db.query(OrgStaffProfile).filter(OrgStaffProfile.user_id == target_user_id).first()

    # Delegations involving this user (expiration already handled by chart loading)
    dlgs = (
        db.query(OrgDelegation)
        .filter(
            (OrgDelegation.delegator_user_id == target_user_id)
            | (OrgDelegation.delegate_user_id == target_user_id)
        )
        .order_by(OrgDelegation.created_at.desc())
        .limit(20)
        .all()
    )
    user_lookup = {s["id"]: s["full_name"] for s in payload["staff"]}
    delegation_list = [
        {
            "id": str(d.id),
            "direction": "outgoing" if d.delegator_user_id == target_user_id else "incoming",
            "delegator_name": user_lookup.get(str(d.delegator_user_id), ""),
            "delegate_name": user_lookup.get(str(d.delegate_user_id), ""),
            "title": d.title,
            "reason": d.reason or "",
            "status": d.status,
            "starts_at": _as_utc(d.starts_at).isoformat() if d.starts_at else None,
            "expires_at": _as_utc(d.expires_at).isoformat() if d.expires_at else None,
        }
        for d in dlgs
    ]

    # Pending VPS approvals targeting this staff member (only if authorized)
    pending_approvals: List[Dict[str, Any]] = []
    if caps["can_view_approvals"]:
        reqs = (
            db.query(StaffApprovalRequest)
            .filter(
                StaffApprovalRequest.target_user_id == target_user_id,
                StaffApprovalRequest.status == ApprovalRequestStatus.PENDING.value,
            )
            .order_by(StaffApprovalRequest.created_at.desc())
            .all()
        )
        pending_approvals = [
            {
                "id": str(r.id),
                "request_code": r.request_code,
                "operation_type": r.operation_type,
                "created_at": _as_utc(r.created_at).isoformat() if r.created_at else None,
            }
            for r in reqs
        ]

    # Org audit history for this staff member
    logs = (
        db.query(OrgAuditLog)
        .filter(
            (OrgAuditLog.target_user_id == target_user_id)
            | (OrgAuditLog.entity_id == str(target_user_id))
        )
        .order_by(OrgAuditLog.created_at.desc())
        .limit(25)
        .all()
    )
    history = [
        {
            "id": str(lg.id),
            "action": lg.action,
            "actor_name": user_lookup.get(str(lg.actor_id), "System") if lg.actor_id else "System",
            "summary": lg.summary,
            "created_at": _as_utc(lg.created_at).isoformat() if lg.created_at else None,
        }
        for lg in logs
    ]

    return {
        "staff": node,
        "notes": prof.notes if prof else "",
        "max_student_capacity_override": prof.max_student_capacity if prof else None,
        "manager": (
            {"id": manager["id"], "full_name": manager["full_name"], "job_title": manager["job_title"]}
            if manager
            else None
        ),
        "direct_reports": direct_reports,
        "delegations": delegation_list,
        "pending_approvals": pending_approvals,
        "history": history,
        "links": {
            "staff_admin": f"/tutor/admin/staff/{target_user_id}" if caps["can_view_staff"] else None,
            "teacher_admin": f"/tutor/admin/teachers/{target_user_id}" if (caps["can_view_teachers"] and node["is_teacher"]) else None,
            "approvals": "/tutor/admin/approvals" if caps["can_view_approvals"] else None,
        },
        "available_actions": {
            "can_edit_org": caps["can_manage"] and (not node["is_owner"] or viewer.is_owner),
            "can_move": caps["can_manage"] and not node["is_owner"],
            "can_transfer": caps["can_transfer"],
            "can_transfer_students": caps["can_transfer"] and caps["can_assign_students"],
            "can_delegate": caps["can_transfer"] or caps["can_manage"],
        },
    }


# ---------------------------------------------------------------------------
# Impact Preview
# ---------------------------------------------------------------------------


def preview_restructure_impact(
    db: Session,
    viewer: User,
    data: Dict[str, Any],
) -> Dict[str, Any]:
    """Validate and preview the impact of an organizational change before committing."""
    op = str(data.get("operation") or "").strip()
    warnings: List[str] = []
    blockers: List[str] = []
    access_impact = "none"
    access_note = "No RBAC permissions, access scopes, or student assignments will change."
    affected_staff_count = 0
    affected_student_count = 0
    vps_required = False

    cfg = get_org_settings(db)

    if op == "move_staff":
        staff_id = _parse_uuid(data.get("user_id"), "user_id")
        if staff_id is None:
            raise OrgValidationError("user_id is required.")
        target = _get_staff_user(db, staff_id)
        new_mgr_id = _parse_uuid(data.get("new_manager_id"), "new_manager_id")
        new_dept_id = _parse_uuid(data.get("new_department_id"), "new_department_id")

        if target.is_owner and new_mgr_id is not None:
            blockers.append("Owner is the protected organizational root and cannot be moved under another manager.")
        else:
            try:
                new_mgr = _assert_no_manager_cycle(db, target, new_mgr_id)
            except OrgError as exc:
                blockers.append(str(exc))
                new_mgr = None

            children_map: Dict[uuid.UUID, List[uuid.UUID]] = defaultdict(list)
            for p in db.query(OrgStaffProfile).all():
                if p.manager_user_id:
                    children_map[p.manager_user_id].append(p.user_id)
            subtree = _collect_direct_report_subtree(target.id, children_map)
            affected_staff_count = 1 + len(subtree)

            if new_mgr is not None:
                cur_reports = len(children_map.get(new_mgr.id, [])) + 1
                if cur_reports > int(cfg.max_direct_reports_warn):
                    warnings.append(
                        f"{new_mgr.full_name} will have {cur_reports} direct reports (limit: {cfg.max_direct_reports_warn})."
                    )
            if new_dept_id is not None:
                dept = db.query(OrgDepartment).filter(OrgDepartment.id == new_dept_id, OrgDepartment.is_archived.is_(False)).first()
                if dept is None:
                    blockers.append("Target department not found or archived.")

    elif op == "archive_department":
        dept_id = _parse_uuid(data.get("department_id"), "department_id")
        migrate_id = _parse_uuid(data.get("migrate_to_department_id"), "migrate_to_department_id")
        if dept_id is None:
            raise OrgValidationError("department_id is required.")
        dept = db.query(OrgDepartment).filter_by(id=dept_id).first()
        if dept is None:
            raise OrgNotFoundError("Department not found.")
        child_count = db.query(func.count(OrgDepartment.id)).filter(
            OrgDepartment.parent_department_id == dept_id, OrgDepartment.is_archived.is_(False)
        ).scalar() or 0
        mem_count = db.query(func.count(OrgMembership.id)).filter(OrgMembership.department_id == dept_id).scalar() or 0
        affected_staff_count = int(mem_count)
        if migrate_id:
            try:
                _assert_no_department_cycle(db, dept_id, migrate_id)
            except OrgValidationError as exc:
                blockers.append(str(exc))
        if child_count > 0 and migrate_id is None:
            warnings.append(f"{child_count} child subdepartments will be detached to top level.")
        if mem_count > 0 and migrate_id is None:
            warnings.append(f"{mem_count} staff memberships remain attached to this archived department.")

    elif op in ("transfer_responsibilities", "bulk_reassign_students"):
        target_id = _parse_uuid(data.get("to_user_id"), "to_user_id")
        if target_id is None:
            raise OrgValidationError("to_user_id is required.")
        to_user = _get_staff_user(db, target_id)
        if not to_user.is_active:
            blockers.append("Target staff member is inactive.")

        raw_sids = data.get("student_ids") or []
        sids = [_parse_uuid(s, "student_id") for s in raw_sids if s]
        valid_sids = {s for s in sids if s is not None}
        source_id = _parse_uuid(data.get("from_user_id"), "from_user_id")
        if source_id and (valid_sids or data.get("transfer_students")):
            if not valid_sids:
                valid_sids = get_assigned_student_ids(db, source_id)
            if valid_sids:
                from app.services.org_relationship_service import _validate_transfer

                _validate_transfer(db, viewer, source_id, target_id, list(valid_sids))
        if valid_sids:
            affected_student_count = len(valid_sids)
            cur_assigned = get_assigned_student_ids(db, to_user.id)
            needs_vps, diff = does_student_assignment_require_approval(cur_assigned, cur_assigned | valid_sids)
            if needs_vps or source_id:
                vps_required = True
                access_impact = "vps_approval_required"
                access_note = (
                    f"Adding {len(diff['added_student_ids'])} student(s) to {to_user.full_name} "
                    "expands data access and requires independent VPS approval. No access is granted until signed."
                )
            proj_count = len(cur_assigned | valid_sids)
            if proj_count >= int(cfg.advisor_student_overload_threshold):
                warnings.append(
                    f"{to_user.full_name} will reach {proj_count} assigned students (overload threshold: {cfg.advisor_student_overload_threshold})."
                )
        if op == "transfer_responsibilities":
            from_id = _parse_uuid(data.get("from_user_id"), "from_user_id")
            if from_id:
                dr_cnt = db.query(func.count(OrgStaffProfile.user_id)).filter(
                    OrgStaffProfile.manager_user_id == from_id
                ).scalar() or 0
                dh_cnt = db.query(func.count(OrgDepartment.id)).filter(
                    OrgDepartment.head_user_id == from_id
                ).scalar() or 0
                affected_staff_count = int(dr_cnt) + int(dh_cnt)
    else:
        raise OrgValidationError(f"Unsupported preview operation '{op}'.")

    return {
        "operation": op,
        "valid": len(blockers) == 0,
        "blockers": blockers,
        "warnings": warnings,
        "affected_staff_count": affected_staff_count,
        "affected_student_count": affected_student_count,
        "access_impact": access_impact,
        "vps_approval_required": vps_required,
        "access_note": access_note,
        "structure_version": int(cfg.structure_version or 1),
    }


# ---------------------------------------------------------------------------
# Department CRUD, Reorder & Archive
# ---------------------------------------------------------------------------


def create_department(
    db: Session,
    actor: User,
    data: Dict[str, Any],
    *,
    ip_address: Optional[str] = None,
) -> OrgDepartment:
    name = str(data.get("name") or "").strip()
    if not name:
        raise OrgValidationError("Department name is required.")
    name_en = (str(data.get("name_en") or "").strip() or None)
    parent_id = _parse_uuid(data.get("parent_department_id"), "parent_department_id")
    head_id = _parse_uuid(data.get("head_user_id"), "head_user_id")
    _assert_no_department_cycle(db, None, parent_id)
    if head_id is not None:
        _get_staff_user(db, head_id)

    cfg = _bump_structure_version(db, expected_structure_version=data.get("expected_structure_version"))
    dept = OrgDepartment(
        name=name[:120],
        name_en=(name_en[:120] if name_en else None),
        slug=_unique_department_slug(db, name_en or name),
        code=(str(data.get("code") or "").strip()[:24] or None),
        color=_clean_color(data.get("color")),
        icon=(str(data.get("icon") or "🏢").strip()[:16] or "🏢"),
        description=str(data.get("description") or "").strip()[:500],
        parent_department_id=parent_id,
        head_user_id=head_id,
        sort_order=int(data.get("sort_order") or 0),
        version=1,
    )
    db.add(dept)
    db.flush()

    log_org_audit(
        db,
        actor_id=actor.id,
        action="DEPARTMENT_CREATED",
        entity_type="department",
        entity_id=str(dept.id),
        summary=f"Created department '{dept.name}'",
        after_json={"name": dept.name, "parent_department_id": str(parent_id) if parent_id else None, "structure_version": cfg.structure_version},
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(dept)
    return dept


def update_department(
    db: Session,
    actor: User,
    dept_id: uuid.UUID,
    data: Dict[str, Any],
    *,
    ip_address: Optional[str] = None,
) -> OrgDepartment:
    dept = db.query(OrgDepartment).populate_existing().with_for_update().filter_by(id=dept_id).first()
    if dept is None:
        raise OrgNotFoundError("Department not found.")
    _check_entity_version(dept.version, data.get("expected_version"), "Department")
    before = {
        "name": dept.name,
        "parent_department_id": str(dept.parent_department_id) if dept.parent_department_id else None,
        "head_user_id": str(dept.head_user_id) if dept.head_user_id else None,
        "is_archived": dept.is_archived,
    }

    if "parent_department_id" in data:
        new_parent = _parse_uuid(data.get("parent_department_id"), "parent_department_id")
        _assert_no_department_cycle(db, dept.id, new_parent)
        dept.parent_department_id = new_parent
    if "head_user_id" in data:
        new_head = _parse_uuid(data.get("head_user_id"), "head_user_id")
        if new_head is not None:
            _get_staff_user(db, new_head)
        dept.head_user_id = new_head
    if "name" in data and not str(data["name"] or "").strip():
        raise OrgValidationError("Department name is required.")
    if "name" in data:
        dept.name = str(data["name"]).strip()[:120]
    if "name_en" in data:
        dept.name_en = (str(data["name_en"] or "").strip()[:120] or None)
    if "code" in data:
        dept.code = (str(data["code"] or "").strip()[:24] or None)
    if "color" in data:
        dept.color = _clean_color(data.get("color"))
    if "icon" in data and str(data["icon"]).strip():
        dept.icon = str(data["icon"]).strip()[:16]
    if "description" in data:
        dept.description = str(data["description"] or "").strip()[:500]
    if "sort_order" in data and data["sort_order"] is not None:
        dept.sort_order = int(data["sort_order"])
    if "is_archived" in data:
        dept.is_archived = bool(data["is_archived"])

    dept.version = int(dept.version or 1) + 1
    _bump_structure_version(db, expected_structure_version=data.get("expected_structure_version"))

    log_org_audit(
        db,
        actor_id=actor.id,
        action="DEPARTMENT_UPDATED",
        entity_type="department",
        entity_id=str(dept.id),
        summary=f"Updated department '{dept.name}'",
        before_json=before,
        after_json={
            "name": dept.name,
            "parent_department_id": str(dept.parent_department_id) if dept.parent_department_id else None,
            "head_user_id": str(dept.head_user_id) if dept.head_user_id else None,
            "is_archived": dept.is_archived,
        },
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(dept)
    return dept


def archive_department(
    db: Session,
    actor: User,
    dept_id: uuid.UUID,
    *,
    migrate_to_department_id: Optional[uuid.UUID] = None,
    ip_address: Optional[str] = None,
) -> OrgDepartment:
    dept = db.query(OrgDepartment).populate_existing().with_for_update().filter_by(id=dept_id).first()
    if dept is None:
        raise OrgNotFoundError("Department not found.")
    if migrate_to_department_id is not None:
        _assert_no_department_cycle(db, dept_id, migrate_to_department_id)
        target_dept = db.query(OrgDepartment).filter(
            OrgDepartment.id == migrate_to_department_id, OrgDepartment.is_archived.is_(False)
        ).first()
        if target_dept is None:
            raise OrgValidationError("Migration target department not found or archived.")
        db.query(OrgPosition).filter(OrgPosition.department_id == dept_id).update(
            {"department_id": migrate_to_department_id, "version": OrgPosition.version + 1}, synchronize_session=False
        )
        # Reparent child departments, memberships, and primary department profiles
        db.query(OrgDepartment).filter(OrgDepartment.parent_department_id == dept_id).update(
            {"parent_department_id": migrate_to_department_id, "version": OrgDepartment.version + 1}, synchronize_session=False
        )
        db.query(OrgMembership).filter(OrgMembership.department_id == dept_id).update(
            {"department_id": migrate_to_department_id}, synchronize_session=False
        )
        db.query(OrgStaffProfile).filter(OrgStaffProfile.primary_department_id == dept_id).update(
            {"primary_department_id": migrate_to_department_id, "version": OrgStaffProfile.version + 1}, synchronize_session=False
        )
    else:
        db.query(OrgDepartment).filter(OrgDepartment.parent_department_id == dept_id).update(
            {"parent_department_id": None, "version": OrgDepartment.version + 1}, synchronize_session=False
        )

    dept.is_archived = True
    dept.version = int(dept.version or 1) + 1
    _bump_structure_version(db)
    log_org_audit(
        db,
        actor_id=actor.id,
        action="DEPARTMENT_ARCHIVED",
        entity_type="department",
        entity_id=str(dept.id),
        summary=f"Archived department '{dept.name}'",
        after_json={"migrated_to": str(migrate_to_department_id) if migrate_to_department_id else None},
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(dept)
    return dept


def reorder_departments(
    db: Session,
    actor: User,
    ordered_ids: Sequence[str],
    *,
    ip_address: Optional[str] = None,
) -> None:
    for idx, raw_id in enumerate(ordered_ids):
        did = _parse_uuid(raw_id, "department_id")
        if did is not None:
            db.query(OrgDepartment).filter(OrgDepartment.id == did).update(
                {"sort_order": idx}, synchronize_session=False
            )
    _bump_structure_version(db)
    log_org_audit(
        db,
        actor_id=actor.id,
        action="DEPARTMENTS_REORDERED",
        entity_type="department",
        summary=f"Reordered {len(ordered_ids)} departments",
        ip_address=ip_address,
    )
    db.commit()


# ---------------------------------------------------------------------------
# Position CRUD
# ---------------------------------------------------------------------------


def create_position(
    db: Session,
    actor: User,
    data: Dict[str, Any],
    *,
    ip_address: Optional[str] = None,
) -> OrgPosition:
    title = str(data.get("title") or "").strip()
    dept_id = _parse_uuid(data.get("department_id"), "department_id")
    if not title or dept_id is None:
        raise OrgValidationError("Position title and department are required.")
    if db.query(OrgDepartment.id).filter(OrgDepartment.id == dept_id).first() is None:
        raise OrgValidationError("Department not found.")
    reports_to = _parse_uuid(data.get("reports_to_position_id"), "reports_to_position_id")
    _assert_no_position_cycle(db, None, reports_to)

    headcount = max(0, int(data.get("target_headcount") if data.get("target_headcount") is not None else 1))
    cap_raw = data.get("max_student_capacity")
    cap = None if cap_raw in (None, "") else max(0, int(cap_raw))

    pos = OrgPosition(
        title=title[:120],
        title_en=(str(data.get("title_en") or "").strip()[:120] or None),
        department_id=dept_id,
        reports_to_position_id=reports_to,
        is_management=bool(data.get("is_management", False)),
        target_headcount=headcount,
        max_student_capacity=cap,
        sort_order=int(data.get("sort_order") or 0),
        version=1,
    )
    db.add(pos)
    db.flush()
    _bump_structure_version(db)
    log_org_audit(
        db,
        actor_id=actor.id,
        action="POSITION_CREATED",
        entity_type="position",
        entity_id=str(pos.id),
        summary=f"Created position '{pos.title}'",
        after_json={"title": pos.title, "is_management": pos.is_management, "target_headcount": pos.target_headcount},
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(pos)
    return pos


def update_position(
    db: Session,
    actor: User,
    pos_id: uuid.UUID,
    data: Dict[str, Any],
    *,
    ip_address: Optional[str] = None,
) -> OrgPosition:
    pos = db.query(OrgPosition).populate_existing().with_for_update().filter_by(id=pos_id).first()
    if pos is None:
        raise OrgNotFoundError("Position not found.")
    _check_entity_version(pos.version, data.get("expected_version"), "Position")

    if "reports_to_position_id" in data:
        rep_id = _parse_uuid(data.get("reports_to_position_id"), "reports_to_position_id")
        _assert_no_position_cycle(db, pos.id, rep_id)
        pos.reports_to_position_id = rep_id
    if "department_id" in data:
        did = _parse_uuid(data.get("department_id"), "department_id")
        if did is None or db.query(OrgDepartment.id).filter(OrgDepartment.id == did).first() is None:
            raise OrgValidationError("Valid department_id is required.")
        pos.department_id = did
    if "title" in data and str(data["title"]).strip():
        pos.title = str(data["title"]).strip()[:120]
    if "title_en" in data:
        pos.title_en = (str(data["title_en"] or "").strip()[:120] or None)
    if "is_management" in data:
        pos.is_management = bool(data["is_management"])
    if "target_headcount" in data and data["target_headcount"] is not None:
        pos.target_headcount = max(0, int(data["target_headcount"]))
    if "max_student_capacity" in data:
        raw = data["max_student_capacity"]
        pos.max_student_capacity = None if raw in (None, "") else max(0, int(raw))
    if "is_archived" in data:
        pos.is_archived = bool(data["is_archived"])

    pos.version = int(pos.version or 1) + 1
    _bump_structure_version(db)
    log_org_audit(
        db,
        actor_id=actor.id,
        action="POSITION_UPDATED",
        entity_type="position",
        entity_id=str(pos.id),
        summary=f"Updated position '{pos.title}'",
        after_json={"title": pos.title, "is_archived": pos.is_archived},
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(pos)
    return pos


# ---------------------------------------------------------------------------
# Staff Org Profile, Multi-Department Memberships & Drag-and-Drop Move
# ---------------------------------------------------------------------------


def update_staff_org_profile(
    db: Session,
    actor: User,
    target_user_id: uuid.UUID,
    data: Dict[str, Any],
    *,
    ip_address: Optional[str] = None,
) -> OrgStaffProfile:
    target = _get_staff_user(db, target_user_id)
    if target.is_owner and not actor.is_owner:
        raise OrgPermissionError("Only the Owner can update the Owner's organizational profile.")

    prof = _get_or_create_profile(db, target.id)
    _check_entity_version(prof.version, data.get("expected_version"), "Staff organizational profile")
    _bump_structure_version(db, expected_structure_version=data.get("expected_structure_version"))

    before = {
        "manager_user_id": str(prof.manager_user_id) if prof.manager_user_id else None,
        "primary_department_id": str(prof.primary_department_id) if prof.primary_department_id else None,
        "job_title": prof.job_title,
        "employment_status": prof.employment_status,
    }

    if "manager_user_id" in data:
        new_mgr_id = _parse_uuid(data.get("manager_user_id"), "manager_user_id")
        if target.is_owner and new_mgr_id is not None:
            raise OrgPermissionError("Owner is the protected organizational root and cannot have a manager.")
        _assert_no_manager_cycle(db, target, new_mgr_id)
        prof.manager_user_id = new_mgr_id

    if "primary_department_id" in data:
        did = _parse_uuid(data.get("primary_department_id"), "primary_department_id")
        if did is not None and db.query(OrgDepartment.id).filter(OrgDepartment.id == did).first() is None:
            raise OrgValidationError("Department not found.")
        prof.primary_department_id = did

    if "job_title" in data:
        prof.job_title = (str(data.get("job_title") or "").strip()[:120] or None)
    if "job_title_en" in data:
        prof.job_title_en = (str(data.get("job_title_en") or "").strip()[:120] or None)
    if "employment_status" in data and data["employment_status"]:
        st = str(data["employment_status"]).strip()
        if st not in VALID_EMPLOYMENT_STATUSES:
            raise OrgValidationError("Invalid employment status.")
        prof.employment_status = st
    if "max_student_capacity" in data:
        raw = data["max_student_capacity"]
        prof.max_student_capacity = None if raw in (None, "") else max(0, int(raw))
    if "notes" in data:
        prof.notes = (str(data.get("notes") or "").strip()[:600] or None)

    # Multi-department / multi-position memberships replacement (transactional)
    if "memberships" in data:
        if not isinstance(data["memberships"], list):
            raise OrgValidationError("Memberships must be a list.")
        seen_memberships = set()
        db.query(OrgMembership).filter(OrgMembership.user_id == target.id).delete(synchronize_session=False)
        primary_seen = False
        for idx, raw_m in enumerate(data["memberships"]):
            if not isinstance(raw_m, dict):
                raise OrgValidationError("Invalid department membership.")
            m_dept_id = _parse_uuid(raw_m.get("department_id"), "department_id")
            if m_dept_id is None:
                raise OrgValidationError("Membership department is required.")
            if db.query(OrgDepartment.id).filter(OrgDepartment.id == m_dept_id).first() is None:
                raise OrgValidationError("One or more membership departments do not exist.")
            m_pos_id = _parse_uuid(raw_m.get("position_id"), "position_id")
            if (m_dept_id, m_pos_id) in seen_memberships:
                raise OrgValidationError("Duplicate department and position membership.")
            seen_memberships.add((m_dept_id, m_pos_id))
            if m_pos_id and not db.query(OrgPosition.id).filter_by(id=m_pos_id, department_id=m_dept_id).first():
                raise OrgValidationError("The position must belong to the selected department.")
            alloc = int(raw_m.get("allocation_pct") if raw_m.get("allocation_pct") is not None else 100)
            if alloc < 0 or alloc > 200:
                raise OrgValidationError("Allocation percentage must be between 0 and 200.")
            is_prim = bool(raw_m.get("is_primary", False)) and not primary_seen
            if is_prim:
                primary_seen = True
                prof.primary_department_id = m_dept_id
            elif idx == 0 and not prof.primary_department_id:
                prof.primary_department_id = m_dept_id
            db.add(
                OrgMembership(
                    user_id=target.id,
                    department_id=m_dept_id,
                    position_id=m_pos_id,
                    responsibility_label=(str(raw_m.get("responsibility_label") or "").strip()[:120] or None),
                    allocation_pct=alloc,
                    is_primary=is_prim,
                )
            )

    prof.version = int(prof.version or 1) + 1
    log_org_audit(
        db,
        actor_id=actor.id,
        action="STAFF_ORG_UPDATED",
        entity_type="staff",
        entity_id=str(target.id),
        target_user_id=target.id,
        summary=f"Updated organizational profile for {target.full_name}",
        before_json=before,
        after_json={
            "manager_user_id": str(prof.manager_user_id) if prof.manager_user_id else None,
            "primary_department_id": str(prof.primary_department_id) if prof.primary_department_id else None,
            "job_title": prof.job_title,
            "employment_status": prof.employment_status,
        },
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(prof)
    return prof


def move_staff_reporting_line(
    db: Session,
    actor: User,
    target_user_id: uuid.UUID,
    *,
    new_manager_id: Optional[uuid.UUID],
    new_department_id: Optional[uuid.UUID] = None,
    expected_structure_version: Optional[int] = None,
    ip_address: Optional[str] = None,
) -> OrgStaffProfile:
    target = _get_staff_user(db, target_user_id)
    if target.is_owner:
        raise OrgPermissionError("Owner is the protected organizational root and cannot be moved.")

    mgr = _assert_no_manager_cycle(db, target, new_manager_id)
    if new_department_id is not None:
        dept = db.query(OrgDepartment).filter(
            OrgDepartment.id == new_department_id, OrgDepartment.is_archived.is_(False)
        ).first()
        if dept is None:
            raise OrgValidationError("Target department not found or archived.")

    _bump_structure_version(db, expected_structure_version=expected_structure_version)
    prof = _get_or_create_profile(db, target.id)
    prev_mgr_id = prof.manager_user_id
    prof.manager_user_id = new_manager_id
    if new_department_id is not None:
        prof.primary_department_id = new_department_id
    prof.version = int(prof.version or 1) + 1

    log_org_audit(
        db,
        actor_id=actor.id,
        action="STAFF_MOVED",
        entity_type="staff",
        entity_id=str(target.id),
        target_user_id=target.id,
        summary=f"Moved {target.full_name} under {mgr.full_name if mgr else 'root'} (no RBAC change)",
        before_json={"manager_user_id": str(prev_mgr_id) if prev_mgr_id else None},
        after_json={
            "manager_user_id": str(new_manager_id) if new_manager_id else None,
            "department_id": str(new_department_id) if new_department_id else None,
        },
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(prof)
    return prof


# ---------------------------------------------------------------------------
# Delegations (Temporary Organizational Coverage — Zero RBAC Grant)
# ---------------------------------------------------------------------------


def create_delegation(
    db: Session,
    actor: User,
    data: Dict[str, Any],
    *,
    ip_address: Optional[str] = None,
) -> OrgDelegation:
    delegator_id = _parse_uuid(data.get("delegator_user_id"), "delegator_user_id")
    delegate_id = _parse_uuid(data.get("delegate_user_id"), "delegate_user_id")
    if delegator_id is None or delegate_id is None:
        raise OrgValidationError("Both delegator and delegate staff members are required.")
    if delegator_id == delegate_id:
        raise OrgValidationError("Cannot delegate responsibilities to the same person.")
    delegator = _get_staff_user(db, delegator_id)
    delegate = _get_staff_user(db, delegate_id)
    if not delegate.is_active:
        raise OrgValidationError("Delegate staff member must be active.")

    title = str(data.get("title") or "").strip()
    if not title:
        raise OrgValidationError("Delegation title is required.")
    starts_at = _parse_iso_dt(data.get("starts_at"), "starts_at") if data.get("starts_at") else now_utc()
    expires_at = _parse_iso_dt(data.get("expires_at"), "expires_at")
    if expires_at <= starts_at or expires_at <= now_utc():
        raise OrgValidationError("Delegation expiration must be in the future and after start time.")
    dept_id = _parse_uuid(data.get("department_id"), "department_id")

    dlg = OrgDelegation(
        delegator_user_id=delegator.id,
        delegate_user_id=delegate.id,
        department_id=dept_id,
        title=title[:160],
        reason=(str(data.get("reason") or "").strip()[:400] or None),
        starts_at=starts_at,
        expires_at=expires_at,
        status="active",
        created_by_id=actor.id,
    )
    db.add(dlg)
    db.flush()
    log_org_audit(
        db,
        actor_id=actor.id,
        action="DELEGATION_CREATED",
        entity_type="delegation",
        entity_id=str(dlg.id),
        target_user_id=delegate.id,
        summary=f"Temporary org delegation '{dlg.title}' ({delegator.full_name} -> {delegate.full_name}, zero RBAC grant)",
        after_json={"expires_at": expires_at.isoformat(), "delegator_id": str(delegator.id), "delegate_id": str(delegate.id)},
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(dlg)
    return dlg


def revoke_delegation(
    db: Session,
    actor: User,
    delegation_id: uuid.UUID,
    *,
    ip_address: Optional[str] = None,
) -> OrgDelegation:
    dlg = db.query(OrgDelegation).filter(OrgDelegation.id == delegation_id).first()
    if dlg is None:
        raise OrgNotFoundError("Delegation not found.")
    dlg.status = "revoked"
    dlg.revoked_by_id = actor.id
    dlg.revoked_at = now_utc()
    log_org_audit(
        db,
        actor_id=actor.id,
        action="DELEGATION_REVOKED",
        entity_type="delegation",
        entity_id=str(dlg.id),
        target_user_id=dlg.delegate_user_id,
        summary=f"Revoked delegation '{dlg.title}'",
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(dlg)
    return dlg


# ---------------------------------------------------------------------------
# Responsibility Transfers & Bulk Student Reassignment (VPS Approval Safe)
# ---------------------------------------------------------------------------


def execute_responsibility_transfer(
    db: Session,
    actor: User,
    data: Dict[str, Any],
    *,
    ip_address: Optional[str] = None,
) -> Dict[str, Any]:
    from_id = _parse_uuid(data.get("from_user_id"), "from_user_id")
    to_id = _parse_uuid(data.get("to_user_id"), "to_user_id")
    if from_id is None or to_id is None or from_id == to_id:
        raise OrgValidationError("Valid distinct source and target staff members are required.")
    from_user = _get_staff_user(db, from_id)
    to_user = _get_staff_user(db, to_id)
    if not to_user.is_active:
        raise OrgValidationError("Target staff member must be active.")

    transfer_reports = bool(data.get("transfer_direct_reports", False))
    transfer_heads = bool(data.get("transfer_department_heads", False))
    transfer_students = bool(data.get("transfer_students", False))

    moved_reports = 0
    moved_heads = 0

    if transfer_reports:
        direct_profiles = (
            db.query(OrgStaffProfile)
            .filter(OrgStaffProfile.manager_user_id == from_user.id)
            .all()
        )
        for p in direct_profiles:
            if p.user_id == to_user.id:
                continue
            sub_user = db.query(User).filter(User.id == p.user_id).first()
            if sub_user and not sub_user.is_owner:
                _assert_no_manager_cycle(db, sub_user, to_user.id)
                p.manager_user_id = to_user.id
                p.version = int(p.version or 1) + 1
                moved_reports += 1

    if transfer_heads:
        depts = db.query(OrgDepartment).filter(OrgDepartment.head_user_id == from_user.id).all()
        for d in depts:
            d.head_user_id = to_user.id
            d.version = int(d.version or 1) + 1
            moved_heads += 1

    student_result: Optional[Dict[str, Any]] = None
    if not (transfer_students or transfer_reports or transfer_heads):
        raise OrgValidationError("Select at least one responsibility to transfer.")
    if transfer_students:
        if not user_has_permission(db, actor, "students.assign_staff"):
            raise OrgPermissionError("Missing 'students.assign_staff' permission to transfer student assignments.")
        raw_sids = data.get("student_ids")
        if raw_sids:
            sids = [u for u in (_parse_uuid(s, "student_id") for s in raw_sids) if u is not None]
        else:
            sids = list(get_assigned_student_ids(db, from_user.id))
        if sids:
            student_result = bulk_reassign_students(
                db,
                actor,
                to_user_id=to_user.id,
                student_ids=sids,
                from_user_id=from_user.id,
                ip_address=ip_address,
                _commit=False,
            )

    if moved_reports > 0 or moved_heads > 0:
        _bump_structure_version(db)
        log_org_audit(
            db,
            actor_id=actor.id,
            action="RESPONSIBILITIES_TRANSFERRED",
            entity_type="staff",
            entity_id=str(from_user.id),
            target_user_id=to_user.id,
            summary=f"Transferred {moved_reports} direct reports and {moved_heads} dept headships from {from_user.full_name} to {to_user.full_name}",
            after_json={"moved_reports": moved_reports, "moved_heads": moved_heads},
            ip_address=ip_address,
        )
    db.commit()

    return {
        "moved_direct_reports": moved_reports,
        "moved_department_heads": moved_heads,
        "student_transfer": student_result,
    }


def bulk_reassign_students(
    db: Session,
    actor: User,
    *,
    to_user_id: uuid.UUID,
    student_ids: Sequence[uuid.UUID],
    from_user_id: Optional[uuid.UUID] = None,
    relationship_type: str = "advisor",
    ip_address: Optional[str] = None,
    _commit: bool = True,
) -> Dict[str, Any]:
    """Reassign students preserving mandatory VPS approval for ANY student access expansion."""
    if not user_has_permission(db, actor, "students.assign_staff"):
        raise OrgPermissionError("Missing 'students.assign_staff' permission.")
    to_user = _get_staff_user(db, to_user_id)
    if not to_user.is_active:
        raise OrgValidationError("Target staff member must be active.")
    unique_sids = list(dict.fromkeys(student_ids))
    if not unique_sids:
        raise OrgValidationError("At least one student must be selected.")

    if from_user_id is not None:
        from app.services.org_relationship_service import request_student_team_transfer

        return request_student_team_transfer(
            db, actor, from_advisor_id=from_user_id, to_advisor_id=to_user_id,
            student_ids=unique_sids, ip_address=ip_address, _commit=_commit,
        )
    cur_target_sids = get_assigned_student_ids(db, to_user.id)
    combined = cur_target_sids | set(unique_sids)
    needs_vps, diff = does_student_assignment_require_approval(cur_target_sids, combined)

    if needs_vps:
        req = request_expand_staff_students_approval(
            db,
            actor,
            to_user.id,
            student_ids=combined,
            relationship_type=relationship_type,
            ip_address=ip_address,
        )
        log_org_audit(
            db,
            actor_id=actor.id,
            action="STUDENT_TRANSFER_PENDING_VPS",
            entity_type="approval",
            entity_id=str(req.id),
            target_user_id=to_user.id,
            summary=f"Requested VPS approval {req.request_code} to add {len(diff['added_student_ids'])} students to {to_user.full_name}",
            after_json={"request_code": req.request_code, "added_count": len(diff["added_student_ids"])},
            ip_address=ip_address,
        )
        db.commit()
        return {
            "vps_approval_required": True,
            "approval_request_id": str(req.id),
            "request_code": req.request_code,
            "ssh_command": format_ssh_approval_command(req.request_code),
            "added_count": len(diff["added_student_ids"]),
            "message": "VPS approval required before any new student access is granted.",
        }

    # Every selected student is already assigned. Preserve assignment metadata.
    return {
        "vps_approval_required": False,
        "added_count": 0,
        "message": "Student assignments updated.",
    }


# ---------------------------------------------------------------------------
# Starter Scaffold & Audit Listing
# ---------------------------------------------------------------------------


def seed_starter_departments(
    db: Session,
    actor: User,
    *,
    ip_address: Optional[str] = None,
) -> List[OrgDepartment]:
    """Create 4 clean bilingual starter departments without overwriting existing records."""
    templates = [
        ("مدیریت و عملیات", "Management & Operations", "OPS", "#6366f1", "🏛️"),
        ("مشاوره و برنامه‌ریزی تحصیلی", "Academic Advisory", "ADV", "#0ea5e9", "🎯"),
        ("دپارتمان علمی و رفع اشکال", "Teaching & Academic Q&A", "TCH", "#10b981", "📚"),
        ("مالی، آزمون و پشتیبانی", "Finance, Exams & Support", "SUP", "#f59e0b", "💼"),
    ]
    created: List[OrgDepartment] = []
    for idx, (fa_name, en_name, code, color, icon) in enumerate(templates):
        slug = _slugify(en_name)
        if db.query(OrgDepartment.id).filter(OrgDepartment.slug == slug).first() is not None:
            continue
        dept = OrgDepartment(
            name=fa_name,
            name_en=en_name,
            slug=slug,
            code=code,
            color=color,
            icon=icon,
            sort_order=idx,
            version=1,
        )
        db.add(dept)
        created.append(dept)
    if created:
        _bump_structure_version(db)
        log_org_audit(
            db,
            actor_id=actor.id,
            action="STARTER_STRUCTURE_CREATED",
            entity_type="department",
            summary=f"Created {len(created)} starter departments",
            ip_address=ip_address,
        )
        db.commit()
    return created


def list_org_audit_logs(
    db: Session,
    *,
    limit: int = 80,
) -> List[Dict[str, Any]]:
    logs = (
        db.query(OrgAuditLog)
        .order_by(OrgAuditLog.created_at.desc())
        .limit(max(1, min(200, int(limit))))
        .all()
    )
    uids = {lg.actor_id for lg in logs if lg.actor_id} | {lg.target_user_id for lg in logs if lg.target_user_id}
    names = (
        {u.id: u.full_name for u in db.query(User.id, User.full_name).filter(User.id.in_(uids)).all()}
        if uids
        else {}
    )
    return [
        {
            "id": str(lg.id),
            "action": lg.action,
            "entity_type": lg.entity_type,
            "entity_id": lg.entity_id,
            "actor_name": names.get(lg.actor_id, "System") if lg.actor_id else "System",
            "target_name": names.get(lg.target_user_id, "") if lg.target_user_id else "",
            "summary": lg.summary,
            "created_at": _as_utc(lg.created_at).isoformat() if lg.created_at else None,
        }
        for lg in logs
    ]

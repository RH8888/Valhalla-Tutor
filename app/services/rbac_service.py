"""Core RBAC service: permission seeding, ownership protection, scoping, and audit logging."""
from __future__ import annotations

import logging
import re
import uuid
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Sequence, Set, Tuple

from sqlalchemy import func, inspect, or_, select
from sqlalchemy.orm import Session, joinedload

from app.core.permissions import (
    BUILTIN_ROLE_TEMPLATES,
    BUILTIN_ROLE_TEMPLATES_BY_SLUG,
    OWNER_ONLY_PERMISSIONS,
    PERMISSION_REGISTRY,
    get_permission_keys,
    get_registered_permissions,
)
from app.core.security import hash_password, verify_password
from app.models.rbac import (
    AccessScopeType,
    ApprovalOperationType,
    Permission,
    RbacAuditLog,
    Role,
    RolePermission,
    StaffAccessScope,
    StaffStudentAssignment,
    StaffUserRole,
)
from app.models.session import UserSession
from app.models.user import User, UserRole
from app.services.auth_service import (
    get_online_user_ids,
    revoke_all_user_sessions,
    revoke_session_by_id,
)
from app.services.user_service import validate_password_strength

_logger = logging.getLogger(__name__)

VALID_SCOPE_TYPES = {s.value for s in AccessScopeType}
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,62}$")


# ---------------------------------------------------------------------------
# Domain Exceptions
# ---------------------------------------------------------------------------

class RbacError(Exception):
    """Base error for RBAC operations."""


class RbacValidationError(RbacError):
    """Raised when RBAC input validation fails (maps to HTTP 400)."""


class RbacNotFoundError(RbacError):
    """Raised when a role or staff record is missing (maps to HTTP 404)."""


class RbacPermissionError(RbacError):
    """Raised when an authorization invariant is violated (maps to HTTP 403)."""


class OwnerProtectionError(RbacPermissionError):
    """Raised when an operation attempts to delete, demote, or lock out the Owner."""


class PrivilegeEscalationError(RbacPermissionError):
    """Raised when a staff actor attempts to grant or manage authority beyond their scope."""


class AmbiguousOwnershipError(RbacError):
    """Raised when multiple tutor accounts exist and no Owner has been explicitly designated."""


# ---------------------------------------------------------------------------
# Audit Logging
# ---------------------------------------------------------------------------

def log_rbac_audit(
    db: Session,
    *,
    action: str,
    actor_id: Optional[uuid.UUID] = None,
    target_user_id: Optional[uuid.UUID] = None,
    target_role_id: Optional[uuid.UUID] = None,
    details: Optional[Dict[str, Any]] = None,
    ip_address: Optional[str] = None,
    commit: bool = False,
) -> RbacAuditLog:
    """Record an RBAC security or administrative change in `rbac_audit_logs`."""
    entry = RbacAuditLog(
        actor_id=actor_id,
        target_user_id=target_user_id,
        target_role_id=target_role_id,
        action=action[:64],
        details=details or {},
        ip_address=(ip_address[:64] if ip_address else None),
    )
    db.add(entry)
    if commit:
        db.commit()
        db.refresh(entry)
    else:
        db.flush()
    return entry


def _persist_blocked_escalation_audit(
    db: Session,
    *,
    actor_id: Optional[uuid.UUID],
    target_user_id: Optional[uuid.UUID] = None,
    target_role_id: Optional[uuid.UUID] = None,
    reason: str,
    details: Optional[Dict[str, Any]] = None,
    ip_address: Optional[str] = None,
) -> None:
    """Best-effort durable audit entry for blocked privilege escalation attempts."""
    payload = {"reason": reason, **(details or {})}
    try:
        log_rbac_audit(
            db,
            action="PRIVILEGE_ESCALATION_BLOCKED",
            actor_id=actor_id,
            target_user_id=target_user_id,
            target_role_id=target_role_id,
            details=payload,
            ip_address=ip_address,
            commit=True,
        )
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Seeding & Initialization
# ---------------------------------------------------------------------------

def _rbac_tables_exist(db: Session) -> bool:
    try:
        bind = db.get_bind()
        if bind is None:
            return False
        insp = inspect(bind)
        return insp.has_table("permissions") and insp.has_table("roles")
    except Exception:
        return False


def sync_permissions_and_builtin_roles(db: Session, *, commit: bool = True) -> Dict[str, int]:
    """Idempotently upsert registered permissions and built-in role templates.

    Custom roles (`is_system=False`) are never modified or deleted.
    """
    existing_perms = {p.key: p for p in db.query(Permission).all()}
    perms_created = 0
    perms_updated = 0

    for defn in get_registered_permissions():
        existing = existing_perms.get(defn.key)
        if existing is None:
            db.add(
                Permission(
                    key=defn.key,
                    domain=defn.domain,
                    action=defn.action,
                    label=defn.label,
                    description=defn.description,
                    is_owner_only=defn.is_owner_only,
                    is_sensitive=defn.is_sensitive,
                    supports_scope=defn.supports_scope,
                )
            )
            perms_created += 1
        else:
            changed = False
            for attr in ("domain", "action", "label", "description", "is_owner_only", "is_sensitive", "supports_scope"):
                new_val = getattr(defn, attr)
                if getattr(existing, attr) != new_val:
                    setattr(existing, attr, new_val)
                    changed = True
            if changed:
                perms_updated += 1

    db.flush()

    existing_roles = {
        r.slug: r
        for r in db.query(Role).options(joinedload(Role.role_permissions)).all()
    }
    roles_created = 0
    role_perms_synced = 0

    for tpl in BUILTIN_ROLE_TEMPLATES:
        role = existing_roles.get(tpl.slug)
        if role is None:
            role = Role(
                slug=tpl.slug,
                name=tpl.name,
                description=tpl.description,
                is_system=True,
                is_owner_role=tpl.is_owner_role,
                default_scope_type=tpl.default_scope_type,
            )
            db.add(role)
            db.flush()
            existing_roles[tpl.slug] = role
            roles_created += 1
            current_keys: Set[str] = set()
        else:
            role.is_system = True
            role.is_owner_role = tpl.is_owner_role
            role.default_scope_type = tpl.default_scope_type
            role.name = tpl.name
            role.description = tpl.description
            current_keys = {rp.permission_key for rp in role.role_permissions}

        target_keys = set(tpl.permissions)
        for add_key in sorted(target_keys - current_keys):
            db.add(RolePermission(role_id=role.id, permission_key=add_key))
            role_perms_synced += 1
        for rp in list(role.role_permissions):
            if rp.permission_key not in target_keys:
                db.delete(rp)
                role_perms_synced += 1

    if commit:
        db.commit()
    else:
        db.flush()

    return {
        "permissions_created": perms_created,
        "permissions_updated": perms_updated,
        "roles_created": roles_created,
        "role_permissions_synced": role_perms_synced,
    }


def ensure_rbac_initialized(db: Session) -> None:
    """Safely ensure built-in permissions and roles exist if RBAC tables are present."""
    if not _rbac_tables_exist(db):
        return
    sync_permissions_and_builtin_roles(db, commit=True)


def _get_or_create_scope_row(db: Session, user_id: uuid.UUID, default_scope: str) -> StaffAccessScope:
    scope = db.query(StaffAccessScope).filter(StaffAccessScope.user_id == user_id).first()
    if scope is None:
        scope = StaffAccessScope(user_id=user_id, scope_type=default_scope)
        db.add(scope)
        db.flush()
    return scope


def _assign_role_by_slug(db: Session, user_id: uuid.UUID, slug: str, assigned_by_id: Optional[uuid.UUID] = None) -> Role:
    role = db.query(Role).filter(Role.slug == slug).first()
    if role is None:
        sync_permissions_and_builtin_roles(db, commit=False)
        role = db.query(Role).filter(Role.slug == slug).first()
    if role is None:
        raise RbacNotFoundError(f"Built-in role '{slug}' not found.")
    existing = (
        db.query(StaffUserRole)
        .filter(StaffUserRole.user_id == user_id, StaffUserRole.role_id == role.id)
        .first()
    )
    if existing is None:
        db.add(StaffUserRole(user_id=user_id, role_id=role.id, assigned_by_id=assigned_by_id))
        db.flush()
    return role


def get_current_owner(db: Session) -> Optional[User]:
    """Return the protected Owner user if one is designated."""
    return db.query(User).filter(User.is_owner.is_(True)).first()


def designate_owner(
    db: Session,
    *,
    username: str,
    actor: Optional[User] = None,
    force_transfer: bool = False,
    ip_address: Optional[str] = None,
    commit: bool = True,
) -> User:
    """Explicitly designate an active tutor account as the single protected Owner."""
    clean_username = (username or "").strip().lower()
    if not clean_username:
        raise RbacValidationError("Owner username is required.")

    sync_permissions_and_builtin_roles(db, commit=False)

    target = (
        db.query(User)
        .filter(func.lower(User.username) == clean_username)
        .first()
    )
    if not target:
        raise RbacNotFoundError(f"User '{clean_username}' not found.")
    if target.role != UserRole.TUTOR:
        raise RbacValidationError("Only a staff/tutor account can be designated as Owner.")
    if not target.is_active:
        raise RbacValidationError("Cannot designate an inactive/suspended account as Owner.")

    current_owner = get_current_owner(db)
    if current_owner is not None and current_owner.id != target.id:
        if not force_transfer:
            raise OwnerProtectionError(
                f"Organization already has an Owner ('{current_owner.username}'). Use force transfer to change ownership."
            )
        # Demote previous owner safely to general_admin with all scope before promoting target
        current_owner.is_owner = False
        current_owner.rbac_version = int(current_owner.rbac_version or 1) + 1
        owner_role = db.query(Role).filter(Role.is_owner_role.is_(True)).first()
        if owner_role is not None:
            db.query(StaffUserRole).filter(
                StaffUserRole.user_id == current_owner.id,
                StaffUserRole.role_id == owner_role.id,
            ).delete(synchronize_session=False)
        _assign_role_by_slug(db, current_owner.id, "general_admin", assigned_by_id=actor.id if actor else None)
        old_scope = _get_or_create_scope_row(db, current_owner.id, AccessScopeType.ALL.value)
        old_scope.scope_type = AccessScopeType.ALL.value
        old_scope.allowed_grades = None
        old_scope.allowed_track_ids = None
        old_scope.updated_by_id = actor.id if actor else None
        db.flush()

    target.is_owner = True
    target.rbac_version = int(target.rbac_version or 1) + 1
    owner_role = _assign_role_by_slug(db, target.id, "owner", assigned_by_id=actor.id if actor else None)
    target_scope = _get_or_create_scope_row(db, target.id, AccessScopeType.ALL.value)
    target_scope.scope_type = AccessScopeType.ALL.value
    target_scope.allowed_grades = None
    target_scope.allowed_track_ids = None
    target_scope.updated_by_id = actor.id if actor else None

    is_transfer = current_owner is not None and current_owner.id != target.id
    log_rbac_audit(
        db,
        action="OWNERSHIP_TRANSFERRED" if is_transfer else "OWNERSHIP_DESIGNATED",
        actor_id=actor.id if actor else None,
        target_user_id=target.id,
        target_role_id=owner_role.id,
        details={
            "new_owner_username": target.username,
            "previous_owner_username": current_owner.username if is_transfer and current_owner else None,
        },
        ip_address=ip_address,
    )

    if commit:
        db.commit()
        db.refresh(target)
    else:
        db.flush()
    return target


def initialize_rbac_and_ownership(
    db: Session,
    *,
    owner_username: Optional[str] = None,
    strict: bool = False,
    commit: bool = True,
) -> Dict[str, Any]:
    """Initialize RBAC catalog and safely resolve initial Owner without ambiguous promotion."""
    sync_stats = sync_permissions_and_builtin_roles(db, commit=False)

    if owner_username and owner_username.strip():
        owner = designate_owner(db, username=owner_username.strip(), commit=commit)
        return {"status": "owner_designated", "owner_username": owner.username, "candidates": [], **sync_stats}

    existing_owner = get_current_owner(db)
    if existing_owner is not None:
        if commit:
            db.commit()
        return {"status": "owner_exists", "owner_username": existing_owner.username, "candidates": [], **sync_stats}

    active_tutors = (
        db.query(User)
        .filter(User.role == UserRole.TUTOR, User.is_active.is_(True))
        .order_by(User.created_at.asc(), User.username.asc())
        .all()
    )
    if len(active_tutors) == 0:
        if commit:
            db.commit()
        return {"status": "no_tutors", "owner_username": None, "candidates": [], **sync_stats}

    if len(active_tutors) == 1:
        sole_tutor = active_tutors[0]
        designate_owner(db, username=sole_tutor.username, commit=commit)
        return {"status": "owner_designated", "owner_username": sole_tutor.username, "candidates": [], **sync_stats}

    candidates = [t.username for t in active_tutors]
    if commit:
        db.commit()
    _logger.warning(
        "Multiple active tutor accounts exist (%s) and no Owner is set. "
        "Refusing to auto-promote. Run: python -m app.cli designate-owner --username <username>",
        ", ".join(candidates),
    )
    if strict:
        raise AmbiguousOwnershipError(
            f"Multiple active tutor accounts found ({', '.join(candidates)}). "
            "Specify the Owner explicitly with --owner-username or `designate-owner --username <username>`."
        )
    return {"status": "ambiguous", "owner_username": None, "candidates": candidates, **sync_stats}


# ---------------------------------------------------------------------------
# Permission & Access Scope Resolution (Default-Deny)
# ---------------------------------------------------------------------------

def get_user_roles(db: Session, user_id: uuid.UUID) -> List[Role]:
    """Return assigned RBAC roles for a staff user ordered by name."""
    return (
        db.query(Role)
        .join(StaffUserRole, StaffUserRole.role_id == Role.id)
        .filter(StaffUserRole.user_id == user_id)
        .order_by(Role.is_owner_role.desc(), Role.name.asc())
        .all()
    )


def get_base_role_permissions(db: Session, user: Optional[User]) -> FrozenSet[str]:
    """Return ONLY role-template permissions (excluding dynamic org relationships)."""
    if user is None or not user.is_active or user.role != UserRole.TUTOR:
        return frozenset()
    if user.is_owner:
        return get_permission_keys()
    rows = (
        db.query(RolePermission.permission_key)
        .join(StaffUserRole, StaffUserRole.role_id == RolePermission.role_id)
        .filter(StaffUserRole.user_id == user.id)
        .distinct()
        .all()
    )
    valid_keys = get_permission_keys()
    return frozenset(row[0] for row in rows if row[0] in valid_keys)


def get_effective_permissions(db: Session, user: Optional[User]) -> FrozenSet[str]:
    """Resolve effective permission keys freshly from the database (roles + active org relationships).

    Default-deny: inactive users, students, and staff without roles/relationships receive empty set.
    NOTE: For student-scoped actions, ALWAYS use `can_access_student(db, user, student_id, permission_key=...)`
    or `get_accessible_student_ids(db, user, permission_key=...)` so permissions from Team A never
    combine with student access from Team B.
    """
    if user is None or not user.is_active or user.role != UserRole.TUTOR:
        return frozenset()
    if user.is_owner:
        return get_permission_keys()
    base = set(get_base_role_permissions(db, user))
    from app.services.org_relationship_service import get_active_relationship_grants

    # Historical permissions are a subset of the same grant, so module-level
    # permission checks need no roster or student history queries.
    for grant in get_active_relationship_grants(db, user, include_students=False):
        base.update(grant.permissions)
    return frozenset(base)


def get_effective_permissions_for_student(
    db: Session,
    user: Optional[User],
    student_id: uuid.UUID,
) -> FrozenSet[str]:
    """Return exact permissions `user` is allowed to exercise on ONE specific `student_id`.

    Evaluates base RBAC grant AND each active relationship grant independently.
    """
    if user is None or not user.is_active or user.role != UserRole.TUTOR:
        return frozenset()
    if user.is_owner:
        return get_permission_keys()
    out: Set[str] = set()
    base_students = _get_base_scope_student_ids(db, user)
    if base_students is None or student_id in base_students:
        out.update(get_base_role_permissions(db, user))
    from app.services.org_relationship_service import get_active_relationship_grants

    for grant in get_active_relationship_grants(db, user):
        if student_id in grant.student_ids:
            out.update(grant.permissions - OWNER_ONLY_PERMISSIONS)
        elif student_id in grant.historical_student_ids:
            out.update(grant.historical_permissions - OWNER_ONLY_PERMISSIONS)
    return frozenset(out)


def _get_base_scope_student_ids(db: Session, user: User) -> Optional[Set[uuid.UUID]]:
    scope = get_staff_access_scope(db, user)
    if scope is None:
        return set()
    if scope.scope_type == AccessScopeType.ALL.value:
        return None
    if scope.scope_type == AccessScopeType.NONE.value:
        return set()
    if scope.scope_type == AccessScopeType.ASSIGNED.value:
        return get_assigned_student_ids(db, user.id)
    if scope.scope_type == AccessScopeType.FILTERED.value:
        grades = _normalize_grades_list(scope.allowed_grades)
        track_ids = _parse_uuid_list(scope.allowed_track_ids)
        if not grades and not track_ids:
            return set()
        query = db.query(User.id).filter(User.role == UserRole.STUDENT)
        clauses = []
        if grades:
            clauses.append(User.grade.in_(grades))
        if track_ids:
            clauses.append(User.academic_track_id.in_(track_ids))
        rows = query.filter(and_or_filter(clauses)).all()
        return {row[0] for row in rows}
    return set()


def user_has_permission(db: Session, user: Optional[User], permission_key: str) -> bool:
    """Return True if `user` currently holds `permission_key`."""
    if user is None or not user.is_active or user.role != UserRole.TUTOR:
        return False
    if user.is_owner:
        return permission_key in PERMISSION_REGISTRY
    return permission_key in get_effective_permissions(db, user)


def user_has_any_permission(
    db: Session,
    user: Optional[User],
    permission_keys: Iterable[str],
) -> bool:
    """Return True if `user` currently holds at least one permission in `permission_keys`."""
    effective = get_effective_permissions(db, user)
    return any(k in effective for k in permission_keys)


def get_staff_access_scope(db: Session, user: User) -> Optional[StaffAccessScope]:
    """Return the StaffAccessScope row for `user`, if present."""
    return db.query(StaffAccessScope).filter(StaffAccessScope.user_id == user.id).first()


def active_assignments(db: Session):
    """Exclude time-limited chart assignments outside their approved window, even before cleanup."""
    from app.models.org_chart import OrgRelationship
    from app.services.org_relationship_service import _tables_ready

    query = db.query(StaffStudentAssignment)
    if not _tables_ready(db):
        return query
    from app.core.timezone import now_utc

    now = now_utc()
    outside_window = db.query(OrgRelationship.id).filter(
        OrgRelationship.relationship_type == "advisor_student",
        OrgRelationship.source_user_id == StaffStudentAssignment.staff_user_id,
        OrgRelationship.target_user_id == StaffStudentAssignment.student_id,
        OrgRelationship.status == "active",
        or_(OrgRelationship.starts_at > now, OrgRelationship.expires_at <= now),
    ).exists()
    return query.filter(~outside_window)


def get_assigned_student_ids(db: Session, staff_user_id: uuid.UUID) -> Set[uuid.UUID]:
    """Return student UUIDs explicitly assigned to `staff_user_id`."""
    rows = (
        active_assignments(db).with_entities(StaffStudentAssignment.student_id)
        .join(User, User.id == StaffStudentAssignment.student_id)
        .filter(
            StaffStudentAssignment.staff_user_id == staff_user_id,
            User.role == UserRole.STUDENT,
        )
        .all()
    )
    return {row[0] for row in rows}


def _parse_uuid_list(raw_values: Optional[Iterable[Any]]) -> List[uuid.UUID]:
    parsed: List[uuid.UUID] = []
    if not raw_values:
        return parsed
    for item in raw_values:
        try:
            parsed.append(item if isinstance(item, uuid.UUID) else uuid.UUID(str(item)))
        except (TypeError, ValueError):
            continue
    return parsed


def _normalize_grades_list(raw_values: Optional[Iterable[Any]]) -> List[str]:
    if not raw_values:
        return []
    out: List[str] = []
    for item in raw_values:
        cleaned = str(item or "").strip()
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out


def get_accessible_student_ids(
    db: Session,
    user: Optional[User],
    *,
    permission_key: Optional[str] = None,
) -> Optional[Set[uuid.UUID]]:
    """Return authorized student UUIDs for `user`.

    When `permission_key` is provided, evaluates base RBAC grant AND each active
    relationship grant independently so permissions from Team A NEVER combine
    with student access from Team B.

    Returns:
        - `None` when the staff member has unrestricted access to ALL students for that permission.
        - `set()` when the staff member has NO access to any student (default-deny).
        - `set[UUID]` for `assigned`, `filtered`, or relationship-scoped grants.
    """
    if user is None or not user.is_active or user.role != UserRole.TUTOR:
        return set()
    if user.is_owner:
        return None

    result: Set[uuid.UUID] = set()
    base_students = _get_base_scope_student_ids(db, user)
    if permission_key is None:
        if base_students is None:
            return None
        result.update(base_students)
    else:
        base_perms = get_base_role_permissions(db, user)
        if permission_key in base_perms:
            if base_students is None:
                return None
            result.update(base_students)

    from app.services.org_relationship_service import get_active_relationship_grants

    for grant in get_active_relationship_grants(db, user):
        if permission_key is None:
            result.update(grant.student_ids)
            result.update(grant.historical_student_ids)
        else:
            if permission_key in grant.permissions:
                result.update(grant.student_ids)
            if permission_key in grant.historical_permissions:
                result.update(grant.historical_student_ids)
    return result


def and_or_filter(clauses: List[Any]) -> Any:
    """Combine grade/track filter criteria with OR when both lists are specified."""
    if len(clauses) == 1:
        return clauses[0]
    return or_(*clauses)


def can_access_student(
    db: Session,
    user: Optional[User],
    student_id: uuid.UUID,
    *,
    permission_key: Optional[str] = None,
) -> bool:
    """Return True if `user`'s record-level scope allows accessing `student_id` (optionally for `permission_key`)."""
    accessible = get_accessible_student_ids(db, user, permission_key=permission_key)
    if accessible is None:
        return True
    return student_id in accessible


def can_perform_on_student(
    db: Session,
    user: Optional[User],
    permission_key: str,
    student_id: uuid.UUID,
    *,
    subject_id: Optional[uuid.UUID] = None,
) -> bool:
    """Single-grant check verifying `user` holds `permission_key` ON `student_id` (and optional `subject_id`)."""
    if user is None or not user.is_active or user.role != UserRole.TUTOR:
        return False
    if user.is_owner:
        return permission_key in PERMISSION_REGISTRY
    if permission_key in OWNER_ONLY_PERMISSIONS:
        return False
    base_perms = get_base_role_permissions(db, user)
    if permission_key in base_perms:
        base_students = _get_base_scope_student_ids(db, user)
        if base_students is None or student_id in base_students:
            return True
    from app.services.org_relationship_service import get_active_relationship_grants

    for grant in get_active_relationship_grants(db, user):
        if subject_id is not None and grant.allowed_subject_ids is not None and subject_id not in grant.allowed_subject_ids:
            continue
        if student_id in grant.student_ids and permission_key in grant.permissions:
            return True
        if student_id in grant.historical_student_ids and permission_key in grant.historical_permissions:
            return True
    return False


def filter_student_ids_by_scope(
    db: Session,
    user: Optional[User],
    student_ids: Iterable[uuid.UUID],
) -> Set[uuid.UUID]:
    """Return subset of `student_ids` accessible to `user`."""
    id_set = set(student_ids)
    accessible = get_accessible_student_ids(db, user)
    if accessible is None:
        return id_set
    return id_set & accessible


def resolve_staff_landing_url(db: Session, user: User) -> str:
    """Return the first permitted landing URL for a staff user."""
    if user.role != UserRole.TUTOR:
        return "/student/dashboard"
    perms = get_effective_permissions(db, user)
    if user.is_owner or "students.view" in perms:
        return "/tutor/students"
    route_order: Tuple[Tuple[str, str], ...] = (
        ("bugs.view", "/developer"),
        ("qa.view_assigned", "/teacher/dashboard"),
        ("qa.answer", "/teacher/dashboard"),
        ("teachers.view", "/tutor/admin/teachers"),
        ("qa.view_all", "/tutor/admin/qa"),
        ("radar.view", "/tutor/radar"),
        ("billing.view", "/tutor/billing"),
        ("exams.view", "/tutor/exams"),
        ("analytics.view", "/tutor/analytics"),
        ("chat.view", "/tutor/messages"),
        ("meetings.view", "/tutor/calendar"),
        ("curriculum.view", "/tutor/books"),
        ("audit.view", "/tutor/settings/appearance"),
        ("integrations.view", "/tutor/settings/captcha"),
        ("ai_support.view", "/tutor/settings/ai-support"),
        ("system.view", "/tutor/settings/system"),
    )
    for perm_key, url in route_order:
        if perm_key in perms:
            return url
    return "/tutor/settings/appearance"


def resolve_settings_landing_url(db: Session, user: User) -> str:
    """Return the first permitted settings page URL for a staff user."""
    perms = get_effective_permissions(db, user)
    if user.is_owner or "system.backups" in perms:
        return "/tutor/settings/backup"
    for perm_key, url in (
        ("system.view", "/tutor/settings/system"),
        ("integrations.view", "/tutor/settings/captcha"),
        ("ai_support.view", "/tutor/settings/ai-support"),
        ("meetings.calendar_sync", "/tutor/settings/calendar"),
        ("system.database", "/tutor/settings/database"),
        ("system.branding", "/tutor/settings/branding"),
    ):
        if perm_key in perms:
            return url
    return "/tutor/settings/appearance"


def get_staff_users_with_permission(
    db: Session,
    permission_key: str,
    *,
    student_id: Optional[uuid.UUID] = None,
    require_telegram_linked: bool = False,
) -> List[User]:
    """Return active staff accounts holding `permission_key` (and optionally access to `student_id`)."""
    query = db.query(User).filter(User.role == UserRole.TUTOR, User.is_active.is_(True))
    if require_telegram_linked:
        query = query.filter(User.telegram_chat_id.is_not(None))
    staff_users = query.all()
    matched: List[User] = []
    for staff in staff_users:
        if not user_has_permission(db, staff, permission_key):
            continue
        if student_id is not None and not can_access_student(db, staff, student_id, permission_key=permission_key):
            continue
        matched.append(staff)
    return matched


# ---------------------------------------------------------------------------
# Anti-Escalation Guards
# ---------------------------------------------------------------------------

def _validate_scope_type(scope_type: str) -> str:
    clean = (scope_type or "").strip().lower()
    if clean not in VALID_SCOPE_TYPES:
        raise RbacValidationError(
            f"Invalid scope_type '{scope_type}'. Supported: {', '.join(sorted(VALID_SCOPE_TYPES))}."
        )
    return clean


def _validate_permission_keys(permission_keys: Iterable[str]) -> List[str]:
    clean_keys = sorted({str(k).strip() for k in permission_keys if str(k).strip()})
    unknown = [k for k in clean_keys if k not in PERMISSION_REGISTRY]
    if unknown:
        raise RbacValidationError(f"Unknown permission key(s): {', '.join(unknown)}")
    return clean_keys


def _assert_can_grant_permissions(
    db: Session,
    actor: User,
    permission_keys: Iterable[str],
    *,
    target_user_id: Optional[uuid.UUID] = None,
    target_role_id: Optional[uuid.UUID] = None,
    ip_address: Optional[str] = None,
) -> List[str]:
    clean_keys = _validate_permission_keys(permission_keys)
    if actor.is_owner:
        return clean_keys

    owner_only_requested = sorted(set(clean_keys) & OWNER_ONLY_PERMISSIONS)
    if owner_only_requested:
        _persist_blocked_escalation_audit(
            db,
            actor_id=actor.id,
            target_user_id=target_user_id,
            target_role_id=target_role_id,
            reason="owner_only_permissions_requested",
            details={"requested": owner_only_requested},
            ip_address=ip_address,
        )
        raise PrivilegeEscalationError(
            f"Only the Owner can grant reserved permissions: {', '.join(owner_only_requested)}."
        )

    actor_perms = get_base_role_permissions(db, actor)
    missing = sorted(set(clean_keys) - actor_perms)
    if missing:
        _persist_blocked_escalation_audit(
            db,
            actor_id=actor.id,
            target_user_id=target_user_id,
            target_role_id=target_role_id,
            reason="permissions_exceed_actor_ceiling",
            details={"missing": missing},
            ip_address=ip_address,
        )
        raise PrivilegeEscalationError(
            f"Cannot grant permissions you do not hold: {', '.join(missing)}."
        )
    return clean_keys


def _assert_can_grant_scope(
    db: Session,
    actor: User,
    scope_type: str,
    allowed_grades: Optional[List[str]] = None,
    allowed_track_ids: Optional[List[str]] = None,
    *,
    target_user_id: Optional[uuid.UUID] = None,
    ip_address: Optional[str] = None,
) -> Tuple[str, Optional[List[str]], Optional[List[str]]]:
    clean_scope = _validate_scope_type(scope_type)
    norm_grades = _normalize_grades_list(allowed_grades) if clean_scope == AccessScopeType.FILTERED.value else None
    norm_tracks = (
        [str(u) for u in _parse_uuid_list(allowed_track_ids)]
        if clean_scope == AccessScopeType.FILTERED.value
        else None
    )

    if actor.is_owner:
        return clean_scope, norm_grades, norm_tracks

    actor_scope = get_staff_access_scope(db, actor)
    actor_type = actor_scope.scope_type if actor_scope else AccessScopeType.NONE.value

    if actor_type == AccessScopeType.ALL.value:
        return clean_scope, norm_grades, norm_tracks

    allowed_ok = False
    if clean_scope == AccessScopeType.NONE.value:
        allowed_ok = True
    elif actor_type == AccessScopeType.ASSIGNED.value and clean_scope == AccessScopeType.ASSIGNED.value:
        allowed_ok = True
    elif actor_type == AccessScopeType.FILTERED.value:
        if clean_scope == AccessScopeType.ASSIGNED.value:
            allowed_ok = True
        elif clean_scope == AccessScopeType.FILTERED.value:
            actor_grades = set(_normalize_grades_list(actor_scope.allowed_grades if actor_scope else None))
            actor_tracks = {str(u) for u in _parse_uuid_list(actor_scope.allowed_track_ids if actor_scope else None)}
            req_grades = set(norm_grades or [])
            req_tracks = set(norm_tracks or [])
            if req_grades.issubset(actor_grades) and req_tracks.issubset(actor_tracks):
                allowed_ok = True

    if not allowed_ok:
        _persist_blocked_escalation_audit(
            db,
            actor_id=actor.id,
            target_user_id=target_user_id,
            reason="scope_exceeds_actor_ceiling",
            details={
                "actor_scope": actor_type,
                "requested_scope": clean_scope,
                "requested_grades": norm_grades,
                "requested_track_ids": norm_tracks,
            },
            ip_address=ip_address,
        )
        raise PrivilegeEscalationError("Cannot grant a broader student access scope than your own.")

    return clean_scope, norm_grades, norm_tracks


def _assert_can_manage_target_staff(
    db: Session,
    actor: User,
    target: User,
    *,
    action: str,
    allow_owner_target: bool = False,
    ip_address: Optional[str] = None,
) -> None:
    if target.role != UserRole.TUTOR:
        raise RbacValidationError("Target user is not a staff account.")

    if target.is_owner and not allow_owner_target:
        _persist_blocked_escalation_audit(
            db,
            actor_id=actor.id,
            target_user_id=target.id,
            reason="attempted_owner_modification",
            details={"action": action},
            ip_address=ip_address,
        )
        raise OwnerProtectionError("The Owner account is protected from modification, demotion, suspension, or deletion.")

    if target.id == actor.id:
        _persist_blocked_escalation_audit(
            db,
            actor_id=actor.id,
            target_user_id=target.id,
            reason="attempted_self_privilege_modification",
            details={"action": action},
            ip_address=ip_address,
        )
        raise PrivilegeEscalationError("Staff members cannot modify their own roles, scope, or account status.")

    if not actor.is_owner:
        actor_perms = get_base_role_permissions(db, actor)
        target_perms = get_effective_permissions(db, target)
        if not target_perms.issubset(actor_perms):
            _persist_blocked_escalation_audit(
                db,
                actor_id=actor.id,
                target_user_id=target.id,
                reason="target_exceeds_actor_ceiling",
                details={"action": action, "excess": sorted(target_perms - actor_perms)},
                ip_address=ip_address,
            )
            raise PrivilegeEscalationError("Cannot manage a staff member who holds permissions beyond your own.")


# ---------------------------------------------------------------------------
# Role Management (Built-in Read + Custom CRUD)
# ---------------------------------------------------------------------------

def list_roles(db: Session) -> List[Role]:
    """Return all roles (system first, then custom) with permissions eagerly loaded."""
    return (
        db.query(Role)
        .options(joinedload(Role.role_permissions))
        .order_by(Role.is_owner_role.desc(), Role.is_system.desc(), Role.name.asc())
        .all()
    )


def get_role_by_id(db: Session, role_id: uuid.UUID) -> Optional[Role]:
    return (
        db.query(Role)
        .options(joinedload(Role.role_permissions))
        .filter(Role.id == role_id)
        .first()
    )


def create_custom_role(
    db: Session,
    actor: User,
    *,
    name: str,
    slug: str,
    description: str = "",
    permission_keys: Iterable[str],
    default_scope_type: str = AccessScopeType.NONE.value,
    ip_address: Optional[str] = None,
) -> Role:
    """Create a custom role composed from registered permissions without code changes."""
    clean_name = (name or "").strip()
    clean_slug = (slug or "").strip().lower()
    if not clean_name or len(clean_name) > 100:
        raise RbacValidationError("Role name must be between 1 and 100 characters.")
    if not _SLUG_RE.match(clean_slug):
        raise RbacValidationError(
            "Role slug must be 2-63 lowercase characters (letters, digits, '-' or '_')."
        )
    if clean_slug in BUILTIN_ROLE_TEMPLATES_BY_SLUG:
        raise RbacValidationError(f"Role slug '{clean_slug}' is reserved for a built-in role.")
    if db.query(Role).filter(or_(func.lower(Role.slug) == clean_slug, func.lower(Role.name) == clean_name.lower())).first():
        raise RbacValidationError("A role with this name or slug already exists.")

    clean_scope = _validate_scope_type(default_scope_type)
    clean_keys = _assert_can_grant_permissions(db, actor, permission_keys, ip_address=ip_address)

    role = Role(
        slug=clean_slug,
        name=clean_name,
        description=(description or "").strip()[:500],
        is_system=False,
        is_owner_role=False,
        default_scope_type=clean_scope,
        created_by_id=actor.id,
    )
    db.add(role)
    db.flush()
    for key in clean_keys:
        db.add(RolePermission(role_id=role.id, permission_key=key))

    log_rbac_audit(
        db,
        action="ROLE_CREATED",
        actor_id=actor.id,
        target_role_id=role.id,
        details={
            "slug": role.slug,
            "name": role.name,
            "default_scope_type": role.default_scope_type,
            "permissions": clean_keys,
        },
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(role)
    return get_role_by_id(db, role.id) or role


def update_custom_role(
    db: Session,
    actor: User,
    role_id: uuid.UUID,
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
    permission_keys: Optional[Iterable[str]] = None,
    default_scope_type: Optional[str] = None,
    ip_address: Optional[str] = None,
    _vps_approval: Any = None,
    _commit: bool = True,
) -> Role:
    """Update a custom role's metadata or permission set (built-in roles are immutable).

    Expanding permissions or default scope on a role assigned to staff requires VPS approval.
    """
    from app.services.vps_approval_service import (
        does_role_edit_require_approval,
        require_verified_vps_approval,
    )

    role = get_role_by_id(db, role_id)
    if role is None:
        raise RbacNotFoundError("Role not found.")
    if role.is_system or role.is_owner_role:
        raise RbacPermissionError("Built-in system roles cannot be modified directly.")

    existing_keys = {rp.permission_key for rp in role.role_permissions}
    _assert_can_grant_permissions(db, actor, existing_keys, target_role_id=role.id, ip_address=ip_address)

    clean_perms: Optional[List[str]] = None
    if permission_keys is not None:
        clean_perms = _assert_can_grant_permissions(
            db, actor, permission_keys, target_role_id=role.id, ip_address=ip_address
        )
    clean_scope = _validate_scope_type(default_scope_type) if default_scope_type is not None else None

    needs_approval, _ = does_role_edit_require_approval(db, role, clean_perms, clean_scope)
    if needs_approval:
        require_verified_vps_approval(_vps_approval, ApprovalOperationType.UPDATE_ROLE_PERMISSIONS.value)

    changed: Dict[str, Any] = {}
    if name is not None:
        clean_name = name.strip()
        if not clean_name or len(clean_name) > 100:
            raise RbacValidationError("Role name must be between 1 and 100 characters.")
        conflict = (
            db.query(Role)
            .filter(func.lower(Role.name) == clean_name.lower(), Role.id != role.id)
            .first()
        )
        if conflict:
            raise RbacValidationError("Another role already uses this name.")
        role.name = clean_name
        changed["name"] = clean_name

    if description is not None:
        role.description = description.strip()[:500]
        changed["description"] = role.description

    if clean_scope is not None:
        role.default_scope_type = clean_scope
        changed["default_scope_type"] = role.default_scope_type

    if clean_perms is not None:
        new_set = set(clean_perms)
        for rp in list(role.role_permissions):
            if rp.permission_key not in new_set:
                db.delete(rp)
        for add_key in sorted(new_set - existing_keys):
            db.add(RolePermission(role_id=role.id, permission_key=add_key))
        changed["permissions_added"] = sorted(new_set - existing_keys)
        changed["permissions_removed"] = sorted(existing_keys - new_set)

        # Bump rbac_version for all users holding this role
        user_ids = [
            row[0]
            for row in db.query(StaffUserRole.user_id).filter(StaffUserRole.role_id == role.id).all()
        ]
        if user_ids:
            db.query(User).filter(User.id.in_(user_ids)).update(
                {User.rbac_version: User.rbac_version + 1}, synchronize_session=False
            )

    log_rbac_audit(
        db,
        action="ROLE_UPDATED",
        actor_id=actor.id,
        target_role_id=role.id,
        details={"slug": role.slug, **changed},
        ip_address=ip_address,
    )
    if _commit:
        db.commit()
    else:
        db.flush()
    return get_role_by_id(db, role.id) or role


def delete_custom_role(
    db: Session,
    actor: User,
    role_id: uuid.UUID,
    *,
    allow_in_use: bool = False,
    ip_address: Optional[str] = None,
) -> None:
    """Delete a custom role safely (blocking deletion when in use unless explicitly overridden)."""
    role = get_role_by_id(db, role_id)
    if role is None:
        raise RbacNotFoundError("Role not found.")
    if role.is_system or role.is_owner_role:
        raise RbacPermissionError("Built-in system roles cannot be deleted.")

    existing_keys = {rp.permission_key for rp in role.role_permissions}
    _assert_can_grant_permissions(db, actor, existing_keys, target_role_id=role.id, ip_address=ip_address)

    affected_user_ids = [
        row[0]
        for row in db.query(StaffUserRole.user_id).filter(StaffUserRole.role_id == role.id).all()
    ]
    if affected_user_ids and not allow_in_use:
        raise RbacValidationError(
            "Cannot delete a role currently assigned to administrators. Reassign them first."
        )
    if affected_user_ids:
        db.query(User).filter(User.id.in_(affected_user_ids)).update(
            {User.rbac_version: User.rbac_version + 1}, synchronize_session=False
        )

    log_rbac_audit(
        db,
        action="ROLE_DELETED",
        actor_id=actor.id,
        target_role_id=role.id,
        details={"slug": role.slug, "name": role.name, "affected_users": len(affected_user_ids)},
        ip_address=ip_address,
    )
    db.delete(role)
    db.commit()


def duplicate_role(
    db: Session,
    actor: User,
    source_role_id: uuid.UUID,
    *,
    name: str,
    slug: str,
    description: Optional[str] = None,
    ip_address: Optional[str] = None,
) -> Role:
    """Duplicate an existing built-in or custom role into a new custom role."""
    source = get_role_by_id(db, source_role_id)
    if source is None:
        raise RbacNotFoundError("Source role not found.")
    source_keys = [rp.permission_key for rp in source.role_permissions]
    if not actor.is_owner:
        actor_perms = get_base_role_permissions(db, actor)
        source_keys = [
            k for k in source_keys
            if k not in OWNER_ONLY_PERMISSIONS and k in actor_perms
        ]
    role = create_custom_role(
        db,
        actor,
        name=name,
        slug=slug,
        description=description if description is not None else source.description,
        permission_keys=source_keys,
        default_scope_type=source.default_scope_type,
        ip_address=ip_address,
    )
    log_rbac_audit(
        db,
        action="ROLE_DUPLICATED",
        actor_id=actor.id,
        target_role_id=role.id,
        details={"source_role_slug": source.slug, "new_role_slug": role.slug},
        ip_address=ip_address,
        commit=True,
    )
    return role


def list_roles_with_usage(db: Session) -> List[Dict[str, Any]]:
    """Return all roles enriched with permission counts and administrators assigned to each."""
    roles = list_roles(db)
    assignments = (
        db.query(StaffUserRole.role_id, User.id, User.full_name, User.username, User.is_active, User.is_owner)
        .join(User, User.id == StaffUserRole.user_id)
        .filter(User.role == UserRole.TUTOR)
        .order_by(User.is_owner.desc(), User.full_name.asc())
        .all()
    )
    users_by_role: Dict[uuid.UUID, List[Dict[str, Any]]] = {}
    for r_id, u_id, full_name, username, is_active, is_owner in assignments:
        users_by_role.setdefault(r_id, []).append(
            {
                "id": u_id,
                "full_name": full_name,
                "username": username,
                "is_active": bool(is_active),
                "is_owner": bool(is_owner),
            }
        )

    out: List[Dict[str, Any]] = []
    for role in roles:
        perm_keys = sorted(rp.permission_key for rp in role.role_permissions)
        sensitive_count = sum(
            1 for k in perm_keys if k in PERMISSION_REGISTRY and PERMISSION_REGISTRY[k].is_sensitive
        )
        owner_only_count = sum(
            1 for k in perm_keys if k in PERMISSION_REGISTRY and PERMISSION_REGISTRY[k].is_owner_only
        )
        assigned_users = users_by_role.get(role.id, [])
        out.append(
            {
                "role": role,
                "permission_keys": perm_keys,
                "permission_count": len(perm_keys),
                "sensitive_count": sensitive_count,
                "owner_only_count": owner_only_count,
                "users": assigned_users,
                "user_count": len(assigned_users),
            }
        )
    return out


# ---------------------------------------------------------------------------
# Staff Account, Role Assignment, Scope & Ownership Management
# ---------------------------------------------------------------------------

def list_staff_users(db: Session) -> List[User]:
    return (
        db.query(User)
        .filter(User.role == UserRole.TUTOR)
        .order_by(User.is_owner.desc(), User.is_active.desc(), User.full_name.asc())
        .all()
    )


def get_staff_user_by_id(db: Session, staff_id: uuid.UUID) -> Optional[User]:
    return db.query(User).filter(User.id == staff_id, User.role == UserRole.TUTOR).first()


def _resolve_assignable_roles(
    db: Session,
    actor: User,
    role_ids: Iterable[uuid.UUID],
    *,
    target_user_id: Optional[uuid.UUID] = None,
    ip_address: Optional[str] = None,
) -> List[Role]:
    unique_ids = list(dict.fromkeys(role_ids))
    if not unique_ids:
        return []
    roles = (
        db.query(Role)
        .options(joinedload(Role.role_permissions))
        .filter(Role.id.in_(unique_ids))
        .all()
    )
    if len(roles) != len(unique_ids):
        raise RbacValidationError("One or more specified roles do not exist.")
    for role in roles:
        if role.is_owner_role:
            _persist_blocked_escalation_audit(
                db,
                actor_id=actor.id,
                target_user_id=target_user_id,
                target_role_id=role.id,
                reason="attempted_owner_role_assignment",
                ip_address=ip_address,
            )
            raise OwnerProtectionError(
                "The Owner role cannot be assigned directly. Use the ownership transfer workflow."
            )
    combined_perms = {rp.permission_key for role in roles for rp in role.role_permissions}
    _assert_can_grant_permissions(
        db, actor, combined_perms, target_user_id=target_user_id, ip_address=ip_address
    )
    return roles


def _pick_default_scope_for_roles(roles: Sequence[Role]) -> str:
    if not roles:
        return AccessScopeType.NONE.value
    rank = {
        AccessScopeType.NONE.value: 0,
        AccessScopeType.ASSIGNED.value: 1,
        AccessScopeType.FILTERED.value: 2,
        AccessScopeType.ALL.value: 3,
    }
    return max((r.default_scope_type for r in roles), key=lambda s: rank.get(s, 0))


def _validate_student_ids_for_actor(
    db: Session,
    actor: User,
    student_ids: Optional[Iterable[uuid.UUID]],
) -> List[uuid.UUID]:
    if not student_ids:
        return []
    unique_sids = list(dict.fromkeys(student_ids))
    found_students = (
        db.query(User.id)
        .filter(User.id.in_(unique_sids), User.role == UserRole.STUDENT)
        .all()
    )
    if len(found_students) != len(unique_sids):
        raise RbacValidationError("One or more assigned student IDs are invalid.")
    if not actor.is_owner:
        actor_accessible = _get_base_scope_student_ids(db, actor)
        if actor_accessible is not None and not set(unique_sids).issubset(actor_accessible):
            raise PrivilegeEscalationError("Cannot assign students outside your own access scope.")
    return unique_sids


def create_staff_user(
    db: Session,
    actor: User,
    *,
    username: str,
    full_name: str,
    password: str,
    hashed_password_override: Optional[str] = None,
    email: Optional[str] = None,
    timezone: str = "Asia/Tehran",
    role_ids: Iterable[uuid.UUID] = (),
    scope_type: Optional[str] = None,
    allowed_grades: Optional[List[str]] = None,
    allowed_track_ids: Optional[List[str]] = None,
    student_ids: Optional[Iterable[uuid.UUID]] = None,
    teacher_config: Optional[Dict[str, Any]] = None,
    ip_address: Optional[str] = None,
    _vps_approval: Any = None,
    _commit: bool = True,
) -> User:
    """Create a new staff account. ALWAYS requires verified independent VPS approval."""
    from app.services.vps_approval_service import require_verified_vps_approval

    require_verified_vps_approval(_vps_approval, ApprovalOperationType.CREATE_STAFF.value)
    if hashed_password_override:
        pw_hash = hashed_password_override
    else:
        validate_password_strength(password)
        pw_hash = hash_password(password)

    clean_username = username.strip().lower()
    clean_email = email.strip().lower() if email and email.strip() else None
    clean_name = full_name.strip()
    if not clean_username or not clean_name:
        raise RbacValidationError("Username and full name are required.")
    if db.query(User).filter(func.lower(User.username) == clean_username).first():
        raise RbacValidationError(f"Username '{clean_username}' is already taken.")
    if clean_email and db.query(User).filter(func.lower(User.email) == clean_email).first():
        raise RbacValidationError(f"Email '{clean_email}' is already in use.")

    roles = _resolve_assignable_roles(db, actor, role_ids, ip_address=ip_address)
    requested_scope = scope_type if scope_type is not None else _pick_default_scope_for_roles(roles)
    clean_scope, norm_grades, norm_tracks = _assert_can_grant_scope(
        db, actor, requested_scope, allowed_grades, allowed_track_ids, ip_address=ip_address
    )
    validated_student_ids = _validate_student_ids_for_actor(db, actor, student_ids)

    staff = User(
        username=clean_username,
        email=clean_email,
        hashed_password=pw_hash,
        role=UserRole.TUTOR,
        full_name=clean_name,
        timezone=timezone or "Asia/Tehran",
        is_active=True,
        is_owner=False,
        rbac_version=1,
    )
    db.add(staff)
    db.flush()

    for role in roles:
        db.add(StaffUserRole(user_id=staff.id, role_id=role.id, assigned_by_id=actor.id))

    db.add(
        StaffAccessScope(
            user_id=staff.id,
            scope_type=clean_scope,
            allowed_grades=norm_grades,
            allowed_track_ids=norm_tracks,
            updated_by_id=actor.id,
        )
    )

    for sid in validated_student_ids:
        db.add(
            StaffStudentAssignment(
                staff_user_id=staff.id,
                student_id=sid,
                relationship_type="advisor",
                assigned_by_id=actor.id,
            )
        )

    if teacher_config is not None:
        from app.services.teacher_service import apply_teacher_config_on_create

        apply_teacher_config_on_create(db, staff, teacher_config, actor_id=actor.id)

    log_rbac_audit(
        db,
        action="STAFF_CREATED",
        actor_id=actor.id,
        target_user_id=staff.id,
        details={
            "username": staff.username,
            "roles": [r.slug for r in roles],
            "scope_type": clean_scope,
            "assigned_student_count": len(validated_student_ids),
            "is_teacher": teacher_config is not None,
        },
        ip_address=ip_address,
    )
    if _commit:
        db.commit()
        db.refresh(staff)
    else:
        db.flush()
    return staff


def promote_student_to_staff(
    db: Session,
    actor: User,
    student_id: uuid.UUID,
    *,
    role_ids: Iterable[uuid.UUID] = (),
    scope_type: Optional[str] = None,
    allowed_grades: Optional[List[str]] = None,
    allowed_track_ids: Optional[List[str]] = None,
    student_ids: Optional[Iterable[uuid.UUID]] = None,
    ip_address: Optional[str] = None,
    _vps_approval: Any = None,
    _commit: bool = True,
) -> User:
    """Promote an existing student account to staff/tutor. ALWAYS requires VPS approval."""
    from app.services.vps_approval_service import require_verified_vps_approval

    require_verified_vps_approval(_vps_approval, ApprovalOperationType.PROMOTE_STUDENT.value)
    student = db.query(User).filter(User.id == student_id, User.role == UserRole.STUDENT).first()
    if student is None:
        raise RbacNotFoundError("Student account not found.")

    roles = _resolve_assignable_roles(db, actor, role_ids, ip_address=ip_address)
    requested_scope = scope_type if scope_type is not None else _pick_default_scope_for_roles(roles)
    clean_scope, norm_grades, norm_tracks = _assert_can_grant_scope(
        db, actor, requested_scope, allowed_grades, allowed_track_ids, ip_address=ip_address
    )
    validated_student_ids = _validate_student_ids_for_actor(db, actor, student_ids)

    student.role = UserRole.TUTOR
    student.is_owner = False
    student.rbac_version = int(student.rbac_version or 1) + 1
    revoke_all_user_sessions(db, student.id)

    db.query(StaffUserRole).filter(StaffUserRole.user_id == student.id).delete(synchronize_session=False)
    for role in roles:
        db.add(StaffUserRole(user_id=student.id, role_id=role.id, assigned_by_id=actor.id))

    scope = _get_or_create_scope_row(db, student.id, clean_scope)
    scope.scope_type = clean_scope
    scope.allowed_grades = norm_grades
    scope.allowed_track_ids = norm_tracks
    scope.updated_by_id = actor.id

    db.query(StaffStudentAssignment).filter(StaffStudentAssignment.staff_user_id == student.id).delete(
        synchronize_session=False
    )
    for sid in validated_student_ids:
        db.add(
            StaffStudentAssignment(
                staff_user_id=student.id,
                student_id=sid,
                relationship_type="advisor",
                assigned_by_id=actor.id,
            )
        )

    log_rbac_audit(
        db,
        action="STUDENT_PROMOTED_TO_STAFF",
        actor_id=actor.id,
        target_user_id=student.id,
        details={
            "username": student.username,
            "roles": [r.slug for r in roles],
            "scope_type": clean_scope,
            "assigned_student_count": len(validated_student_ids),
        },
        ip_address=ip_address,
    )
    if _commit:
        db.commit()
        db.refresh(student)
    else:
        db.flush()
    return student


def assign_staff_roles(
    db: Session,
    actor: User,
    target_user_id: uuid.UUID,
    *,
    role_ids: Iterable[uuid.UUID],
    ip_address: Optional[str] = None,
    _vps_approval: Any = None,
    _commit: bool = True,
) -> User:
    """Replace the assigned RBAC roles for a non-owner staff account.

    Adding any role or increasing effective permissions requires VPS approval.
    Strictly removing roles/permissions remains immediate.
    """
    from app.services.vps_approval_service import (
        does_role_assignment_require_approval,
        require_verified_vps_approval,
    )

    target = get_staff_user_by_id(db, target_user_id)
    if target is None:
        raise RbacNotFoundError("Staff account not found.")
    _assert_can_manage_target_staff(db, actor, target, action="assign_staff_roles", ip_address=ip_address)

    new_roles = _resolve_assignable_roles(
        db, actor, role_ids, target_user_id=target.id, ip_address=ip_address
    )
    needs_approval, _ = does_role_assignment_require_approval(db, target, new_roles)
    if needs_approval:
        require_verified_vps_approval(_vps_approval, ApprovalOperationType.ASSIGN_STAFF_ROLES.value)

    old_roles = get_user_roles(db, target.id)

    db.query(StaffUserRole).filter(StaffUserRole.user_id == target.id).delete(synchronize_session=False)
    for role in new_roles:
        db.add(StaffUserRole(user_id=target.id, role_id=role.id, assigned_by_id=actor.id))
    target.rbac_version = int(target.rbac_version or 1) + 1

    log_rbac_audit(
        db,
        action="STAFF_ROLES_UPDATED",
        actor_id=actor.id,
        target_user_id=target.id,
        details={
            "previous_roles": [r.slug for r in old_roles],
            "new_roles": [r.slug for r in new_roles],
        },
        ip_address=ip_address,
    )
    if _commit:
        db.commit()
        db.refresh(target)
    else:
        db.flush()
    return target


def set_staff_access_scope(
    db: Session,
    actor: User,
    target_user_id: uuid.UUID,
    *,
    scope_type: str,
    allowed_grades: Optional[List[str]] = None,
    allowed_track_ids: Optional[List[str]] = None,
    ip_address: Optional[str] = None,
    _vps_approval: Any = None,
    _commit: bool = True,
) -> StaffAccessScope:
    """Update record-level student access scope for a non-owner staff account.

    Broadening or non-comparable scope changes require VPS approval. Narrowing is immediate.
    """
    from app.services.vps_approval_service import (
        does_scope_change_require_approval,
        require_verified_vps_approval,
    )

    target = get_staff_user_by_id(db, target_user_id)
    if target is None:
        raise RbacNotFoundError("Staff account not found.")
    _assert_can_manage_target_staff(db, actor, target, action="set_staff_access_scope", ip_address=ip_address)

    clean_scope, norm_grades, norm_tracks = _assert_can_grant_scope(
        db,
        actor,
        scope_type,
        allowed_grades,
        allowed_track_ids,
        target_user_id=target.id,
        ip_address=ip_address,
    )
    existing_scope = get_staff_access_scope(db, target)
    needs_approval, _ = does_scope_change_require_approval(existing_scope, clean_scope, norm_grades, norm_tracks)
    if needs_approval:
        require_verified_vps_approval(_vps_approval, ApprovalOperationType.EXPAND_STAFF_SCOPE.value)

    scope = _get_or_create_scope_row(db, target.id, clean_scope)
    prev_scope = scope.scope_type
    scope.scope_type = clean_scope
    scope.allowed_grades = norm_grades
    scope.allowed_track_ids = norm_tracks
    scope.updated_by_id = actor.id
    target.rbac_version = int(target.rbac_version or 1) + 1

    log_rbac_audit(
        db,
        action="STAFF_SCOPE_UPDATED",
        actor_id=actor.id,
        target_user_id=target.id,
        details={
            "previous_scope": prev_scope,
            "new_scope": clean_scope,
            "allowed_grades": norm_grades,
            "allowed_track_ids": norm_tracks,
        },
        ip_address=ip_address,
    )
    if _commit:
        db.commit()
        db.refresh(scope)
    else:
        db.flush()
    return scope


def set_staff_student_assignments(
    db: Session,
    actor: User,
    target_user_id: uuid.UUID,
    *,
    student_ids: Iterable[uuid.UUID],
    relationship_type: str = "advisor",
    ip_address: Optional[str] = None,
    _vps_approval: Any = None,
    _commit: bool = True,
) -> List[StaffStudentAssignment]:
    """Replace assigned students for `target_user_id`.

    Adding any new student requires VPS approval. Removing students remains immediate.
    """
    from app.services.vps_approval_service import (
        does_student_assignment_require_approval,
        require_verified_vps_approval,
    )

    target = get_staff_user_by_id(db, target_user_id)
    if target is None:
        raise RbacNotFoundError("Staff account not found.")
    if target.id == actor.id and not actor.is_owner:
        _persist_blocked_escalation_audit(
            db,
            actor_id=actor.id,
            target_user_id=target.id,
            reason="attempted_self_student_assignment",
            ip_address=ip_address,
        )
        raise PrivilegeEscalationError("Staff members cannot modify their own student assignments.")
    if not actor.is_owner and target.is_owner:
        raise OwnerProtectionError("Only the Owner can modify Owner student assignments.")

    unique_sids = _validate_student_ids_for_actor(db, actor, student_ids)
    current_ids = get_assigned_student_ids(db, target.id)
    needs_approval, _ = does_student_assignment_require_approval(current_ids, unique_sids)
    if needs_approval:
        require_verified_vps_approval(_vps_approval, ApprovalOperationType.EXPAND_STAFF_STUDENTS.value)

    clean_rel = (relationship_type or "advisor").strip()[:30] or "advisor"
    prev_ids = sorted(str(sid) for sid in current_ids)

    # Preserve unchanged rows and scheduled assignments. Removing a student
    # also retires the corresponding chart link in the same transaction.
    existing = db.query(StaffStudentAssignment).filter_by(staff_user_id=target.id).with_for_update().all()
    by_id = {row.student_id: row for row in existing}
    for sid in current_ids - set(unique_sids):
        db.delete(by_id[sid])
    created: List[StaffStudentAssignment] = []
    for sid in unique_sids:
        if sid in by_id:
            if sid not in current_ids:
                raise RbacValidationError("Student already has a scheduled chart assignment.")
            by_id[sid].relationship_type = clean_rel
            created.append(by_id[sid])
            continue
        rec = StaffStudentAssignment(
            staff_user_id=target.id,
            student_id=sid,
            relationship_type=clean_rel,
            assigned_by_id=actor.id,
        )
        db.add(rec)
        created.append(rec)

    from app.services.org_relationship_service import (
        bump_team_dependents_rbac_version,
        sync_student_team_history_delta,
    )

    removed_sids = set(current_ids) - set(unique_sids)
    added_sids = set(unique_sids) - set(current_ids)
    if removed_sids or added_sids:
        from app.services.org_relationship_service import retire_student_links

        retire_student_links(db, target.id, removed_sids)
        sync_student_team_history_delta(
            db,
            advisor_user_id=target.id,
            removed_student_ids=removed_sids,
            added_student_ids=added_sids,
            actor_id=actor.id,
        )
        bump_team_dependents_rbac_version(db, target.id)
    else:
        target.rbac_version = int(target.rbac_version or 1) + 1
    log_rbac_audit(
        db,
        action="STAFF_STUDENTS_ASSIGNED",
        actor_id=actor.id,
        target_user_id=target.id,
        details={
            "previous_student_ids": prev_ids,
            "new_student_ids": sorted(str(sid) for sid in unique_sids),
            "relationship_type": clean_rel,
        },
        ip_address=ip_address,
    )
    if _commit:
        db.commit()
    else:
        db.flush()
    return created


def set_staff_active_status(
    db: Session,
    actor: User,
    target_user_id: uuid.UUID,
    *,
    is_active: bool,
    ip_address: Optional[str] = None,
    _vps_approval: Any = None,
    _commit: bool = True,
) -> User:
    """Suspend or reactivate a non-owner staff account.

    Suspension is immediate and revokes sessions. Reactivation ALWAYS requires VPS approval.
    """
    from app.services.vps_approval_service import require_verified_vps_approval

    target = get_staff_user_by_id(db, target_user_id)
    if target is None:
        raise RbacNotFoundError("Staff account not found.")
    _assert_can_manage_target_staff(
        db,
        actor,
        target,
        action="activate_staff" if is_active else "suspend_staff",
        ip_address=ip_address,
    )

    if is_active:
        require_verified_vps_approval(_vps_approval, ApprovalOperationType.REACTIVATE_STAFF.value)

    target.is_active = bool(is_active)
    target.rbac_version = int(target.rbac_version or 1) + 1
    revoked_count = 0
    if not is_active:
        revoked_count = revoke_all_user_sessions(db, target.id)

    log_rbac_audit(
        db,
        action="STAFF_ACTIVATED" if is_active else "STAFF_SUSPENDED",
        actor_id=actor.id,
        target_user_id=target.id,
        details={"username": target.username, "sessions_revoked": revoked_count},
        ip_address=ip_address,
    )
    if _commit:
        db.commit()
        db.refresh(target)
    else:
        db.flush()
    return target


def delete_staff_user(
    db: Session,
    actor: User,
    target_user_id: uuid.UUID,
    *,
    ip_address: Optional[str] = None,
) -> None:
    """Delete a non-owner staff account after revoking all active sessions."""
    target = get_staff_user_by_id(db, target_user_id)
    if target is None:
        raise RbacNotFoundError("Staff account not found.")
    _assert_can_manage_target_staff(db, actor, target, action="delete_staff", ip_address=ip_address)

    revoke_all_user_sessions(db, target.id)
    log_rbac_audit(
        db,
        action="STAFF_DELETED",
        actor_id=actor.id,
        target_user_id=None,
        details={"deleted_user_id": str(target.id), "username": target.username},
        ip_address=ip_address,
    )
    db.delete(target)
    db.commit()


def transfer_ownership(
    db: Session,
    current_owner: User,
    new_owner_id: uuid.UUID,
    *,
    current_password: Optional[str] = None,
    require_password: bool = True,
    ip_address: Optional[str] = None,
    _vps_approval: Any = None,
    _commit: bool = True,
) -> User:
    """Atomically transfer protected Owner status. ALWAYS requires VPS approval."""
    from app.services.vps_approval_service import require_verified_vps_approval

    if not current_owner.is_owner:
        _persist_blocked_escalation_audit(
            db,
            actor_id=current_owner.id,
            target_user_id=new_owner_id,
            reason="non_owner_ownership_transfer_attempt",
            ip_address=ip_address,
        )
        raise OwnerProtectionError("Only the current Owner can transfer ownership.")

    require_verified_vps_approval(_vps_approval, ApprovalOperationType.TRANSFER_OWNERSHIP.value)

    if require_password:
        if not current_password or not verify_password(current_password, current_owner.hashed_password):
            raise RbacValidationError("Current Owner password confirmation is invalid.")

    target = get_staff_user_by_id(db, new_owner_id)
    if target is None:
        raise RbacNotFoundError("Target staff account not found.")
    if target.id == current_owner.id:
        raise RbacValidationError("You are already the Owner.")
    if not target.is_active:
        raise RbacValidationError("Cannot transfer ownership to a suspended account.")

    return designate_owner(
        db,
        username=target.username,
        actor=current_owner,
        force_transfer=True,
        ip_address=ip_address,
        commit=_commit,
    )


def update_staff_profile(
    db: Session,
    actor: User,
    target_user_id: uuid.UUID,
    *,
    full_name: str,
    email: Optional[str] = None,
    timezone: str = "Asia/Tehran",
    ip_address: Optional[str] = None,
) -> User:
    """Update a non-owner staff member's profile details."""
    target = get_staff_user_by_id(db, target_user_id)
    if target is None:
        raise RbacNotFoundError("Staff account not found.")
    _assert_can_manage_target_staff(db, actor, target, action="update_staff_profile", ip_address=ip_address)

    clean_name = (full_name or "").strip()
    if not clean_name or len(clean_name) > 100:
        raise RbacValidationError("Full name must be between 1 and 100 characters.")
    clean_email = email.strip().lower() if email and email.strip() else None
    if clean_email:
        conflict = (
            db.query(User)
            .filter(func.lower(User.email) == clean_email, User.id != target.id)
            .first()
        )
        if conflict:
            raise RbacValidationError(f"Email '{clean_email}' is already in use.")

    target.full_name = clean_name
    target.email = clean_email
    target.timezone = (timezone or "Asia/Tehran").strip()[:50] or "Asia/Tehran"

    log_rbac_audit(
        db,
        action="STAFF_PROFILE_UPDATED",
        actor_id=actor.id,
        target_user_id=target.id,
        details={
            "full_name": target.full_name,
            "email": target.email,
            "timezone": target.timezone,
        },
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(target)
    return target


def reset_staff_password(
    db: Session,
    actor: User,
    target_user_id: uuid.UUID,
    *,
    new_password: str,
    hashed_password_override: Optional[str] = None,
    confirm_password: Optional[str] = None,
    ip_address: Optional[str] = None,
    _vps_approval: Any = None,
    _commit: bool = True,
) -> int:
    """Reset a non-owner staff account password and revoke sessions. ALWAYS requires VPS approval."""
    from app.services.vps_approval_service import require_verified_vps_approval

    target = get_staff_user_by_id(db, target_user_id)
    if target is None:
        raise RbacNotFoundError("Staff account not found.")
    _assert_can_manage_target_staff(db, actor, target, action="reset_staff_password", ip_address=ip_address)
    require_verified_vps_approval(_vps_approval, ApprovalOperationType.RESET_STAFF_PASSWORD.value)

    if hashed_password_override:
        pw_hash = hashed_password_override
    else:
        validate_password_strength(new_password)
        if confirm_password is not None and new_password != confirm_password:
            raise RbacValidationError("Password and confirmation do not match.")
        pw_hash = hash_password(new_password)

    target.hashed_password = pw_hash
    target.rbac_version = int(target.rbac_version or 1) + 1
    revoked_count = revoke_all_user_sessions(db, target.id)

    log_rbac_audit(
        db,
        action="STAFF_PASSWORD_RESET",
        actor_id=actor.id,
        target_user_id=target.id,
        details={"username": target.username, "sessions_revoked": revoked_count},
        ip_address=ip_address,
    )
    if _commit:
        db.commit()
    else:
        db.flush()
    return revoked_count


def reset_staff_two_factor(
    db: Session,
    actor: User,
    target_user_id: uuid.UUID,
    *,
    ip_address: Optional[str] = None,
    _vps_approval: Any = None,
    _commit: bool = True,
) -> bool:
    """Reset 2FA for a non-owner staff member and revoke all sessions. ALWAYS requires VPS approval."""
    from app.services.two_factor_service import reset_user_two_factor
    from app.services.vps_approval_service import require_verified_vps_approval

    target = get_staff_user_by_id(db, target_user_id)
    if target is None:
        raise RbacNotFoundError("Staff account not found.")
    _assert_can_manage_target_staff(db, actor, target, action="reset_staff_2fa", ip_address=ip_address)
    require_verified_vps_approval(_vps_approval, ApprovalOperationType.RESET_STAFF_2FA.value)

    was_enabled = bool(reset_user_two_factor(db, target))
    target.rbac_version = int(target.rbac_version or 1) + 1
    revoked_count = revoke_all_user_sessions(db, target.id)

    log_rbac_audit(
        db,
        action="STAFF_2FA_RESET",
        actor_id=actor.id,
        target_user_id=target.id,
        details={
            "username": target.username,
            "was_enabled": was_enabled,
            "sessions_revoked": revoked_count,
        },
        ip_address=ip_address,
    )
    if _commit:
        db.commit()
    else:
        db.flush()
    return was_enabled


def revoke_staff_sessions(
    db: Session,
    actor: User,
    target_user_id: uuid.UUID,
    *,
    session_id: Optional[uuid.UUID] = None,
    ip_address: Optional[str] = None,
) -> int:
    """Revoke one or all active sessions for a non-owner staff member."""
    target = get_staff_user_by_id(db, target_user_id)
    if target is None:
        raise RbacNotFoundError("Staff account not found.")
    _assert_can_manage_target_staff(db, actor, target, action="revoke_staff_sessions", ip_address=ip_address)

    if session_id is not None:
        ok = revoke_session_by_id(db, session_id=session_id, user_id=target.id)
        if not ok:
            raise RbacNotFoundError("Active session not found or already revoked.")
        revoked_count = 1
    else:
        revoked_count = revoke_all_user_sessions(db, target.id)

    log_rbac_audit(
        db,
        action="STAFF_SESSIONS_REVOKED",
        actor_id=actor.id,
        target_user_id=target.id,
        details={
            "username": target.username,
            "session_id": str(session_id) if session_id else "all",
            "sessions_revoked": revoked_count,
        },
        ip_address=ip_address,
    )
    db.commit()
    return revoked_count


def list_staff_with_metadata(
    db: Session,
    *,
    search: str = "",
    role_id: Optional[uuid.UUID] = None,
    status_filter: str = "all",
    scope_filter: str = "",
    page: int = 1,
    per_page: int = 20,
) -> Dict[str, Any]:
    """Return paginated staff rows with roles, scope, student counts, active sessions, and last login."""
    safe_page = max(1, int(page or 1))
    safe_per_page = max(5, min(100, int(per_page or 20)))

    total_staff = int(db.query(func.count(User.id)).filter(User.role == UserRole.TUTOR).scalar() or 0)
    active_count = int(
        db.query(func.count(User.id)).filter(User.role == UserRole.TUTOR, User.is_active.is_(True)).scalar() or 0
    )
    suspended_count = total_staff - active_count
    custom_roles_count = int(db.query(func.count(Role.id)).filter(Role.is_system.is_(False)).scalar() or 0)

    query = db.query(User).filter(User.role == UserRole.TUTOR)
    clean_search = (search or "").strip()
    if clean_search:
        pat = f"%{clean_search}%"
        query = query.filter(
            or_(
                User.full_name.ilike(pat),
                User.username.ilike(pat),
                User.email.ilike(pat),
            )
        )
    if status_filter == "active":
        query = query.filter(User.is_active.is_(True))
    elif status_filter == "suspended":
        query = query.filter(User.is_active.is_(False))
    if role_id is not None:
        query = query.join(StaffUserRole, StaffUserRole.user_id == User.id).filter(
            StaffUserRole.role_id == role_id
        )
    clean_scope = (scope_filter or "").strip().lower()
    if clean_scope in VALID_SCOPE_TYPES:
        if clean_scope == AccessScopeType.ALL.value:
            query = query.outerjoin(StaffAccessScope, StaffAccessScope.user_id == User.id).filter(
                or_(User.is_owner.is_(True), StaffAccessScope.scope_type == AccessScopeType.ALL.value)
            )
        elif clean_scope == AccessScopeType.NONE.value:
            query = query.outerjoin(StaffAccessScope, StaffAccessScope.user_id == User.id).filter(
                User.is_owner.is_(False),
                or_(StaffAccessScope.scope_type == AccessScopeType.NONE.value, StaffAccessScope.id.is_(None)),
            )
        else:
            query = query.join(StaffAccessScope, StaffAccessScope.user_id == User.id).filter(
                User.is_owner.is_(False),
                StaffAccessScope.scope_type == clean_scope,
            )

    filtered_total = int(query.count() or 0)
    total_pages = max(1, (filtered_total + safe_per_page - 1) // safe_per_page)
    safe_page = min(safe_page, total_pages)

    users = (
        query.order_by(User.is_owner.desc(), User.is_active.desc(), User.full_name.asc())
        .offset((safe_page - 1) * safe_per_page)
        .limit(safe_per_page)
        .all()
    )
    user_ids = [u.id for u in users]

    roles_by_user: Dict[uuid.UUID, List[Role]] = {}
    scopes_by_user: Dict[uuid.UUID, StaffAccessScope] = {}
    student_counts: Dict[uuid.UUID, int] = {}
    last_login_by_user: Dict[uuid.UUID, Any] = {}
    last_seen_by_user: Dict[uuid.UUID, Any] = {}
    active_sess_counts: Dict[uuid.UUID, int] = {}
    online_ids: Set[uuid.UUID] = set()

    if user_ids:
        for uid, role in (
            db.query(StaffUserRole.user_id, Role)
            .join(Role, Role.id == StaffUserRole.role_id)
            .filter(StaffUserRole.user_id.in_(user_ids))
            .order_by(Role.is_owner_role.desc(), Role.name.asc())
            .all()
        ):
            roles_by_user.setdefault(uid, []).append(role)

        for sc in db.query(StaffAccessScope).filter(StaffAccessScope.user_id.in_(user_ids)).all():
            scopes_by_user[sc.user_id] = sc

        for uid, cnt in (
            db.query(StaffStudentAssignment.staff_user_id, func.count(StaffStudentAssignment.id))
            .filter(StaffStudentAssignment.staff_user_id.in_(user_ids))
            .group_by(StaffStudentAssignment.staff_user_id)
            .all()
        ):
            student_counts[uid] = int(cnt or 0)

        for uid, max_created, max_seen in (
            db.query(
                UserSession.user_id,
                func.max(UserSession.created_at),
                func.max(UserSession.last_seen_at),
            )
            .filter(UserSession.user_id.in_(user_ids))
            .group_by(UserSession.user_id)
            .all()
        ):
            last_login_by_user[uid] = max_created
            last_seen_by_user[uid] = max_seen

        from app.core.timezone import now_utc
        cur_now = now_utc()
        for uid, cnt in (
            db.query(UserSession.user_id, func.count(UserSession.id))
            .filter(
                UserSession.user_id.in_(user_ids),
                UserSession.is_revoked.is_(False),
                UserSession.expires_at > cur_now,
            )
            .group_by(UserSession.user_id)
            .all()
        ):
            active_sess_counts[uid] = int(cnt or 0)

        online_ids = get_online_user_ids(db, user_ids)

    items = []
    for u in users:
        sc = scopes_by_user.get(u.id)
        scope_type = AccessScopeType.ALL.value if u.is_owner else (sc.scope_type if sc else AccessScopeType.NONE.value)
        items.append(
            {
                "user": u,
                "roles": roles_by_user.get(u.id, []),
                "scope_type": scope_type,
                "allowed_grades": sc.allowed_grades if sc else None,
                "assigned_students_count": student_counts.get(u.id, 0),
                "last_login_at": last_login_by_user.get(u.id),
                "last_seen_at": last_seen_by_user.get(u.id),
                "active_sessions_count": active_sess_counts.get(u.id, 0),
                "is_online": u.id in online_ids,
            }
        )

    return {
        "items": items,
        "total": filtered_total,
        "page": safe_page,
        "per_page": safe_per_page,
        "total_pages": total_pages,
        "kpis": {
            "total_staff": total_staff,
            "active_count": active_count,
            "suspended_count": suspended_count,
            "custom_roles_count": custom_roles_count,
        },
    }


def list_staff_activity(
    db: Session,
    staff_user_id: uuid.UUID,
    *,
    limit: int = 50,
) -> List[Dict[str, Any]]:
    """Return enriched audit history entries where staff member is actor or target."""
    logs = (
        db.query(RbacAuditLog)
        .filter(
            or_(
                RbacAuditLog.actor_id == staff_user_id,
                RbacAuditLog.target_user_id == staff_user_id,
            )
        )
        .order_by(RbacAuditLog.created_at.desc())
        .limit(max(1, min(int(limit or 50), 200)))
        .all()
    )
    return enrich_audit_logs(db, logs)


def enrich_audit_logs(db: Session, logs: Sequence[RbacAuditLog]) -> List[Dict[str, Any]]:
    """Attach actor, target user, and target role display names without N+1 queries."""
    user_ids: Set[uuid.UUID] = set()
    role_ids: Set[uuid.UUID] = set()
    for entry in logs:
        if entry.actor_id:
            user_ids.add(entry.actor_id)
        if entry.target_user_id:
            user_ids.add(entry.target_user_id)
        if entry.target_role_id:
            role_ids.add(entry.target_role_id)

    users_map: Dict[uuid.UUID, User] = {}
    if user_ids:
        users_map = {u.id: u for u in db.query(User).filter(User.id.in_(list(user_ids))).all()}
    roles_map: Dict[uuid.UUID, Role] = {}
    if role_ids:
        roles_map = {r.id: r for r in db.query(Role).filter(Role.id.in_(list(role_ids))).all()}

    return [
        {
            "entry": entry,
            "actor": users_map.get(entry.actor_id) if entry.actor_id else None,
            "target_user": users_map.get(entry.target_user_id) if entry.target_user_id else None,
            "target_role": roles_map.get(entry.target_role_id) if entry.target_role_id else None,
        }
        for entry in logs
    ]


def list_rbac_audit_logs(
    db: Session,
    *,
    action: Optional[str] = None,
    actor_id: Optional[uuid.UUID] = None,
    target_user_id: Optional[uuid.UUID] = None,
    limit: int = 100,
    offset: int = 0,
) -> List[RbacAuditLog]:
    """Query RBAC audit logs newest first."""
    safe_limit = max(1, min(int(limit or 100), 500))
    safe_offset = max(0, int(offset or 0))
    query = db.query(RbacAuditLog)
    if action and action.strip():
        query = query.filter(RbacAuditLog.action == action.strip())
    if actor_id is not None:
        query = query.filter(RbacAuditLog.actor_id == actor_id)
    if target_user_id is not None:
        query = query.filter(RbacAuditLog.target_user_id == target_user_id)
    return (
        query.order_by(RbacAuditLog.created_at.desc())
        .offset(safe_offset)
        .limit(safe_limit)
        .all()
    )

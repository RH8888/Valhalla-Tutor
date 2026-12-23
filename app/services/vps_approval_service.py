"""Independent VPS approval workflow service for privileged staff administration.

Security model:
    - The web application ONLY holds the Ed25519 public key (never the private key).
    - Every privileged operation creates a short-lived, single-use pending request
      bound to a canonical SHA-256 digest of the exact operation payload and a
      256-bit random nonce.
    - Plaintext passwords are never stored, logged, or returned. Password-bearing
      operations validate and Argon2id-hash the password at request time and omit
      the hash from ``summary_json``, audit logs, API responses, and inspection views.
    - Only ``execute_vps_approval_decision()`` constructs ``VerifiedVpsApproval``
      after strict Ed25519 signature verification against the host-only private key.
"""
from __future__ import annotations

import hmac
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.core.config import settings
from app.core.security import hash_password, verify_password
from app.core.timezone import now_utc
from app.core.vps_crypto import (
    KEY_PREFIX,
    build_approval_signing_message,
    compute_payload_sha256,
    generate_nonce,
    generate_request_code,
    verify_ed25519,
)
from app.models.rbac import (
    AccessScopeType,
    ApprovalOperationType,
    ApprovalRequestStatus,
    RbacAuditLog,
    Role,
    StaffAccessScope,
    StaffApprovalRequest,
    StaffUserRole,
)
from app.models.user import User, UserRole
from app.services.user_service import validate_password_strength

_logger = logging.getLogger(__name__)

_SCOPE_RANK = {
    AccessScopeType.NONE.value: 0,
    AccessScopeType.ASSIGNED.value: 1,
    AccessScopeType.FILTERED.value: 2,
    AccessScopeType.ALL.value: 3,
}

_SENSITIVE_PAYLOAD_KEYS = {"hashed_password", "password", "current_password", "new_password"}


# ---------------------------------------------------------------------------
# Exceptions & Verified Token
# ---------------------------------------------------------------------------

class VpsApprovalError(Exception):
    """Base error for VPS approval workflow failures."""


class VpsApprovalRequiredError(PermissionError, VpsApprovalError):
    """Raised when a privileged RBAC mutation is attempted without verified VPS approval."""


class VpsApprovalKeyNotConfiguredError(VpsApprovalError):
    """Raised when no Ed25519 public key is configured for verifying VPS approvals."""


class VpsApprovalExpiredError(VpsApprovalError):
    """Raised when attempting to approve or reject an expired request."""


class VpsApprovalVerificationError(VpsApprovalError):
    """Raised when Ed25519 signature, payload digest, or single-use checks fail."""


@dataclass(frozen=True)
class VerifiedVpsApproval:
    """Proof token constructed strictly after successful Ed25519 verification."""

    request_id: uuid.UUID
    operation_type: str
    payload_sha256: str
    signature: str
    decided_by: str


def require_verified_vps_approval(
    approval: Optional[VerifiedVpsApproval],
    expected_operation: str,
) -> VerifiedVpsApproval:
    """Fail-closed check enforced inside privileged `rbac_service` mutations."""
    if not isinstance(approval, VerifiedVpsApproval):
        raise VpsApprovalRequiredError(
            f"Independent VPS approval is required for operation '{expected_operation}'."
        )
    if approval.operation_type != expected_operation:
        raise VpsApprovalRequiredError(
            f"VPS approval is bound to '{approval.operation_type}', not '{expected_operation}'."
        )
    return approval


# ---------------------------------------------------------------------------
# Time, Key & Display Helpers
# ---------------------------------------------------------------------------

def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _expires_at_epoch(dt: datetime) -> int:
    return int(_as_utc(dt).timestamp())


def get_vps_approval_public_key() -> Optional[str]:
    """Load the configured Ed25519 public key (never any private key)."""
    inline = (settings.VPS_APPROVAL_PUBLIC_KEY or "").strip()
    if inline:
        return inline if inline.startswith(KEY_PREFIX) else f"{KEY_PREFIX}{inline}"
    key_file = (settings.VPS_APPROVAL_PUBLIC_KEY_FILE or "").strip()
    if key_file:
        path = Path(key_file)
        if path.is_file():
            raw = path.read_text(encoding="utf-8").strip()
            if raw:
                return raw if raw.startswith(KEY_PREFIX) else f"{KEY_PREFIX}{raw}"
    return None


def is_vps_approval_configured() -> bool:
    return get_vps_approval_public_key() is not None


def _get_ttl_minutes() -> int:
    raw = int(getattr(settings, "VPS_APPROVAL_TTL_MINUTES", 15) or 15)
    return max(1, min(60, raw))


def format_ssh_approval_command(request_code: str) -> str:
    prefix = (getattr(settings, "VPS_APPROVAL_CLI_PREFIX", "") or "./scripts/manage.sh vps-approve").strip()
    return f"{prefix} {request_code}"


def _sanitize_for_display(data: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in data.items() if k not in _SENSITIVE_PAYLOAD_KEYS}


# ---------------------------------------------------------------------------
# Privilege-Increase Change Detectors (Fail-Closed)
# ---------------------------------------------------------------------------

def _normalize_str_set(values: Optional[Iterable[Any]]) -> Set[str]:
    if not values:
        return set()
    return {str(v).strip() for v in values if str(v).strip()}


def does_role_assignment_require_approval(
    db: Session,
    target: User,
    new_roles: Sequence[Role],
) -> Tuple[bool, Dict[str, Any]]:
    """Return True if assigning `new_roles` adds any role or effective permission."""
    from app.services.rbac_service import get_effective_permissions, get_user_roles

    old_roles = get_user_roles(db, target.id)
    old_role_ids = {r.id for r in old_roles}
    new_role_ids = {r.id for r in new_roles}

    old_perms = set(get_effective_permissions(db, target))
    new_perms = {rp.permission_key for r in new_roles for rp in r.role_permissions}

    added_roles = sorted(r.slug for r in new_roles if r.id not in old_role_ids)
    removed_roles = sorted(r.slug for r in old_roles if r.id not in new_role_ids)
    added_perms = sorted(new_perms - old_perms)
    removed_perms = sorted(old_perms - new_perms)

    requires = bool(added_roles or added_perms)
    return requires, {
        "previous_roles": sorted(r.slug for r in old_roles),
        "new_roles": sorted(r.slug for r in new_roles),
        "added_roles": added_roles,
        "removed_roles": removed_roles,
        "added_permissions": added_perms,
        "removed_permissions": removed_perms,
    }


def does_scope_change_require_approval(
    current_scope: Optional[StaffAccessScope],
    new_scope_type: str,
    new_grades: Optional[List[str]] = None,
    new_tracks: Optional[List[str]] = None,
) -> Tuple[bool, Dict[str, Any]]:
    """Return False ONLY if scope is unchanged or strictly narrowed (fail-closed)."""
    cur_type = (current_scope.scope_type if current_scope else AccessScopeType.NONE.value).lower()
    cur_grades = _normalize_str_set(current_scope.allowed_grades if current_scope else None)
    cur_tracks = _normalize_str_set(current_scope.allowed_track_ids if current_scope else None)

    nxt_type = (new_scope_type or AccessScopeType.NONE.value).lower()
    nxt_grades = _normalize_str_set(new_grades) if nxt_type == AccessScopeType.FILTERED.value else set()
    nxt_tracks = _normalize_str_set(new_tracks) if nxt_type == AccessScopeType.FILTERED.value else set()

    is_narrowing_or_same = False
    if cur_type == AccessScopeType.ALL.value:
        is_narrowing_or_same = True
    elif nxt_type == AccessScopeType.NONE.value:
        is_narrowing_or_same = True
    elif cur_type == nxt_type:
        if cur_type == AccessScopeType.FILTERED.value:
            is_narrowing_or_same = nxt_grades.issubset(cur_grades) and nxt_tracks.issubset(cur_tracks)
        else:
            is_narrowing_or_same = True
    # Any transition into ALL, or between ASSIGNED and FILTERED, or NONE -> anything else requires approval.

    return (not is_narrowing_or_same), {
        "previous_scope_type": cur_type,
        "previous_grades": sorted(cur_grades),
        "previous_track_ids": sorted(cur_tracks),
        "new_scope_type": nxt_type,
        "new_grades": sorted(nxt_grades),
        "new_track_ids": sorted(nxt_tracks),
    }


def does_student_assignment_require_approval(
    current_student_ids: Set[uuid.UUID],
    new_student_ids: Iterable[uuid.UUID],
) -> Tuple[bool, Dict[str, Any]]:
    """Return True if any new student is being added to the staff member's assignments."""
    new_set = set(new_student_ids)
    added = sorted(str(sid) for sid in (new_set - current_student_ids))
    removed = sorted(str(sid) for sid in (current_student_ids - new_set))
    return bool(added), {
        "previous_count": len(current_student_ids),
        "new_count": len(new_set),
        "added_student_ids": added,
        "removed_student_ids": removed,
    }


def does_role_edit_require_approval(
    db: Session,
    role: Role,
    new_permission_keys: Optional[Iterable[str]],
    new_default_scope_type: Optional[str],
) -> Tuple[bool, Dict[str, Any]]:
    """Return True if editing a shared role in active use increases its permissions or scope."""
    assigned_count = int(
        db.query(func.count(StaffUserRole.user_id))
        .join(User, User.id == StaffUserRole.user_id)
        .filter(StaffUserRole.role_id == role.id)
        .scalar()
        or 0
    )
    existing_perms = {rp.permission_key for rp in role.role_permissions}
    added_perms: List[str] = []
    removed_perms: List[str] = []
    if new_permission_keys is not None:
        new_set = {str(k).strip() for k in new_permission_keys if str(k).strip()}
        added_perms = sorted(new_set - existing_perms)
        removed_perms = sorted(existing_perms - new_set)

    scope_expanded = False
    if new_default_scope_type is not None:
        cur_rank = _SCOPE_RANK.get(role.default_scope_type, 0)
        new_rank = _SCOPE_RANK.get(new_default_scope_type.strip().lower(), 0)
        scope_expanded = new_rank > cur_rank

    requires = assigned_count > 0 and (bool(added_perms) or scope_expanded)
    return requires, {
        "role_slug": role.slug,
        "role_name": role.name,
        "assigned_staff_count": assigned_count,
        "added_permissions": added_perms,
        "removed_permissions": removed_perms,
        "previous_default_scope": role.default_scope_type,
        "new_default_scope": (new_default_scope_type or role.default_scope_type).strip().lower(),
        "scope_expanded": scope_expanded,
    }


# ---------------------------------------------------------------------------
# Internal Request Builder
# ---------------------------------------------------------------------------

def _create_request_record(
    db: Session,
    *,
    operation_type: ApprovalOperationType,
    requester: User,
    target_user_id: Optional[uuid.UUID] = None,
    target_role_id: Optional[uuid.UUID] = None,
    target_label: str,
    payload: Dict[str, Any],
    summary: Dict[str, Any],
    ip_address: Optional[str] = None,
    ttl_minutes: Optional[int] = None,
    _commit: bool = True,
) -> StaffApprovalRequest:
    from app.services.rbac_service import log_rbac_audit

    if not is_vps_approval_configured():
        # Still allow creating? No, fail closed unless key configured so requests can actually be verified!
        raise VpsApprovalKeyNotConfiguredError(
            "VPS approval public key is not configured. Set VPS_APPROVAL_PUBLIC_KEY on the server."
        )

    effective_ttl = max(1, min(60, int(ttl_minutes))) if ttl_minutes is not None else _get_ttl_minutes()
    created_at = now_utc()
    # Truncate microseconds to match integer-epoch signing cleanly across SQLite/Postgres
    expires_at = (created_at + timedelta(minutes=effective_ttl)).replace(microsecond=0)

    # Guarantee unique short code
    code = generate_request_code()
    for _ in range(10):
        if not db.query(StaffApprovalRequest.id).filter(StaffApprovalRequest.request_code == code).first():
            break
        code = generate_request_code()

    op_val = operation_type.value
    payload_sha = compute_payload_sha256(op_val, payload)
    safe_summary = _sanitize_for_display(summary)

    req = StaffApprovalRequest(
        request_code=code,
        operation_type=op_val,
        status=ApprovalRequestStatus.PENDING.value,
        requester_id=requester.id,
        target_user_id=target_user_id,
        target_role_id=target_role_id,
        target_label=target_label[:200],
        payload_json=payload,
        payload_sha256=payload_sha,
        summary_json=safe_summary,
        nonce=generate_nonce(),
        requester_ip=(ip_address[:64] if ip_address else None),
        expires_at=expires_at,
    )
    db.add(req)
    db.flush()

    log_rbac_audit(
        db,
        action="VPS_APPROVAL_REQUESTED",
        actor_id=requester.id,
        target_user_id=target_user_id,
        target_role_id=target_role_id,
        details={
            "request_id": str(req.id),
            "request_code": req.request_code,
            "operation_type": req.operation_type,
            "target_label": req.target_label,
            "payload_sha256": req.payload_sha256,
            "expires_at": _as_utc(req.expires_at).isoformat(),
        },
        ip_address=ip_address,
    )
    if _commit:
        db.commit()
        db.refresh(req)
    return req


# ---------------------------------------------------------------------------
# Request Creators (All 10 Gated Operations)
# ---------------------------------------------------------------------------

def request_create_staff_approval(
    db: Session,
    actor: User,
    *,
    username: str,
    full_name: str,
    password: str,
    email: Optional[str] = None,
    timezone_name: str = "Asia/Tehran",
    role_ids: Iterable[uuid.UUID] = (),
    scope_type: Optional[str] = None,
    allowed_grades: Optional[List[str]] = None,
    allowed_track_ids: Optional[List[str]] = None,
    student_ids: Optional[Iterable[uuid.UUID]] = None,
    teacher_config: Optional[Dict[str, Any]] = None,
    ip_address: Optional[str] = None,
) -> StaffApprovalRequest:
    from app.services.rbac_service import (
        RbacValidationError,
        _assert_can_grant_scope,
        _pick_default_scope_for_roles,
        _resolve_assignable_roles,
        _validate_student_ids_for_actor,
    )

    validate_password_strength(password)
    clean_username = (username or "").strip().lower()
    clean_email = email.strip().lower() if email and email.strip() else None
    clean_name = (full_name or "").strip()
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
    validated_sids = _validate_student_ids_for_actor(db, actor, student_ids)
    effective_perms = sorted({rp.permission_key for r in roles for rp in r.role_permissions})

    normalized_teacher_cfg: Optional[Dict[str, Any]] = None
    teacher_summary_extra: Dict[str, Any] = {}
    if teacher_config is not None:
        from app.services.teacher_service import validate_and_normalize_teacher_config

        normalized_teacher_cfg, teacher_summary_extra = validate_and_normalize_teacher_config(
            db, teacher_config
        )

    payload = {
        "username": clean_username,
        "full_name": clean_name,
        "email": clean_email,
        "timezone": (timezone_name or "Asia/Tehran").strip()[:50] or "Asia/Tehran",
        "hashed_password": hash_password(password),
        "role_ids": sorted(str(r.id) for r in roles),
        "scope_type": clean_scope,
        "allowed_grades": sorted(norm_grades) if norm_grades else [],
        "allowed_track_ids": sorted(norm_tracks) if norm_tracks else [],
        "student_ids": sorted(str(s) for s in validated_sids),
    }
    if normalized_teacher_cfg is not None:
        payload["teacher_config"] = normalized_teacher_cfg
    summary = {
        "username": clean_username,
        "full_name": clean_name,
        "email": clean_email,
        "timezone": payload["timezone"],
        "roles": [{"id": str(r.id), "slug": r.slug, "name": r.name} for r in roles],
        "effective_permissions": effective_perms,
        "added_permissions": effective_perms,
        "scope_type": clean_scope,
        "allowed_grades": payload["allowed_grades"],
        "allowed_track_ids": payload["allowed_track_ids"],
        "assigned_student_count": len(validated_sids),
        **teacher_summary_extra,
    }
    return _create_request_record(
        db,
        operation_type=ApprovalOperationType.CREATE_STAFF,
        requester=actor,
        target_label=f"{clean_name} (@{clean_username})",
        payload=payload,
        summary=summary,
        ip_address=ip_address,
    )


def request_promote_student_approval(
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
) -> StaffApprovalRequest:
    from app.services.rbac_service import (
        RbacNotFoundError,
        RbacValidationError,
        _assert_can_grant_scope,
        _pick_default_scope_for_roles,
        _resolve_assignable_roles,
        _validate_student_ids_for_actor,
    )

    student = db.query(User).filter(User.id == student_id, User.role == UserRole.STUDENT).first()
    if student is None:
        raise RbacNotFoundError("Student account not found.")
    if not actor.is_owner:
        # Must hold staff.create to promote anyone to staff
        from app.services.rbac_service import PrivilegeEscalationError, user_has_permission
        if not user_has_permission(db, actor, "staff.create"):
            raise PrivilegeEscalationError("Permission 'staff.create' is required to promote a student to staff.")

    roles = _resolve_assignable_roles(db, actor, role_ids, ip_address=ip_address)
    requested_scope = scope_type if scope_type is not None else _pick_default_scope_for_roles(roles)
    clean_scope, norm_grades, norm_tracks = _assert_can_grant_scope(
        db, actor, requested_scope, allowed_grades, allowed_track_ids, ip_address=ip_address
    )
    validated_sids = _validate_student_ids_for_actor(db, actor, student_ids)
    effective_perms = sorted({rp.permission_key for r in roles for rp in r.role_permissions})

    payload = {
        "student_id": str(student.id),
        "username": student.username,
        "role_ids": sorted(str(r.id) for r in roles),
        "scope_type": clean_scope,
        "allowed_grades": sorted(norm_grades) if norm_grades else [],
        "allowed_track_ids": sorted(norm_tracks) if norm_tracks else [],
        "student_ids": sorted(str(s) for s in validated_sids),
    }
    summary = {
        "student_id": str(student.id),
        "username": student.username,
        "full_name": student.full_name,
        "roles": [{"id": str(r.id), "slug": r.slug, "name": r.name} for r in roles],
        "effective_permissions": effective_perms,
        "added_permissions": effective_perms,
        "scope_type": clean_scope,
        "allowed_grades": payload["allowed_grades"],
        "allowed_track_ids": payload["allowed_track_ids"],
        "assigned_student_count": len(validated_sids),
    }
    return _create_request_record(
        db,
        operation_type=ApprovalOperationType.PROMOTE_STUDENT,
        requester=actor,
        target_user_id=student.id,
        target_label=f"{student.full_name} (@{student.username})",
        payload=payload,
        summary=summary,
        ip_address=ip_address,
    )


def request_reactivate_staff_approval(
    db: Session,
    actor: User,
    target_user_id: uuid.UUID,
    *,
    ip_address: Optional[str] = None,
) -> StaffApprovalRequest:
    from app.services.rbac_service import (
        RbacNotFoundError,
        RbacValidationError,
        _assert_can_manage_target_staff,
        get_effective_permissions,
        get_staff_user_by_id,
        get_user_roles,
    )

    target = get_staff_user_by_id(db, target_user_id)
    if target is None:
        raise RbacNotFoundError("Staff account not found.")
    _assert_can_manage_target_staff(db, actor, target, action="reactivate_staff", ip_address=ip_address)
    if target.is_active:
        raise RbacValidationError("Staff account is already active.")

    roles = get_user_roles(db, target.id)
    perms = sorted(get_effective_permissions(db, target))
    payload = {"target_user_id": str(target.id), "username": target.username}
    summary = {
        "username": target.username,
        "full_name": target.full_name,
        "roles": [{"id": str(r.id), "slug": r.slug, "name": r.name} for r in roles],
        "effective_permissions": perms,
    }
    return _create_request_record(
        db,
        operation_type=ApprovalOperationType.REACTIVATE_STAFF,
        requester=actor,
        target_user_id=target.id,
        target_label=f"{target.full_name} (@{target.username})",
        payload=payload,
        summary=summary,
        ip_address=ip_address,
    )


def request_assign_staff_roles_approval(
    db: Session,
    actor: User,
    target_user_id: uuid.UUID,
    *,
    role_ids: Iterable[uuid.UUID],
    ip_address: Optional[str] = None,
) -> StaffApprovalRequest:
    from app.services.rbac_service import (
        RbacNotFoundError,
        _assert_can_manage_target_staff,
        _resolve_assignable_roles,
        get_staff_user_by_id,
    )

    target = get_staff_user_by_id(db, target_user_id)
    if target is None:
        raise RbacNotFoundError("Staff account not found.")
    _assert_can_manage_target_staff(db, actor, target, action="assign_staff_roles", ip_address=ip_address)
    new_roles = _resolve_assignable_roles(db, actor, role_ids, target_user_id=target.id, ip_address=ip_address)
    _, diff = does_role_assignment_require_approval(db, target, new_roles)

    effective_perms = sorted({rp.permission_key for r in new_roles for rp in r.role_permissions})
    payload = {
        "target_user_id": str(target.id),
        "username": target.username,
        "role_ids": sorted(str(r.id) for r in new_roles),
    }
    summary = {
        "username": target.username,
        "full_name": target.full_name,
        "roles": [{"id": str(r.id), "slug": r.slug, "name": r.name} for r in new_roles],
        "effective_permissions": effective_perms,
        **diff,
    }
    return _create_request_record(
        db,
        operation_type=ApprovalOperationType.ASSIGN_STAFF_ROLES,
        requester=actor,
        target_user_id=target.id,
        target_label=f"{target.full_name} (@{target.username})",
        payload=payload,
        summary=summary,
        ip_address=ip_address,
    )


def request_expand_staff_scope_approval(
    db: Session,
    actor: User,
    target_user_id: uuid.UUID,
    *,
    scope_type: str,
    allowed_grades: Optional[List[str]] = None,
    allowed_track_ids: Optional[List[str]] = None,
    ip_address: Optional[str] = None,
) -> StaffApprovalRequest:
    from app.services.rbac_service import (
        RbacNotFoundError,
        _assert_can_grant_scope,
        _assert_can_manage_target_staff,
        get_staff_access_scope,
        get_staff_user_by_id,
    )

    target = get_staff_user_by_id(db, target_user_id)
    if target is None:
        raise RbacNotFoundError("Staff account not found.")
    _assert_can_manage_target_staff(db, actor, target, action="set_staff_access_scope", ip_address=ip_address)
    clean_scope, norm_grades, norm_tracks = _assert_can_grant_scope(
        db, actor, scope_type, allowed_grades, allowed_track_ids,
        target_user_id=target.id, ip_address=ip_address,
    )
    current_scope = get_staff_access_scope(db, target)
    _, diff = does_scope_change_require_approval(current_scope, clean_scope, norm_grades, norm_tracks)

    payload = {
        "target_user_id": str(target.id),
        "username": target.username,
        "scope_type": clean_scope,
        "allowed_grades": sorted(norm_grades) if norm_grades else [],
        "allowed_track_ids": sorted(norm_tracks) if norm_tracks else [],
    }
    summary = {
        "username": target.username,
        "full_name": target.full_name,
        "scope_type": clean_scope,
        "allowed_grades": payload["allowed_grades"],
        "allowed_track_ids": payload["allowed_track_ids"],
        **diff,
    }
    return _create_request_record(
        db,
        operation_type=ApprovalOperationType.EXPAND_STAFF_SCOPE,
        requester=actor,
        target_user_id=target.id,
        target_label=f"{target.full_name} (@{target.username})",
        payload=payload,
        summary=summary,
        ip_address=ip_address,
    )


def request_expand_staff_students_approval(
    db: Session,
    actor: User,
    target_user_id: uuid.UUID,
    *,
    student_ids: Iterable[uuid.UUID],
    relationship_type: str = "advisor",
    ip_address: Optional[str] = None,
) -> StaffApprovalRequest:
    from app.services.rbac_service import (
        OwnerProtectionError,
        PrivilegeEscalationError,
        RbacNotFoundError,
        _validate_student_ids_for_actor,
        get_assigned_student_ids,
        get_staff_user_by_id,
    )

    target = get_staff_user_by_id(db, target_user_id)
    if target is None:
        raise RbacNotFoundError("Staff account not found.")
    if target.id == actor.id and not actor.is_owner:
        raise PrivilegeEscalationError("Staff members cannot modify their own student assignments.")
    if not actor.is_owner and target.is_owner:
        raise OwnerProtectionError("Only the Owner can modify Owner student assignments.")

    validated_sids = _validate_student_ids_for_actor(db, actor, student_ids)
    current_ids = get_assigned_student_ids(db, target.id)
    _, diff = does_student_assignment_require_approval(current_ids, validated_sids)
    clean_rel = (relationship_type or "advisor").strip()[:30] or "advisor"

    added_uuids = [uuid.UUID(s) for s in diff["added_student_ids"]]
    added_names = [
        f"{u.full_name} (@{u.username})"
        for u in db.query(User).filter(User.id.in_(added_uuids)).all()
    ] if added_uuids else []

    payload = {
        "target_user_id": str(target.id),
        "username": target.username,
        "student_ids": sorted(str(s) for s in validated_sids),
        "previous_ids": sorted(str(s) for s in current_ids),
        "relationship_type": clean_rel,
    }
    summary = {
        "username": target.username,
        "full_name": target.full_name,
        "relationship_type": clean_rel,
        "added_students": added_names,
        **diff,
    }
    return _create_request_record(
        db,
        operation_type=ApprovalOperationType.EXPAND_STAFF_STUDENTS,
        requester=actor,
        target_user_id=target.id,
        target_label=f"{target.full_name} (@{target.username})",
        payload=payload,
        summary=summary,
        ip_address=ip_address,
    )


def request_update_role_permissions_approval(
    db: Session,
    actor: User,
    role_id: uuid.UUID,
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
    permission_keys: Optional[Iterable[str]] = None,
    default_scope_type: Optional[str] = None,
    ip_address: Optional[str] = None,
) -> StaffApprovalRequest:
    from app.services.rbac_service import (
        RbacNotFoundError,
        RbacPermissionError,
        RbacValidationError,
        _assert_can_grant_permissions,
        _validate_scope_type,
        get_role_by_id,
    )

    role = get_role_by_id(db, role_id)
    if role is None:
        raise RbacNotFoundError("Role not found.")
    if role.is_system or role.is_owner_role:
        raise RbacPermissionError("Built-in system roles cannot be modified directly.")

    existing_keys = {rp.permission_key for rp in role.role_permissions}
    _assert_can_grant_permissions(db, actor, existing_keys, target_role_id=role.id, ip_address=ip_address)

    clean_name = None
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

    clean_scope = _validate_scope_type(default_scope_type) if default_scope_type is not None else None
    clean_perms = (
        _assert_can_grant_permissions(db, actor, permission_keys, target_role_id=role.id, ip_address=ip_address)
        if permission_keys is not None
        else None
    )
    _, diff = does_role_edit_require_approval(db, role, clean_perms, clean_scope)

    payload = {
        "role_id": str(role.id),
        "name": clean_name,
        "description": description.strip()[:500] if description is not None else None,
        "default_scope_type": clean_scope,
        "permission_keys": sorted(clean_perms) if clean_perms is not None else None,
    }
    summary = {
        "role_name": clean_name or role.name,
        "role_slug": role.slug,
        "effective_permissions": sorted(clean_perms) if clean_perms is not None else sorted(existing_keys),
        **diff,
    }
    return _create_request_record(
        db,
        operation_type=ApprovalOperationType.UPDATE_ROLE_PERMISSIONS,
        requester=actor,
        target_role_id=role.id,
        target_label=f"{role.name} ({role.slug})",
        payload=payload,
        summary=summary,
        ip_address=ip_address,
    )


def request_reset_staff_password_approval(
    db: Session,
    actor: User,
    target_user_id: uuid.UUID,
    *,
    new_password: str,
    confirm_password: Optional[str] = None,
    ip_address: Optional[str] = None,
) -> StaffApprovalRequest:
    from app.services.rbac_service import (
        RbacNotFoundError,
        RbacValidationError,
        _assert_can_manage_target_staff,
        get_staff_user_by_id,
    )

    target = get_staff_user_by_id(db, target_user_id)
    if target is None:
        raise RbacNotFoundError("Staff account not found.")
    _assert_can_manage_target_staff(db, actor, target, action="reset_staff_password", ip_address=ip_address)

    validate_password_strength(new_password)
    if confirm_password is not None and new_password != confirm_password:
        raise RbacValidationError("Password and confirmation do not match.")

    payload = {
        "target_user_id": str(target.id),
        "username": target.username,
        "hashed_password": hash_password(new_password),
    }
    summary = {
        "username": target.username,
        "full_name": target.full_name,
        "action": "password_reset_and_revoke_sessions",
    }
    return _create_request_record(
        db,
        operation_type=ApprovalOperationType.RESET_STAFF_PASSWORD,
        requester=actor,
        target_user_id=target.id,
        target_label=f"{target.full_name} (@{target.username})",
        payload=payload,
        summary=summary,
        ip_address=ip_address,
    )


def request_reset_staff_2fa_approval(
    db: Session,
    actor: User,
    target_user_id: uuid.UUID,
    *,
    ip_address: Optional[str] = None,
) -> StaffApprovalRequest:
    from app.services.rbac_service import (
        RbacNotFoundError,
        _assert_can_manage_target_staff,
        get_staff_user_by_id,
    )

    target = get_staff_user_by_id(db, target_user_id)
    if target is None:
        raise RbacNotFoundError("Staff account not found.")
    _assert_can_manage_target_staff(db, actor, target, action="reset_staff_2fa", ip_address=ip_address)

    payload = {
        "target_user_id": str(target.id),
        "username": target.username,
    }
    summary = {
        "username": target.username,
        "full_name": target.full_name,
        "totp_enabled": bool(target.totp_enabled),
        "action": "two_factor_reset_and_revoke_sessions",
    }
    return _create_request_record(
        db,
        operation_type=ApprovalOperationType.RESET_STAFF_2FA,
        requester=actor,
        target_user_id=target.id,
        target_label=f"{target.full_name} (@{target.username})",
        payload=payload,
        summary=summary,
        ip_address=ip_address,
    )


def request_transfer_ownership_approval(
    db: Session,
    current_owner: User,
    new_owner_id: uuid.UUID,
    *,
    current_password: Optional[str] = None,
    ip_address: Optional[str] = None,
) -> StaffApprovalRequest:
    from app.services.rbac_service import (
        OwnerProtectionError,
        RbacNotFoundError,
        RbacValidationError,
        _persist_blocked_escalation_audit,
        get_staff_user_by_id,
    )

    if not current_owner.is_owner:
        _persist_blocked_escalation_audit(
            db,
            actor_id=current_owner.id,
            target_user_id=new_owner_id,
            reason="non_owner_ownership_transfer_attempt",
            ip_address=ip_address,
        )
        raise OwnerProtectionError("Only the current Owner can transfer ownership.")

    if not current_password or not verify_password(current_password, current_owner.hashed_password):
        raise RbacValidationError("Current Owner password confirmation is invalid.")

    target = get_staff_user_by_id(db, new_owner_id)
    if target is None:
        raise RbacNotFoundError("Target staff account not found.")
    if target.id == current_owner.id:
        raise RbacValidationError("You are already the Owner.")
    if not target.is_active:
        raise RbacValidationError("Cannot transfer ownership to a suspended account.")

    payload = {
        "previous_owner_id": str(current_owner.id),
        "new_owner_id": str(target.id),
        "new_owner_username": target.username,
    }
    summary = {
        "previous_owner_username": current_owner.username,
        "new_owner_username": target.username,
        "new_owner_full_name": target.full_name,
        "username": target.username,
        "full_name": target.full_name,
    }
    return _create_request_record(
        db,
        operation_type=ApprovalOperationType.TRANSFER_OWNERSHIP,
        requester=current_owner,
        target_user_id=target.id,
        target_label=f"{target.full_name} (@{target.username})",
        payload=payload,
        summary=summary,
        ip_address=ip_address,
    )


# ---------------------------------------------------------------------------
# Lifecycle, Inspection & Verified VPS Execution
# ---------------------------------------------------------------------------

def expire_stale_approval_requests(db: Session, *, commit: bool = True) -> int:
    """Mark overdue pending requests as expired and audit each transition."""
    from app.services.rbac_service import log_rbac_audit

    cur_now = now_utc()
    pending = (
        db.query(StaffApprovalRequest)
        .filter(StaffApprovalRequest.status == ApprovalRequestStatus.PENDING.value)
        .all()
    )
    expired_count = 0
    for req in pending:
        if _as_utc(req.expires_at) <= cur_now:
            req.status = ApprovalRequestStatus.EXPIRED.value
            log_rbac_audit(
                db,
                action="VPS_APPROVAL_EXPIRED",
                actor_id=None,
                target_user_id=req.target_user_id,
                target_role_id=req.target_role_id,
                details={
                    "request_id": str(req.id),
                    "request_code": req.request_code,
                    "operation_type": req.operation_type,
                },
            )
            expired_count += 1
    if expired_count > 0:
        if commit:
            db.commit()
        else:
            db.flush()
    return expired_count


def get_approval_request_by_id_or_code(
    db: Session,
    code_or_id: str,
) -> Optional[StaffApprovalRequest]:
    raw = (code_or_id or "").strip()
    if not raw:
        return None
    try:
        uid = uuid.UUID(raw)
        found = db.query(StaffApprovalRequest).filter(StaffApprovalRequest.id == uid).first()
        if found is not None:
            return found
    except ValueError:
        pass
    return (
        db.query(StaffApprovalRequest)
        .filter(func.upper(StaffApprovalRequest.request_code) == raw.upper())
        .first()
    )


def count_pending_approvals(db: Session) -> int:
    expire_stale_approval_requests(db, commit=True)
    return int(
        db.query(func.count(StaffApprovalRequest.id))
        .filter(StaffApprovalRequest.status == ApprovalRequestStatus.PENDING.value)
        .scalar()
        or 0
    )


def list_approval_requests(
    db: Session,
    *,
    status_filter: str = "pending",
    requester_id: Optional[uuid.UUID] = None,
    page: int = 1,
    per_page: int = 20,
) -> Dict[str, Any]:
    """Return paginated approval requests enriched with requester/target info and status counts."""
    expire_stale_approval_requests(db, commit=True)

    counts_raw = (
        db.query(StaffApprovalRequest.status, func.count(StaffApprovalRequest.id))
        .group_by(StaffApprovalRequest.status)
        .all()
    )
    counts = {s.value: 0 for s in ApprovalRequestStatus}
    for st, cnt in counts_raw:
        counts[st] = int(cnt or 0)
    counts["all"] = sum(v for k, v in counts.items() if k != "all")

    query = db.query(StaffApprovalRequest)
    clean_status = (status_filter or "pending").strip().lower()
    if clean_status != "all" and clean_status in counts:
        query = query.filter(StaffApprovalRequest.status == clean_status)
    if requester_id is not None:
        query = query.filter(StaffApprovalRequest.requester_id == requester_id)

    total = int(query.count() or 0)
    safe_per_page = max(5, min(100, int(per_page or 20)))
    total_pages = max(1, (total + safe_per_page - 1) // safe_per_page)
    safe_page = max(1, min(int(page or 1), total_pages))

    rows = (
        query.order_by(StaffApprovalRequest.created_at.desc())
        .offset((safe_page - 1) * safe_per_page)
        .limit(safe_per_page)
        .all()
    )

    user_ids: Set[uuid.UUID] = set()
    for r in rows:
        if r.requester_id:
            user_ids.add(r.requester_id)
        if r.target_user_id:
            user_ids.add(r.target_user_id)
    users_map: Dict[uuid.UUID, User] = {}
    if user_ids:
        users_map = {u.id: u for u in db.query(User).filter(User.id.in_(list(user_ids))).all()}

    items = [
        {
            "request": r,
            "requester": users_map.get(r.requester_id) if r.requester_id else None,
            "target_user": users_map.get(r.target_user_id) if r.target_user_id else None,
            "ssh_command": format_ssh_approval_command(r.request_code),
            "expires_at_iso": _as_utc(r.expires_at).isoformat(),
            "expires_at_epoch": _expires_at_epoch(r.expires_at),
        }
        for r in rows
    ]
    return {
        "items": items,
        "counts": counts,
        "total": total,
        "page": safe_page,
        "per_page": safe_per_page,
        "total_pages": total_pages,
        "status_filter": clean_status,
    }


def cancel_approval_request(
    db: Session,
    actor: User,
    request_id: uuid.UUID,
    *,
    reason: Optional[str] = None,
    ip_address: Optional[str] = None,
) -> StaffApprovalRequest:
    """Allow the requester or the Owner to cancel a pending VPS approval request."""
    from app.services.rbac_service import RbacNotFoundError, RbacPermissionError, RbacValidationError, log_rbac_audit

    expire_stale_approval_requests(db, commit=True)
    req = db.query(StaffApprovalRequest).filter(StaffApprovalRequest.id == request_id).first()
    if req is None:
        raise RbacNotFoundError("Approval request not found.")
    if not actor.is_owner and req.requester_id != actor.id:
        raise RbacPermissionError("Only the requester or the Owner can cancel this approval request.")
    if req.status != ApprovalRequestStatus.PENDING.value:
        raise RbacValidationError(f"Only pending requests can be cancelled (current status: {req.status}).")

    req.status = ApprovalRequestStatus.CANCELLED.value
    req.decided_at = now_utc()
    req.decided_by = f"web:{actor.username}"
    req.decision_reason = (reason or "").strip()[:500] or None

    log_rbac_audit(
        db,
        action="VPS_APPROVAL_CANCELLED",
        actor_id=actor.id,
        target_user_id=req.target_user_id,
        target_role_id=req.target_role_id,
        details={
            "request_id": str(req.id),
            "request_code": req.request_code,
            "operation_type": req.operation_type,
            "reason": req.decision_reason,
        },
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(req)
    return req


def inspect_approval_request_for_vps(db: Session, code_or_id: str) -> Dict[str, Any]:
    """Return display-safe request details and canonical signing envelope for VPS SSH review."""
    from app.services.rbac_service import RbacNotFoundError

    expire_stale_approval_requests(db, commit=True)
    req = get_approval_request_by_id_or_code(db, code_or_id)
    if req is None:
        raise RbacNotFoundError(f"Approval request '{code_or_id}' not found.")

    recomputed = compute_payload_sha256(req.operation_type, req.payload_json)
    integrity_ok = hmac.compare_digest(recomputed, req.payload_sha256)

    requester = db.query(User).filter(User.id == req.requester_id).first() if req.requester_id else None
    return {
        "id": str(req.id),
        "request_code": req.request_code,
        "operation_type": req.operation_type,
        "status": req.status,
        "requester_username": requester.username if requester else None,
        "requester_full_name": requester.full_name if requester else None,
        "requester_ip": req.requester_ip,
        "target_label": req.target_label,
        "summary": _sanitize_for_display(req.summary_json or {}),
        "payload_sha256": req.payload_sha256,
        "integrity_ok": integrity_ok,
        "nonce": req.nonce,
        "expires_at": _as_utc(req.expires_at).isoformat(),
        "expires_at_epoch": _expires_at_epoch(req.expires_at),
        "created_at": _as_utc(req.created_at).isoformat(),
    }


def _persist_failed_verification_audit(
    db: Session,
    *,
    req: StaffApprovalRequest,
    reason: str,
    decided_by: str,
) -> None:
    from app.services.rbac_service import log_rbac_audit

    try:
        log_rbac_audit(
            db,
            action="VPS_APPROVAL_FAILED_VERIFICATION",
            actor_id=None,
            target_user_id=req.target_user_id,
            target_role_id=req.target_role_id,
            details={
                "request_id": str(req.id),
                "request_code": req.request_code,
                "operation_type": req.operation_type,
                "reason": reason,
                "decided_by": decided_by[:120],
            },
            commit=True,
        )
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


def request_org_relationship_approval(
    db: Session,
    actor: User,
    *,
    relationship_id: uuid.UUID,
    proposed: Dict[str, Any],
    action: str,
    source_user: User,
    target_user: User,
    relationship_type: str,
    diff: Dict[str, Any],
    summary_extra: Optional[Dict[str, Any]] = None,
    ip_address: Optional[str] = None,
) -> StaffApprovalRequest:
    payload = {
        "relationship_id": str(relationship_id),
        "proposed": proposed,
        "action": action,
        "source_user_id": str(source_user.id),
        "target_user_id": str(target_user.id),
        "relationship_type": relationship_type,
    }
    summary = {
        "action": action,
        "source_name": source_user.full_name,
        "target_name": target_user.full_name,
        "relationship_type": relationship_type,
        **(summary_extra or {}),
        "proposed": proposed,
        **diff,
    }
    return _create_request_record(
        db,
        _commit=False,
        operation_type=ApprovalOperationType.APPROVE_ORG_RELATIONSHIP,
        requester=actor,
        target_user_id=target_user.id,
        target_label=f"{source_user.full_name} → {target_user.full_name} ({relationship_type})",
        payload=payload,
        summary=summary,
        ip_address=ip_address,
    )


def request_org_student_transfer_approval(
    db: Session,
    actor: User,
    *,
    from_advisor: User,
    to_advisor: User,
    student_ids: Sequence[uuid.UUID],
    ip_address: Optional[str] = None,
) -> StaffApprovalRequest:
    sid_strs = sorted(str(s) for s in student_ids)
    names = [
        u.full_name for u in db.query(User).filter(User.id.in_(list(student_ids))).all()
    ]
    payload = {
        "from_advisor_id": str(from_advisor.id),
        "to_advisor_id": str(to_advisor.id),
        "student_ids": sid_strs,
    }
    summary = {
        "from_advisor": from_advisor.full_name,
        "to_advisor": to_advisor.full_name,
        "student_count": len(sid_strs),
        "student_names": names[:25],
        "historical_ownership": "preserved_unchanged",
    }
    return _create_request_record(
        db,
        _commit=False,
        operation_type=ApprovalOperationType.TRANSFER_ORG_STUDENT,
        requester=actor,
        target_user_id=to_advisor.id,
        target_label=f"{len(sid_strs)} student(s): {from_advisor.full_name} → {to_advisor.full_name}",
        payload=payload,
        summary=summary,
        ip_address=ip_address,
    )


def execute_vps_approval_decision(
    db: Session,
    *,
    code_or_id: str,
    decision: str,
    signature_hex: str,
    decided_by: str = "ssh:vps",
    reason: Optional[str] = None,
) -> StaffApprovalRequest:
    """Verify an Ed25519 VPS signature and atomically reject or execute the bound operation."""
    from app.services.rbac_service import (
        RbacNotFoundError,
        assign_staff_roles,
        create_staff_user,
        log_rbac_audit,
        promote_student_to_staff,
        reset_staff_password,
        reset_staff_two_factor,
        set_staff_access_scope,
        set_staff_active_status,
        set_staff_student_assignments,
        transfer_ownership,
        update_custom_role,
    )

    clean_decision = (decision or "").strip().lower()
    if clean_decision not in ("approve", "reject"):
        raise VpsApprovalVerificationError("Decision must be 'approve' or 'reject'.")

    pub_key = get_vps_approval_public_key()
    if not pub_key:
        raise VpsApprovalKeyNotConfiguredError(
            "VPS_APPROVAL_PUBLIC_KEY is not configured; refusing to verify approval."
        )

    expire_stale_approval_requests(db, commit=True)
    req = get_approval_request_by_id_or_code(db, code_or_id)
    if req is not None:
        req = db.query(StaffApprovalRequest).populate_existing().with_for_update().filter_by(id=req.id).first()
    if req is None:
        raise RbacNotFoundError(f"Approval request '{code_or_id}' not found.")

    if req.status == ApprovalRequestStatus.EXPIRED.value or _as_utc(req.expires_at) <= now_utc():
        if req.status == ApprovalRequestStatus.PENDING.value:
            req.status = ApprovalRequestStatus.EXPIRED.value
            db.commit()
        raise VpsApprovalExpiredError(f"Approval request '{req.request_code}' has expired.")

    if req.status != ApprovalRequestStatus.PENDING.value:
        _persist_failed_verification_audit(
            db, req=req, reason=f"replay_or_non_pending_status:{req.status}", decided_by=decided_by
        )
        raise VpsApprovalVerificationError(
            f"Approval request '{req.request_code}' is no longer pending (status: {req.status})."
        )

    # Verify payload integrity against bound SHA-256 digest
    recomputed_sha = compute_payload_sha256(req.operation_type, req.payload_json)
    if not hmac.compare_digest(recomputed_sha, req.payload_sha256):
        _persist_failed_verification_audit(
            db, req=req, reason="payload_digest_mismatch", decided_by=decided_by
        )
        raise VpsApprovalVerificationError(
            "Approval request payload integrity check failed (tampered payload). Fresh approval required."
        )

    # Verify Ed25519 signature over canonical binding envelope
    msg = build_approval_signing_message(
        request_id=str(req.id),
        operation_type=req.operation_type,
        payload_sha256=req.payload_sha256,
        nonce=req.nonce,
        expires_at_epoch=_expires_at_epoch(req.expires_at),
        decision=clean_decision,
    )
    clean_sig = (signature_hex or "").strip().lower()
    if not verify_ed25519(pub_key, msg, clean_sig):
        _persist_failed_verification_audit(
            db, req=req, reason="invalid_ed25519_signature", decided_by=decided_by
        )
        raise VpsApprovalVerificationError("Invalid Ed25519 VPS approval signature.")

    decided_by_clean = (decided_by or "ssh:vps").strip()[:120]
    clean_reason = (reason or "").strip()[:500] or None
    cur_now = now_utc()

    if clean_decision == "reject":
        req.status = ApprovalRequestStatus.REJECTED.value
        req.decided_at = cur_now
        req.decided_by = decided_by_clean
        req.decision_reason = clean_reason
        req.vps_signature = clean_sig
        log_rbac_audit(
            db,
            action="VPS_APPROVAL_REJECTED",
            actor_id=None,
            target_user_id=req.target_user_id,
            target_role_id=req.target_role_id,
            details={
                "request_id": str(req.id),
                "request_code": req.request_code,
                "operation_type": req.operation_type,
                "decided_by": decided_by_clean,
                "reason": clean_reason,
            },
        )
        db.commit()
        db.refresh(req)
        return req

    # Execute approved operation atomically
    requester = db.query(User).filter(User.id == req.requester_id).first() if req.requester_id else None
    if requester is None or not requester.is_active or requester.role != UserRole.TUTOR:
        raise VpsApprovalVerificationError("Original requester is no longer an active staff account.")

    proof = VerifiedVpsApproval(
        request_id=req.id,
        operation_type=req.operation_type,
        payload_sha256=req.payload_sha256,
        signature=clean_sig,
        decided_by=decided_by_clean,
    )
    p = req.payload_json
    op = req.operation_type
    result_user_id: Optional[uuid.UUID] = req.target_user_id

    try:
        if op == ApprovalOperationType.CREATE_STAFF.value:
            created = create_staff_user(
                db,
                requester,
                username=p["username"],
                full_name=p["full_name"],
                password="",
                hashed_password_override=p["hashed_password"],
                email=p.get("email"),
                timezone=p.get("timezone") or "Asia/Tehran",
                role_ids=[uuid.UUID(rid) for rid in (p.get("role_ids") or [])],
                scope_type=p.get("scope_type"),
                allowed_grades=p.get("allowed_grades") or None,
                allowed_track_ids=p.get("allowed_track_ids") or None,
                student_ids=[uuid.UUID(sid) for sid in (p.get("student_ids") or [])],
                teacher_config=p.get("teacher_config"),
                ip_address=req.requester_ip,
                _vps_approval=proof,
                _commit=False,
            )
            result_user_id = created.id
        elif op == ApprovalOperationType.PROMOTE_STUDENT.value:
            promoted = promote_student_to_staff(
                db,
                requester,
                uuid.UUID(p["student_id"]),
                role_ids=[uuid.UUID(rid) for rid in (p.get("role_ids") or [])],
                scope_type=p.get("scope_type"),
                allowed_grades=p.get("allowed_grades") or None,
                allowed_track_ids=p.get("allowed_track_ids") or None,
                student_ids=[uuid.UUID(sid) for sid in (p.get("student_ids") or [])],
                ip_address=req.requester_ip,
                _vps_approval=proof,
                _commit=False,
            )
            result_user_id = promoted.id
        elif op == ApprovalOperationType.REACTIVATE_STAFF.value:
            user = set_staff_active_status(
                db,
                requester,
                uuid.UUID(p["target_user_id"]),
                is_active=True,
                ip_address=req.requester_ip,
                _vps_approval=proof,
                _commit=False,
            )
            result_user_id = user.id
        elif op == ApprovalOperationType.ASSIGN_STAFF_ROLES.value:
            user = assign_staff_roles(
                db,
                requester,
                uuid.UUID(p["target_user_id"]),
                role_ids=[uuid.UUID(rid) for rid in (p.get("role_ids") or [])],
                ip_address=req.requester_ip,
                _vps_approval=proof,
                _commit=False,
            )
            result_user_id = user.id
        elif op == ApprovalOperationType.EXPAND_STAFF_SCOPE.value:
            set_staff_access_scope(
                db,
                requester,
                uuid.UUID(p["target_user_id"]),
                scope_type=p["scope_type"],
                allowed_grades=p.get("allowed_grades") or None,
                allowed_track_ids=p.get("allowed_track_ids") or None,
                ip_address=req.requester_ip,
                _vps_approval=proof,
                _commit=False,
            )
        elif op == ApprovalOperationType.EXPAND_STAFF_STUDENTS.value:
            if "previous_ids" in p:
                from app.services.rbac_service import get_assigned_student_ids

                target_id = uuid.UUID(p["target_user_id"])
                db.query(User.id).filter_by(id=target_id).with_for_update().one()
                if sorted(map(str, get_assigned_student_ids(db, target_id))) != p["previous_ids"]:
                    raise VpsApprovalVerificationError("Student assignments changed. Request fresh approval.")
            set_staff_student_assignments(
                db,
                requester,
                uuid.UUID(p["target_user_id"]),
                student_ids=[uuid.UUID(sid) for sid in (p.get("student_ids") or [])],
                relationship_type=p.get("relationship_type") or "advisor",
                ip_address=req.requester_ip,
                _vps_approval=proof,
                _commit=False,
            )
        elif op == ApprovalOperationType.UPDATE_ROLE_PERMISSIONS.value:
            update_custom_role(
                db,
                requester,
                uuid.UUID(p["role_id"]),
                name=p.get("name"),
                description=p.get("description"),
                permission_keys=p.get("permission_keys"),
                default_scope_type=p.get("default_scope_type"),
                ip_address=req.requester_ip,
                _vps_approval=proof,
                _commit=False,
            )
        elif op == ApprovalOperationType.RESET_STAFF_PASSWORD.value:
            reset_staff_password(
                db,
                requester,
                uuid.UUID(p["target_user_id"]),
                new_password="",
                hashed_password_override=p["hashed_password"],
                ip_address=req.requester_ip,
                _vps_approval=proof,
                _commit=False,
            )
        elif op == ApprovalOperationType.RESET_STAFF_2FA.value:
            reset_staff_two_factor(
                db,
                requester,
                uuid.UUID(p["target_user_id"]),
                ip_address=req.requester_ip,
                _vps_approval=proof,
                _commit=False,
            )
        elif op == ApprovalOperationType.TRANSFER_OWNERSHIP.value:
            new_owner = transfer_ownership(
                db,
                requester,
                uuid.UUID(p["new_owner_id"]),
                require_password=False,
                ip_address=req.requester_ip,
                _vps_approval=proof,
                _commit=False,
            )
            result_user_id = new_owner.id
        elif op == ApprovalOperationType.APPROVE_ORG_RELATIONSHIP.value:
            from app.services.org_relationship_service import apply_approved_org_relationship

            rel = apply_approved_org_relationship(
                db,
                requester,
                p,
                _vps_approval=proof,
                _commit=False,
            )
            result_user_id = rel.target_user_id
        elif op == ApprovalOperationType.TRANSFER_ORG_STUDENT.value:
            from app.services.org_relationship_service import apply_approved_student_transfer

            apply_approved_student_transfer(
                db,
                requester,
                p,
                _vps_approval=proof,
                _commit=False,
            )
            result_user_id = uuid.UUID(p["to_advisor_id"])
        else:
            raise VpsApprovalVerificationError(f"Unsupported approval operation '{op}'.")

        req.status = ApprovalRequestStatus.APPROVED.value
        req.decided_at = cur_now
        req.executed_at = cur_now
        req.decided_by = decided_by_clean
        req.decision_reason = clean_reason
        req.vps_signature = clean_sig
        req.result_user_id = result_user_id
        # Scrub stored Argon2id hash after execution so executed request rows retain zero secrets
        if any(k in req.payload_json for k in _SENSITIVE_PAYLOAD_KEYS):
            scrubbed = _sanitize_for_display(req.payload_json)
            scrubbed["_secret_scrubbed_after_execution"] = True
            req.payload_json = scrubbed

        log_rbac_audit(
            db,
            action="VPS_APPROVAL_APPROVED",
            actor_id=requester.id,
            target_user_id=result_user_id,
            target_role_id=req.target_role_id,
            details={
                "request_id": str(req.id),
                "request_code": req.request_code,
                "operation_type": req.operation_type,
                "decided_by": decided_by_clean,
                "payload_sha256": req.payload_sha256,
            },
            ip_address=req.requester_ip,
        )
        db.commit()
        db.refresh(req)
        return req
    except Exception:
        db.rollback()
        raise

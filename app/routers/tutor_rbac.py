"""Backend API endpoints for managing staff accounts, roles, scopes, ownership, and RBAC audit logs."""
from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import (
    get_current_user,
    require_any_permission,
    require_owner,
    require_permission,
    require_tutor,
    verify_csrf_token,
)
from app.core.permissions import get_permissions_grouped_by_domain
from app.core.rate_limit import get_client_ip
from app.models.rbac import Role
from app.models.user import User
from app.schemas.rbac import (
    OwnershipTransferRequest,
    RoleCreateRequest,
    RoleUpdateRequest,
    StaffCreateRequest,
    StaffRolesUpdateRequest,
    StaffScopeUpdateRequest,
    StaffStudentAssignmentsRequest,
)
from app.services.rbac_service import (
    RbacError,
    RbacNotFoundError,
    RbacPermissionError,
    RbacValidationError,
    assign_staff_roles,
    create_custom_role,
    create_staff_user,
    delete_custom_role,
    delete_staff_user,
    get_assigned_student_ids,
    get_effective_permissions,
    get_staff_access_scope,
    get_staff_user_by_id,
    get_user_roles,
    list_rbac_audit_logs,
    list_roles,
    list_staff_users,
    set_staff_access_scope,
    set_staff_active_status,
    set_staff_student_assignments,
    transfer_ownership,
    update_custom_role,
)

router = APIRouter(
    prefix="/api/admin/rbac",
    tags=["rbac"],
    dependencies=[Depends(require_tutor), Depends(verify_csrf_token)],
)


def _raise_http_for_rbac_error(exc: RbacError) -> None:
    if isinstance(exc, RbacPermissionError):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    if isinstance(exc, RbacNotFoundError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, RbacValidationError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


def _serialize_role(role: Role) -> Dict[str, Any]:
    return {
        "id": str(role.id),
        "slug": role.slug,
        "name": role.name,
        "description": role.description,
        "is_system": bool(role.is_system),
        "is_owner_role": bool(role.is_owner_role),
        "default_scope_type": role.default_scope_type,
        "permission_keys": sorted(rp.permission_key for rp in role.role_permissions),
        "created_at": role.created_at.isoformat() if role.created_at else None,
        "updated_at": role.updated_at.isoformat() if role.updated_at else None,
    }


def _serialize_staff(db: Session, user: User, *, include_assignments: bool = False) -> Dict[str, Any]:
    roles = get_user_roles(db, user.id)
    scope = get_staff_access_scope(db, user)
    perms = sorted(get_effective_permissions(db, user))
    payload: Dict[str, Any] = {
        "id": str(user.id),
        "username": user.username,
        "email": user.email,
        "full_name": user.full_name,
        "timezone": user.timezone,
        "is_active": bool(user.is_active),
        "is_owner": bool(user.is_owner),
        "rbac_version": int(user.rbac_version or 1),
        "roles": [{"id": str(r.id), "slug": r.slug, "name": r.name} for r in roles],
        "effective_permissions": perms,
        "scope": {
            "scope_type": "all" if user.is_owner else (scope.scope_type if scope else "none"),
            "allowed_grades": scope.allowed_grades if scope else None,
            "allowed_track_ids": scope.allowed_track_ids if scope else None,
        },
        "created_at": user.created_at.isoformat() if user.created_at else None,
    }
    if include_assignments:
        payload["assigned_student_ids"] = sorted(
            str(sid) for sid in get_assigned_student_ids(db, user.id)
        )
    return payload


@router.get("/me")
def get_my_rbac_profile(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_tutor),
):
    """Return the authenticated staff member's own roles, permissions, and access scope."""
    return _serialize_staff(db, current_user, include_assignments=True)


@router.get("/permissions")
def list_registered_permissions(
    current_user: User = Depends(require_any_permission("roles.view", "staff.view")),
):
    """List all registered application permissions grouped by domain."""
    grouped = get_permissions_grouped_by_domain()
    return {
        domain: [
            {
                "key": p.key,
                "action": p.action,
                "label": p.label,
                "description": p.description,
                "is_owner_only": p.is_owner_only,
                "is_sensitive": p.is_sensitive,
                "supports_scope": p.supports_scope,
            }
            for p in perms
        ]
        for domain, perms in grouped.items()
    }


@router.get("/roles")
def api_list_roles(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("roles.view")),
):
    return [_serialize_role(r) for r in list_roles(db)]


@router.post("/roles", status_code=status.HTTP_201_CREATED)
def api_create_role(
    payload: RoleCreateRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("roles.manage")),
):
    try:
        role = create_custom_role(
            db,
            current_user,
            name=payload.name,
            slug=payload.slug,
            description=payload.description,
            permission_keys=payload.permission_keys,
            default_scope_type=payload.default_scope_type,
            ip_address=get_client_ip(request),
        )
    except RbacError as exc:
        _raise_http_for_rbac_error(exc)
    return _serialize_role(role)


@router.patch("/roles/{role_id}")
def api_update_role(
    role_id: uuid.UUID,
    payload: RoleUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("roles.manage")),
):
    try:
        role = update_custom_role(
            db,
            current_user,
            role_id,
            name=payload.name,
            description=payload.description,
            permission_keys=payload.permission_keys,
            default_scope_type=payload.default_scope_type,
            ip_address=get_client_ip(request),
        )
    except RbacError as exc:
        _raise_http_for_rbac_error(exc)
    return _serialize_role(role)


@router.delete("/roles/{role_id}")
def api_delete_role(
    role_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("roles.manage")),
):
    try:
        delete_custom_role(db, current_user, role_id, ip_address=get_client_ip(request))
    except RbacError as exc:
        _raise_http_for_rbac_error(exc)
    return {"deleted": True, "id": str(role_id)}


@router.get("/staff")
def api_list_staff(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("staff.view")),
):
    return [_serialize_staff(db, u) for u in list_staff_users(db)]


@router.post("/staff", status_code=status.HTTP_201_CREATED)
def api_create_staff(
    payload: StaffCreateRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("staff.create")),
):
    try:
        staff = create_staff_user(
            db,
            current_user,
            username=payload.username,
            full_name=payload.full_name,
            password=payload.password,
            email=payload.email,
            timezone=payload.timezone,
            role_ids=payload.role_ids,
            scope_type=payload.scope_type,
            allowed_grades=payload.allowed_grades,
            allowed_track_ids=payload.allowed_track_ids,
            student_ids=payload.student_ids,
            ip_address=get_client_ip(request),
        )
    except RbacError as exc:
        _raise_http_for_rbac_error(exc)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return _serialize_staff(db, staff, include_assignments=True)


@router.get("/staff/{staff_id}")
def api_get_staff_detail(
    staff_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("staff.view")),
):
    staff = get_staff_user_by_id(db, staff_id)
    if staff is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Staff account not found.")
    return _serialize_staff(db, staff, include_assignments=True)


@router.patch("/staff/{staff_id}/roles")
def api_update_staff_roles(
    staff_id: uuid.UUID,
    payload: StaffRolesUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("staff.edit")),
):
    try:
        staff = assign_staff_roles(
            db,
            current_user,
            staff_id,
            role_ids=payload.role_ids,
            ip_address=get_client_ip(request),
        )
    except RbacError as exc:
        _raise_http_for_rbac_error(exc)
    return _serialize_staff(db, staff, include_assignments=True)


@router.patch("/staff/{staff_id}/scope")
def api_update_staff_scope(
    staff_id: uuid.UUID,
    payload: StaffScopeUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("staff.edit")),
):
    try:
        set_staff_access_scope(
            db,
            current_user,
            staff_id,
            scope_type=payload.scope_type,
            allowed_grades=payload.allowed_grades,
            allowed_track_ids=payload.allowed_track_ids,
            ip_address=get_client_ip(request),
        )
    except RbacError as exc:
        _raise_http_for_rbac_error(exc)
    staff = get_staff_user_by_id(db, staff_id)
    assert staff is not None
    return _serialize_staff(db, staff, include_assignments=True)


@router.put("/staff/{staff_id}/students")
def api_update_staff_students(
    staff_id: uuid.UUID,
    payload: StaffStudentAssignmentsRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_permission("students.assign_staff", "staff.edit")),
):
    try:
        set_staff_student_assignments(
            db,
            current_user,
            staff_id,
            student_ids=payload.student_ids,
            relationship_type=payload.relationship_type,
            ip_address=get_client_ip(request),
        )
    except RbacError as exc:
        _raise_http_for_rbac_error(exc)
    staff = get_staff_user_by_id(db, staff_id)
    assert staff is not None
    return _serialize_staff(db, staff, include_assignments=True)


@router.post("/staff/{staff_id}/suspend")
def api_suspend_staff(
    staff_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("staff.suspend")),
):
    try:
        staff = set_staff_active_status(
            db,
            current_user,
            staff_id,
            is_active=False,
            ip_address=get_client_ip(request),
        )
    except RbacError as exc:
        _raise_http_for_rbac_error(exc)
    return _serialize_staff(db, staff)


@router.post("/staff/{staff_id}/activate")
def api_activate_staff(
    staff_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("staff.suspend")),
):
    try:
        staff = set_staff_active_status(
            db,
            current_user,
            staff_id,
            is_active=True,
            ip_address=get_client_ip(request),
        )
    except RbacError as exc:
        _raise_http_for_rbac_error(exc)
    return _serialize_staff(db, staff)


@router.delete("/staff/{staff_id}")
def api_delete_staff(
    staff_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("staff.delete")),
):
    try:
        delete_staff_user(db, current_user, staff_id, ip_address=get_client_ip(request))
    except RbacError as exc:
        _raise_http_for_rbac_error(exc)
    return {"deleted": True, "id": str(staff_id)}


@router.post("/ownership/transfer")
def api_transfer_ownership(
    payload: OwnershipTransferRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_owner),
    _perm: User = Depends(require_permission("system.ownership")),
):
    try:
        new_owner = transfer_ownership(
            db,
            current_user,
            payload.new_owner_id,
            current_password=payload.current_password,
            require_password=True,
            ip_address=get_client_ip(request),
        )
    except RbacError as exc:
        _raise_http_for_rbac_error(exc)
    return {
        "transferred": True,
        "new_owner_id": str(new_owner.id),
        "new_owner_username": new_owner.username,
    }


@router.get("/audit-logs")
def api_list_rbac_audit_logs(
    action: Optional[str] = None,
    actor_id: Optional[uuid.UUID] = None,
    target_user_id: Optional[uuid.UUID] = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("audit.view")),
):
    logs = list_rbac_audit_logs(
        db,
        action=action,
        actor_id=actor_id,
        target_user_id=target_user_id,
        limit=limit,
        offset=offset,
    )
    return [
        {
            "id": str(entry.id),
            "actor_id": str(entry.actor_id) if entry.actor_id else None,
            "target_user_id": str(entry.target_user_id) if entry.target_user_id else None,
            "target_role_id": str(entry.target_role_id) if entry.target_role_id else None,
            "action": entry.action,
            "details": entry.details or {},
            "ip_address": entry.ip_address,
            "created_at": entry.created_at.isoformat() if entry.created_at else None,
        }
        for entry in logs
    ]

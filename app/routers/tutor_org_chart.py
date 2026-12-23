"""Visual Organization Chart & Organizational Management API/UI router."""
from __future__ import annotations

import uuid
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import (
    get_current_session,
    require_any_permission,
    require_permission,
    require_tutor,
    verify_csrf_token,
)
from app.core.i18n import get_locale_from_request
from app.core.rate_limit import get_client_ip
from app.core.templates import templates
from app.models.session import UserSession
from app.models.user import User
from app.services.org_chart_service import (
    OrgConflictError,
    OrgError,
    OrgNotFoundError,
    OrgPermissionError,
    OrgValidationError,
    archive_department,
    build_org_chart_payload,
    bulk_reassign_students,
    create_delegation,
    create_department,
    create_position,
    execute_responsibility_transfer,
    get_org_settings,
    get_staff_org_detail,
    list_org_audit_logs,
    move_staff_reporting_line,
    preview_restructure_impact,
    reorder_departments,
    revoke_delegation,
    seed_starter_departments,
    serialize_org_settings,
    update_department,
    update_org_settings,
    update_position,
    update_staff_org_profile,
)
from app.services.rbac_service import (
    OwnerProtectionError,
    PrivilegeEscalationError,
    RbacError,
    RbacNotFoundError,
    RbacPermissionError,
    RbacValidationError,
)
from app.services.vps_approval_service import VpsApprovalError

router = APIRouter(
    tags=["tutor-org-chart"],
    dependencies=[Depends(require_tutor), Depends(verify_csrf_token)],
)


def _parse_uuid_or_400(raw: str, label: str = "id") -> uuid.UUID:
    try:
        return uuid.UUID(str(raw).strip())
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid {label}.") from exc


def _raise_for_org_error(exc: Exception) -> None:
    if isinstance(exc, OrgNotFoundError) or isinstance(exc, RbacNotFoundError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    if isinstance(exc, OrgConflictError):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if isinstance(exc, (OrgPermissionError, RbacPermissionError, PrivilegeEscalationError, OwnerProtectionError)):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    if isinstance(exc, (OrgValidationError, RbacValidationError, VpsApprovalError, OrgError, RbacError)):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    raise exc


async def _json_body(request: Request) -> Dict[str, Any]:
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON payload.") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="JSON object required.")
    return body


@router.get("/tutor/admin/org-chart", response_class=HTMLResponse)
def get_org_chart_page(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("org.view")),
    current_session: UserSession = Depends(get_current_session),
):
    locale = get_locale_from_request(request)
    cfg = get_org_settings(db)
    return templates.TemplateResponse(
        request,
        "tutor/admin/org_chart.html",
        {
            "current_user": current_user,
            "current_session": current_session,
            "locale": locale,
            "org_settings": serialize_org_settings(cfg),
        },
    )


@router.get("/api/admin/org/chart")
def api_get_org_chart(
    include_archived: bool = Query(default=False),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("org.view")),
):
    payload = build_org_chart_payload(db, current_user, include_archived=include_archived)
    return JSONResponse(payload)


@router.get("/api/admin/org/staff/{user_id}")
def api_get_org_staff_detail(
    user_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("org.view")),
):
    uid = _parse_uuid_or_400(user_id, "user_id")
    try:
        return JSONResponse(get_staff_org_detail(db, current_user, uid))
    except Exception as exc:
        _raise_for_org_error(exc)


@router.get("/api/admin/org/history")
def api_get_org_history(
    limit: int = Query(default=80, ge=1, le=200),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("org.view")),
):
    return JSONResponse({"items": list_org_audit_logs(db, limit=limit)})


@router.post("/api/admin/org/impact-preview")
async def api_impact_preview(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_permission("org.manage", "org.transfer")),
):
    data = await _json_body(request)
    try:
        return JSONResponse(preview_restructure_impact(db, current_user, data))
    except Exception as exc:
        _raise_for_org_error(exc)


@router.post("/api/admin/org/departments")
async def api_create_department(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("org.manage")),
):
    data = await _json_body(request)
    try:
        dept = create_department(db, current_user, data, ip_address=get_client_ip(request))
        return JSONResponse({"id": str(dept.id), "name": dept.name, "version": dept.version}, status_code=201)
    except Exception as exc:
        _raise_for_org_error(exc)


@router.patch("/api/admin/org/departments/{dept_id}")
async def api_update_department(
    dept_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("org.manage")),
):
    did = _parse_uuid_or_400(dept_id, "dept_id")
    data = await _json_body(request)
    try:
        dept = update_department(db, current_user, did, data, ip_address=get_client_ip(request))
        return JSONResponse({"id": str(dept.id), "name": dept.name, "version": dept.version})
    except Exception as exc:
        _raise_for_org_error(exc)


@router.post("/api/admin/org/departments/{dept_id}/archive")
async def api_archive_department(
    dept_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("org.manage")),
):
    did = _parse_uuid_or_400(dept_id, "dept_id")
    data = await _json_body(request)
    mig_raw = data.get("migrate_to_department_id")
    mig_id = _parse_uuid_or_400(mig_raw, "migrate_to_department_id") if mig_raw else None
    try:
        dept = archive_department(
            db, current_user, did, migrate_to_department_id=mig_id, ip_address=get_client_ip(request)
        )
        return JSONResponse({"id": str(dept.id), "is_archived": dept.is_archived})
    except Exception as exc:
        _raise_for_org_error(exc)


@router.post("/api/admin/org/departments/reorder")
async def api_reorder_departments(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("org.manage")),
):
    data = await _json_body(request)
    ordered = data.get("ordered_ids") or []
    if not isinstance(ordered, list):
        raise HTTPException(status_code=400, detail="ordered_ids must be a list.")
    try:
        reorder_departments(db, current_user, ordered, ip_address=get_client_ip(request))
        return JSONResponse({"ok": True})
    except Exception as exc:
        _raise_for_org_error(exc)


@router.post("/api/admin/org/positions")
async def api_create_position(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("org.manage")),
):
    data = await _json_body(request)
    try:
        pos = create_position(db, current_user, data, ip_address=get_client_ip(request))
        return JSONResponse({"id": str(pos.id), "title": pos.title, "version": pos.version}, status_code=201)
    except Exception as exc:
        _raise_for_org_error(exc)


@router.patch("/api/admin/org/positions/{pos_id}")
async def api_update_position(
    pos_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("org.manage")),
):
    pid = _parse_uuid_or_400(pos_id, "pos_id")
    data = await _json_body(request)
    try:
        pos = update_position(db, current_user, pid, data, ip_address=get_client_ip(request))
        return JSONResponse({"id": str(pos.id), "title": pos.title, "version": pos.version})
    except Exception as exc:
        _raise_for_org_error(exc)


@router.patch("/api/admin/org/staff/{user_id}")
async def api_update_staff_org(
    user_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("org.manage")),
):
    uid = _parse_uuid_or_400(user_id, "user_id")
    data = await _json_body(request)
    try:
        prof = update_staff_org_profile(db, current_user, uid, data, ip_address=get_client_ip(request))
        return JSONResponse({"user_id": str(prof.user_id), "version": prof.version})
    except Exception as exc:
        _raise_for_org_error(exc)


@router.post("/api/admin/org/staff/{user_id}/move")
async def api_move_staff(
    user_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("org.manage")),
):
    uid = _parse_uuid_or_400(user_id, "user_id")
    data = await _json_body(request)
    mgr_raw = data.get("new_manager_id")
    dept_raw = data.get("new_department_id")
    mgr_id = _parse_uuid_or_400(mgr_raw, "new_manager_id") if mgr_raw else None
    dept_id = _parse_uuid_or_400(dept_raw, "new_department_id") if dept_raw else None
    try:
        prof = move_staff_reporting_line(
            db,
            current_user,
            uid,
            new_manager_id=mgr_id,
            new_department_id=dept_id,
            expected_structure_version=data.get("expected_structure_version"),
            ip_address=get_client_ip(request),
        )
        return JSONResponse({"user_id": str(prof.user_id), "version": prof.version})
    except Exception as exc:
        _raise_for_org_error(exc)


@router.post("/api/admin/org/transfer")
async def api_transfer_responsibilities(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("org.transfer")),
):
    data = await _json_body(request)
    try:
        res = execute_responsibility_transfer(db, current_user, data, ip_address=get_client_ip(request))
        return JSONResponse(res)
    except Exception as exc:
        _raise_for_org_error(exc)


@router.post("/api/admin/org/bulk-reassign-students")
async def api_bulk_reassign_students(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("org.transfer")),
    _assign_guard: User = Depends(require_permission("students.assign_staff")),
):
    data = await _json_body(request)
    to_id = _parse_uuid_or_400(str(data.get("to_user_id") or ""), "to_user_id")
    from_raw = data.get("from_user_id")
    from_id = _parse_uuid_or_400(from_raw, "from_user_id") if from_raw else None
    raw_sids = data.get("student_ids") or []
    if not isinstance(raw_sids, list):
        raise HTTPException(status_code=400, detail="student_ids must be a list.")
    sids: List[uuid.UUID] = [_parse_uuid_or_400(s, "student_id") for s in raw_sids if s]
    try:
        res = bulk_reassign_students(
            db,
            current_user,
            to_user_id=to_id,
            student_ids=sids,
            from_user_id=from_id,
            relationship_type=str(data.get("relationship_type") or "advisor"),
            ip_address=get_client_ip(request),
        )
        return JSONResponse(res)
    except Exception as exc:
        _raise_for_org_error(exc)


@router.post("/api/admin/org/delegations")
async def api_create_delegation(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_permission("org.transfer", "org.manage")),
):
    data = await _json_body(request)
    try:
        dlg = create_delegation(db, current_user, data, ip_address=get_client_ip(request))
        return JSONResponse({"id": str(dlg.id), "status": dlg.status}, status_code=201)
    except Exception as exc:
        _raise_for_org_error(exc)


@router.post("/api/admin/org/delegations/{delegation_id}/revoke")
async def api_revoke_delegation(
    delegation_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_permission("org.transfer", "org.manage")),
):
    did = _parse_uuid_or_400(delegation_id, "delegation_id")
    try:
        dlg = revoke_delegation(db, current_user, did, ip_address=get_client_ip(request))
        return JSONResponse({"id": str(dlg.id), "status": dlg.status})
    except Exception as exc:
        _raise_for_org_error(exc)


@router.patch("/api/admin/org/settings")
async def api_update_org_settings(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("org.configure")),
):
    data = await _json_body(request)
    try:
        cfg = update_org_settings(db, current_user, data, ip_address=get_client_ip(request))
        return JSONResponse(serialize_org_settings(cfg))
    except Exception as exc:
        _raise_for_org_error(exc)


@router.post("/api/admin/org/starter-structure")
async def api_seed_starter_structure(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("org.manage")),
):
    try:
        created = seed_starter_departments(db, current_user, ip_address=get_client_ip(request))
        return JSONResponse({"created_count": len(created)})
    except Exception as exc:
        _raise_for_org_error(exc)

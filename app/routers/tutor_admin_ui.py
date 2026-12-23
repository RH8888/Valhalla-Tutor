"""Server-rendered Multi-Admin Management UI router (/tutor/admin/*)."""
from __future__ import annotations

import json
import uuid
from typing import Any, Dict, List, Optional, Set
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import (
    get_current_session,
    get_current_user,
    get_form_data,
    require_any_permission,
    require_owner,
    require_permission,
    require_tutor,
    verify_csrf_token,
)
from app.core.i18n import get_locale_from_request, translate
from app.core.permissions import (
    OWNER_ONLY_PERMISSIONS,
    PERMISSION_REGISTRY,
    get_permissions_grouped_by_domain,
)
from app.core.rate_limit import get_client_ip
from app.core.templates import templates
from app.models.rbac import AccessScopeType, RbacAuditLog, Role
from app.models.session import UserSession
from app.models.user import User
from app.services.academic_service import list_tracks
from app.services.auth_service import list_active_sessions_for_user
from app.services.rbac_service import (
    RbacError,
    RbacNotFoundError,
    RbacPermissionError,
    RbacValidationError,
    assign_staff_roles,
    create_custom_role,
    delete_custom_role,
    delete_staff_user,
    duplicate_role,
    enrich_audit_logs,
    get_assigned_student_ids,
    get_effective_permissions,
    get_role_by_id,
    get_staff_access_scope,
    get_staff_user_by_id,
    get_user_roles,
    list_rbac_audit_logs,
    list_roles,
    list_roles_with_usage,
    list_staff_activity,
    list_staff_users,
    list_staff_with_metadata,
    revoke_staff_sessions,
    set_staff_access_scope,
    set_staff_active_status,
    set_staff_student_assignments,
    update_custom_role,
    update_staff_profile,
)
from app.services.vps_approval_service import (
    VpsApprovalError,
    _as_utc,
    cancel_approval_request,
    does_role_assignment_require_approval,
    does_role_edit_require_approval,
    does_scope_change_require_approval,
    does_student_assignment_require_approval,
    format_ssh_approval_command,
    get_approval_request_by_id_or_code,
    is_vps_approval_configured,
    list_approval_requests,
    request_assign_staff_roles_approval,
    request_create_staff_approval,
    request_expand_staff_scope_approval,
    request_expand_staff_students_approval,
    request_promote_student_approval,
    request_reactivate_staff_approval,
    request_reset_staff_2fa_approval,
    request_reset_staff_password_approval,
    request_transfer_ownership_approval,
    request_update_role_permissions_approval,
)
from app.services.user_service import list_students

router = APIRouter(
    prefix="/tutor/admin",
    tags=["tutor-admin-ui"],
    dependencies=[Depends(require_tutor), Depends(verify_csrf_token)],
)

SUPPORTED_GRADES = ("10", "11", "12", "Konkur")

_DOMAIN_META: Dict[str, Dict[str, str]] = {
    "students": {"icon": "👥", "en": "Students", "fa": "دانش‌آموزان"},
    "plans": {"icon": "📅", "en": "Study Plans & Assignments", "fa": "برنامه‌های مطالعاتی"},
    "exams": {"icon": "📝", "en": "Exams & Grading", "fa": "آزمون‌ها و تصحیح"},
    "analytics": {"icon": "📈", "en": "Reports & Analytics", "fa": "گزارش‌ها و تحلیل‌ها"},
    "billing": {"icon": "💳", "en": "Billing & Financial", "fa": "شهریه و امور مالی"},
    "chat": {"icon": "💬", "en": "Chat & Attachments", "fa": "گفت‌وگو و پیوست‌ها"},
    "meetings": {"icon": "🗓️", "en": "Meetings & Scheduling", "fa": "جلسات و زمان‌بندی"},
    "curriculum": {"icon": "📚", "en": "Books & Curriculum", "fa": "منابع و سرفصل‌ها"},
    "ai_support": {"icon": "🤖", "en": "AI Support", "fa": "پشتیبانی هوشمند"},
    "landing": {"icon": "🌐", "en": "Landing Page & Achievements", "fa": "صفحه اصلی و افتخارات"},
    "staff": {"icon": "👤", "en": "Staff Management", "fa": "مدیریت مدیران"},
    "roles": {"icon": "🛡️", "en": "Role Management", "fa": "مدیریت نقش‌ها"},
    "integrations": {"icon": "🔌", "en": "Integrations", "fa": "اتصالات و یکپارچه‌سازی"},
    "system": {"icon": "🖥️", "en": "System & Maintenance", "fa": "سیستم و نگهداری"},
    "audit": {"icon": "📋", "en": "Audit Logs", "fa": "تاریخچه رویدادها"},
    "teachers": {"icon": "👨‍🏫", "en": "Teacher Management", "fa": "مدیریت دبیران"},
    "qa": {"icon": "❓", "en": "Academic Q&A", "fa": "رفع اشکال علمی"},
    "radar": {"icon": "📡", "en": "Smart Student Radar", "fa": "رادار هوشمند دانش‌آموزان"},
    "bugs": {"icon": "🛠️", "en": "Bug Reporting & Developer Center", "fa": "گزارش خطا و مرکز توسعه‌دهندگان"},
    "org": {"icon": "🏛️", "en": "Organization Chart", "fa": "چارت سازمانی"},
    "system_owner": {"icon": "🔒", "en": "Owner-Only System Operations", "fa": "عملیات حساس مخصوص مالک"},
}

_SCOPE_LABELS: Dict[str, Dict[str, str]] = {
    "all": {"en": "All students", "fa": "همه دانش‌آموزان"},
    "assigned": {"en": "Assigned students only", "fa": "فقط دانش‌آموزان تخصیص‌یافته"},
    "filtered": {"en": "Selected grades or tracks", "fa": "پایه‌ها یا رشته‌های انتخابی"},
    "none": {"en": "No student access", "fa": "بدون دسترسی به دانش‌آموز"},
}

_AUDIT_ACTION_LABELS: Dict[str, Dict[str, str]] = {
    "STAFF_CREATED": {"en": "Staff Created", "fa": "ایجاد مدیر"},
    "STAFF_PROFILE_UPDATED": {"en": "Profile Updated", "fa": "ویرایش پروفایل"},
    "STAFF_ROLES_UPDATED": {"en": "Roles Changed", "fa": "تغییر نقش‌ها"},
    "STAFF_SCOPE_UPDATED": {"en": "Scope Changed", "fa": "تغییر محدوده دانش‌آموز"},
    "STAFF_STUDENTS_ASSIGNED": {"en": "Students Assigned", "fa": "تخصیص دانش‌آموزان"},
    "STAFF_SUSPENDED": {"en": "Account Suspended", "fa": "تعلیق حساب"},
    "STAFF_ACTIVATED": {"en": "Account Activated", "fa": "فعال‌سازی حساب"},
    "STAFF_DELETED": {"en": "Staff Deleted", "fa": "حذف مدیر"},
    "STAFF_PASSWORD_RESET": {"en": "Password Reset", "fa": "بازنشانی رمز عبور"},
    "STAFF_SESSIONS_REVOKED": {"en": "Sessions Revoked", "fa": "لغو نشست‌های فعال"},
    "ROLE_CREATED": {"en": "Role Created", "fa": "ایجاد نقش"},
    "ROLE_UPDATED": {"en": "Role Updated", "fa": "ویرایش نقش"},
    "ROLE_DUPLICATED": {"en": "Role Duplicated", "fa": "کپی نقش"},
    "ROLE_DELETED": {"en": "Role Deleted", "fa": "حذف نقش"},
    "OWNERSHIP_DESIGNATED": {"en": "Owner Designated", "fa": "تعیین مالک"},
    "OWNERSHIP_TRANSFERRED": {"en": "Ownership Transferred", "fa": "انتقال مالکیت"},
    "PRIVILEGE_ESCALATION_BLOCKED": {"en": "Escalation Blocked", "fa": "مسدودسازی افزایش غیرمجاز سطح دسترسی"},
    "STUDENT_PROMOTED_TO_STAFF": {"en": "Student Promoted to Staff", "fa": "ارتقای دانش‌آموز به مدیر"},
    "STAFF_2FA_RESET": {"en": "Staff 2FA Reset", "fa": "بازنشانی ورود دومرحله‌ای مدیر"},
    "VPS_APPROVAL_REQUESTED": {"en": "VPS Approval Requested", "fa": "ثبت درخواست تأیید VPS"},
    "VPS_APPROVAL_APPROVED": {"en": "VPS Approval Approved", "fa": "تأیید VPS و اجرا"},
    "VPS_APPROVAL_REJECTED": {"en": "VPS Approval Rejected", "fa": "رد درخواست در VPS"},
    "VPS_APPROVAL_CANCELLED": {"en": "VPS Approval Cancelled", "fa": "لغو درخواست تأیید"},
    "VPS_APPROVAL_EXPIRED": {"en": "VPS Approval Expired", "fa": "انقضای درخواست تأیید"},
    "VPS_APPROVAL_FAILED_VERIFICATION": {"en": "VPS Verification Failed", "fa": "شکست راستی‌آزمایی امضای VPS"},
    "TEACHER_PROFILE_UPDATED": {"en": "Teacher Profile Updated", "fa": "ویرایش پروفایل دبیر"},
    "TEACHER_SUBJECTS_UPDATED": {"en": "Teacher Subjects Updated", "fa": "تغییر دروس دبیر"},
    "TEACHER_STUDENTS_UPDATED": {"en": "Teacher Students Updated", "fa": "تغییر دانش‌آموزان مجاز دبیر"},
    "TEACHER_AVAILABILITY_UPDATED": {"en": "Teacher Availability Updated", "fa": "تغییر وضعیت در دسترس بودن دبیر"},
}

_APPROVAL_STATUS_LABELS: Dict[str, Dict[str, str]] = {
    "pending": {"en": "Pending Approval", "fa": "درخواست‌های در انتظار تأیید"},
    "approved": {"en": "Approved", "fa": "تأیید شده"},
    "rejected": {"en": "Rejected", "fa": "رد شده"},
    "expired": {"en": "Expired", "fa": "منقضی شده"},
    "cancelled": {"en": "Cancelled", "fa": "لغو شده"},
    "all": {"en": "All", "fa": "همه"},
}

_APPROVAL_OP_LABELS: Dict[str, Dict[str, str]] = {
    "create_staff": {"en": "Create Staff Account", "fa": "ایجاد حساب مدیر جدید"},
    "promote_student": {"en": "Promote Student to Staff", "fa": "ارتقای دانش‌آموز به مدیر"},
    "reactivate_staff": {"en": "Reactivate Staff Account", "fa": "فعال‌سازی مجدد حساب مدیر"},
    "assign_staff_roles": {"en": "Increase Staff Roles/Permissions", "fa": "افزایش نقش‌ها یا دسترسی‌های مدیر"},
    "expand_staff_scope": {"en": "Expand Student Access Scope", "fa": "گسترش محدوده دسترسی به دانش‌آموزان"},
    "expand_staff_students": {"en": "Assign Additional Students", "fa": "تخصیص دانش‌آموزان جدید به مدیر"},
    "update_role_permissions": {"en": "Expand Shared Role Access", "fa": "افزایش دسترسی‌های نقش مشترک"},
    "reset_staff_password": {"en": "Reset Staff Password", "fa": "بازنشانی رمز عبور مدیر"},
    "reset_staff_2fa": {"en": "Reset Staff 2FA", "fa": "بازنشانی ورود دومرحله‌ای مدیر"},
    "transfer_ownership": {"en": "Transfer Ownership", "fa": "انتقال مالکیت سیستم"},
}


def _build_domain_groups(locale: str) -> List[Dict[str, Any]]:
    grouped = get_permissions_grouped_by_domain()
    out: List[Dict[str, Any]] = []
    for domain, perms in grouped.items():
        meta = _DOMAIN_META.get(domain, {})
        label = meta.get("fa" if locale == "fa" else "en") or domain.replace("_", " ").title()
        out.append(
            {
                "domain": domain,
                "icon": meta.get("icon", "🔑"),
                "label": label,
                "permissions": perms,
                "is_owner_only": all(p.is_owner_only for p in perms),
            }
        )
    return out


def _actor_grantable_permissions(db: Session, actor: User) -> Set[str]:
    if actor.is_owner:
        return set(PERMISSION_REGISTRY.keys())
    return set(get_effective_permissions(db, actor)) - set(OWNER_ONLY_PERMISSIONS)


def _assignable_roles_for_actor(db: Session, actor: User) -> List[Role]:
    all_roles = list_roles(db)
    grantable = _actor_grantable_permissions(db, actor)
    assignable: List[Role] = []
    for r in all_roles:
        if r.is_owner_role:
            continue
        r_perms = {rp.permission_key for rp in r.role_permissions}
        if actor.is_owner or r_perms.issubset(grantable):
            assignable.append(r)
    return assignable


def _role_permissions_json(roles: List[Role], locale: str = "fa") -> str:
    payload = {
        str(r.id): {
            "name": translate(r.name, locale),
            "slug": r.slug,
            "default_scope": r.default_scope_type,
            "permissions": sorted(rp.permission_key for rp in r.role_permissions),
        }
        for r in roles
    }
    return json.dumps(payload, ensure_ascii=False)


def _perm_meta_json(locale: str) -> str:
    payload = {}
    for key, defn in PERMISSION_REGISTRY.items():
        meta = _DOMAIN_META.get(defn.domain, {})
        dom_label = meta.get("fa" if locale == "fa" else "en") or defn.domain.replace("_", " ").title()
        payload[key] = {
            "label": translate(defn.label, locale),
            "domain": defn.domain,
            "domain_label": dom_label,
            "is_sensitive": defn.is_sensitive,
            "is_owner_only": defn.is_owner_only,
        }
    return json.dumps(payload, ensure_ascii=False)


def _redirect(path: str, *, msg: Optional[str] = None, err: Optional[str] = None) -> RedirectResponse:
    params = []
    if msg:
        params.append(f"msg={quote(msg, safe='')}")
    if err:
        params.append(f"err={quote(err, safe='')}")
    url = f"{path}?{'&'.join(params)}" if params else path
    return RedirectResponse(url=url, status_code=status.HTTP_303_SEE_OTHER)


def _can_actor_manage_staff(db: Session, actor: User, target: User) -> bool:
    if target.is_owner or target.id == actor.id:
        return False
    if actor.is_owner:
        return True
    return get_effective_permissions(db, target).issubset(get_effective_permissions(db, actor))


def _parse_uuid_optional(raw: Optional[str]) -> Optional[uuid.UUID]:
    if not raw or not str(raw).strip():
        return None
    try:
        return uuid.UUID(str(raw).strip())
    except ValueError:
        return None


def _parse_uuid_list(values: List[str]) -> List[uuid.UUID]:
    out: List[uuid.UUID] = []
    for v in values:
        u = _parse_uuid_optional(v)
        if u is not None and u not in out:
            out.append(u)
    return out


# ---------------------------------------------------------------------------
# Index Redirect
# ---------------------------------------------------------------------------

@router.get("")
@router.get("/")
def admin_index(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_permission("staff.view", "roles.view", "audit.view")),
):
    perms = get_effective_permissions(db, current_user)
    if current_user.is_owner or "staff.view" in perms:
        return RedirectResponse(url="/tutor/admin/staff", status_code=status.HTTP_303_SEE_OTHER)
    if "roles.view" in perms:
        return RedirectResponse(url="/tutor/admin/roles", status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url="/tutor/admin/audit", status_code=status.HTTP_303_SEE_OTHER)


# ---------------------------------------------------------------------------
# 1. Staff Management (/tutor/admin/staff)
# ---------------------------------------------------------------------------

@router.get("/staff", response_class=HTMLResponse)
def get_staff_list_page(
    request: Request,
    q: str = "",
    role_id: Optional[str] = None,
    status_filter: str = "all",
    scope_filter: str = "",
    page: int = 1,
    per_page: int = 20,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("staff.view")),
    current_session: UserSession = Depends(get_current_session),
):
    parsed_role_id = _parse_uuid_optional(role_id)
    listing = list_staff_with_metadata(
        db,
        search=q,
        role_id=parsed_role_id,
        status_filter=status_filter,
        scope_filter=scope_filter,
        page=page,
        per_page=per_page,
    )
    all_roles = list_roles(db)
    transfer_candidates = (
        [u for u in list_staff_users(db) if u.is_active and not u.is_owner]
        if current_user.is_owner
        else []
    )
    return templates.TemplateResponse(
        request=request,
        name="tutor/admin/staff_list.html",
        context={
            **listing,
            "all_roles": all_roles,
            "transfer_candidates": transfer_candidates,
            "search_query": q,
            "selected_role_id": str(parsed_role_id) if parsed_role_id else "",
            "selected_status": status_filter,
            "selected_scope": scope_filter,
            "scope_labels": _SCOPE_LABELS,
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/staff/create", response_class=HTMLResponse)
def get_create_staff_page(
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("staff.create")),
    current_session: UserSession = Depends(get_current_session),
):
    locale = get_locale_from_request(request)
    assignable_roles = _assignable_roles_for_actor(db, current_user)
    tracks = list_tracks(db)
    students = list_students(db, include_inactive=True)
    actor_scope = get_staff_access_scope(db, current_user)
    return templates.TemplateResponse(
        request=request,
        name="tutor/admin/staff_create.html",
        context={
            "assignable_roles": assignable_roles,
            "role_perms_json": _role_permissions_json(assignable_roles, locale),
            "perm_meta_json": _perm_meta_json(locale),
            "tracks": tracks,
            "students": students,
            "supported_grades": SUPPORTED_GRADES,
            "scope_labels": _SCOPE_LABELS,
            "actor_scope_type": "all" if current_user.is_owner else (actor_scope.scope_type if actor_scope else "none"),
            "form_values": {},
            "selected_role_ids": set(),
            "selected_student_ids": set(),
            "selected_grades": set(),
            "selected_track_ids": set(),
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/staff/create")
def post_create_staff_page(
    request: Request,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("staff.create")),
    current_session: UserSession = Depends(get_current_session),
):
    full_name = str(form_data.get("full_name") or "").strip()
    username = str(form_data.get("username") or "").strip()
    email = str(form_data.get("email") or "").strip() or None
    password = str(form_data.get("password") or "")
    confirm_password = str(form_data.get("confirm_password") or "")
    timezone = str(form_data.get("timezone") or "Asia/Tehran").strip() or "Asia/Tehran"
    scope_type = str(form_data.get("scope_type") or "assigned").strip().lower()
    role_ids = _parse_uuid_list([str(x) for x in form_data.getlist("role_ids")])
    student_ids = _parse_uuid_list([str(x) for x in form_data.getlist("student_ids")])
    allowed_grades = [str(g).strip() for g in form_data.getlist("allowed_grades") if str(g).strip()]
    allowed_track_ids = [str(t).strip() for t in form_data.getlist("allowed_track_ids") if str(t).strip()]

    try:
        if password != confirm_password:
            raise RbacValidationError("Password and confirmation do not match.")
        req = request_create_staff_approval(
            db,
            current_user,
            username=username,
            full_name=full_name,
            password=password,
            email=email,
            timezone_name=timezone,
            role_ids=role_ids,
            scope_type=scope_type,
            allowed_grades=allowed_grades if scope_type == AccessScopeType.FILTERED.value else None,
            allowed_track_ids=allowed_track_ids if scope_type == AccessScopeType.FILTERED.value else None,
            student_ids=student_ids if scope_type == AccessScopeType.ASSIGNED.value else None,
            ip_address=get_client_ip(request),
        )
        return _redirect(
            f"/tutor/admin/approvals/{req.id}",
            msg="VPS approval request created. Complete SSH confirmation to activate this administrator.",
        )
    except (RbacError, VpsApprovalError, ValueError) as exc:
        locale = get_locale_from_request(request)
        assignable_roles = _assignable_roles_for_actor(db, current_user)
        actor_scope = get_staff_access_scope(db, current_user)
        return templates.TemplateResponse(
            request=request,
            name="tutor/admin/staff_create.html",
            context={
                "assignable_roles": assignable_roles,
                "role_perms_json": _role_permissions_json(assignable_roles, locale),
                "perm_meta_json": _perm_meta_json(locale),
                "tracks": list_tracks(db),
                "students": list_students(db, include_inactive=True),
                "supported_grades": SUPPORTED_GRADES,
                "scope_labels": _SCOPE_LABELS,
                "actor_scope_type": "all" if current_user.is_owner else (actor_scope.scope_type if actor_scope else "none"),
                "form_values": {
                    "full_name": full_name,
                    "username": username,
                    "email": email or "",
                    "timezone": timezone,
                    "scope_type": scope_type,
                },
                "selected_role_ids": {str(r) for r in role_ids},
                "selected_student_ids": {str(s) for s in student_ids},
                "selected_grades": set(allowed_grades),
                "selected_track_ids": set(allowed_track_ids),
                "err": str(exc),
                "current_user": current_user,
                "current_session": current_session,
            },
            status_code=status.HTTP_403_FORBIDDEN if isinstance(exc, RbacPermissionError) else status.HTTP_400_BAD_REQUEST,
        )


@router.get("/staff/{staff_id}", response_class=HTMLResponse)
def get_staff_detail_page(
    request: Request,
    staff_id: uuid.UUID,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("staff.view")),
    current_session: UserSession = Depends(get_current_session),
):
    target = get_staff_user_by_id(db, staff_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Staff account not found.")

    locale = get_locale_from_request(request)
    target_roles = get_user_roles(db, target.id)
    target_role_ids = {str(r.id) for r in target_roles}
    target_scope = get_staff_access_scope(db, target)
    target_scope_type = (
        AccessScopeType.ALL.value
        if target.is_owner
        else (target_scope.scope_type if target_scope else AccessScopeType.NONE.value)
    )
    assigned_student_ids = get_assigned_student_ids(db, target.id)
    effective_perms = get_effective_permissions(db, target)
    assignable_roles = _assignable_roles_for_actor(db, current_user)
    can_manage = _can_actor_manage_staff(db, current_user, target)
    actor_perms = get_effective_permissions(db, current_user)
    actor_scope = get_staff_access_scope(db, current_user)

    # Map permission -> source role names
    perm_sources: Dict[str, List[str]] = {}
    if target.is_owner:
        for pk in PERMISSION_REGISTRY:
            perm_sources[pk] = ["Owner"]
    else:
        for r in target_roles:
            role_obj = get_role_by_id(db, r.id)
            if role_obj:
                for rp in role_obj.role_permissions:
                    perm_sources.setdefault(rp.permission_key, []).append(translate(role_obj.name, locale))

    sessions = list_active_sessions_for_user(db, target.id)
    activity = list_staff_activity(db, target.id, limit=40)

    return templates.TemplateResponse(
        request=request,
        name="tutor/admin/staff_detail.html",
        context={
            "target": target,
            "target_roles": target_roles,
            "target_role_ids": target_role_ids,
            "target_scope": target_scope,
            "target_scope_type": target_scope_type,
            "selected_grades": set(target_scope.allowed_grades or []) if target_scope else set(),
            "selected_track_ids": set(target_scope.allowed_track_ids or []) if target_scope else set(),
            "assigned_student_ids": assigned_student_ids,
            "assigned_student_id_strs": {str(s) for s in assigned_student_ids},
            "effective_perms": effective_perms,
            "perm_sources": perm_sources,
            "domain_groups": _build_domain_groups(locale),
            "assignable_roles": assignable_roles,
            "role_perms_json": _role_permissions_json(assignable_roles, locale),
            "perm_meta_json": _perm_meta_json(locale),
            "tracks": list_tracks(db),
            "students": list_students(db, include_inactive=True),
            "supported_grades": SUPPORTED_GRADES,
            "scope_labels": _SCOPE_LABELS,
            "audit_labels": _AUDIT_ACTION_LABELS,
            "sessions": sessions,
            "activity": activity,
            "can_manage": can_manage,
            "can_edit": can_manage and (current_user.is_owner or "staff.edit" in actor_perms),
            "can_suspend": can_manage and (current_user.is_owner or "staff.suspend" in actor_perms),
            "can_delete": can_manage and (current_user.is_owner or "staff.delete" in actor_perms),
            "can_assign_students": (
                (current_user.is_owner or "students.assign_staff" in actor_perms or "staff.edit" in actor_perms)
                and (current_user.is_owner or (not target.is_owner and target.id != current_user.id))
            ),
            "actor_scope_type": "all" if current_user.is_owner else (actor_scope.scope_type if actor_scope else "none"),
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/staff/{staff_id}/profile")
def post_update_staff_profile(
    request: Request,
    staff_id: uuid.UUID,
    full_name: str = Form(...),
    email: Optional[str] = Form(None),
    timezone: str = Form("Asia/Tehran"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("staff.edit")),
):
    try:
        update_staff_profile(
            db,
            current_user,
            staff_id,
            full_name=full_name,
            email=email,
            timezone=timezone,
            ip_address=get_client_ip(request),
        )
        return _redirect(f"/tutor/admin/staff/{staff_id}", msg="Administrator profile updated.")
    except RbacError as exc:
        return _redirect(f"/tutor/admin/staff/{staff_id}", err=str(exc))


@router.post("/staff/promote-student")
def post_promote_student_ui(
    request: Request,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("staff.create")),
):
    student_id = _parse_uuid_optional(str(form_data.get("student_id") or ""))
    if student_id is None:
        return _redirect("/tutor/admin/staff/create", err="Please select a valid student account.")
    role_ids = _parse_uuid_list([str(x) for x in form_data.getlist("role_ids")])
    scope_type = str(form_data.get("scope_type") or "assigned").strip().lower()
    allowed_grades = [str(g).strip() for g in form_data.getlist("allowed_grades") if str(g).strip()]
    allowed_track_ids = [str(t).strip() for t in form_data.getlist("allowed_track_ids") if str(t).strip()]
    student_ids = _parse_uuid_list([str(x) for x in form_data.getlist("student_ids")])
    try:
        req = request_promote_student_approval(
            db,
            current_user,
            student_id,
            role_ids=role_ids,
            scope_type=scope_type,
            allowed_grades=allowed_grades if scope_type == AccessScopeType.FILTERED.value else None,
            allowed_track_ids=allowed_track_ids if scope_type == AccessScopeType.FILTERED.value else None,
            student_ids=student_ids if scope_type == AccessScopeType.ASSIGNED.value else None,
            ip_address=get_client_ip(request),
        )
        return _redirect(
            f"/tutor/admin/approvals/{req.id}",
            msg="VPS approval request created for student promotion.",
        )
    except (RbacError, VpsApprovalError, ValueError) as exc:
        return _redirect("/tutor/admin/staff/create", err=str(exc))


@router.post("/staff/{staff_id}/roles")
def post_update_staff_roles_ui(
    request: Request,
    staff_id: uuid.UUID,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("staff.edit")),
):
    role_ids = _parse_uuid_list([str(x) for x in form_data.getlist("role_ids")])
    try:
        target = get_staff_user_by_id(db, staff_id)
        if target is None:
            raise RbacNotFoundError("Staff account not found.")
        new_roles = db.query(Role).filter(Role.id.in_(role_ids)).all() if role_ids else []
        needs_approval, _ = does_role_assignment_require_approval(db, target, new_roles)
        if needs_approval:
            req = request_assign_staff_roles_approval(
                db, current_user, staff_id, role_ids=role_ids, ip_address=get_client_ip(request)
            )
            return _redirect(
                f"/tutor/admin/approvals/{req.id}",
                msg="VPS approval required to increase roles or permissions.",
            )
        assign_staff_roles(
            db,
            current_user,
            staff_id,
            role_ids=role_ids,
            ip_address=get_client_ip(request),
        )
        return _redirect(f"/tutor/admin/staff/{staff_id}", msg="Administrator roles updated.")
    except (RbacError, VpsApprovalError) as exc:
        return _redirect(f"/tutor/admin/staff/{staff_id}", err=str(exc))


@router.post("/staff/{staff_id}/scope")
def post_update_staff_scope_ui(
    request: Request,
    staff_id: uuid.UUID,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("staff.edit")),
):
    scope_type = str(form_data.get("scope_type") or "none").strip().lower()
    allowed_grades = [str(g).strip() for g in form_data.getlist("allowed_grades") if str(g).strip()]
    allowed_track_ids = [str(t).strip() for t in form_data.getlist("allowed_track_ids") if str(t).strip()]
    eff_grades = allowed_grades if scope_type == AccessScopeType.FILTERED.value else None
    eff_tracks = allowed_track_ids if scope_type == AccessScopeType.FILTERED.value else None
    try:
        target = get_staff_user_by_id(db, staff_id)
        if target is None:
            raise RbacNotFoundError("Staff account not found.")
        cur_scope = get_staff_access_scope(db, target)
        needs_approval, _ = does_scope_change_require_approval(cur_scope, scope_type, eff_grades, eff_tracks)
        if needs_approval:
            req = request_expand_staff_scope_approval(
                db,
                current_user,
                staff_id,
                scope_type=scope_type,
                allowed_grades=eff_grades,
                allowed_track_ids=eff_tracks,
                ip_address=get_client_ip(request),
            )
            return _redirect(
                f"/tutor/admin/approvals/{req.id}",
                msg="VPS approval required to expand student access scope.",
            )
        set_staff_access_scope(
            db,
            current_user,
            staff_id,
            scope_type=scope_type,
            allowed_grades=eff_grades,
            allowed_track_ids=eff_tracks,
            ip_address=get_client_ip(request),
        )
        return _redirect(f"/tutor/admin/staff/{staff_id}", msg="Student access scope updated.")
    except (RbacError, VpsApprovalError) as exc:
        return _redirect(f"/tutor/admin/staff/{staff_id}", err=str(exc))


@router.post("/staff/{staff_id}/students")
def post_update_staff_students_ui(
    request: Request,
    staff_id: uuid.UUID,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_permission("students.assign_staff", "staff.edit")),
):
    student_ids = _parse_uuid_list([str(x) for x in form_data.getlist("student_ids")])
    rel_type = str(form_data.get("relationship_type") or "advisor").strip() or "advisor"
    try:
        target = get_staff_user_by_id(db, staff_id)
        if target is None:
            raise RbacNotFoundError("Staff account not found.")
        cur_ids = get_assigned_student_ids(db, target.id)
        needs_approval, _ = does_student_assignment_require_approval(cur_ids, student_ids)
        if needs_approval:
            req = request_expand_staff_students_approval(
                db,
                current_user,
                staff_id,
                student_ids=student_ids,
                relationship_type=rel_type,
                ip_address=get_client_ip(request),
            )
            return _redirect(
                f"/tutor/admin/approvals/{req.id}",
                msg="VPS approval required to assign additional students.",
            )
        set_staff_student_assignments(
            db,
            current_user,
            staff_id,
            student_ids=student_ids,
            relationship_type=rel_type,
            ip_address=get_client_ip(request),
        )
        return _redirect(
            f"/tutor/admin/staff/{staff_id}",
            msg=f"Assigned students updated ({len(student_ids)} selected).",
        )
    except (RbacError, VpsApprovalError) as exc:
        return _redirect(f"/tutor/admin/staff/{staff_id}", err=str(exc))


@router.post("/staff/{staff_id}/toggle-status")
def post_toggle_staff_status_ui(
    request: Request,
    staff_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("staff.suspend")),
):
    target = get_staff_user_by_id(db, staff_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Staff account not found.")
    new_active = not bool(target.is_active)
    try:
        if new_active:
            req = request_reactivate_staff_approval(
                db, current_user, staff_id, ip_address=get_client_ip(request)
            )
            return _redirect(
                f"/tutor/admin/approvals/{req.id}",
                msg="VPS approval required to reactivate a suspended staff account.",
            )
        set_staff_active_status(
            db,
            current_user,
            staff_id,
            is_active=False,
            ip_address=get_client_ip(request),
        )
        return _redirect(f"/tutor/admin/staff/{staff_id}", msg="Account suspended and all sessions revoked.")
    except (RbacError, VpsApprovalError) as exc:
        return _redirect(f"/tutor/admin/staff/{staff_id}", err=str(exc))


@router.post("/staff/{staff_id}/reset-password")
def post_reset_staff_password_ui(
    request: Request,
    staff_id: uuid.UUID,
    new_password: str = Form(...),
    confirm_password: str = Form(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("staff.edit")),
):
    try:
        req = request_reset_staff_password_approval(
            db,
            current_user,
            staff_id,
            new_password=new_password,
            confirm_password=confirm_password,
            ip_address=get_client_ip(request),
        )
        return _redirect(
            f"/tutor/admin/approvals/{req.id}",
            msg="VPS approval request created for staff password reset.",
        )
    except (RbacError, VpsApprovalError, ValueError) as exc:
        return _redirect(f"/tutor/admin/staff/{staff_id}", err=str(exc))


@router.post("/staff/{staff_id}/2fa/reset")
def post_reset_staff_2fa_ui(
    request: Request,
    staff_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("staff.edit")),
):
    try:
        req = request_reset_staff_2fa_approval(
            db, current_user, staff_id, ip_address=get_client_ip(request)
        )
        return _redirect(
            f"/tutor/admin/approvals/{req.id}",
            msg="VPS approval request created for staff 2FA reset.",
        )
    except (RbacError, VpsApprovalError) as exc:
        return _redirect(f"/tutor/admin/staff/{staff_id}", err=str(exc))


@router.post("/staff/{staff_id}/sessions/revoke-all")
def post_revoke_all_staff_sessions_ui(
    request: Request,
    staff_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("staff.suspend")),
):
    try:
        revoked = revoke_staff_sessions(db, current_user, staff_id, ip_address=get_client_ip(request))
        return _redirect(
            f"/tutor/admin/staff/{staff_id}",
            msg=f"Revoked {revoked} active session(s).",
        )
    except RbacError as exc:
        return _redirect(f"/tutor/admin/staff/{staff_id}", err=str(exc))


@router.post("/staff/{staff_id}/sessions/{session_id}/revoke")
def post_revoke_single_staff_session_ui(
    request: Request,
    staff_id: uuid.UUID,
    session_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("staff.suspend")),
):
    try:
        revoke_staff_sessions(
            db,
            current_user,
            staff_id,
            session_id=session_id,
            ip_address=get_client_ip(request),
        )
        return _redirect(f"/tutor/admin/staff/{staff_id}", msg="Session revoked.")
    except RbacError as exc:
        return _redirect(f"/tutor/admin/staff/{staff_id}", err=str(exc))


@router.post("/staff/{staff_id}/delete")
def post_delete_staff_ui(
    request: Request,
    staff_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("staff.delete")),
):
    try:
        delete_staff_user(db, current_user, staff_id, ip_address=get_client_ip(request))
        return _redirect("/tutor/admin/staff", msg="Administrator account deleted.")
    except RbacError as exc:
        return _redirect(f"/tutor/admin/staff/{staff_id}", err=str(exc))


@router.post("/ownership/transfer")
def post_transfer_ownership_ui(
    request: Request,
    new_owner_id: str = Form(...),
    current_password: str = Form(...),
    confirm_phrase: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_owner),
    _perm: User = Depends(require_permission("system.ownership")),
):
    if (confirm_phrase or "").strip().upper() != "TRANSFER":
        return _redirect(
            "/tutor/admin/staff",
            err="Please type TRANSFER to confirm ownership transfer.",
        )
    target_uuid = _parse_uuid_optional(new_owner_id)
    if target_uuid is None:
        return _redirect("/tutor/admin/staff", err="Please select a valid active administrator.")
    try:
        req = request_transfer_ownership_approval(
            db,
            current_user,
            target_uuid,
            current_password=current_password,
            ip_address=get_client_ip(request),
        )
        return _redirect(
            f"/tutor/admin/approvals/{req.id}",
            msg="VPS approval request created for ownership transfer.",
        )
    except (RbacError, VpsApprovalError) as exc:
        return _redirect("/tutor/admin/staff", err=str(exc))


# ---------------------------------------------------------------------------
# 2. Role Builder & Permission Matrix (/tutor/admin/roles)
# ---------------------------------------------------------------------------

@router.get("/roles", response_class=HTMLResponse)
def get_roles_list_page(
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("roles.view")),
    current_session: UserSession = Depends(get_current_session),
):
    rows = list_roles_with_usage(db)
    builtin_roles = [r for r in rows if r["role"].is_system]
    custom_roles = [r for r in rows if not r["role"].is_system]
    return templates.TemplateResponse(
        request=request,
        name="tutor/admin/roles_list.html",
        context={
            "builtin_roles": builtin_roles,
            "custom_roles": custom_roles,
            "total_permissions_count": len(PERMISSION_REGISTRY),
            "scope_labels": _SCOPE_LABELS,
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/roles/create", response_class=HTMLResponse)
def get_create_role_page(
    request: Request,
    duplicate_from: Optional[str] = None,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("roles.manage")),
    current_session: UserSession = Depends(get_current_session),
):
    locale = get_locale_from_request(request)
    grantable = _actor_grantable_permissions(db, current_user)
    selected_perms: Set[str] = set()
    form_values: Dict[str, str] = {"default_scope_type": "assigned"}
    duplicated_source_name: Optional[str] = None

    dup_uuid = _parse_uuid_optional(duplicate_from)
    if dup_uuid is not None:
        source = get_role_by_id(db, dup_uuid)
        if source is not None:
            duplicated_source_name = source.name
            form_values = {
                "name": f"{source.name} (Copy)",
                "slug": f"{source.slug}_copy",
                "description": source.description,
                "default_scope_type": source.default_scope_type,
            }
            selected_perms = {rp.permission_key for rp in source.role_permissions} & grantable

    return templates.TemplateResponse(
        request=request,
        name="tutor/admin/role_editor.html",
        context={
            "is_create": True,
            "is_readonly": False,
            "role": None,
            "role_users": [],
            "duplicated_source_name": duplicated_source_name,
            "domain_groups": _build_domain_groups(locale),
            "grantable_permissions": grantable,
            "selected_permissions": selected_perms,
            "perm_meta_json": _perm_meta_json(locale),
            "scope_labels": _SCOPE_LABELS,
            "form_values": form_values,
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/roles/create")
def post_create_role_ui(
    request: Request,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("roles.manage")),
    current_session: UserSession = Depends(get_current_session),
):
    name = str(form_data.get("name") or "").strip()
    slug = str(form_data.get("slug") or "").strip().lower()
    description = str(form_data.get("description") or "").strip()
    default_scope_type = str(form_data.get("default_scope_type") or "none").strip().lower()
    permission_keys = [str(k).strip() for k in form_data.getlist("permissions") if str(k).strip()]

    try:
        role = create_custom_role(
            db,
            current_user,
            name=name,
            slug=slug,
            description=description,
            permission_keys=permission_keys,
            default_scope_type=default_scope_type,
            ip_address=get_client_ip(request),
        )
        return _redirect(f"/tutor/admin/roles/{role.id}", msg="Custom role created successfully.")
    except RbacError as exc:
        locale = get_locale_from_request(request)
        return templates.TemplateResponse(
            request=request,
            name="tutor/admin/role_editor.html",
            context={
                "is_create": True,
                "is_readonly": False,
                "role": None,
                "role_users": [],
                "duplicated_source_name": None,
                "domain_groups": _build_domain_groups(locale),
                "grantable_permissions": _actor_grantable_permissions(db, current_user),
                "selected_permissions": set(permission_keys),
                "perm_meta_json": _perm_meta_json(locale),
                "scope_labels": _SCOPE_LABELS,
                "form_values": {
                    "name": name,
                    "slug": slug,
                    "description": description,
                    "default_scope_type": default_scope_type,
                },
                "err": str(exc),
                "current_user": current_user,
                "current_session": current_session,
            },
            status_code=status.HTTP_403_FORBIDDEN if isinstance(exc, RbacPermissionError) else status.HTTP_400_BAD_REQUEST,
        )


@router.get("/roles/{role_id}", response_class=HTMLResponse)
def get_role_detail_page(
    request: Request,
    role_id: uuid.UUID,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("roles.view")),
    current_session: UserSession = Depends(get_current_session),
):
    role = get_role_by_id(db, role_id)
    if role is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Role not found.")

    locale = get_locale_from_request(request)
    usage_rows = list_roles_with_usage(db)
    usage = next((row for row in usage_rows if row["role"].id == role.id), None)
    role_users = usage["users"] if usage else []
    actor_perms = get_effective_permissions(db, current_user)
    grantable = _actor_grantable_permissions(db, current_user)
    selected_perms = {rp.permission_key for rp in role.role_permissions}
    can_edit = (
        not role.is_system
        and not role.is_owner_role
        and (current_user.is_owner or ("roles.manage" in actor_perms and selected_perms.issubset(grantable)))
    )

    return templates.TemplateResponse(
        request=request,
        name="tutor/admin/role_editor.html",
        context={
            "is_create": False,
            "is_readonly": not can_edit,
            "role": role,
            "role_users": role_users,
            "duplicated_source_name": None,
            "domain_groups": _build_domain_groups(locale),
            "grantable_permissions": grantable,
            "selected_permissions": selected_perms,
            "perm_meta_json": _perm_meta_json(locale),
            "scope_labels": _SCOPE_LABELS,
            "form_values": {
                "name": translate(role.name, locale) if role.is_system else role.name,
                "slug": role.slug,
                "description": translate(role.description, locale) if (role.is_system and role.description) else role.description,
                "default_scope_type": role.default_scope_type,
            },
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/roles/{role_id}/edit")
def post_edit_role_ui(
    request: Request,
    role_id: uuid.UUID,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("roles.manage")),
):
    name = str(form_data.get("name") or "").strip()
    description = str(form_data.get("description") or "").strip()
    default_scope_type = str(form_data.get("default_scope_type") or "none").strip().lower()
    permission_keys = [str(k).strip() for k in form_data.getlist("permissions") if str(k).strip()]
    try:
        role_obj = get_role_by_id(db, role_id)
        if role_obj is None:
            raise RbacNotFoundError("Role not found.")
        needs_approval, _ = does_role_edit_require_approval(
            db, role_obj, permission_keys, default_scope_type
        )
        if needs_approval:
            req = request_update_role_permissions_approval(
                db,
                current_user,
                role_id,
                name=name,
                description=description,
                permission_keys=permission_keys,
                default_scope_type=default_scope_type,
                ip_address=get_client_ip(request),
            )
            return _redirect(
                f"/tutor/admin/approvals/{req.id}",
                msg="VPS approval required to expand permissions on a role currently in use.",
            )
        update_custom_role(
            db,
            current_user,
            role_id,
            name=name,
            description=description,
            permission_keys=permission_keys,
            default_scope_type=default_scope_type,
            ip_address=get_client_ip(request),
        )
        return _redirect(f"/tutor/admin/roles/{role_id}", msg="Role updated successfully.")
    except (RbacError, VpsApprovalError) as exc:
        return _redirect(f"/tutor/admin/roles/{role_id}", err=str(exc))


@router.post("/roles/{role_id}/duplicate")
def post_duplicate_role_ui(
    request: Request,
    role_id: uuid.UUID,
    name: str = Form(...),
    slug: str = Form(...),
    description: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("roles.manage")),
):
    try:
        new_role = duplicate_role(
            db,
            current_user,
            role_id,
            name=name,
            slug=slug,
            description=description,
            ip_address=get_client_ip(request),
        )
        return _redirect(f"/tutor/admin/roles/{new_role.id}", msg="Role duplicated into a custom role.")
    except RbacError as exc:
        return _redirect(f"/tutor/admin/roles/{role_id}", err=str(exc))


@router.post("/roles/{role_id}/delete")
def post_delete_role_ui(
    request: Request,
    role_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("roles.manage")),
):
    try:
        delete_custom_role(db, current_user, role_id, allow_in_use=False, ip_address=get_client_ip(request))
        return _redirect("/tutor/admin/roles", msg="Custom role deleted successfully.")
    except RbacError as exc:
        return _redirect(f"/tutor/admin/roles/{role_id}", err=str(exc))


# ---------------------------------------------------------------------------
# 2b. Independent VPS Approval Center (/tutor/admin/approvals)
# ---------------------------------------------------------------------------

@router.get("/approvals", response_class=HTMLResponse)
def get_approvals_list_page(
    request: Request,
    status_filter: str = "pending",
    page: int = 1,
    per_page: int = 20,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(
        require_any_permission("staff.view", "staff.create", "staff.edit", "staff.suspend", "roles.manage", "audit.view")
    ),
    current_session: UserSession = Depends(get_current_session),
):
    data = list_approval_requests(db, status_filter=status_filter, page=page, per_page=per_page)
    return templates.TemplateResponse(
        request=request,
        name="tutor/admin/approvals_list.html",
        context={
            **data,
            "approval_status_labels": _APPROVAL_STATUS_LABELS,
            "approval_op_labels": _APPROVAL_OP_LABELS,
            "scope_labels": _SCOPE_LABELS,
            "vps_key_configured": is_vps_approval_configured(),
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/approvals/{request_id}", response_class=HTMLResponse)
def get_approval_detail_page(
    request: Request,
    request_id: str,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(
        require_any_permission("staff.view", "staff.create", "staff.edit", "staff.suspend", "roles.manage", "audit.view")
    ),
    current_session: UserSession = Depends(get_current_session),
):
    from app.services.vps_approval_service import expire_stale_approval_requests

    expire_stale_approval_requests(db, commit=True)
    req = get_approval_request_by_id_or_code(db, request_id)
    if req is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Approval request not found.")
    requester = db.query(User).filter(User.id == req.requester_id).first() if req.requester_id else None
    return templates.TemplateResponse(
        request=request,
        name="tutor/admin/approval_detail.html",
        context={
            "approval": req,
            "summary": req.summary_json or {},
            "requester": requester,
            "ssh_command": format_ssh_approval_command(req.request_code),
            "expires_at_iso": _as_utc(req.expires_at).isoformat(),
            "approval_status_labels": _APPROVAL_STATUS_LABELS,
            "approval_op_labels": _APPROVAL_OP_LABELS,
            "scope_labels": _SCOPE_LABELS,
            "perm_registry": PERMISSION_REGISTRY,
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/approvals/{request_id}/status", response_class=HTMLResponse)
def get_approval_status_partial(
    request: Request,
    request_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(
        require_any_permission("staff.view", "staff.create", "staff.edit", "staff.suspend", "roles.manage", "audit.view")
    ),
    current_session: UserSession = Depends(get_current_session),
):
    from app.services.vps_approval_service import expire_stale_approval_requests

    expire_stale_approval_requests(db, commit=True)
    req = get_approval_request_by_id_or_code(db, request_id)
    if req is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Approval request not found.")
    return templates.TemplateResponse(
        request=request,
        name="partials/approval_status_banner.html",
        context={
            "approval": req,
            "expires_at_iso": _as_utc(req.expires_at).isoformat(),
            "approval_status_labels": _APPROVAL_STATUS_LABELS,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/approvals/{request_id}/cancel")
def post_cancel_approval_ui(
    request: Request,
    request_id: uuid.UUID,
    reason: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(
        require_any_permission("staff.view", "staff.create", "staff.edit", "staff.suspend", "roles.manage")
    ),
):
    try:
        cancel_approval_request(
            db,
            current_user,
            request_id,
            reason=reason,
            ip_address=get_client_ip(request),
        )
        return _redirect(f"/tutor/admin/approvals/{request_id}", msg="Approval request cancelled.")
    except (RbacError, VpsApprovalError) as exc:
        return _redirect(f"/tutor/admin/approvals/{request_id}", err=str(exc))


# ---------------------------------------------------------------------------
# 3. Audit Log Viewer (/tutor/admin/audit)
# ---------------------------------------------------------------------------

@router.get("/audit", response_class=HTMLResponse)
def get_admin_audit_logs_page(
    request: Request,
    action: str = "",
    page: int = 1,
    per_page: int = 50,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("audit.view")),
    current_session: UserSession = Depends(get_current_session),
):
    safe_page = max(1, int(page or 1))
    safe_per_page = max(10, min(100, int(per_page or 50)))
    clean_action = (action or "").strip()

    count_query = db.query(RbacAuditLog)
    if clean_action:
        count_query = count_query.filter(RbacAuditLog.action == clean_action)
    total = int(count_query.count() or 0)
    total_pages = max(1, (total + safe_per_page - 1) // safe_per_page)
    safe_page = min(safe_page, total_pages)

    raw_logs = list_rbac_audit_logs(
        db,
        action=clean_action or None,
        limit=safe_per_page,
        offset=(safe_page - 1) * safe_per_page,
    )
    entries = enrich_audit_logs(db, raw_logs)

    return templates.TemplateResponse(
        request=request,
        name="tutor/admin/audit_logs.html",
        context={
            "entries": entries,
            "total": total,
            "page": safe_page,
            "per_page": safe_per_page,
            "total_pages": total_pages,
            "selected_action": clean_action,
            "audit_labels": _AUDIT_ACTION_LABELS,
            "current_user": current_user,
            "current_session": current_session,
        },
    )

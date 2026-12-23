"""Administrator UI router for Teacher Management (/tutor/admin/teachers/*)."""
from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from app.core.database import get_db
from app.core.dependencies import (
    get_current_session,
    get_form_data,
    require_permission,
    require_tutor,
    verify_csrf_token,
)
from app.core.rate_limit import get_client_ip
from app.core.templates import templates
from app.models.rbac import Role
from app.models.session import UserSession
from app.models.user import User
from app.services.academic_service import SUPPORTED_GRADES, list_subjects, list_tracks
from app.services.qa_service import QaError, bulk_reassign_teacher_open_questions
from app.services.rbac_service import (
    RbacError,
    assign_staff_roles,
    get_role_by_id,
    list_roles,
    set_staff_active_status,
)
from app.services.teacher_service import (
    TeacherError,
    TeacherNotFoundError,
    get_teacher_detail,
    list_teachers_with_stats,
    update_teacher_availability,
    update_teacher_profile,
    update_teacher_student_scope,
    update_teacher_subjects,
)
from app.services.user_service import list_students
from app.services.vps_approval_service import (
    VpsApprovalError,
    does_role_assignment_require_approval,
    is_vps_approval_configured,
    request_assign_staff_roles_approval,
    request_create_staff_approval,
    request_reactivate_staff_approval,
)

router = APIRouter(
    prefix="/tutor/admin/teachers",
    tags=["tutor-teachers"],
    dependencies=[Depends(require_tutor), Depends(verify_csrf_token)],
)


def _redirect(path: str, *, msg: Optional[str] = None, err: Optional[str] = None) -> RedirectResponse:
    parts = []
    if msg:
        parts.append(f"msg={quote(msg, safe='')}")
    if err:
        parts.append(f"err={quote(err, safe='')}")
    return RedirectResponse(
        url=f"{path}?{'&'.join(parts)}" if parts else path,
        status_code=status.HTTP_303_SEE_OTHER,
    )


def _parse_uuid(raw: Optional[str]) -> Optional[uuid.UUID]:
    if not raw or not str(raw).strip():
        return None
    try:
        return uuid.UUID(str(raw).strip())
    except ValueError:
        return None


def _parse_subject_configs_from_form(form_data, all_subjects) -> List[Dict[str, Any]]:
    selected_sids = {str(x).strip() for x in form_data.getlist("subject_ids") if str(x).strip()}
    configs: List[Dict[str, Any]] = []
    for s in all_subjects:
        sid_str = str(s.id)
        if sid_str not in selected_sids:
            continue
        grades = [str(g).strip() for g in form_data.getlist(f"grades_{sid_str}") if str(g).strip()]
        tracks = [str(t).strip() for t in form_data.getlist(f"tracks_{sid_str}") if str(t).strip()]
        configs.append(
            {
                "subject_id": sid_str,
                "allowed_grades": grades,
                "allowed_track_ids": tracks,
                "is_active": True,
            }
        )
    return configs


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def get_teachers_list_page(
    request: Request,
    q: str = "",
    subject_id: Optional[str] = None,
    grade: str = "",
    status_filter: str = "all",
    availability_filter: str = "all",
    page: int = 1,
    per_page: int = 20,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("teachers.view")),
    current_session: UserSession = Depends(get_current_session),
):
    parsed_sid = _parse_uuid(subject_id)
    listing = list_teachers_with_stats(
        db,
        search=q,
        subject_id=parsed_sid,
        grade=grade,
        status_filter=status_filter,
        availability_filter=availability_filter,
        page=page,
        per_page=per_page,
    )
    return templates.TemplateResponse(
        request=request,
        name="tutor/admin/teachers_list.html",
        context={
            **listing,
            "subjects": list_subjects(db),
            "supported_grades": SUPPORTED_GRADES,
            "search_query": q,
            "selected_subject_id": str(parsed_sid) if parsed_sid else "",
            "selected_grade": grade,
            "selected_status": status_filter,
            "selected_availability": availability_filter,
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/create", response_class=HTMLResponse)
def get_create_teacher_page(
    request: Request,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("teachers.create")),
    current_session: UserSession = Depends(get_current_session),
):
    teacher_role = db.query(Role).filter(Role.slug == "teacher").first()
    return templates.TemplateResponse(
        request=request,
        name="tutor/admin/teacher_create.html",
        context={
            "subjects": list_subjects(db),
            "tracks": list_tracks(db),
            "students": list_students(db, include_inactive=False),
            "supported_grades": SUPPORTED_GRADES,
            "teacher_role": teacher_role,
            "vps_configured": is_vps_approval_configured(),
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/create")
def post_create_teacher(
    request: Request,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("teachers.create")),
):
    full_name = str(form_data.get("full_name") or "").strip()
    username = str(form_data.get("username") or "").strip()
    email = str(form_data.get("email") or "").strip() or None
    password = str(form_data.get("password") or "")
    confirm_password = str(form_data.get("confirm_password") or "")
    timezone_name = str(form_data.get("timezone") or "Asia/Tehran").strip() or "Asia/Tehran"
    bio = str(form_data.get("bio") or "").strip()
    student_scope_mode = str(form_data.get("student_scope_mode") or "all_eligible").strip()
    is_available = str(form_data.get("is_available") or "").lower() in ("1", "true", "on", "yes")
    daily_capacity_raw = str(form_data.get("daily_capacity") or "").strip()

    if password != confirm_password:
        return _redirect("/tutor/admin/teachers/create", err="Passwords do not match.")

    teacher_role = db.query(Role).filter(Role.slug == "teacher").first()
    if teacher_role is None:
        return _redirect("/tutor/admin/teachers/create", err="Built-in teacher role is not initialized.")

    all_subjects = list_subjects(db)
    subject_configs = _parse_subject_configs_from_form(form_data, all_subjects)
    assigned_student_ids = [
        str(x).strip() for x in form_data.getlist("assigned_student_ids") if str(x).strip()
    ]

    teacher_config = {
        "bio": bio,
        "student_scope_mode": student_scope_mode,
        "is_available": is_available,
        "daily_capacity": daily_capacity_raw or None,
        "subjects": subject_configs,
        "assigned_student_ids": assigned_student_ids,
    }
    try:
        req = request_create_staff_approval(
            db,
            current_user,
            username=username,
            full_name=full_name,
            password=password,
            email=email,
            timezone_name=timezone_name,
            role_ids=[teacher_role.id],
            scope_type="none",
            teacher_config=teacher_config,
            ip_address=get_client_ip(request),
        )
        return _redirect(
            "/tutor/admin/approvals",
            msg=f"درخواست ایجاد دبیر با کد {req.request_code} ثبت شد و منتظر تأیید VPS است.",
        )
    except (RbacError, TeacherError, VpsApprovalError, ValueError) as exc:
        return _redirect("/tutor/admin/teachers/create", err=str(exc))


@router.get("/{teacher_id}", response_class=HTMLResponse)
def get_teacher_detail_page(
    teacher_id: uuid.UUID,
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("teachers.view")),
    current_session: UserSession = Depends(get_current_session),
):
    detail = get_teacher_detail(db, teacher_id)
    if detail is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Teacher not found.")

    subj_map = {str(sa.subject_id): sa for sa in detail["subject_assignments"]}
    other_teachers = [
        item["user"]
        for item in list_teachers_with_stats(db, status_filter="active", per_page=100)["items"]
        if item["user"].id != teacher_id
    ]
    all_roles = [r for r in list_roles(db) if not r.is_owner_role]

    from app.models.org_chart import OrgRelationship, OrgTeam
    from app.models.rbac import StaffStudentAssignment, StaffUserRole
    from app.models.user import UserRole
    from sqlalchemy import func as sa_func

    stu_counts = dict(
        db.query(StaffStudentAssignment.staff_user_id, sa_func.count(StaffStudentAssignment.student_id))
        .group_by(StaffStudentAssignment.staff_user_id)
        .all()
    )
    existing_links = {
        r.source_user_id: r
        for r in db.query(OrgRelationship)
        .filter(
            OrgRelationship.target_user_id == teacher_id,
            OrgRelationship.relationship_type == "advisor_teacher",
            OrgRelationship.status.in_(("active", "pending_vps", "suspended")),
        )
        .all()
    }
    advisor_role_user_ids = {
        row[0]
        for row in db.query(StaffUserRole.user_id)
        .join(Role, Role.id == StaffUserRole.role_id)
        .filter(Role.slug == "academic_advisor")
        .all()
    }
    team_advisor_ids = {row[0] for row in db.query(OrgTeam.advisor_user_id).all()}
    candidate_advisor_ids = (
        advisor_role_user_ids
        | set(stu_counts.keys())
        | team_advisor_ids
        | set(existing_links.keys())
    )
    q_filter = User.is_owner.is_(True)
    if candidate_advisor_ids:
        q_filter = q_filter | User.id.in_(candidate_advisor_ids)
    advisor_users = (
        db.query(User)
        .filter(
            User.role == UserRole.TUTOR,
            User.is_active.is_(True),
            User.id != teacher_id,
            q_filter,
        )
        .order_by(User.is_owner.desc(), User.full_name.asc())
        .all()
    )
    advisor_options = []
    has_active_advisor_links = False
    for adv in advisor_users:
        rel = existing_links.get(adv.id)
        rel_status = rel.status if rel else None
        if rel_status == "active":
            has_active_advisor_links = True
        advisor_options.append(
            {
                "user": adv,
                "is_owner": bool(adv.is_owner),
                "student_count": int(stu_counts.get(adv.id, 0)),
                "relationship_id": str(rel.id) if rel else None,
                "relationship_status": rel_status,
            }
        )

    return templates.TemplateResponse(
        request=request,
        name="tutor/admin/teacher_detail.html",
        context={
            **detail,
            "subject_assignments_map": subj_map,
            "all_subjects": list_subjects(db),
            "tracks": list_tracks(db),
            "students": list_students(db, include_inactive=False),
            "supported_grades": SUPPORTED_GRADES,
            "all_roles": all_roles,
            "other_teachers": other_teachers,
            "advisor_options": advisor_options,
            "has_active_advisor_links": has_active_advisor_links,
            "can_manage_teacher_advisors": bool(current_user.is_owner),
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/{teacher_id}/profile")
def post_update_teacher_profile(
    teacher_id: uuid.UUID,
    request: Request,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("teachers.edit")),
):
    full_name = str(form_data.get("full_name") or "").strip()
    email = str(form_data.get("email") or "").strip()
    bio = str(form_data.get("bio") or "")
    remove_avatar = str(form_data.get("remove_avatar") or "").lower() in ("1", "true", "on", "yes")
    avatar = form_data.get("avatar")
    avatar_file: Optional[UploadFile] = avatar if isinstance(avatar, UploadFile) and avatar.filename else None
    try:
        update_teacher_profile(
            db,
            current_user,
            teacher_id,
            full_name=full_name,
            email=email,
            bio=bio,
            avatar_upload=avatar_file,
            remove_avatar=remove_avatar,
            ip_address=get_client_ip(request),
        )
        return _redirect(f"/tutor/admin/teachers/{teacher_id}", msg="پروفایل دبیر با موفقیت ذخیره شد.")
    except (TeacherError, HTTPException) as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return _redirect(f"/tutor/admin/teachers/{teacher_id}", err=str(detail))


@router.post("/{teacher_id}/subjects")
def post_update_teacher_subjects(
    teacher_id: uuid.UUID,
    request: Request,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("teachers.edit")),
):
    all_subjects = list_subjects(db)
    configs = _parse_subject_configs_from_form(form_data, all_subjects)
    try:
        res = update_teacher_subjects(
            db, current_user, teacher_id, configs, ip_address=get_client_ip(request)
        )
        message = "دروس و پایه‌های مجاز دبیر به‌روزرسانی شد."
        if res["affected_open_questions"] > 0:
            message += f" ({res['affected_open_questions']} پرسش باز در دروس حذف‌شده باقی مانده است؛ در صورت نیاز بازتخصیص دهید.)"
        return _redirect(f"/tutor/admin/teachers/{teacher_id}", msg=message)
    except TeacherError as exc:
        return _redirect(f"/tutor/admin/teachers/{teacher_id}", err=str(exc))


@router.post("/{teacher_id}/advisors")
def post_update_teacher_advisors(
    teacher_id: uuid.UUID,
    request: Request,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("org.relationships")),
):
    from app.models.org_chart import OrgRelationship
    from app.services.org_chart_service import OrgError
    from app.services.org_relationship_service import (
        create_relationship,
        remove_relationship,
        suspend_or_resume_relationship,
    )

    if not current_user.is_owner:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the Owner can manage advisor sharing.")

    detail = get_teacher_detail(db, teacher_id)
    if detail is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Teacher not found.")

    selected_ids = set()
    for raw in form_data.getlist("advisor_ids"):
        s = str(raw).strip()
        if not s:
            continue
        try:
            selected_ids.add(uuid.UUID(s))
        except ValueError:
            return _redirect(f"/tutor/admin/teachers/{teacher_id}", err="شناسه مشاور نامعتبر است.")
    selected_ids.discard(teacher_id)

    existing_links = {
        r.source_user_id: r
        for r in db.query(OrgRelationship)
        .filter(
            OrgRelationship.target_user_id == teacher_id,
            OrgRelationship.relationship_type == "advisor_teacher",
            OrgRelationship.status.in_(("active", "pending_vps", "suspended")),
        )
        .all()
    }

    ip_addr = get_client_ip(request)
    created_codes = []
    removed_count = 0
    resumed_count = 0
    try:
        for adv_id, rel in list(existing_links.items()):
            if adv_id not in selected_ids:
                if rel.status in ("active", "pending_vps"):
                    remove_relationship(db, current_user, rel.id, ip_address=ip_addr)
                    removed_count += 1
            elif rel.status == "suspended":
                suspend_or_resume_relationship(db, current_user, rel.id, suspend=False, ip_address=ip_addr)
                resumed_count += 1
        for adv_id in sorted(selected_ids, key=str):
            if adv_id in existing_links:
                continue
            res = create_relationship(
                db,
                current_user,
                {
                    "source_user_id": str(adv_id),
                    "target_user_id": str(teacher_id),
                    "relationship_type": "advisor_teacher",
                    "permission_keys": ["qa.view_assigned", "qa.answer", "qa.templates"],
                    "student_scope_mode": "team_all",
                    "auto_include_future_students": True,
                },
                ip_address=ip_addr,
            )
            if res.get("request_code"):
                created_codes.append(res["request_code"])
    except (OrgError, RbacError, VpsApprovalError) as exc:
        return _redirect(f"/tutor/admin/teachers/{teacher_id}", err=str(exc))

    parts = []
    if created_codes:
        parts.append(f"درخواست اتصال برای تأیید VPS ثبت شد: {', '.join(created_codes)}")
    if resumed_count:
        parts.append(f"{resumed_count} اتصال معلق فعال شد.")
    if removed_count:
        parts.append(f"{removed_count} اتصال حذف شد.")
    if not parts:
        parts.append("تغییری در مشاوران مجاز دبیر ثبت نشد.")
    return _redirect(f"/tutor/admin/teachers/{teacher_id}", msg=" | ".join(parts))


@router.post("/{teacher_id}/students")
def post_update_teacher_students(
    teacher_id: uuid.UUID,
    request: Request,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("teachers.edit")),
):
    scope_mode = str(form_data.get("student_scope_mode") or "all_eligible").strip()
    sids = []
    for raw in form_data.getlist("student_ids"):
        u = _parse_uuid(raw)
        if u is not None:
            sids.append(u)
    try:
        update_teacher_student_scope(
            db,
            current_user,
            teacher_id,
            student_scope_mode=scope_mode,
            student_ids=sids,
            ip_address=get_client_ip(request),
        )
        return _redirect(f"/tutor/admin/teachers/{teacher_id}", msg="محدوده دانش‌آموزان مجاز ذخیره شد.")
    except TeacherError as exc:
        return _redirect(f"/tutor/admin/teachers/{teacher_id}", err=str(exc))


@router.post("/{teacher_id}/availability")
def post_update_teacher_availability(
    teacher_id: uuid.UUID,
    request: Request,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("teachers.edit")),
):
    is_available = str(form_data.get("is_available") or "").lower() in ("1", "true", "on", "yes")
    daily_cap = form_data.get("daily_capacity")
    try:
        update_teacher_availability(
            db,
            current_user,
            teacher_id,
            is_available=is_available,
            daily_capacity=daily_cap,
            update_capacity=True,
            ip_address=get_client_ip(request),
        )
        return _redirect(f"/tutor/admin/teachers/{teacher_id}", msg="وضعیت در دسترس بودن و ظرفیت روزانه ذخیره شد.")
    except TeacherError as exc:
        return _redirect(f"/tutor/admin/teachers/{teacher_id}", err=str(exc))


@router.post("/{teacher_id}/roles")
def post_update_teacher_roles(
    teacher_id: uuid.UUID,
    request: Request,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("staff.edit")),
):
    target = db.get(User, teacher_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Teacher not found.")
    role_ids = [u for r in form_data.getlist("role_ids") if (u := _parse_uuid(r)) is not None]
    roles = [r for rid in role_ids if (r := get_role_by_id(db, rid)) is not None]
    try:
        needs_approval, _ = does_role_assignment_require_approval(db, target, roles)
        if needs_approval:
            req = request_assign_staff_roles_approval(
                db, current_user, teacher_id, role_ids=role_ids, ip_address=get_client_ip(request)
            )
            return _redirect(
                "/tutor/admin/approvals",
                msg=f"درخواست افزایش دسترسی با کد {req.request_code} ثبت شد و منتظر تأیید VPS است.",
            )
        assign_staff_roles(
            db, current_user, teacher_id, role_ids=role_ids, ip_address=get_client_ip(request)
        )
        return _redirect(f"/tutor/admin/teachers/{teacher_id}", msg="نقش‌های دبیر به‌روزرسانی شد.")
    except (RbacError, VpsApprovalError) as exc:
        return _redirect(f"/tutor/admin/teachers/{teacher_id}", err=str(exc))


@router.post("/{teacher_id}/status")
def post_toggle_teacher_status(
    teacher_id: uuid.UUID,
    request: Request,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("teachers.suspend")),
):
    action = str(form_data.get("action") or "").strip().lower()
    reassign_open = str(form_data.get("reassign_open") or "").lower() in ("1", "true", "on", "yes")
    try:
        if action == "suspend":
            set_staff_active_status(
                db, current_user, teacher_id, is_active=False, ip_address=get_client_ip(request)
            )
            from app.services.teacher_service import get_or_create_teacher_profile

            prof = get_or_create_teacher_profile(db, teacher_id)
            prof.is_available = False
            db.commit()
            msg = "حساب دبیر تعلیق شد و همه نشست‌های فعال لغو گردید."
            if reassign_open:
                res = bulk_reassign_teacher_open_questions(db, current_user, teacher_id)
                msg += f" ({res['reassigned']} پرسش بازتخصیص یافت، {res['pending']} پرسش در انتظار تخصیص قرار گرفت.)"
            return _redirect(f"/tutor/admin/teachers/{teacher_id}", msg=msg)
        if action == "reactivate":
            req = request_reactivate_staff_approval(
                db, current_user, teacher_id, ip_address=get_client_ip(request)
            )
            return _redirect(
                "/tutor/admin/approvals",
                msg=f"درخواست فعال‌سازی مجدد دبیر با کد {req.request_code} ثبت شد.",
            )
        return _redirect(f"/tutor/admin/teachers/{teacher_id}", err="Invalid action.")
    except (RbacError, QaError, VpsApprovalError, TeacherError) as exc:
        return _redirect(f"/tutor/admin/teachers/{teacher_id}", err=str(exc))


@router.post("/{teacher_id}/reassign-open")
def post_reassign_teacher_open(
    teacher_id: uuid.UUID,
    request: Request,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("qa.reassign")),
):
    target_tid = _parse_uuid(str(form_data.get("target_teacher_id") or ""))
    try:
        res = bulk_reassign_teacher_open_questions(
            db, current_user, teacher_id, target_teacher_id=target_tid
        )
        return _redirect(
            f"/tutor/admin/teachers/{teacher_id}",
            msg=f"{res['reassigned']} پرسش بازتخصیص یافت و {res['pending']} پرسش در وضعیت انتظار تخصیص قرار گرفت.",
        )
    except QaError as exc:
        return _redirect(f"/tutor/admin/teachers/{teacher_id}", err=str(exc))

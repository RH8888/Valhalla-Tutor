import uuid
from datetime import datetime
from typing import List, Optional
from urllib.parse import quote
from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import (
    enforce_student_scope,
    get_current_session,
    get_current_user,
    require_permission,
    require_tutor,
    verify_csrf_token,
)
from app.core.i18n import get_locale_from_request, to_ascii_digits
from app.core.rate_limit import get_client_ip
from app.core.timezone import to_utc
from app.services.rbac_service import get_accessible_student_ids, user_has_permission
from app.core.security import is_safe_redirect_url  # noqa: F401
from app.core.templates import templates
from app.models.billing import Invoice
from app.models.session import UserSession
from app.models.user import User
from app.services.academic_service import (
    assign_student_track,
    customize_student_subjects,
    get_student_effective_subjects,
    list_subjects,
    list_tracks,
    reset_student_subjects_to_track,
)
from app.services.billing_service import (
    BillingError,
    issue_invoice_for_student,
    mark_invoice_paid_manual,
)
from app.services.plan_service import (
    PlanValidationError,
    get_assignment,
    get_assignment_audit_logs,
    reset_assignment_completion,
)
from app.services.meeting_service import (
    get_dashboard_meetings,
)
from app.services.student_360_service import (
    Student360Error,
    Student360NotFoundError,
    Student360PermissionError,
    Student360ValidationError,
    create_student_staff_note,
    get_student_360_analytics,
    get_student_360_communication,
    get_student_360_finance,
    get_student_360_overview,
    get_student_360_study_data,
    get_student_360_timeline,
    get_visible_tabs,
    resolve_student_360_viewer_context,
    toggle_student_followup_done,
)
from app.services.auth_service import (
    get_online_user_ids,
    list_active_sessions_for_user,
    revoke_all_user_sessions,
    revoke_session_by_id,
)
from app.services.two_factor_service import reset_user_two_factor
from app.services.user_service import (
    UserAlreadyExistsError,
    UserNotFoundError,
    create_student,
    get_student_by_id,
    list_students,
    reset_student_password,
    set_student_active_status,
    update_student_grade,
)

router = APIRouter(
    prefix="/tutor",
    tags=["tutor"],
    dependencies=[Depends(require_tutor), Depends(verify_csrf_token)],
)


@router.get("/students", response_class=HTMLResponse)
def get_students_list(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.view")),
    current_session: UserSession = Depends(get_current_session),
):
    accessible_ids = get_accessible_student_ids(db, current_user, permission_key="students.view")
    students = list_students(db, include_inactive=True, student_ids=accessible_ids)
    online_student_ids = get_online_user_ids(db, [s.id for s in students])
    meeting_dashboard = (
        get_dashboard_meetings(db, current_user)
        if user_has_permission(db, current_user, "meetings.view")
        else None
    )
    radar_summary = None
    radar_priority_alerts = []
    radar_rule_defs = {}
    if user_has_permission(db, current_user, "radar.view"):
        try:
            from app.services.radar_service import (
                RADAR_RULE_DEFS_BY_KEY,
                get_radar_dashboard_summary,
                list_radar_alerts,
            )

            radar_summary = get_radar_dashboard_summary(db, current_user)
            radar_listing = list_radar_alerts(
                db,
                current_user,
                tab="all",
                status_filter="active",
                sort="priority",
                page=1,
                per_page=5,
            )
            radar_priority_alerts = radar_listing.get("items", [])
            radar_rule_defs = RADAR_RULE_DEFS_BY_KEY
        except Exception:
            radar_summary = None
            radar_priority_alerts = []
            radar_rule_defs = {}
    return templates.TemplateResponse(
        request=request,
        name="tutor/students/list.html",
        context={
            "students": students,
            "online_student_ids": online_student_ids,
            "meeting_dashboard": meeting_dashboard,
            "radar_summary": radar_summary,
            "radar_priority_alerts": radar_priority_alerts,
            "radar_rule_defs": radar_rule_defs,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/students/create", response_class=HTMLResponse)
def get_create_student_page(
    request: Request,
    current_user: User = Depends(require_permission("students.create")),
    current_session: UserSession = Depends(get_current_session),
):
    return templates.TemplateResponse(
        request=request,
        name="tutor/students/create.html",
        context={
            "error": None,
            "supported_grades": ["10", "11", "12", "Konkur"],
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/students")
def post_create_student(
    request: Request,
    full_name: str = Form(...),
    username: str = Form(...),
    password: str = Form(...),
    grade: Optional[str] = Form("12"),
    email: Optional[str] = Form(None),
    timezone: str = Form("Asia/Tehran"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.create")),
    current_session: UserSession = Depends(get_current_session),
):
    clean_grade = (grade or "12").strip()
    if clean_grade.lower() in ("konkur", "graduate") or clean_grade in ("فارغ‌التحصیل", "فارغ التحصیل", "پشت کنکور"):
        clean_grade = "Konkur"
    if clean_grade not in ["10", "11", "12", "Konkur"]:
        return templates.TemplateResponse(
            request=request,
            name="tutor/students/create.html",
            context={
                "error": "A valid academic grade (10, 11, 12, or Konkur) is required.",
                "full_name": full_name,
                "username": username,
                "email": email,
                "grade": grade,
                "timezone": timezone,
                "supported_grades": ["10", "11", "12", "Konkur"],
                "current_user": current_user,
                "current_session": current_session,
            },
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    try:
        student = create_student(
            db=db,
            username=username,
            full_name=full_name,
            password=password,
            email=email,
            timezone=timezone,
            grade=clean_grade,
        )
        return RedirectResponse(
            url=f"/tutor/students/{student.id}?msg=Student account created",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    except (UserAlreadyExistsError, ValueError) as exc:
        return templates.TemplateResponse(
            request=request,
            name="tutor/students/create.html",
            context={
                "error": str(exc),
                "full_name": full_name,
                "username": username,
                "email": email,
                "grade": grade,
                "timezone": timezone,
                "supported_grades": ["10", "11", "12", "Konkur"],
                "current_user": current_user,
                "current_session": current_session,
            },
            status_code=status.HTTP_400_BAD_REQUEST,
        )


def _parse_optional_uuid(raw: Optional[str]) -> Optional[uuid.UUID]:
    if not raw or not str(raw).strip():
        return None
    try:
        return uuid.UUID(str(raw).strip())
    except ValueError:
        return None


def _parse_optional_dt(raw: Optional[str]) -> Optional[datetime]:
    val = (raw or "").strip()
    if not val:
        return None
    try:
        parsed = datetime.fromisoformat(val)
        return to_utc(parsed) if parsed.tzinfo else to_utc(parsed.astimezone())
    except ValueError:
        return None


def _parse_optional_int(raw: Optional[str]) -> Optional[int]:
    if raw is None:
        return None
    cleaned = to_ascii_digits(raw).replace(",", "").replace("٬", "").strip()
    if not cleaned:
        return None
    try:
        return int(cleaned)
    except ValueError as exc:
        raise ValueError("Invalid numeric value.") from exc


@router.get("/students/{student_id}", response_class=HTMLResponse)
def get_student_detail(
    request: Request,
    student_id: uuid.UUID,
    tab: str = "overview",
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.view")),
    current_session: UserSession = Depends(get_current_session),
):
    student = enforce_student_scope(db, current_user, student_id, permission_key="students.view")
    try:
        viewer = resolve_student_360_viewer_context(db, current_user, student)
    except Student360PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))

    locale = get_locale_from_request(request)
    visible_tabs = get_visible_tabs(viewer)
    active_tab = tab if tab in visible_tabs else "overview"

    overview = get_student_360_overview(db, student, viewer, locale=locale)
    study_data = get_student_360_study_data(db, student, viewer)

    can_edit_student = viewer.can("students.edit")
    can_manage_status = viewer.can("students.manage_status")
    tracks = list_tracks(db) if can_edit_student else []
    all_subjects = list_subjects(db) if can_edit_student else []
    effective_subjects = overview["effective_subjects"]
    custom_subject_ids = {s.id for s in student.custom_subjects} if can_edit_student else set()
    student_sessions = list_active_sessions_for_user(db, student.id) if can_manage_status else []
    student_is_online = student.id in get_online_user_ids(db, [student.id])

    return templates.TemplateResponse(
        request=request,
        name="tutor/students/detail.html",
        context={
            "student": student,
            "student_is_online": student_is_online,
            "viewer": viewer,
            "visible_tabs": visible_tabs,
            "active_tab": active_tab,
            "overview": overview,
            "study_data": study_data,
            "monitoring": study_data["monitoring"] if study_data else None,
            "tracks": tracks,
            "all_subjects": all_subjects,
            "effective_subjects": effective_subjects,
            "custom_subject_ids": custom_subject_ids,
            "student_sessions": student_sessions,
            "supported_grades": ["10", "11", "12", "Konkur"],
            "message": msg,
            "error": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/students/{student_id}/360/analytics", response_class=JSONResponse)
def get_student_360_analytics_api(
    request: Request,
    student_id: uuid.UUID,
    range: str = "30d",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    subject_id: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.view")),
):
    student = enforce_student_scope(db, current_user, student_id, permission_key="students.view")
    try:
        viewer = resolve_student_360_viewer_context(db, current_user, student)
        parsed_sub_id = _parse_optional_uuid(subject_id)
        if subject_id and subject_id.strip() and parsed_sub_id is None:
            raise Student360ValidationError("Invalid subject_id.")
        payload = get_student_360_analytics(
            db,
            student,
            viewer,
            range_key=range,
            start_date_str=start_date,
            end_date_str=end_date,
            subject_id=parsed_sub_id,
            locale=get_locale_from_request(request),
        )
        return JSONResponse(content=payload)
    except Student360PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except (Student360ValidationError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get("/students/{student_id}/360/tab/communication", response_class=HTMLResponse)
def get_student_360_communication_partial(
    request: Request,
    student_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.view")),
    current_session: UserSession = Depends(get_current_session),
):
    student = enforce_student_scope(db, current_user, student_id, permission_key="students.view")
    try:
        viewer = resolve_student_360_viewer_context(db, current_user, student)
        comm = get_student_360_communication(db, student, viewer)
    except Student360PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    return templates.TemplateResponse(
        request=request,
        name="tutor/students/partials/s360_communication.html",
        context={
            "student": student,
            "viewer": viewer,
            "comm": comm,
            "s360_msg": None,
            "s360_err": None,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/students/{student_id}/360/tab/finance", response_class=HTMLResponse)
def get_student_360_finance_partial(
    request: Request,
    student_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.view")),
    _billing_check: User = Depends(require_permission("billing.view")),
    current_session: UserSession = Depends(get_current_session),
):
    enforce_student_scope(db, current_user, student_id, permission_key="billing.view")
    student = enforce_student_scope(db, current_user, student_id, permission_key="students.view")
    try:
        viewer = resolve_student_360_viewer_context(db, current_user, student)
        finance = get_student_360_finance(db, student, viewer)
    except Student360PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    return templates.TemplateResponse(
        request=request,
        name="tutor/students/partials/s360_finance.html",
        context={
            "student": student,
            "viewer": viewer,
            "finance": finance,
            "s360_msg": None,
            "s360_err": None,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/students/{student_id}/360/tab/timeline", response_class=HTMLResponse)
def get_student_360_timeline_partial(
    request: Request,
    student_id: uuid.UUID,
    category: str = "all",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.view")),
    current_session: UserSession = Depends(get_current_session),
):
    student = enforce_student_scope(db, current_user, student_id, permission_key="students.view")
    try:
        viewer = resolve_student_360_viewer_context(db, current_user, student)
    except Student360PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    timeline = get_student_360_timeline(
        db,
        student,
        viewer,
        category=category,
        locale=get_locale_from_request(request),
    )
    return templates.TemplateResponse(
        request=request,
        name="tutor/students/partials/s360_timeline.html",
        context={
            "student": student,
            "viewer": viewer,
            "timeline": timeline,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/students/{student_id}/360/notes", response_class=HTMLResponse)
def post_student_360_note(
    request: Request,
    student_id: uuid.UUID,
    note: str = Form(""),
    action_type: str = Form("note"),
    reminder_at: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.view")),
    _fu_check: User = Depends(require_permission("radar.followups")),
    current_session: UserSession = Depends(get_current_session),
):
    enforce_student_scope(db, current_user, student_id, permission_key="radar.followups")
    student = enforce_student_scope(db, current_user, student_id, permission_key="students.view")
    s360_msg = None
    s360_err = None
    try:
        viewer = resolve_student_360_viewer_context(db, current_user, student)
        create_student_staff_note(
            db,
            current_user,
            student,
            note=note,
            action_type=action_type,
            reminder_at=_parse_optional_dt(reminder_at),
            ip_address=get_client_ip(request),
        )
        s360_msg = "Staff note saved."
    except Student360PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except Student360Error as exc:
        s360_err = str(exc)

    if request.headers.get("HX-Request"):
        comm = get_student_360_communication(db, student, viewer)
        return templates.TemplateResponse(
            request=request,
            name="tutor/students/partials/s360_communication.html",
            context={
                "student": student,
                "viewer": viewer,
                "comm": comm,
                "s360_msg": s360_msg,
                "s360_err": s360_err,
                "current_user": current_user,
                "current_session": current_session,
            },
        )
    if s360_err:
        return RedirectResponse(
            url=f"/tutor/students/{student_id}?tab=communication&err={quote(s360_err, safe='')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    return RedirectResponse(
        url=f"/tutor/students/{student_id}?tab=communication&msg={quote(s360_msg or '', safe='')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/students/{student_id}/360/notes/{followup_id}/complete", response_class=HTMLResponse)
def post_student_360_toggle_reminder(
    request: Request,
    student_id: uuid.UUID,
    followup_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.view")),
    _fu_check: User = Depends(require_permission("radar.followups")),
    current_session: UserSession = Depends(get_current_session),
):
    enforce_student_scope(db, current_user, student_id, permission_key="radar.followups")
    student = enforce_student_scope(db, current_user, student_id, permission_key="students.view")
    s360_msg = None
    s360_err = None
    try:
        viewer = resolve_student_360_viewer_context(db, current_user, student)
        toggle_student_followup_done(
            db,
            current_user,
            student.id,
            followup_id,
            ip_address=get_client_ip(request),
        )
        s360_msg = "Reminder updated."
    except Student360PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except Student360NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except Student360Error as exc:
        s360_err = str(exc)

    if request.headers.get("HX-Request"):
        comm = get_student_360_communication(db, student, viewer)
        return templates.TemplateResponse(
            request=request,
            name="tutor/students/partials/s360_communication.html",
            context={
                "student": student,
                "viewer": viewer,
                "comm": comm,
                "s360_msg": s360_msg,
                "s360_err": s360_err,
                "current_user": current_user,
                "current_session": current_session,
            },
        )
    return RedirectResponse(
        url=f"/tutor/students/{student_id}?tab=communication&msg={quote(s360_msg or '', safe='')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/students/{student_id}/360/finance/issue", response_class=HTMLResponse)
def post_student_360_issue_invoice(
    request: Request,
    student_id: uuid.UUID,
    title: Optional[str] = Form(None),
    base_amount: Optional[str] = Form(None),
    due_days: Optional[str] = Form(None),
    notes: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.view")),
    _bill_issue_check: User = Depends(require_permission("billing.issue")),
    current_session: UserSession = Depends(get_current_session),
):
    enforce_student_scope(db, current_user, student_id, permission_key="billing.issue")
    student = enforce_student_scope(db, current_user, student_id, permission_key="students.view")
    s360_msg = None
    s360_err = None
    try:
        viewer = resolve_student_360_viewer_context(db, current_user, student)
        parsed_amount = _parse_optional_int(base_amount)
        parsed_due = _parse_optional_int(due_days)
        inv = issue_invoice_for_student(
            db,
            student_id=student.id,
            title=title,
            base_amount=parsed_amount,
            due_days=parsed_due,
            notes=notes,
            respect_disabled=True,
        )
        s360_msg = f"Invoice issued: {inv.title}"
    except Student360PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except (BillingError, ValueError) as exc:
        s360_err = str(exc)

    if request.headers.get("HX-Request"):
        finance = get_student_360_finance(db, student, viewer)
        return templates.TemplateResponse(
            request=request,
            name="tutor/students/partials/s360_finance.html",
            context={
                "student": student,
                "viewer": viewer,
                "finance": finance,
                "s360_msg": s360_msg,
                "s360_err": s360_err,
                "current_user": current_user,
                "current_session": current_session,
            },
        )
    if s360_err:
        return RedirectResponse(
            url=f"/tutor/students/{student_id}?tab=finance&err={quote(s360_err, safe='')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    return RedirectResponse(
        url=f"/tutor/students/{student_id}?tab=finance&msg={quote(s360_msg or '', safe='')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/students/{student_id}/360/finance/{invoice_id}/mark-paid", response_class=HTMLResponse)
def post_student_360_mark_invoice_paid(
    request: Request,
    student_id: uuid.UUID,
    invoice_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.view")),
    _bill_settle_check: User = Depends(require_permission("billing.settle")),
    current_session: UserSession = Depends(get_current_session),
):
    enforce_student_scope(db, current_user, student_id, permission_key="billing.settle")
    student = enforce_student_scope(db, current_user, student_id, permission_key="students.view")
    inv_row = db.get(Invoice, invoice_id)
    if inv_row is None or inv_row.student_id != student.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found.")
    s360_msg = None
    s360_err = None
    try:
        viewer = resolve_student_360_viewer_context(db, current_user, student)
        inv = mark_invoice_paid_manual(db, invoice_id)
        s360_msg = f"Invoice marked paid: {inv.title}"
    except Student360PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except BillingError as exc:
        s360_err = str(exc)

    if request.headers.get("HX-Request"):
        finance = get_student_360_finance(db, student, viewer)
        return templates.TemplateResponse(
            request=request,
            name="tutor/students/partials/s360_finance.html",
            context={
                "student": student,
                "viewer": viewer,
                "finance": finance,
                "s360_msg": s360_msg,
                "s360_err": s360_err,
                "current_user": current_user,
                "current_session": current_session,
            },
        )
    if s360_err:
        return RedirectResponse(
            url=f"/tutor/students/{student_id}?tab=finance&err={quote(s360_err, safe='')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    return RedirectResponse(
        url=f"/tutor/students/{student_id}?tab=finance&msg={quote(s360_msg or '', safe='')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/students/{student_id}/sessions/revoke-all")
def post_revoke_all_student_sessions(
    student_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.manage_status")),
):
    student = enforce_student_scope(db, current_user, student_id, permission_key="students.manage_status")
    revoked_count = revoke_all_user_sessions(db, student.id)
    return RedirectResponse(
        url=f"/tutor/students/{student_id}?msg={quote(f'Revoked {revoked_count} active session(s) for student.', safe='')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/students/{student_id}/sessions/{session_id}/revoke")
def post_revoke_single_student_session(
    student_id: uuid.UUID,
    session_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.manage_status")),
):
    student = enforce_student_scope(db, current_user, student_id, permission_key="students.manage_status")
    ok = revoke_session_by_id(db, session_id=session_id, user_id=student.id)
    if not ok:
        return RedirectResponse(
            url=f"/tutor/students/{student_id}?err={quote('Active session not found or already revoked.', safe='')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    return RedirectResponse(
        url=f"/tutor/students/{student_id}?msg={quote('Student session revoked.', safe='')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/students/{student_id}/grade")
def post_update_student_grade(
    student_id: uuid.UUID,
    grade: str = Form(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.edit")),
):
    enforce_student_scope(db, current_user, student_id, permission_key="students.edit")
    try:
        update_student_grade(db, student_id=student_id, grade=grade)
        return RedirectResponse(
            url=f"/tutor/students/{student_id}?msg=Academic grade updated to Grade {grade.strip()}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    except Exception as exc:
        return RedirectResponse(
            url=f"/tutor/students/{student_id}?err={quote(str(exc), safe='')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )


@router.post("/students/{student_id}/assign-track")
def post_assign_student_track(
    student_id: uuid.UUID,
    track_id: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.edit")),
):
    enforce_student_scope(db, current_user, student_id, permission_key="students.edit")
    try:
        t_id = uuid.UUID(track_id.strip()) if track_id and track_id.strip() else None
        assign_student_track(db, student_id=student_id, track_id=t_id)
        return RedirectResponse(
            url=f"/tutor/students/{student_id}?msg=Academic track updated successfully",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    except Exception as exc:
        return RedirectResponse(
            url=f"/tutor/students/{student_id}?err={quote(str(exc), safe='')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )


@router.post("/students/{student_id}/customize-subjects")
def post_customize_student_subjects(
    student_id: uuid.UUID,
    subject_ids: List[uuid.UUID] = Form(default=[]),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.edit")),
):
    enforce_student_scope(db, current_user, student_id, permission_key="students.edit")
    try:
        customize_student_subjects(db, student_id=student_id, subject_ids=subject_ids)
        return RedirectResponse(
            url=f"/tutor/students/{student_id}?msg=Student subjects customized successfully",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    except Exception as exc:
        return RedirectResponse(
            url=f"/tutor/students/{student_id}?err={quote(str(exc), safe='')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )


@router.post("/students/{student_id}/reset-subjects")
def post_reset_student_subjects(
    student_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.edit")),
):
    enforce_student_scope(db, current_user, student_id, permission_key="students.edit")
    try:
        reset_student_subjects_to_track(db, student_id=student_id)
        return RedirectResponse(
            url=f"/tutor/students/{student_id}?msg=Student subjects reset to track defaults",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    except Exception as exc:
        return RedirectResponse(
            url=f"/tutor/students/{student_id}?err={quote(str(exc), safe='')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )


@router.post("/students/{student_id}/toggle-status")
def post_toggle_student_status(
    student_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.manage_status")),
):
    student = enforce_student_scope(db, current_user, student_id, permission_key="students.manage_status")

    new_status = not student.is_active
    set_student_active_status(db, student_id, new_status)
    action = "activated" if new_status else "deactivated"
    return RedirectResponse(
        url=f"/tutor/students/{student_id}?msg=Account successfully {action}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/students/{student_id}/reset-password")
def post_reset_student_password(
    student_id: uuid.UUID,
    new_password: str = Form(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.manage_status")),
):
    enforce_student_scope(db, current_user, student_id, permission_key="students.manage_status")
    if not new_password or not new_password.strip():
        return RedirectResponse(
            url=f"/tutor/students/{student_id}?err=Password cannot be empty",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    try:
        reset_student_password(db, student_id, new_password.strip())
        return RedirectResponse(
            url=f"/tutor/students/{student_id}?msg=Password reset successfully",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    except UserNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Student not found")
    except ValueError as exc:
        return RedirectResponse(
            url=f"/tutor/students/{student_id}?err={quote(str(exc), safe='')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )


@router.post("/assignments/{assignment_id}/reset-completion")
def post_reset_assignment_completion(
    assignment_id: uuid.UUID,
    request: Request,
    note: Optional[str] = Form(None),
    redirect_url: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("plans.edit")),
):
    assignment = get_assignment(db, assignment_id, tutor_id=None)
    if not assignment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")
    enforce_student_scope(db, current_user, assignment.student_id, permission_key="plans.edit")

    student_id = assignment.student_id
    try:
        reset_assignment_completion(
            db=db,
            assignment_id=assignment_id,
            tutor_id=None,
            note=note,
        )
    except PlanValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    if request.headers.get("HX-Request"):
        return HTMLResponse(
            f'<div id="assignment-status-{assignment_id}" class="text-xs text-amber-700 font-bold bg-amber-50 px-2 py-1 rounded border border-amber-200">Reset to Pending ✓</div>'
        )

    default_redirect = f"/tutor/students/{student_id}?msg=Assignment completion was reset."
    target_url = redirect_url if (redirect_url and is_safe_redirect_url(redirect_url)) else default_redirect
    return RedirectResponse(url=target_url, status_code=status.HTTP_303_SEE_OTHER)


@router.get("/assignments/{assignment_id}/audits", response_class=HTMLResponse)
def get_assignment_audits_view(
    assignment_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("audit.view")),
    current_session: UserSession = Depends(get_current_session),
):
    assignment = get_assignment(db, assignment_id, tutor_id=None)
    if not assignment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")
    enforce_student_scope(db, current_user, assignment.student_id, permission_key="audit.view")

    audits = get_assignment_audit_logs(db, assignment_id, tutor_id=None)
    return templates.TemplateResponse(
        request=request,
        name="tutor/plans/assignment_audits.html",
        context={
            "assignment": assignment,
            "audits": audits,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/students/{student_id}/2fa/reset")
def post_reset_student_two_factor(
    student_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.manage_status")),
):
    student = enforce_student_scope(db, current_user, student_id, permission_key="students.manage_status")

    reset_user_two_factor(db, student)
    return RedirectResponse(
        url=f"/tutor/students/{student_id}?msg=Student two-factor authentication was reset.",
        status_code=status.HTTP_303_SEE_OTHER,
    )



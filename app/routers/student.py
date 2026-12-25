import uuid
from datetime import date, timedelta
from typing import Dict, List, Optional, Tuple
from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from urllib.parse import quote
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_session, get_current_user, require_student, verify_csrf_token
from app.core.i18n import get_locale_from_request
from app.core.security import resolve_safe_prefixed_redirect
from app.core.templates import templates
from app.core.timezone import now_utc, today_local
from app.models.meeting import MeetingStatus, TutorMeeting
from app.services.plan_export_service import build_plan_export_sheet_data
from app.services.plan_png_renderer import render_study_plan_png_bytes
from app.models.plan import PlanAssignment, PlanStatus
from app.models.session import UserSession
from app.models.user import User
from app.services.auth_service import (
    list_active_sessions_for_user,
    revoke_other_user_sessions,
    revoke_session_by_id,
)
from app.services.academic_service import get_student_effective_subjects
from app.services.plan_service import (
    AssignmentNotFoundError,
    calculate_plan_totals,
    complete_assignment,
    undo_assignment_completion,
    format_duration_minutes,
    get_active_student_plan,
    get_assignment,
    get_student_completion_history,
    get_student_dashboard_data,
    get_study_plan,
    list_student_plans,
    PlanValidationError,
)
from app.services.exam_service import get_student_external_exams_in_date_range
from app.services.resource_service import list_books, sort_resources_for_student_grade
from app.services.user_service import change_user_password
from app.services.two_factor_service import (
    clear_flash_recovery_codes,
    get_two_factor_context,
    handle_2fa_cancel_redirect,
    handle_2fa_disable_redirect,
    handle_2fa_enable_redirect,
    handle_2fa_regenerate_redirect,
    handle_2fa_setup_redirect,
    pop_flash_recovery_codes,
)
from app.services.appearance_service import get_appearance_customizer_context
from app.services.billing_service import get_student_due_banner

router = APIRouter(
    prefix="/student",
    tags=["student"],
    dependencies=[Depends(require_student), Depends(verify_csrf_token)],
)


@router.get("/profile")
def get_student_profile(current_user: User = Depends(get_current_user)):
    """Simple authenticated student-only endpoint for Stage 2 authorization validation."""
    return {
        "id": str(current_user.id),
        "username": current_user.username,
        "full_name": current_user.full_name,
        "role": current_user.role,
        "timezone": current_user.timezone,
    }


@router.get("/dashboard", response_class=HTMLResponse)
def get_student_dashboard(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    dashboard_data = get_student_dashboard_data(db, current_user)
    from app.services.student_preview_service import is_student_preview_request

    if is_student_preview_request(request):
        actor = getattr(request.state, "preview_actor", None)
        perms = getattr(request.state, "preview_actor_permissions", frozenset())
        can_billing = bool(actor and (actor.is_owner or "billing.view" in perms))
        due_invoice_banner = get_student_due_banner(db, current_user.id) if can_billing else None
    else:
        due_invoice_banner = get_student_due_banner(db, current_user.id)

    today = today_local(getattr(current_user, "timezone", None))
    upcoming_meetings = (
        db.query(TutorMeeting)
        .filter(
            TutorMeeting.student_id == current_user.id,
            TutorMeeting.status == MeetingStatus.SCHEDULED,
            TutorMeeting.end_time >= now_utc(),
        )
        .order_by(TutorMeeting.start_time.asc())
        .limit(3)
        .all()
    )

    upcoming_exams_map = get_student_external_exams_in_date_range(
        db, current_user, today, today + timedelta(days=30)
    )
    upcoming_exams = []
    for ex_date in sorted(upcoming_exams_map.keys()):
        for sess in upcoming_exams_map[ex_date]:
            upcoming_exams.append({"date": ex_date, "session": sess})
            if len(upcoming_exams) >= 4:
                break
        if len(upcoming_exams) >= 4:
            break

    recent_completed = get_student_completion_history(db, current_user.id, limit=4)

    return templates.TemplateResponse(
        request=request,
        name="student/dashboard.html",
        context={
            "data": dashboard_data,
            "due_invoice_banner": due_invoice_banner,
            "upcoming_meetings": upcoming_meetings,
            "upcoming_exams": upcoming_exams,
            "recent_completed": recent_completed,
            "today": today,
            "student": current_user,
            "current_user": current_user,
            "current_session": current_session,
        },
    )



@router.get("/curriculum", response_class=HTMLResponse)
def get_student_curriculum(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    effective_subjects = get_student_effective_subjects(current_user)
    books_by_subject = {}
    for sub in effective_subjects:
        books_by_subject[sub.id] = sort_resources_for_student_grade(
            list_books(db, subject_id=sub.id, track_id=current_user.academic_track_id),
            current_user.grade,
        )

    return templates.TemplateResponse(
        request=request,
        name="student/curriculum.html",
        context={
            "student": current_user,
            "track": current_user.academic_track,
            "is_customized": current_user.is_subjects_customized,
            "effective_subjects": effective_subjects,
            "books_by_subject": books_by_subject,
            "current_user": current_user,
            "current_session": current_session,
        },
    )




@router.get("/plan", response_class=HTMLResponse)
def get_student_active_plan(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    plan = get_active_student_plan(db, current_user.id)
    if not plan:
        return templates.TemplateResponse(
            request=request,
            name="student/plan_empty.html",
            context={
                "student": current_user,
                "current_user": current_user,
                "current_session": current_session,
            },
        )

    effective_subjects = get_student_effective_subjects(current_user)
    assignments = plan.assignments
    days = [plan.start_date + timedelta(days=i) for i in range(14)]

    daily_totals, subject_totals, plan_total = calculate_plan_totals(assignments, days, effective_subjects)
    daily_totals_formatted = {d: format_duration_minutes(m) for d, m in daily_totals.items()}
    subject_totals_formatted = {sub_id: format_duration_minutes(m) for sub_id, m in subject_totals.items()}
    plan_total_formatted = format_duration_minutes(plan_total)

    assignments_by_cell: Dict[Tuple[date, uuid.UUID], List[PlanAssignment]] = {}
    completed_count = 0
    for a in assignments:
        key = (a.scheduled_date, a.subject_id)
        if key not in assignments_by_cell:
            assignments_by_cell[key] = []
        assignments_by_cell[key].append(a)
        if a.is_completed:
            completed_count += 1

    external_exams_by_day = get_student_external_exams_in_date_range(db, current_user, plan.start_date, plan.end_date)
    today = today_local(getattr(current_user, "timezone", None))
    raw_day = (request.query_params.get("day") or "").strip()
    focus_day = None
    if raw_day:
        try:
            parsed_day = date.fromisoformat(raw_day)
            if parsed_day in days:
                focus_day = parsed_day
        except ValueError:
            pass
    if focus_day is None:
        focus_day = today if today in days else days[0]

    return templates.TemplateResponse(
        request=request,
        name="student/plan.html",
        context={
            "plan": plan,
            "student": current_user,
            "effective_subjects": effective_subjects,
            "days": days,
            "today": today,
            "focus_day": focus_day,
            "focus_day_explicit": bool(raw_day and focus_day is not None and raw_day == focus_day.isoformat()),
            "assignments_by_cell": assignments_by_cell,
            "external_exams_by_day": external_exams_by_day,
            "daily_totals": daily_totals,
            "daily_totals_formatted": daily_totals_formatted,
            "subject_totals": subject_totals,
            "subject_totals_formatted": subject_totals_formatted,
            "plan_total": plan_total,
            "plan_total_formatted": plan_total_formatted,
            "completed_count": completed_count,
            "total_assignments_count": len(assignments),
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/plan/export", response_class=HTMLResponse)
def export_student_active_plan_sheet(
    request: Request,
    format: str = "sheet",
    mode: Optional[str] = None,
    preset: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_student),
):
    locale = get_locale_from_request(request)
    sheet = build_plan_export_sheet_data(
        db,
        viewer_user=current_user,
        plan_id=None,
        locale=locale,
        mode_override=mode,
        preset_override=preset,
    )
    if not sheet:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Active study plan not found")
    clean_fmt = format.strip().lower() if format and format.strip().lower() in ("sheet", "png", "pdf", "png_raw") else "sheet"
    if clean_fmt == "png_raw":
        png_bytes = render_study_plan_png_bytes(sheet)
        raw_name = f"{sheet['student']['full_name']}-{sheet['plan']['title']}.png"
        return Response(
            content=png_bytes,
            media_type="image/png",
            headers={
                "Content-Disposition": f"attachment; filename=\"study_plan.png\"; filename*=UTF-8''{quote(raw_name)}"
            },
        )
    return templates.TemplateResponse(
        request=request,
        name="export/study_plan_sheet.html",
        context={"sheet": sheet, "export_format": clean_fmt},
    )


@router.get("/plans/history", response_class=HTMLResponse)
def get_student_plans_history(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    all_plans = list_student_plans(db, current_user.id, exclude_drafts=True)
    plans_data = []
    for p in all_plans:
        total_tasks = len(p.assignments)
        completed_tasks = sum(1 for a in p.assignments if a.is_completed)
        pct = round((completed_tasks / total_tasks) * 100) if total_tasks > 0 else 0
        total_minutes = sum(a.recommended_duration_minutes or 0 for a in p.assignments)
        plans_data.append({
            "plan": p,
            "total_tasks": total_tasks,
            "completed_tasks": completed_tasks,
            "completion_percentage": pct,
            "total_minutes": total_minutes,
            "total_formatted": format_duration_minutes(total_minutes),
        })

    return templates.TemplateResponse(
        request=request,
        name="student/plans_history.html",
        context={
            "student": current_user,
            "plans_data": plans_data,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/plans/{plan_id}", response_class=HTMLResponse)
def get_student_plan_detail(
    plan_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    plan = get_study_plan(db, plan_id, student_id=current_user.id, exclude_drafts=True)
    if not plan:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")

    effective_subjects = get_student_effective_subjects(current_user)
    assignments = plan.assignments
    days = [plan.start_date + timedelta(days=i) for i in range(14)]

    daily_totals, subject_totals, plan_total = calculate_plan_totals(assignments, days, effective_subjects)
    daily_totals_formatted = {d: format_duration_minutes(m) for d, m in daily_totals.items()}
    subject_totals_formatted = {sub_id: format_duration_minutes(m) for sub_id, m in subject_totals.items()}
    plan_total_formatted = format_duration_minutes(plan_total)

    assignments_by_cell: Dict[Tuple[date, uuid.UUID], List[PlanAssignment]] = {}
    completed_count = 0
    for a in assignments:
        key = (a.scheduled_date, a.subject_id)
        if key not in assignments_by_cell:
            assignments_by_cell[key] = []
        assignments_by_cell[key].append(a)
        if a.is_completed:
            completed_count += 1

    from app.models.plan import PlanStatus
    is_archived = (plan.status != PlanStatus.PUBLISHED)

    external_exams_by_day = get_student_external_exams_in_date_range(db, current_user, plan.start_date, plan.end_date)
    today = today_local(getattr(current_user, "timezone", None))
    raw_day = (request.query_params.get("day") or "").strip()
    focus_day = None
    if raw_day:
        try:
            parsed_day = date.fromisoformat(raw_day)
            if parsed_day in days:
                focus_day = parsed_day
        except ValueError:
            pass
    if focus_day is None:
        focus_day = today if today in days else days[0]

    return templates.TemplateResponse(
        request=request,
        name="student/plan.html",
        context={
            "plan": plan,
            "student": current_user,
            "effective_subjects": effective_subjects,
            "days": days,
            "today": today,
            "focus_day": focus_day,
            "focus_day_explicit": bool(raw_day and focus_day is not None and raw_day == focus_day.isoformat()),
            "assignments_by_cell": assignments_by_cell,
            "external_exams_by_day": external_exams_by_day,
            "daily_totals": daily_totals,
            "daily_totals_formatted": daily_totals_formatted,
            "subject_totals": subject_totals,
            "subject_totals_formatted": subject_totals_formatted,
            "plan_total": plan_total,
            "plan_total_formatted": plan_total_formatted,
            "completed_count": completed_count,
            "total_assignments_count": len(assignments),
            "is_archived": is_archived,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/plans/{plan_id}/export", response_class=HTMLResponse)
def export_student_plan_detail_sheet(
    request: Request,
    plan_id: uuid.UUID,
    format: str = "sheet",
    mode: Optional[str] = None,
    preset: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_student),
):
    locale = get_locale_from_request(request)
    sheet = build_plan_export_sheet_data(
        db,
        viewer_user=current_user,
        plan_id=plan_id,
        locale=locale,
        mode_override=mode,
        preset_override=preset,
    )
    if not sheet:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Study plan not found")
    clean_fmt = format.strip().lower() if format and format.strip().lower() in ("sheet", "png", "pdf", "png_raw") else "sheet"
    if clean_fmt == "png_raw":
        png_bytes = render_study_plan_png_bytes(sheet)
        raw_name = f"{sheet['student']['full_name']}-{sheet['plan']['title']}.png"
        return Response(
            content=png_bytes,
            media_type="image/png",
            headers={
                "Content-Disposition": f"attachment; filename=\"study_plan.png\"; filename*=UTF-8''{quote(raw_name)}"
            },
        )
    return templates.TemplateResponse(
        request=request,
        name="export/study_plan_sheet.html",
        context={"sheet": sheet, "export_format": clean_fmt},
    )


@router.get("/history", response_class=HTMLResponse)
def get_student_history(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    completed_tasks = get_student_completion_history(db, current_user.id)
    return templates.TemplateResponse(
        request=request,
        name="student/history.html",
        context={
            "student": current_user,
            "completed_tasks": completed_tasks,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/assignments/{assignment_id}/complete", response_class=HTMLResponse)
def post_complete_assignment(
    assignment_id: uuid.UUID,
    request: Request,
    actual_duration_minutes: Optional[int] = Form(None),
    actual_test_count: Optional[int] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    assignment_obj = get_assignment(db, assignment_id)
    if not assignment_obj:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")

    if assignment_obj.student_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Unauthorized: assignment does not belong to this student.")

    if not assignment_obj.study_plan or assignment_obj.study_plan.status != PlanStatus.PUBLISHED:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Can only complete assignments in an active published plan.")

    if actual_duration_minutes is not None:
        if actual_duration_minutes <= 0:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="A positive actual duration in minutes is required.")
        final_actual = actual_duration_minutes
    else:
        final_actual = assignment_obj.recommended_duration_minutes if assignment_obj.recommended_duration_minutes > 0 else 30

    try:
        assignment = complete_assignment(
            db=db,
            assignment_id=assignment_id,
            student_id=current_user.id,
            actual_duration_minutes=final_actual,
            actual_test_count=actual_test_count,
        )
    except AssignmentNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")
    except PlanValidationError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))

    if request.headers.get("HX-Request"):
        view_type = request.query_params.get("view")
        template_name = "student/partials/dashboard_task_item.html" if view_type == "dashboard" else "student/partials/task_card.html"
        return templates.TemplateResponse(
            request=request,
            name=template_name,
            context={
                "assignment": assignment,
                "current_user": current_user,
                "current_session": current_session,
            },
        )

    return HTMLResponse('<div class="text-xs text-emerald-600 font-semibold">Completed!</div>')


@router.post("/assignments/{assignment_id}/undo", response_class=HTMLResponse)
def post_undo_assignment(
    assignment_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    assignment_obj = get_assignment(db, assignment_id)
    if not assignment_obj:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")

    if assignment_obj.student_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Unauthorized: assignment does not belong to this student.")

    if not assignment_obj.study_plan or assignment_obj.study_plan.status != PlanStatus.PUBLISHED:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Can only undo assignments in an active published plan.")

    try:
        assignment = undo_assignment_completion(
            db=db,
            assignment_id=assignment_id,
            student_id=current_user.id,
        )
    except AssignmentNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")
    except PlanValidationError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))

    if request.headers.get("HX-Request"):
        view_type = request.query_params.get("view")
        template_name = "student/partials/dashboard_task_item.html" if view_type == "dashboard" else "student/partials/task_card.html"
        return templates.TemplateResponse(
            request=request,
            name=template_name,
            context={
                "assignment": assignment,
                "current_user": current_user,
                "current_session": current_session,
            },
        )

    return HTMLResponse('<div class="text-xs text-slate-600 font-semibold">Pending</div>')


@router.get("/sessions", response_class=HTMLResponse)
def get_student_sessions_page(
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    sessions = list_active_sessions_for_user(
        db,
        current_user.id,
        current_session_id=current_session.id,
    )
    from app.services.telegram_service import (
        get_pending_telegram_deep_link,
        resolve_telegram_bot_token,
    )

    new_recovery_codes, clear_codes_cookie = pop_flash_recovery_codes(request)
    resp = templates.TemplateResponse(
        request=request,
        name="student/sessions.html",
        context={
            "sessions": sessions,
            "two_factor": get_two_factor_context(current_user, new_recovery_codes=new_recovery_codes),
            "tg_bot_configured": bool(resolve_telegram_bot_token(db)),
            "pending_tg_link": get_pending_telegram_deep_link(db, current_user),
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )
    if clear_codes_cookie:
        clear_flash_recovery_codes(resp)
    return resp


@router.post("/sessions/2fa/setup")
def post_student_2fa_setup(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return handle_2fa_setup_redirect(db, current_user, "/student/sessions")


@router.post("/sessions/2fa/cancel")
def post_student_2fa_cancel(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return handle_2fa_cancel_redirect(db, current_user, "/student/sessions")


@router.post("/sessions/2fa/enable")
def post_student_2fa_enable(
    code: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return handle_2fa_enable_redirect(db, current_user, code, "/student/sessions")


@router.post("/sessions/2fa/recovery-codes")
def post_student_2fa_regenerate_codes(
    code: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return handle_2fa_regenerate_redirect(db, current_user, code, "/student/sessions")


@router.post("/sessions/2fa/disable")
def post_student_2fa_disable(
    code: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return handle_2fa_disable_redirect(db, current_user, code, "/student/sessions")


@router.post("/sessions/password")
def post_student_change_password(
    current_password: str = Form(""),
    new_password: str = Form(""),
    confirm_password: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    try:
        change_user_password(
            db,
            current_user,
            current_password=current_password,
            new_password=new_password,
            confirm_password=confirm_password,
            current_session_id=current_session.id,
        )
    except ValueError as exc:
        return RedirectResponse(
            url=f"/student/sessions?err={quote(str(exc), safe='')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    return RedirectResponse(
        url=f"/student/sessions?msg={quote('Your password was updated and other devices were signed out.', safe='')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/sessions/revoke-others")
def post_student_revoke_other_sessions(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    revoked_count = revoke_other_user_sessions(
        db,
        user_id=current_user.id,
        keep_session_id=current_session.id,
    )
    return RedirectResponse(
        url=f"/student/sessions?msg={quote(f'Signed out {revoked_count} other device(s).', safe='')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/sessions/{session_id}/revoke")
def post_student_revoke_session(
    session_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    if session_id == current_session.id:
        return RedirectResponse(
            url=f"/student/sessions?err={quote('Use Sign Out to end your current session.', safe='')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    ok = revoke_session_by_id(db, session_id=session_id, user_id=current_user.id)
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    return RedirectResponse(
        url=f"/student/sessions?msg={quote('Session revoked.', safe='')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/appearance", response_class=HTMLResponse)
@router.get("/settings/appearance", response_class=HTMLResponse)
def get_student_appearance_settings(
    request: Request,
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    return templates.TemplateResponse(
        request=request,
        name="student/appearance.html",
        context={
            "current_user": current_user,
            "current_session": current_session,
            **get_appearance_customizer_context(current_user),
        },
    )


@router.get("/telegram", response_class=HTMLResponse)
def get_student_telegram_settings(
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    from app.services.telegram_service import (
        get_pending_telegram_deep_link,
        resolve_telegram_bot_token,
    )

    return templates.TemplateResponse(
        request=request,
        name="student/telegram.html",
        context={
            "tg_bot_configured": bool(resolve_telegram_bot_token(db)),
            "pending_tg_link": get_pending_telegram_deep_link(db, current_user),
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/telegram/connect")
def post_student_telegram_connect(
    request: Request,
    next_url: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from app.services.telegram_service import (
        TelegramBotConfigError,
        ensure_telegram_webhook_for_request,
        generate_student_telegram_link,
    )

    fallback = resolve_safe_prefixed_redirect(next_url, "/student/", "/student/sessions")
    try:
        ensure_telegram_webhook_for_request(db, request)
        deep_link = generate_student_telegram_link(db, current_user)
    except TelegramBotConfigError as exc:
        return RedirectResponse(
            url=f"{fallback}?err={quote(str(exc), safe='')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    return RedirectResponse(url=deep_link, status_code=status.HTTP_303_SEE_OTHER)


@router.post("/telegram/preferences")
def post_student_telegram_preferences(
    tg_notify_billing: Optional[str] = Form(None),
    tg_notify_academic: Optional[str] = Form(None),
    tg_notify_messages: Optional[str] = Form(None),
    next_url: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from app.services.telegram_service import update_student_telegram_preferences

    update_student_telegram_preferences(
        db,
        current_user,
        notify_billing=tg_notify_billing in ("1", "true", "on", "yes"),
        notify_academic=tg_notify_academic in ("1", "true", "on", "yes"),
        notify_messages=tg_notify_messages in ("1", "true", "on", "yes"),
    )
    fallback = resolve_safe_prefixed_redirect(next_url, "/student/", "/student/sessions")
    return RedirectResponse(
        url=f"{fallback}?msg={quote('Telegram notification preferences saved.', safe='')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/telegram/test")
def post_student_telegram_test(
    next_url: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from app.services.telegram_service import send_test_student_telegram

    ok, feedback = send_test_student_telegram(db, current_user)
    fallback = resolve_safe_prefixed_redirect(next_url, "/student/", "/student/sessions")
    param = "msg" if ok else "err"
    return RedirectResponse(
        url=f"{fallback}?{param}={quote(feedback, safe='')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/telegram/disconnect")
def post_student_telegram_disconnect(
    next_url: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from app.services.telegram_service import disconnect_student_telegram

    disconnect_student_telegram(db, current_user)
    fallback = resolve_safe_prefixed_redirect(next_url, "/student/", "/student/sessions")
    return RedirectResponse(
        url=f"{fallback}?msg={quote('Telegram bot disconnected.', safe='')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


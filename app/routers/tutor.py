import uuid
from typing import List, Optional
from urllib.parse import quote
from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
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
from app.services.rbac_service import get_accessible_student_ids, user_has_permission
from app.core.security import is_safe_redirect_url  # noqa: F401
from app.core.templates import templates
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
from app.services.plan_service import (
    PlanValidationError,
    get_assignment,
    get_assignment_audit_logs,
    get_student_monitoring_data,
    reset_assignment_completion,
)
from app.services.meeting_service import (
    get_dashboard_meetings,
    list_student_meetings,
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
    accessible_ids = get_accessible_student_ids(db, current_user)
    students = list_students(db, include_inactive=True, student_ids=accessible_ids)
    online_student_ids = get_online_user_ids(db, [s.id for s in students])
    meeting_dashboard = (
        get_dashboard_meetings(db, current_user)
        if user_has_permission(db, current_user, "meetings.view")
        else None
    )
    radar_summary = None
    if user_has_permission(db, current_user, "radar.view"):
        try:
            from app.services.radar_service import get_radar_dashboard_summary

            radar_summary = get_radar_dashboard_summary(db, current_user)
        except Exception:
            radar_summary = None
    return templates.TemplateResponse(
        request=request,
        name="tutor/students/list.html",
        context={
            "students": students,
            "online_student_ids": online_student_ids,
            "meeting_dashboard": meeting_dashboard,
            "radar_summary": radar_summary,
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


@router.get("/students/{student_id}", response_class=HTMLResponse)
def get_student_detail(
    request: Request,
    student_id: uuid.UUID,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.view")),
    current_session: UserSession = Depends(get_current_session),
):
    student = enforce_student_scope(db, current_user, student_id)

    tracks = list_tracks(db)
    all_subjects = list_subjects(db)
    effective_subjects = get_student_effective_subjects(student)
    custom_subject_ids = {s.id for s in student.custom_subjects}
    monitoring_data = get_student_monitoring_data(db, student_id, tutor_id=None)
    student_upcoming, student_previous = list_student_meetings(db, student_id, tutor_id=current_user.id)
    student_sessions = list_active_sessions_for_user(db, student.id)
    student_is_online = any(s.get("is_online") for s in student_sessions)

    return templates.TemplateResponse(
        request=request,
        name="tutor/students/detail.html",
        context={
            "student": student,
            "student_is_online": student_is_online,
            "tracks": tracks,
            "all_subjects": all_subjects,
            "effective_subjects": effective_subjects,
            "custom_subject_ids": custom_subject_ids,
            "monitoring": monitoring_data,
            "student_upcoming_meetings": student_upcoming,
            "student_previous_meetings": student_previous,
            "student_sessions": student_sessions,
            "supported_grades": ["10", "11", "12", "Konkur"],
            "message": msg,
            "error": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/students/{student_id}/sessions/revoke-all")
def post_revoke_all_student_sessions(
    student_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.manage_status")),
):
    student = enforce_student_scope(db, current_user, student_id)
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
    student = enforce_student_scope(db, current_user, student_id)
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
    enforce_student_scope(db, current_user, student_id)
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
    enforce_student_scope(db, current_user, student_id)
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
    enforce_student_scope(db, current_user, student_id)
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
    enforce_student_scope(db, current_user, student_id)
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
    student = enforce_student_scope(db, current_user, student_id)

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
    enforce_student_scope(db, current_user, student_id)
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
    enforce_student_scope(db, current_user, assignment.student_id)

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
    enforce_student_scope(db, current_user, assignment.student_id)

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
    student = enforce_student_scope(db, current_user, student_id)

    reset_user_two_factor(db, student)
    return RedirectResponse(
        url=f"/tutor/students/{student_id}?msg=Student two-factor authentication was reset.",
        status_code=status.HTTP_303_SEE_OTHER,
    )



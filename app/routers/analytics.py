import uuid
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import (
    enforce_student_scope,
    get_current_session,
    get_current_user,
    require_permission,
    require_student,
    require_tutor,
)
from app.services.rbac_service import get_accessible_student_ids
from app.core.i18n import get_locale_from_request
from app.core.templates import templates
from app.models.session import UserSession
from app.models.user import User
from app.services.analytics_service import (
    get_student_progress_analytics,
    get_tutor_cohort_analytics,
)
from app.services.user_service import get_student_by_id

router = APIRouter(tags=["analytics"])


@router.get("/api/analytics/my-progress")
def api_get_my_progress(
    request: Request,
    subject: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return chronological progress timeline and topic mastery breakdown scoped strictly to `current_user.id`."""
    locale = get_locale_from_request(request)
    return get_student_progress_analytics(
        db,
        student_id=current_user.id,
        subject=subject,
        locale=locale,
    )


@router.get("/student/progress", response_class=HTMLResponse)
def get_student_progress_page(
    request: Request,
    subject: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_student),
    current_session: UserSession = Depends(get_current_session),
):
    """Render visual progress timeline and topic mastery breakdown page for the authenticated student."""
    locale = get_locale_from_request(request)
    analytics = get_student_progress_analytics(
        db,
        student_id=current_user.id,
        subject=subject,
        locale=locale,
    )
    return templates.TemplateResponse(
        request=request,
        name="student/progress.html",
        context={
            "analytics": analytics,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/api/tutor/analytics/overview")
def api_get_tutor_cohort_overview(
    request: Request,
    subject: Optional[str] = None,
    refresh: bool = False,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("analytics.view")),
):
    """Return cohort analytics, at-risk students, and weakest topics across authorized students."""
    locale = get_locale_from_request(request)
    accessible_ids = get_accessible_student_ids(db, current_user, permission_key="analytics.view")
    return get_tutor_cohort_analytics(
        db,
        subject=subject,
        locale=locale,
        force_refresh=refresh,
        accessible_student_ids=accessible_ids,
    )


@router.get("/api/tutor/analytics/students/{student_id}")
def api_get_tutor_student_progress(
    student_id: uuid.UUID,
    request: Request,
    subject: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("analytics.view")),
):
    """Return detailed progress timeline and topic breakdown for an authorized student."""
    student = enforce_student_scope(db, current_user, student_id, permission_key="analytics.view")
    locale = get_locale_from_request(request)
    analytics = get_student_progress_analytics(
        db,
        student_id=student.id,
        subject=subject,
        locale=locale,
    )
    return {
        "student": {
            "id": str(student.id),
            "full_name": student.full_name,
            "username": student.username,
            "grade": student.grade,
            "track": student.academic_track.name if student.academic_track else None,
        },
        **analytics,
    }


@router.get("/tutor/analytics", response_class=HTMLResponse)
def get_tutor_analytics_page(
    request: Request,
    student_id: Optional[str] = None,
    subject: Optional[str] = None,
    refresh: bool = False,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("analytics.view")),
    current_session: UserSession = Depends(get_current_session),
):
    """Render Tutor cohort & individual student progress analytics workspace."""
    locale = get_locale_from_request(request)
    accessible_ids = get_accessible_student_ids(db, current_user, permission_key="analytics.view")
    cohort = get_tutor_cohort_analytics(
        db,
        subject=subject,
        locale=locale,
        force_refresh=refresh,
        accessible_student_ids=accessible_ids,
    )

    selected_student = None
    if student_id and student_id.strip():
        try:
            parsed_id = uuid.UUID(student_id.strip())
            selected_student = enforce_student_scope(db, current_user, parsed_id, permission_key="analytics.view")
        except ValueError:
            selected_student = None

    if selected_student is None and cohort["students_overview"]:
        first_id = uuid.UUID(cohort["students_overview"][0]["student_id"])
        selected_student = get_student_by_id(db, first_id)

    student_analytics = (
        get_student_progress_analytics(
            db,
            student_id=selected_student.id,
            subject=subject,
            locale=locale,
        )
        if selected_student
        else None
    )

    return templates.TemplateResponse(
        request=request,
        name="tutor/analytics.html",
        context={
            "cohort": cohort,
            "selected_student": selected_student,
            "student_analytics": student_analytics,
            "current_user": current_user,
            "current_session": current_session,
        },
    )

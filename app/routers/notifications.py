"""In-app notification endpoints and authorized teacher avatar serving."""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import (
    get_current_session,
    get_current_user,
    require_permission,
    verify_csrf_token,
)
from app.core.storage import (
    FilePathTraversalError,
    build_safe_attachment_response,
    get_absolute_file_path,
)
from app.core.templates import templates
from app.core.timezone import to_local
from app.models.qa import QaQuestion, TeacherProfile, TeacherSubjectAssignment
from app.models.session import UserSession
from app.models.user import User, UserRole
from app.services.meeting_service import (
    MeetingNotFoundError,
    dismiss_reminder,
    get_due_reminders,
)
from app.services.notification_service import (
    count_unread_notifications,
    list_user_notifications,
    mark_all_notifications_read,
    mark_notification_read,
)
from app.services.qa_service import get_student_qa_eligible_subjects
from app.services.rbac_service import user_has_any_permission, user_has_permission

router = APIRouter(tags=["notifications"])


def _get_meeting_reminders_for_user(db: Session, user: User) -> list[dict]:
    if user.role != UserRole.TUTOR:
        return []
    if not (user.is_owner or user_has_permission(db, user, "meetings.view")):
        return []
    reminders = get_due_reminders(db, user.id)
    out = []
    for r in reminders:
        local_start = to_local(r.meeting.start_time, user.timezone)
        out.append(
            {
                "reminder": r,
                "meeting": r.meeting,
                "time_str": local_start.strftime("%b %d, %H:%M"),
            }
        )
    return out


def _render_notifications_dropdown(
    request: Request,
    db: Session,
    current_user: User,
    current_session: UserSession,
) -> HTMLResponse:
    items = list_user_notifications(db, current_user.id, limit=15)
    unread_count = count_unread_notifications(db, current_user.id)
    reminders = _get_meeting_reminders_for_user(db, current_user)
    can_dismiss = current_user.role == UserRole.TUTOR and (
        current_user.is_owner or user_has_permission(db, current_user, "meetings.edit")
    )
    return templates.TemplateResponse(
        request=request,
        name="qa/notifications_dropdown.html",
        context={
            "notifications": items,
            "unread_count": unread_count,
            "reminders": reminders,
            "can_dismiss_reminders": can_dismiss,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/notifications/unread-badge", response_class=HTMLResponse)
def get_notifications_unread_badge(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    count = count_unread_notifications(db, current_user.id) + len(
        _get_meeting_reminders_for_user(db, current_user)
    )
    if count <= 0:
        return HTMLResponse(
            '<span id="vt-notif-badge" class="hidden"></span>'
        )
    display = "99+" if count > 99 else str(count)
    return HTMLResponse(
        f'<span id="vt-notif-badge" class="absolute -top-1 -end-1 min-w-[18px] h-[18px] px-1 '
        f'rounded-full bg-rose-600 text-white text-[10px] font-bold flex items-center justify-center tnum">'
        f"{display}</span>"
    )


@router.get("/notifications/dropdown", response_class=HTMLResponse)
def get_notifications_dropdown(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    return _render_notifications_dropdown(request, db, current_user, current_session)


@router.post("/notifications/{notification_id}/read", response_class=HTMLResponse)
def post_mark_notification_read(
    notification_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
    _csrf: None = Depends(verify_csrf_token),
):
    mark_notification_read(db, current_user.id, notification_id)
    return _render_notifications_dropdown(request, db, current_user, current_session)


@router.post("/notifications/read-all", response_class=HTMLResponse)
def post_mark_all_notifications_read(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
    _csrf: None = Depends(verify_csrf_token),
):
    mark_all_notifications_read(db, current_user.id)
    return _render_notifications_dropdown(request, db, current_user, current_session)


@router.post("/notifications/reminders/{reminder_id}/dismiss", response_class=HTMLResponse)
def post_dismiss_notification_reminder(
    reminder_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("meetings.edit")),
    current_session: UserSession = Depends(get_current_session),
    _csrf: None = Depends(verify_csrf_token),
):
    try:
        dismiss_reminder(db, reminder_id, current_user.id)
    except MeetingNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Reminder not found")
    return _render_notifications_dropdown(request, db, current_user, current_session)


@router.get("/qa/teachers/{teacher_id}/avatar")
def get_teacher_avatar(
    teacher_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    allowed = False
    if current_user.is_owner or current_user.id == teacher_id:
        allowed = True
    elif current_user.role == UserRole.TUTOR:
        allowed = user_has_any_permission(db, current_user, ("teachers.view", "qa.view_all"))
    elif current_user.role == UserRole.STUDENT:
        teacher_user = db.get(User, teacher_id)
        if teacher_user is not None and teacher_user.is_active and teacher_user.role == UserRole.TUTOR:
            has_question = (
                db.query(QaQuestion.id)
                .filter(
                    QaQuestion.student_id == current_user.id,
                    QaQuestion.assigned_teacher_id == teacher_id,
                )
                .first()
                is not None
            )
            if has_question:
                allowed = True
            else:
                eligible_sids = [s.id for s in get_student_qa_eligible_subjects(db, current_user)]
                if eligible_sids:
                    has_subj = (
                        db.query(TeacherSubjectAssignment.id)
                        .filter(
                            TeacherSubjectAssignment.teacher_user_id == teacher_id,
                            TeacherSubjectAssignment.subject_id.in_(eligible_sids),
                            TeacherSubjectAssignment.is_active.is_(True),
                        )
                        .first()
                        is not None
                    )
                    allowed = has_subj
    if not allowed:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")

    profile = db.get(TeacherProfile, teacher_id)
    if profile is None or not profile.avatar_path:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Avatar not found.")
    try:
        file_path = get_absolute_file_path(profile.avatar_path)
    except FilePathTraversalError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    if not file_path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Avatar missing.")
    return build_safe_attachment_response(
        file_path,
        file_path.name,
        media_type=profile.avatar_mime or "image/jpeg",
        force_download=False,
        cache_control="private, max-age=3600",
    )

import html
import uuid
from datetime import date, datetime, time, timedelta
from typing import List, Optional
from urllib.parse import quote
from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session, joinedload

from app.core.database import get_db
from app.core.dependencies import (
    get_current_session,
    get_current_user,
    get_form_data,
    require_permission,
    require_tutor,
    verify_csrf_token,
)
from app.services.rbac_service import get_accessible_student_ids
from app.core.templates import templates
from app.core.timezone import get_timezone, now_utc, to_local
from app.models.meeting import (
    MeetingType,
    TutorMeeting,
    ProposalStatus,
    WeeklyScheduleItem,
    WeeklyScheduleProposal,
)
from app.models.session import UserSession
from app.models.user import User
from app.services.calendar_integration_service import (
    sync_meeting_outbound,
    sync_meetings_batch_outbound,
)
from app.services.meeting_service import (
    MeetingOverlapError,
    MeetingValidationError,
)
from app.services.scheduler_service import (
    SchedulerError,
    approve_weekly_proposal,
    generate_weekly_proposal,
    get_target_week_start,
    learn_student_preferred_hour,
    quick_move_meeting,
    regenerate_unadjusted_items,
    update_proposal_item,
)
from app.services.user_service import list_students

router = APIRouter(
    prefix="/tutor",
    tags=["tutor-scheduler"],
    dependencies=[Depends(require_tutor), Depends(verify_csrf_token)],
)


def _check_proposal_scope(db, user, proposal_id, permission, *, item_id=None):
    query = db.query(WeeklyScheduleItem.student_id).join(WeeklyScheduleProposal).filter(
        WeeklyScheduleProposal.id == proposal_id, WeeklyScheduleProposal.tutor_id == user.id
    )
    if item_id is not None:
        query = query.filter(WeeklyScheduleItem.id == item_id)
        if not query.first():
            raise HTTPException(status_code=404, detail="Proposal item not found.")
    allowed = get_accessible_student_ids(db, user, permission_key=permission)
    if allowed is not None and query.filter(~WeeklyScheduleItem.student_id.in_(allowed)).first():
        raise HTTPException(status_code=403, detail="Proposal contains students outside your scope.")


DAY_KEYS = [
    ("saturday", "Saturday", "شنبه"),
    ("sunday", "Sunday", "یکشنبه"),
    ("monday", "Monday", "دوشنبه"),
    ("tuesday", "Tuesday", "سه‌شنبه"),
    ("wednesday", "Wednesday", "چهارشنبه"),
    ("thursday", "Thursday", "پنج‌شنبه"),
    ("friday", "Friday", "جمعه"),
]


@router.get("/scheduler", response_class=HTMLResponse)
def get_scheduler_dashboard(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("meetings.view")),
    current_session: UserSession = Depends(get_current_session),
):
    target_week_start = get_target_week_start(tz_name=current_user.timezone)
    accessible_ids = get_accessible_student_ids(db, current_user, permission_key="meetings.view")
    students = list_students(db, include_inactive=False, student_ids=accessible_ids)

    # Attach learned preference info for each student
    student_preferences = []
    for s in students:
        pref = learn_student_preferred_hour(db, s.id, current_user.timezone)
        student_preferences.append({
            "student": s,
            "pref": pref,
        })

    # Find latest draft proposal if any
    draft_proposal = (
        db.query(WeeklyScheduleProposal)
        .options(joinedload(WeeklyScheduleProposal.items).joinedload(WeeklyScheduleItem.student))
        .filter(
            WeeklyScheduleProposal.tutor_id == current_user.id,
            WeeklyScheduleProposal.status == ProposalStatus.DRAFT,
        )
        .order_by(WeeklyScheduleProposal.created_at.desc())
        .first()
    )

    days_info = []
    for offset, (key, en_name, fa_name) in enumerate(DAY_KEYS):
        d_date = target_week_start + timedelta(days=offset)
        if key == "friday":
            def_start = "09:00"
            def_end = "13:00"
            def_mode = "custom"
        else:
            def_start = "14:00"
            def_end = "21:00"
            def_mode = "custom"
        days_info.append({
            "key": key,
            "en_name": en_name,
            "fa_name": fa_name,
            "date": d_date,
            "default_start": def_start,
            "default_end": def_end,
            "default_mode": def_mode,
        })

    return templates.TemplateResponse(
        request=request,
        name="tutor/scheduler/index.html",
        context={
            "request": request,
            "current_user": current_user,
            "current_session": current_session,
            "target_week_start": target_week_start,
            "target_week_end": target_week_start + timedelta(days=6),
            "student_preferences": student_preferences,
            "draft_proposal": draft_proposal,
            "days_info": days_info,
        },
    )


@router.post("/scheduler/generate", response_class=HTMLResponse)
def post_generate_schedule(
    request: Request,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("meetings.create")),
    current_session: UserSession = Depends(get_current_session),
):
    target_week_str = form_data.get("target_week_start")
    try:
        if target_week_str:
            target_week = datetime.strptime(str(target_week_str), "%Y-%m-%d").date()
        else:
            target_week = get_target_week_start(tz_name=current_user.timezone)

        selected_student_ids = form_data.getlist("selected_students")
        accessible_ids = get_accessible_student_ids(db, current_user, permission_key="meetings.create")
        student_selections = []

        for s_id_str in selected_student_ids:
            s_id = uuid.UUID(s_id_str)
            if accessible_ids is not None and s_id not in accessible_ids:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Access denied: one or more students are outside your assigned scope.",
                )
            days = form_data.getlist(f"days_{s_id_str}")
            if not days:
                days = ["saturday"]
            dur = int(form_data.get(f"duration_{s_id_str}", 60))
            m_type_str = str(form_data.get(f"type_{s_id_str}", "ONLINE"))
            m_type = MeetingType.OFFLINE if m_type_str == "OFFLINE" else MeetingType.ONLINE
            url = form_data.get(f"url_{s_id_str}")
            loc = form_data.get(f"loc_{s_id_str}")

            student_selections.append({
                "student_id": s_id,
                "days": days,
                "duration_minutes": dur,
                "meeting_type": m_type,
                "meeting_url": str(url) if url else None,
                "location": str(loc) if loc else None,
            })
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date, student ID, or duration in schedule request.")

    daily_availability = {}
    first_avail_start = "14:00"
    first_avail_end = "21:00"
    found_avail = False

    for key, _, _ in DAY_KEYS:
        mode = str(form_data.get(f"avail_mode_{key}", "custom")).strip().lower()
        if mode == "none":
            daily_availability[key] = {
                "is_available": False,
                "mode": "none",
                "start_time": None,
                "end_time": None,
            }
        elif mode == "open":
            daily_availability[key] = {
                "is_available": True,
                "mode": "open",
                "start_time": "08:00",
                "end_time": "23:00",
            }
            if not found_avail:
                first_avail_start = "08:00"
                first_avail_end = "23:00"
                found_avail = True
        else:  # custom
            s_time = str(form_data.get(f"avail_start_{key}") or "14:00").strip()
            e_time = str(form_data.get(f"avail_end_{key}") or "21:00").strip()
            daily_availability[key] = {
                "is_available": True,
                "mode": "custom",
                "start_time": s_time,
                "end_time": e_time,
            }
            if not found_avail:
                first_avail_start = s_time
                first_avail_end = e_time
                found_avail = True

    try:
        proposal = generate_weekly_proposal(
            db=db,
            tutor=current_user,
            target_week_start=target_week,
            student_selections=student_selections,
            avail_start_time_str=first_avail_start,
            avail_end_time_str=first_avail_end,
            daily_availability=daily_availability,
        )
        return RedirectResponse(url=f"/tutor/scheduler/proposals/{proposal.id}", status_code=303)
    except SchedulerError as e:
        students = list_students(db, include_inactive=False, student_ids=accessible_ids)
        student_preferences = [
            {"student": s, "pref": learn_student_preferred_hour(db, s.id, current_user.timezone)}
            for s in students
        ]
        days_info = []
        for offset, (key, en_name, fa_name) in enumerate(DAY_KEYS):
            d_date = target_week + timedelta(days=offset)
            cfg = daily_availability.get(key, {})
            days_info.append({
                "key": key,
                "en_name": en_name,
                "fa_name": fa_name,
                "date": d_date,
                "default_start": cfg.get("start_time") or "14:00",
                "default_end": cfg.get("end_time") or "21:00",
                "default_mode": cfg.get("mode") or "custom",
            })
        return templates.TemplateResponse(
            request=request,
            name="tutor/scheduler/index.html",
            context={
                "request": request,
                "current_user": current_user,
                "current_session": current_session,
                "target_week_start": target_week,
                "target_week_end": target_week + timedelta(days=6),
                "student_preferences": student_preferences,
                "draft_proposal": None,
                "days_info": days_info,
                "error_message": str(e),
            },
            status_code=400,
        )


@router.get("/scheduler/proposals/{proposal_id}", response_class=HTMLResponse)
def get_proposal_review(
    proposal_id: uuid.UUID,
    request: Request,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("meetings.view")),
    current_session: UserSession = Depends(get_current_session),
):
    proposal = (
        db.query(WeeklyScheduleProposal)
        .options(joinedload(WeeklyScheduleProposal.items).joinedload(WeeklyScheduleItem.student))
        .filter(WeeklyScheduleProposal.id == proposal_id, WeeklyScheduleProposal.tutor_id == current_user.id)
        .first()
    )
    if not proposal:
        raise HTTPException(status_code=404, detail="Schedule proposal not found.")

    _check_proposal_scope(db, current_user, proposal_id, "meetings.view")
    daily_avail = proposal.get_daily_availability()

    return templates.TemplateResponse(
        request=request,
        name="tutor/scheduler/review.html",
        context={
            "request": request,
            "current_user": current_user,
            "current_session": current_session,
            "proposal": proposal,
            "daily_avail": daily_avail,
            "err": err,
        },
    )


@router.post("/scheduler/proposals/{proposal_id}/items/{item_id}", response_class=HTMLResponse)
def post_update_proposal_item(
    proposal_id: uuid.UUID,
    item_id: uuid.UUID,
    scheduled_date: str = Form(...),
    start_time: str = Form(...),
    duration_minutes: int = Form(...),
    meeting_type: str = Form("ONLINE"),
    notes: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("meetings.edit")),
):
    _check_proposal_scope(db, current_user, proposal_id, "meetings.edit", item_id=item_id)
    try:
        p_date = datetime.strptime(scheduled_date, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid scheduled date format.")
    m_type = MeetingType.OFFLINE if meeting_type == "OFFLINE" else MeetingType.ONLINE

    try:
        update_proposal_item(
            db=db,
            item_id=item_id,
            scheduled_date=p_date,
            start_time_str=start_time,
            duration_minutes=duration_minutes,
            meeting_type=m_type,
            notes=notes,
            tutor_id=current_user.id,
        )
    except (SchedulerError, ValueError) as exc:
        if "not found" in str(exc).lower():
            raise HTTPException(status_code=404, detail=str(exc))
        return RedirectResponse(
            url=f"/tutor/scheduler/proposals/{proposal_id}?err={quote(str(exc), safe='')}",
            status_code=303,
        )
    return RedirectResponse(url=f"/tutor/scheduler/proposals/{proposal_id}", status_code=303)


@router.post("/scheduler/proposals/{proposal_id}/regenerate", response_class=HTMLResponse)
def post_regenerate_proposal(
    proposal_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("meetings.edit")),
):
    _check_proposal_scope(db, current_user, proposal_id, "meetings.edit")
    try:
        regenerate_unadjusted_items(db, proposal_id, current_user)
    except (SchedulerError, ValueError) as exc:
        if "not found" in str(exc).lower():
            raise HTTPException(status_code=404, detail=str(exc))
        return RedirectResponse(
            url=f"/tutor/scheduler/proposals/{proposal_id}?err={quote(str(exc), safe='')}",
            status_code=303,
        )
    return RedirectResponse(url=f"/tutor/scheduler/proposals/{proposal_id}", status_code=303)


@router.post("/scheduler/proposals/{proposal_id}/approve", response_class=HTMLResponse)
def post_approve_proposal(
    proposal_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("meetings.approve")),
):
    proposal = db.get(WeeklyScheduleProposal, proposal_id)
    if not proposal or proposal.tutor_id != current_user.id:
        raise HTTPException(status_code=404, detail="Proposal not found.")

    _check_proposal_scope(db, current_user, proposal_id, "meetings.approve")
    try:
        created_meetings = approve_weekly_proposal(db, proposal_id, current_user)
        sync_meetings_batch_outbound(db, tutor=current_user, meetings=created_meetings)
    except (SchedulerError, MeetingValidationError, MeetingOverlapError, ValueError) as exc:
        return RedirectResponse(
            url=f"/tutor/scheduler/proposals/{proposal_id}?err={quote(str(exc), safe='')}",
            status_code=303,
        )
    target_date_str = proposal.target_week_start.strftime("%Y-%m-%d")
    return RedirectResponse(url=f"/tutor/calendar?date={target_date_str}&approved=1", status_code=303)


@router.post("/meetings/{meeting_id}/quick-move", response_class=HTMLResponse)
def post_quick_move(
    meeting_id: uuid.UUID,
    request: Request,
    target_date: str = Form(...),
    target_time: str = Form(...),
    notify: bool = Form(True),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("meetings.edit")),
):
    """
    Handle drag-and-drop or quick time swap for a meeting,
    updating history, checking conflicts, and privately notifying the student.
    """
    try:
        t_date = datetime.strptime(target_date.strip(), "%Y-%m-%d").date()
        meeting = db.query(TutorMeeting).filter_by(id=meeting_id, tutor_id=current_user.id).first()
        allowed = get_accessible_student_ids(db, current_user, permission_key="meetings.edit")
        if meeting and allowed is not None and meeting.student_id not in allowed:
            raise HTTPException(status_code=403, detail="Meeting is outside your assigned scope.")
        moved_meeting = quick_move_meeting(
            db=db,
            meeting_id=meeting_id,
            tutor=current_user,
            target_date=t_date,
            target_time_str=target_time.strip(),
            notify_student=notify,
        )
        sync_meeting_outbound(db, tutor=current_user, meeting=moved_meeting)
    except HTTPException:
        raise
    except Exception as e:
        if isinstance(e, (SchedulerError, MeetingValidationError, MeetingOverlapError, ValueError)):
            error_msg = str(e)
        else:
            error_msg = "Unable to reschedule meeting."

        if request.headers.get("HX-Request"):
            escaped_msg = html.escape(error_msg)
            return HTMLResponse(
                content=f'<div class="p-3 rounded-lg bg-red-50 border border-red-200 text-red-700 text-xs font-medium">{escaped_msg}</div>',
                status_code=400,
            )
        raise HTTPException(status_code=400, detail=error_msg)

    if request.headers.get("HX-Request"):
        response = Response(status_code=200)
        response.headers["HX-Trigger"] = "meetingChanged"
        return response

    return RedirectResponse(url=f"/tutor/calendar?date={t_date.strftime('%Y-%m-%d')}", status_code=303)

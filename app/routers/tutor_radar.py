"""Tutor & Admin routes for the Smart Student Radar & configurable monitoring system."""
from __future__ import annotations

import urllib.parse
import uuid
from datetime import date, datetime
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session, joinedload

from app.core.database import get_db
from app.core.dependencies import (
    get_current_session,
    require_permission,
    require_tutor,
    verify_csrf_token,
)
from app.core.rate_limit import get_client_ip
from app.core.templates import templates
from app.core.timezone import to_utc
from app.models.radar import RadarRuleOverride, RadarStudentAbsence
from app.models.session import UserSession
from app.models.subject import Subject
from app.models.track import AcademicTrack
from app.models.user import User, UserRole
from app.services.radar_service import (
    RADAR_RULE_DEFAULTS,
    RADAR_RULE_DEFS_BY_KEY,
    UNIT_LABELS,
    VALID_PRIORITIES,
    WEEKDAY_LABELS,
    RadarError,
    RadarNotFoundError,
    RadarPermissionError,
    add_followup_note,
    assign_alert_followup,
    complete_followup_reminder,
    create_radar_override,
    create_student_absence,
    delete_radar_override,
    delete_student_absence,
    ensure_radar_defaults,
    get_alert_for_user,
    get_daily_briefing,
    get_radar_dashboard_summary,
    list_radar_alerts,
    list_radar_history_and_audit,
    preview_rule_impact,
    reset_all_radar_rules,
    reset_radar_rule_to_default,
    run_radar_evaluation,
    snooze_alert,
    update_alert_status,
    update_radar_global_settings,
    update_radar_rule_config,
)
from app.services.rbac_service import get_accessible_student_ids, user_has_permission
from app.services.user_service import list_students

router = APIRouter(
    prefix="/tutor/radar",
    tags=["tutor-radar"],
    dependencies=[Depends(require_tutor), Depends(verify_csrf_token)],
)

SUPPORTED_GRADES = ("10", "11", "12", "Konkur")


def _redirect(url: str, msg: Optional[str] = None, err: Optional[str] = None) -> RedirectResponse:
    params: Dict[str, str] = {}
    if msg:
        params["msg"] = msg
    if err:
        params["err"] = err
    target = url
    if params:
        sep = "&" if "?" in url else "?"
        target = f"{url}{sep}{urllib.parse.urlencode(params)}"
    return RedirectResponse(url=target, status_code=303)


def _parse_uuid_opt(raw: Optional[str]) -> Optional[uuid.UUID]:
    if not raw or not str(raw).strip():
        return None
    try:
        return uuid.UUID(str(raw).strip())
    except ValueError:
        return None


def _parse_datetime_opt(raw: Optional[str]) -> Optional[datetime]:
    val = (raw or "").strip()
    if not val:
        return None
    try:
        parsed = datetime.fromisoformat(val)
        return to_utc(parsed) if parsed.tzinfo else to_utc(parsed.astimezone())
    except ValueError:
        return None


def _parse_date_req(raw: str) -> date:
    return date.fromisoformat((raw or "").strip())


def _radar_staff_choices(db: Session) -> List[User]:
    staff = (
        db.query(User)
        .filter(User.role == UserRole.TUTOR, User.is_active.is_(True))
        .order_by(User.full_name.asc())
        .all()
    )
    return [u for u in staff if u.is_owner or user_has_permission(db, u, "radar.view")]


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def get_radar_dashboard(
    request: Request,
    tab: str = "all",
    q: str = "",
    grade: str = "",
    advisor_id: Optional[str] = None,
    subject_id: Optional[str] = None,
    category: str = "",
    priority: str = "",
    status_filter: str = "active",
    sort: str = "priority",
    page: int = 1,
    per_page: int = 20,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("radar.view")),
    current_session: UserSession = Depends(get_current_session),
):
    summary = get_radar_dashboard_summary(db, current_user)
    listing = list_radar_alerts(
        db,
        current_user,
        tab=tab,
        search=q,
        grade=grade,
        advisor_id=_parse_uuid_opt(advisor_id),
        subject_id=_parse_uuid_opt(subject_id),
        category=category,
        priority=priority,
        status_filter=status_filter,
        sort=sort,
        page=page,
        per_page=per_page,
    )
    advisors = _radar_staff_choices(db)
    subjects = db.query(Subject).order_by(Subject.name.asc()).all()
    return templates.TemplateResponse(
        request=request,
        name="radar/dashboard.html",
        context={
            "summary": summary,
            "listing": listing,
            "rule_defs": RADAR_RULE_DEFS_BY_KEY,
            "advisors": advisors,
            "subjects": subjects,
            "supported_grades": SUPPORTED_GRADES,
            "tab": tab,
            "q": q,
            "selected_grade": grade,
            "selected_advisor_id": advisor_id or "",
            "selected_subject_id": subject_id or "",
            "selected_category": category,
            "selected_priority": priority,
            "selected_status": status_filter,
            "selected_sort": sort,
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/evaluate")
def post_trigger_evaluation(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("radar.view")),
):
    stats = run_radar_evaluation(db, dispatch_notifications=True)
    return _redirect(
        "/tutor/radar",
        msg=f"Scan complete: {stats['evaluated_students']} students, {stats['created']} new, {stats['updated']} updated, {stats['auto_resolved']} auto-resolved.",
    )


@router.get("/briefing", response_class=HTMLResponse)
def get_radar_briefing_page(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("radar.view")),
    current_session: UserSession = Depends(get_current_session),
):
    briefing = get_daily_briefing(db, current_user)
    summary = get_radar_dashboard_summary(db, current_user)
    return templates.TemplateResponse(
        request=request,
        name="radar/briefing.html",
        context={
            "briefing": briefing,
            "summary": summary,
            "rule_defs": RADAR_RULE_DEFS_BY_KEY,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/history", response_class=HTMLResponse)
def get_radar_history_page(
    request: Request,
    student_id: Optional[str] = None,
    page: int = 1,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("radar.history")),
    current_session: UserSession = Depends(get_current_session),
):
    parsed_sid = _parse_uuid_opt(student_id)
    try:
        data = list_radar_history_and_audit(db, current_user, student_id=parsed_sid, page=page)
    except RadarPermissionError as exc:
        return _redirect("/tutor/radar", err=str(exc))
    accessible = get_accessible_student_ids(db, current_user, permission_key="radar.view")
    students = list_students(db, include_inactive=True, student_ids=accessible)
    return templates.TemplateResponse(
        request=request,
        name="radar/history.html",
        context={
            **data,
            "students": students,
            "selected_student_id": student_id or "",
            "rule_defs": RADAR_RULE_DEFS_BY_KEY,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/alerts/{alert_id}", response_class=HTMLResponse)
def get_radar_alert_detail(
    request: Request,
    alert_id: uuid.UUID,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("radar.view")),
    current_session: UserSession = Depends(get_current_session),
):
    try:
        alert = get_alert_for_user(db, current_user, alert_id)
    except RadarNotFoundError:
        return _redirect("/tutor/radar", err="Alert not found.")
    except RadarPermissionError as exc:
        return _redirect("/tutor/radar", err=str(exc))
    advisors = _radar_staff_choices(db)
    return templates.TemplateResponse(
        request=request,
        name="radar/alert_detail.html",
        context={
            "alert": alert,
            "rule_def": RADAR_RULE_DEFS_BY_KEY.get(alert.rule_key),
            "unit_labels": UNIT_LABELS,
            "advisors": advisors,
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/alerts/{alert_id}/status")
def post_alert_status(
    request: Request,
    alert_id: uuid.UUID,
    new_status: str = Form(...),
    note: str = Form(""),
    next_url: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("radar.resolve")),
):
    target = next_url if next_url.startswith("/tutor/radar") else f"/tutor/radar/alerts/{alert_id}"
    try:
        update_alert_status(
            db,
            current_user,
            alert_id,
            new_status=new_status,
            note=note,
            ip_address=get_client_ip(request),
        )
        return _redirect(target, msg="Alert status updated.")
    except RadarError as exc:
        return _redirect(target, err=str(exc))


@router.post("/alerts/{alert_id}/snooze")
def post_alert_snooze(
    request: Request,
    alert_id: uuid.UUID,
    hours: int = Form(24),
    note: str = Form(""),
    next_url: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("radar.resolve")),
):
    target = next_url if next_url.startswith("/tutor/radar") else f"/tutor/radar/alerts/{alert_id}"
    try:
        snooze_alert(
            db,
            current_user,
            alert_id,
            hours=hours,
            note=note,
            ip_address=get_client_ip(request),
        )
        return _redirect(target, msg=f"Alert snoozed for {hours}h.")
    except RadarError as exc:
        return _redirect(target, err=str(exc))


@router.post("/alerts/{alert_id}/assign")
def post_alert_assign(
    request: Request,
    alert_id: uuid.UUID,
    assigned_staff_id: str = Form(""),
    followup_due_at: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("radar.followups")),
):
    try:
        assign_alert_followup(
            db,
            current_user,
            alert_id,
            assigned_staff_id=_parse_uuid_opt(assigned_staff_id),
            followup_due_at=_parse_datetime_opt(followup_due_at),
            ip_address=get_client_ip(request),
        )
        return _redirect(f"/tutor/radar/alerts/{alert_id}", msg="Follow-up assignment updated.")
    except RadarError as exc:
        return _redirect(f"/tutor/radar/alerts/{alert_id}", err=str(exc))


@router.post("/alerts/{alert_id}/notes")
def post_alert_note(
    request: Request,
    alert_id: uuid.UUID,
    note: str = Form(...),
    reminder_at: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("radar.followups")),
):
    try:
        add_followup_note(
            db,
            current_user,
            alert_id,
            note=note,
            reminder_at=_parse_datetime_opt(reminder_at),
            ip_address=get_client_ip(request),
        )
        return _redirect(f"/tutor/radar/alerts/{alert_id}", msg="Private follow-up note saved.")
    except RadarError as exc:
        return _redirect(f"/tutor/radar/alerts/{alert_id}", err=str(exc))


@router.post("/followups/{followup_id}/done")
def post_followup_done(
    request: Request,
    followup_id: uuid.UUID,
    next_url: str = Form("/tutor/radar"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("radar.followups")),
):
    target = next_url if next_url.startswith("/tutor/radar") else "/tutor/radar"
    try:
        complete_followup_reminder(db, current_user, followup_id, ip_address=get_client_ip(request))
        return _redirect(target, msg="Reminder completed.")
    except RadarError as exc:
        return _redirect(target, err=str(exc))


# ---------------------------------------------------------------------------
# Settings UI
# ---------------------------------------------------------------------------

@router.get("/settings", response_class=HTMLResponse)
def get_radar_settings_page(
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("radar.manage_rules")),
    current_session: UserSession = Depends(get_current_session),
):
    settings_row, rules_by_key = ensure_radar_defaults(db, commit=True)
    overrides = (
        db.query(RadarRuleOverride)
        .options(joinedload(RadarRuleOverride.student), joinedload(RadarRuleOverride.academic_track))
        .order_by(RadarRuleOverride.rule_key.asc(), RadarRuleOverride.created_at.desc())
        .all()
    )
    absences = (
        db.query(RadarStudentAbsence)
        .options(joinedload(RadarStudentAbsence.student))
        .order_by(RadarStudentAbsence.start_date.desc())
        .limit(100)
        .all()
    )
    tracks = db.query(AcademicTrack).order_by(AcademicTrack.name.asc()).all()
    accessible = get_accessible_student_ids(db, current_user, permission_key="radar.view")
    students = list_students(db, include_inactive=False, student_ids=accessible)
    return templates.TemplateResponse(
        request=request,
        name="radar/settings.html",
        context={
            "radar_settings": settings_row,
            "rule_defaults": RADAR_RULE_DEFAULTS,
            "rules_by_key": rules_by_key,
            "rule_defs_by_key": RADAR_RULE_DEFS_BY_KEY,
            "overrides": overrides,
            "absences": absences,
            "tracks": tracks,
            "students": students,
            "supported_grades": SUPPORTED_GRADES,
            "weekdays": WEEKDAY_LABELS,
            "unit_labels": UNIT_LABELS,
            "valid_priorities": VALID_PRIORITIES,
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/settings/global")
async def post_radar_global_settings(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("radar.manage_rules")),
):
    form = await request.form()
    rest_days: List[int] = []
    for raw in form.getlist("default_rest_weekdays"):
        try:
            rest_days.append(int(raw))
        except ValueError:
            pass
    try:
        update_radar_global_settings(
            db,
            current_user,
            radar_enabled=bool(form.get("radar_enabled")),
            evaluation_interval_minutes=int(form.get("evaluation_interval_minutes") or 30),
            default_rest_weekdays=rest_days,
            new_student_grace_days=int(form.get("new_student_grace_days") or 3),
            daily_briefing_enabled=bool(form.get("daily_briefing_enabled")),
            briefing_hour_local=int(form.get("briefing_hour_local") or 8),
            in_app_notifications_enabled=bool(form.get("in_app_notifications_enabled")),
            external_notifications_enabled=bool(form.get("external_notifications_enabled")),
            ip_address=get_client_ip(request),
        )
        return _redirect("/tutor/radar/settings", msg="Global Radar settings saved.")
    except (RadarError, ValueError) as exc:
        return _redirect("/tutor/radar/settings", err=str(exc))


@router.post("/settings/rules/{rule_key}")
async def post_radar_rule_update(
    request: Request,
    rule_key: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("radar.manage_rules")),
):
    form = await request.form()
    try:
        update_radar_rule_config(
            db,
            current_user,
            rule_key,
            is_enabled=bool(form.get("is_enabled")),
            threshold_value=float(form.get("threshold_value") or 0),
            evaluation_period_days=int(form.get("evaluation_period_days") or 7),
            priority=str(form.get("priority") or "medium"),
            min_observations=int(form.get("min_observations") or 0),
            notify_in_app=bool(form.get("notify_in_app")),
            notify_external=bool(form.get("notify_external")),
            repeat_interval_hours=int(form.get("repeat_interval_hours") or 24),
            cooldown_hours=int(form.get("cooldown_hours") or 48),
            respect_rest_days=bool(form.get("respect_rest_days")),
            applicable_grades=[str(x) for x in form.getlist("applicable_grades")],
            applicable_track_ids=[str(x) for x in form.getlist("applicable_track_ids")],
            excluded_student_ids=[str(x) for x in form.getlist("excluded_student_ids")],
            ip_address=get_client_ip(request),
        )
        return _redirect("/tutor/radar/settings", msg=f"Rule '{rule_key}' saved.")
    except (RadarError, ValueError) as exc:
        return _redirect("/tutor/radar/settings", err=str(exc))


@router.post("/settings/rules/{rule_key}/preview")
async def post_radar_rule_preview(
    request: Request,
    rule_key: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("radar.manage_rules")),
):
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"detail": "Invalid JSON payload."})
    try:
        preview = preview_rule_impact(db, rule_key, payload if isinstance(payload, dict) else {}, actor=current_user)
        return JSONResponse(status_code=200, content=preview)
    except RadarError as exc:
        return JSONResponse(status_code=400, content={"detail": str(exc)})


@router.post("/settings/rules/{rule_key}/reset")
def post_radar_rule_reset(
    request: Request,
    rule_key: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("radar.manage_rules")),
):
    try:
        reset_radar_rule_to_default(db, current_user, rule_key, ip_address=get_client_ip(request))
        return _redirect("/tutor/radar/settings", msg=f"Rule '{rule_key}' reset to default.")
    except RadarError as exc:
        return _redirect("/tutor/radar/settings", err=str(exc))


@router.post("/settings/reset-all")
def post_radar_reset_all(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("radar.manage_rules")),
):
    reset_all_radar_rules(db, current_user, ip_address=get_client_ip(request))
    return _redirect("/tutor/radar/settings", msg="All Radar rules and settings reset to defaults.")


@router.post("/settings/overrides")
async def post_radar_override_create(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("radar.manage_rules")),
):
    form = await request.form()
    raw_enabled = str(form.get("is_enabled") or "").strip().lower()
    is_enabled = True if raw_enabled == "1" else (False if raw_enabled == "0" else None)
    raw_thr = str(form.get("threshold_value") or "").strip()
    raw_period = str(form.get("evaluation_period_days") or "").strip()
    raw_priority = str(form.get("priority") or "").strip() or None
    raw_min_obs = str(form.get("min_observations") or "").strip()
    try:
        create_radar_override(
            db,
            current_user,
            rule_key=str(form.get("rule_key") or ""),
            scope_type=str(form.get("scope_type") or "student"),
            student_id=_parse_uuid_opt(str(form.get("student_id") or "")),
            grade=str(form.get("grade") or "") or None,
            academic_track_id=_parse_uuid_opt(str(form.get("academic_track_id") or "")),
            is_enabled=is_enabled,
            threshold_value=float(raw_thr) if raw_thr else None,
            evaluation_period_days=int(raw_period) if raw_period else None,
            priority=raw_priority,
            min_observations=int(raw_min_obs) if raw_min_obs else None,
            note=str(form.get("note") or ""),
            ip_address=get_client_ip(request),
        )
        return _redirect("/tutor/radar/settings", msg="Override created.")
    except (RadarError, ValueError) as exc:
        return _redirect("/tutor/radar/settings", err=str(exc))


@router.post("/settings/overrides/{override_id}/delete")
def post_radar_override_delete(
    request: Request,
    override_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("radar.manage_rules")),
):
    try:
        delete_radar_override(db, current_user, override_id, ip_address=get_client_ip(request))
        return _redirect("/tutor/radar/settings", msg="Override deleted.")
    except RadarError as exc:
        return _redirect("/tutor/radar/settings", err=str(exc))


@router.post("/settings/absences")
def post_radar_absence_create(
    request: Request,
    student_id: str = Form(...),
    start_date: str = Form(...),
    end_date: str = Form(...),
    reason: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("radar.manage_rules")),
):
    sid = _parse_uuid_opt(student_id)
    if sid is None:
        return _redirect("/tutor/radar/settings", err="Invalid student.")
    try:
        create_student_absence(
            db,
            current_user,
            student_id=sid,
            start_date=_parse_date_req(start_date),
            end_date=_parse_date_req(end_date),
            reason=reason,
            ip_address=get_client_ip(request),
        )
        return _redirect("/tutor/radar/settings", msg="Approved absence recorded.")
    except (RadarError, ValueError) as exc:
        return _redirect("/tutor/radar/settings", err=str(exc))


@router.post("/settings/absences/{absence_id}/delete")
def post_radar_absence_delete(
    request: Request,
    absence_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("radar.manage_rules")),
):
    try:
        delete_student_absence(db, current_user, absence_id, ip_address=get_client_ip(request))
        return _redirect("/tutor/radar/settings", msg="Absence deleted.")
    except RadarError as exc:
        return _redirect("/tutor/radar/settings", err=str(exc))

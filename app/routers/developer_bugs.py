"""Developer Center router (/developer/*) — strictly RBAC-isolated diagnostic workspace."""
from __future__ import annotations

import json
import uuid
from typing import Dict, List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import (
    get_current_session,
    require_permission,
    require_tutor,
    verify_csrf_token,
)
from app.core.i18n import get_locale_from_request
from app.core.rate_limit import get_client_ip
from app.core.templates import templates
from app.models.session import UserSession
from app.models.user import User
from app.services.bug_reporting_service import (
    BugNotFoundError,
    BugReportingError,
    add_developer_report_comment,
    add_error_group_note,
    get_bug_report_detail_for_dev,
    get_developer_dashboard,
    get_error_group_detail,
    get_or_create_bug_settings,
    merge_error_groups,
    run_bug_retention_cleanup,
    update_bug_report_triage,
    update_bug_settings,
    update_error_group,
)
from app.services.rbac_service import user_has_permission

router = APIRouter(
    prefix="/developer",
    tags=["developer-center"],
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


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def get_developer_dashboard_page(
    request: Request,
    tab: str = "errors",
    status_filter: str = "active",
    severity: str = "",
    source: str = "",
    q: str = "",
    assigned_to: Optional[str] = None,
    page: int = 1,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("bugs.view")),
    current_session: UserSession = Depends(get_current_session),
):
    locale = get_locale_from_request(request)
    data = get_developer_dashboard(
        db,
        tab=tab,
        status_filter=status_filter,
        severity=severity,
        source=source,
        search=q,
        assigned_to=_parse_uuid(assigned_to),
        page=page,
        locale=locale,
    )
    return templates.TemplateResponse(
        request=request,
        name="developer/dashboard.html",
        context={
            **data,
            "status_filter": status_filter,
            "selected_severity": severity,
            "selected_source": source,
            "search_query": q,
            "selected_assigned_to": assigned_to or "",
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/errors/{group_id}", response_class=HTMLResponse)
def get_developer_error_detail(
    request: Request,
    group_id: uuid.UUID,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("bugs.view")),
    current_session: UserSession = Depends(get_current_session),
):
    try:
        detail = get_error_group_detail(db, group_id, locale=get_locale_from_request(request))
    except BugNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Error group not found.")
    can_export = bool(current_user.is_owner or user_has_permission(db, current_user, "bugs.export"))
    if not can_export:
        detail["debug_report_md"] = ""
    return templates.TemplateResponse(
        request=request,
        name="developer/error_detail.html",
        context={
            **detail,
            "can_export": can_export,
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/errors/{group_id}/triage")
def post_developer_error_triage(
    request: Request,
    group_id: uuid.UUID,
    status_val: str = Form(""),
    severity: str = Form(""),
    assigned_to_id: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("bugs.triage")),
):
    clear_assignee = assigned_to_id.strip().lower() == "__none__"
    assignee = None if clear_assignee else _parse_uuid(assigned_to_id)
    try:
        update_error_group(
            db,
            current_user,
            group_id,
            status_val=status_val.strip() or None,
            severity=severity.strip() or None,
            assigned_to_id=assignee,
            clear_assignee=clear_assignee,
            ip_address=get_client_ip(request),
        )
        return _redirect(f"/developer/errors/{group_id}", msg="Error group updated.")
    except BugReportingError as exc:
        return _redirect(f"/developer/errors/{group_id}", err=str(exc))


@router.post("/errors/{group_id}/merge")
def post_developer_error_merge(
    request: Request,
    group_id: uuid.UUID,
    target_group_id: str = Form(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("bugs.triage")),
):
    tgt = _parse_uuid(target_group_id)
    if tgt is None:
        return _redirect(f"/developer/errors/{group_id}", err="Invalid target group.")
    try:
        merged_into = merge_error_groups(
            db, current_user, group_id, tgt, ip_address=get_client_ip(request)
        )
        return _redirect(f"/developer/errors/{merged_into.id}", msg="Error groups merged.")
    except BugReportingError as exc:
        return _redirect(f"/developer/errors/{group_id}", err=str(exc))


@router.post("/errors/{group_id}/notes")
def post_developer_error_note(
    group_id: uuid.UUID,
    body: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("bugs.triage")),
):
    try:
        add_error_group_note(db, current_user, group_id, body)
        return _redirect(f"/developer/errors/{group_id}", msg="Internal note added.")
    except BugReportingError as exc:
        return _redirect(f"/developer/errors/{group_id}", err=str(exc))


@router.get("/reports/{report_id}", response_class=HTMLResponse)
def get_developer_report_detail(
    request: Request,
    report_id: uuid.UUID,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("bugs.view")),
    current_session: UserSession = Depends(get_current_session),
):
    try:
        detail = get_bug_report_detail_for_dev(db, report_id)
    except BugNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bug report not found.")
    can_export = bool(current_user.is_owner or user_has_permission(db, current_user, "bugs.export"))
    if not can_export:
        detail["debug_report_md"] = ""
    return templates.TemplateResponse(
        request=request,
        name="developer/report_detail.html",
        context={
            **detail,
            "can_export": can_export,
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/reports/{report_id}/triage")
def post_developer_report_triage(
    request: Request,
    report_id: uuid.UUID,
    status_val: str = Form(""),
    severity: str = Form(""),
    assigned_to_id: str = Form(""),
    linked_error_group_id: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("bugs.triage")),
):
    clear_assignee = assigned_to_id.strip().lower() == "__none__"
    assignee = None if clear_assignee else _parse_uuid(assigned_to_id)
    try:
        update_bug_report_triage(
            db,
            current_user,
            report_id,
            status_val=status_val.strip() or None,
            severity=severity.strip() or None,
            assigned_to_id=assignee,
            clear_assignee=clear_assignee,
            linked_error_group_id=_parse_uuid(linked_error_group_id),
            ip_address=get_client_ip(request),
        )
        return _redirect(f"/developer/reports/{report_id}", msg="Bug report updated.")
    except BugReportingError as exc:
        return _redirect(f"/developer/reports/{report_id}", err=str(exc))


@router.post("/reports/{report_id}/comment")
def post_developer_report_comment(
    report_id: uuid.UUID,
    body: str = Form(""),
    visibility: str = Form("public"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("bugs.triage")),
):
    is_internal = visibility.strip().lower() == "internal"
    try:
        add_developer_report_comment(db, current_user, report_id, body=body, is_internal=is_internal)
        msg = "Internal note added." if is_internal else "Reply sent to reporter."
        return _redirect(f"/developer/reports/{report_id}", msg=msg)
    except BugReportingError as exc:
        return _redirect(f"/developer/reports/{report_id}", err=str(exc))


@router.get("/settings", response_class=HTMLResponse)
def get_developer_settings_page(
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("bugs.configure")),
    current_session: UserSession = Depends(get_current_session),
):
    cfg = get_or_create_bug_settings(db)
    categories_text = "\n".join(
        f"{c.get('key', '')}|{c.get('label_fa', '')}|{c.get('label_en', '')}"
        for c in (cfg.categories or [])
    )
    return templates.TemplateResponse(
        request=request,
        name="developer/settings.html",
        context={
            "cfg": cfg,
            "categories_text": categories_text,
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/settings")
def post_developer_settings(
    request: Request,
    enabled: Optional[str] = Form(None),
    manual_reporting_enabled: Optional[str] = Form(None),
    auto_backend_enabled: Optional[str] = Form(None),
    auto_frontend_enabled: Optional[str] = Form(None),
    auto_htmx_api_enabled: Optional[str] = Form(None),
    auto_websocket_enabled: Optional[str] = Form(None),
    auto_background_enabled: Optional[str] = Form(None),
    retention_days: int = Form(60),
    max_occurrences_per_group: int = Form(50),
    max_total_occurrences: int = Form(5000),
    sampling_rate: float = Form(1.0),
    notify_in_app_enabled: Optional[str] = Form(None),
    notify_telegram_enabled: Optional[str] = Form(None),
    notify_min_severity: str = Form("high"),
    notify_occurrence_threshold: int = Form(1),
    notify_cooldown_minutes: int = Form(30),
    manual_rate_limit_per_hour: int = Form(6),
    auto_rate_limit_per_minute: int = Form(30),
    max_attachment_size_mb: int = Form(5),
    max_attachments_per_report: int = Form(3),
    categories_text: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("bugs.configure")),
):
    parsed_cats: Optional[List[Dict[str, str]]] = None
    if categories_text.strip():
        parsed_cats = []
        for line in categories_text.splitlines():
            parts = [p.strip() for p in line.split("|")]
            if len(parts) >= 2 and parts[0]:
                parsed_cats.append(
                    {
                        "key": parts[0],
                        "label_fa": parts[1],
                        "label_en": parts[2] if len(parts) >= 3 else parts[1],
                    }
                )
    try:
        update_bug_settings(
            db,
            current_user,
            enabled=bool(enabled),
            manual_reporting_enabled=bool(manual_reporting_enabled),
            auto_backend_enabled=bool(auto_backend_enabled),
            auto_frontend_enabled=bool(auto_frontend_enabled),
            auto_htmx_api_enabled=bool(auto_htmx_api_enabled),
            auto_websocket_enabled=bool(auto_websocket_enabled),
            auto_background_enabled=bool(auto_background_enabled),
            retention_days=retention_days,
            max_occurrences_per_group=max_occurrences_per_group,
            max_total_occurrences=max_total_occurrences,
            sampling_rate=sampling_rate,
            notify_in_app_enabled=bool(notify_in_app_enabled),
            notify_telegram_enabled=bool(notify_telegram_enabled),
            notify_min_severity=notify_min_severity,
            notify_occurrence_threshold=notify_occurrence_threshold,
            notify_cooldown_minutes=notify_cooldown_minutes,
            manual_rate_limit_per_hour=manual_rate_limit_per_hour,
            auto_rate_limit_per_minute=auto_rate_limit_per_minute,
            max_attachment_size_mb=max_attachment_size_mb,
            max_attachments_per_report=max_attachments_per_report,
            categories=parsed_cats,
            ip_address=get_client_ip(request),
        )
        return _redirect("/developer/settings", msg="Bug reporting settings saved.")
    except (BugReportingError, ValueError) as exc:
        return _redirect("/developer/settings", err=str(exc))


@router.post("/settings/cleanup")
def post_developer_cleanup(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("bugs.configure")),
):
    stats = run_bug_retention_cleanup(db, actor=current_user)
    return _redirect(
        "/developer/settings",
        msg=f"Cleanup complete: {stats['deleted_occurrences']} expired, {stats['capped_occurrences']} capped, {stats['deleted_groups']} old groups removed.",
    )

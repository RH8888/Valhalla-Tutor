"""Authenticated user bug reporting routes and client-side automatic error ingestion."""
from __future__ import annotations

import json
import uuid
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import (
    get_current_session,
    get_current_user,
    get_form_data,
    verify_csrf_token,
)
from app.core.i18n import get_locale_from_request
from app.core.storage import (
    FilePathTraversalError,
    build_safe_attachment_response,
    get_absolute_file_path,
)
from app.core.templates import templates
from app.models.bug_report import BugReportAttachment, ErrorSource
from app.models.session import UserSession
from app.models.user import User
from app.services.bug_reporting_service import (
    BugNotFoundError,
    BugRateLimitError,
    BugReportingError,
    BugValidationError,
    add_reporter_comment,
    confirm_bug_report_resolution,
    create_manual_bug_report,
    get_or_create_bug_settings,
    get_user_bug_report_for_reporter,
    list_user_bug_reports,
    record_automatic_error,
)
from app.services.bug_sanitizer import (
    extract_browser_os_family,
    sanitize_route_path,
    should_ignore_frontend_error,
)
from app.services.rbac_service import user_has_permission

router = APIRouter(
    tags=["bug-reports"],
    dependencies=[Depends(verify_csrf_token)],
)


def _redirect(path: str, *, msg: Optional[str] = None, err: Optional[str] = None) -> RedirectResponse:
    parts = []
    if msg:
        parts.append(f"msg={quote(msg, safe='')}")
    if err:
        parts.append(f"err={quote(err, safe='')}")
    url = f"{path}?{'&'.join(parts)}" if parts else path
    return RedirectResponse(url=url, status_code=status.HTTP_303_SEE_OTHER)


@router.get("/bugs/report", response_class=HTMLResponse)
def get_bug_report_page(
    request: Request,
    error_ref: str = "",
    route: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    cfg = get_or_create_bug_settings(db)
    browser_fam, os_fam = extract_browser_os_family(request.headers.get("user-agent"))
    safe_route = sanitize_route_path(route) if route else ""
    clean_ref = (error_ref or "").strip().upper()[:24]
    return templates.TemplateResponse(
        request=request,
        name="bugs/report.html",
        context={
            "cfg": cfg,
            "error_ref": clean_ref,
            "prefill_route": safe_route,
            "preview_browser": browser_fam,
            "preview_os": os_fam,
            "release_version": settings.APP_RELEASE,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/bugs/report")
def post_bug_report(
    request: Request,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    wants_json = "application/json" in (request.headers.get("accept") or "").lower()
    category = str(form_data.get("category") or "other")
    title = str(form_data.get("title") or "")
    description = str(form_data.get("description") or "")
    reproduction_steps = str(form_data.get("reproduction_steps") or "").strip() or None
    error_reference_id = str(form_data.get("error_reference_id") or "").strip() or None

    raw_context_str = str(form_data.get("client_context") or "").strip()
    client_ctx: Dict[str, Any] = {}
    if raw_context_str and len(raw_context_str) <= 4000:
        try:
            decoded = json.loads(raw_context_str)
            if isinstance(decoded, dict):
                client_ctx = decoded
        except Exception:
            client_ctx = {}

    # Always inject trusted server locale if missing
    client_ctx.setdefault("locale", get_locale_from_request(request))

    uploads: List[UploadFile] = []
    for item in form_data.getlist("screenshots"):
        if isinstance(item, UploadFile) and item.filename:
            uploads.append(item)

    try:
        report = create_manual_bug_report(
            db,
            current_user,
            category=category,
            title=title,
            description=description,
            reproduction_steps=reproduction_steps,
            context=client_ctx,
            error_reference_id=error_reference_id,
            attachments=uploads,
            user_agent=request.headers.get("user-agent"),
        )
    except BugRateLimitError as exc:
        if wants_json:
            return JSONResponse({"detail": str(exc)}, status_code=status.HTTP_429_TOO_MANY_REQUESTS)
        return _redirect("/bugs/report", err=str(exc))
    except (BugReportingError, HTTPException) as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        if wants_json:
            return JSONResponse({"detail": str(detail)}, status_code=status.HTTP_400_BAD_REQUEST)
        return _redirect("/bugs/report", err=str(detail))

    detail_url = f"/bugs/my-reports/{report.id}"
    if wants_json:
        return JSONResponse(
            {
                "id": str(report.id),
                "reference_id": report.reference_id,
                "linked_error_reference_id": report.linked_error_reference_id,
                "reporter_username": current_user.username,
                "reporter_role": report.reporter_role_label,
                "detail_url": detail_url,
            },
            status_code=status.HTTP_201_CREATED,
        )
    return _redirect(detail_url, msg=f"Bug report submitted: {report.reference_id}")


@router.get("/bugs/my-reports", response_class=HTMLResponse)
def get_my_bug_reports(
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    reports = list_user_bug_reports(db, current_user.id)
    cfg = get_or_create_bug_settings(db)
    return templates.TemplateResponse(
        request=request,
        name="bugs/my_reports.html",
        context={
            "reports": reports,
            "cfg": cfg,
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/bugs/my-reports/{report_id}", response_class=HTMLResponse)
def get_my_bug_report_detail(
    request: Request,
    report_id: uuid.UUID,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    try:
        report, comments = get_user_bug_report_for_reporter(db, current_user.id, report_id)
    except BugNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bug report not found.")
    cfg = get_or_create_bug_settings(db)
    return templates.TemplateResponse(
        request=request,
        name="bugs/report_detail.html",
        context={
            "report": report,
            "comments": comments,
            "cfg": cfg,
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/bugs/my-reports/{report_id}/reply")
def post_my_bug_report_reply(
    report_id: uuid.UUID,
    body: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        add_reporter_comment(db, current_user, report_id, body)
        return _redirect(f"/bugs/my-reports/{report_id}", msg="Reply posted.")
    except BugNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bug report not found.")
    except BugValidationError as exc:
        return _redirect(f"/bugs/my-reports/{report_id}", err=str(exc))


@router.post("/bugs/my-reports/{report_id}/confirm")
def post_confirm_bug_resolution(
    report_id: uuid.UUID,
    decision: str = Form(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    confirmed = decision.strip().lower() in ("confirm", "confirmed", "yes", "1")
    try:
        confirm_bug_report_resolution(db, current_user, report_id, confirmed=confirmed)
        msg = "Resolution confirmed." if confirmed else "Report reopened."
        return _redirect(f"/bugs/my-reports/{report_id}", msg=msg)
    except BugNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bug report not found.")
    except BugValidationError as exc:
        return _redirect(f"/bugs/my-reports/{report_id}", err=str(exc))


@router.get("/bugs/attachments/{attachment_id}")
def get_bug_attachment(
    attachment_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    att = db.get(BugReportAttachment, attachment_id)
    if att is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attachment not found.")
    report = att.report
    is_reporter = report is not None and report.reporter_id == current_user.id
    is_dev = bool(current_user.is_owner or user_has_permission(db, current_user, "bugs.view"))
    if not is_reporter and not is_dev:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")
    try:
        abs_path = get_absolute_file_path(att.storage_path)
    except FilePathTraversalError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    if not abs_path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found.")
    return build_safe_attachment_response(
        abs_path,
        att.original_name,
        media_type=att.mime_type,
        force_download=False,
    )


@router.post("/api/bugs/client-error")
async def ingest_client_error(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Ingest untrusted browser JS/Promise/5xx HTMX errors safely without ever throwing 500."""
    try:
        raw_bytes = await request.body()
        if not raw_bytes or len(raw_bytes) > 16384:
            return JSONResponse({"recorded": False}, status_code=status.HTTP_202_ACCEPTED)
        payload = json.loads(raw_bytes.decode("utf-8", errors="ignore"))
        if not isinstance(payload, dict):
            return JSONResponse({"recorded": False}, status_code=status.HTTP_202_ACCEPTED)

        source = str(payload.get("source") or "frontend_js").strip().lower()
        if source not in (
            ErrorSource.FRONTEND_JS.value,
            ErrorSource.FRONTEND_PROMISE.value,
            ErrorSource.HTMX_API.value,
        ):
            return JSONResponse({"recorded": False}, status_code=status.HTTP_202_ACCEPTED)

        exc_type = str(payload.get("exception_type") or "ClientError")[:120]
        raw_stack = str(payload.get("stack") or "")[:6000]
        route_path = str(payload.get("route") or "/")[:200]
        status_code = payload.get("status_code")
        method = str(payload.get("method") or "")[:12] or None

        if should_ignore_frontend_error(
            exception_type=exc_type,
            raw_stack=raw_stack,
            route_path=route_path,
            status_code=status_code,
            source=source,
        ):
            return JSONResponse({"recorded": False, "ignored": True}, status_code=status.HTTP_202_ACCEPTED)

        ctx = {
            "route_template": route_path,
            "method": method,
            "status_code": status_code,
            "locale": get_locale_from_request(request),
            "theme": payload.get("theme"),
            "viewport": payload.get("viewport"),
            "htmx_trigger": payload.get("htmx_trigger"),
        }
        ref_id = record_automatic_error(
            db,
            source=source,
            exception_type=exc_type,
            route_template=route_path,
            http_method=method,
            http_status=int(status_code) if str(status_code or "").isdigit() else None,
            raw_js_stack=raw_stack,
            context=ctx,
            user=current_user,
            user_agent=request.headers.get("user-agent"),
        )
        return JSONResponse(
            {"recorded": bool(ref_id), "reference_id": ref_id},
            status_code=status.HTTP_202_ACCEPTED,
        )
    except Exception:
        return JSONResponse({"recorded": False}, status_code=status.HTTP_202_ACCEPTED)

"""Routes for View as Student (read-only preview) and Global Command Palette APIs."""
from __future__ import annotations

import uuid
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import (
    get_current_session,
    get_current_user,
    require_permission,
    require_tutor,
    verify_csrf_token,
)
from app.core.i18n import get_locale_from_request
from app.core.rate_limit import get_client_ip
from app.core.templates import templates
from app.models.session import UserSession
from app.models.user import User
from app.services.command_palette_service import (
    record_palette_usage,
    search_command_palette,
    search_step_students,
    toggle_palette_favorite,
)
from app.services.student_preview_service import (
    PREVIEW_EMBED_PARAM,
    PREVIEW_QUERY_PARAM,
    exit_student_preview,
    list_switchable_students,
    sanitize_student_preview_path,
    start_student_preview,
    switch_student_preview,
)

router = APIRouter(
    tags=["workspace-ux"],
    dependencies=[Depends(verify_csrf_token)],
)


def _preview_redirect_url(token: str, viewport: str, path: str) -> str:
    safe_path = sanitize_student_preview_path(path)
    if viewport in ("tablet", "mobile"):
        from urllib.parse import quote

        return f"/tutor/preview/viewport?{PREVIEW_QUERY_PARAM}={token}&vp={viewport}&path={quote(safe_path, safe='/')}"
    return f"{safe_path}?{PREVIEW_QUERY_PARAM}={token}"


@router.post("/tutor/preview/start")
def post_start_student_preview(
    request: Request,
    student_id: uuid.UUID = Form(...),
    return_url: str = Form("/tutor/students"),
    viewport: str = Form("desktop"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.view_as")),
    current_session: UserSession = Depends(get_current_session),
):
    raw_token, rec, _ = start_student_preview(
        db,
        current_user,
        current_session,
        student_id,
        return_url=return_url,
        viewport=viewport,
        ip_address=get_client_ip(request),
    )
    return RedirectResponse(
        url=_preview_redirect_url(raw_token, rec.viewport, "/student/dashboard"),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/tutor/preview/switch")
def post_switch_student_preview(
    request: Request,
    pv_token: str = Form(""),
    new_student_id: uuid.UUID = Form(...),
    current_path: str = Form("/student/dashboard"),
    viewport: str = Form("desktop"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.view_as")),
    current_session: UserSession = Depends(get_current_session),
):
    raw_token, rec, _ = switch_student_preview(
        db,
        current_user,
        current_session,
        pv_token or request.query_params.get(PREVIEW_QUERY_PARAM),
        new_student_id,
        viewport=viewport,
        ip_address=get_client_ip(request),
    )
    return RedirectResponse(
        url=_preview_redirect_url(raw_token, rec.viewport, current_path),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/tutor/preview/exit")
def post_exit_student_preview(
    request: Request,
    pv_token: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_tutor),
    current_session: UserSession = Depends(get_current_session),
):
    dest = exit_student_preview(
        db,
        current_user,
        current_session,
        pv_token or request.query_params.get(PREVIEW_QUERY_PARAM),
        ip_address=get_client_ip(request),
    )
    return RedirectResponse(url=dest, status_code=status.HTTP_303_SEE_OTHER)


@router.get("/tutor/preview/viewport", response_class=HTMLResponse)
def get_preview_viewport(
    request: Request,
    vp: str = "tablet",
    path: str = "/student/dashboard",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.view_as")),
    current_session: UserSession = Depends(get_current_session),
):
    if not getattr(request.state, "is_student_preview", False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Active student preview token required.",
        )
    token = getattr(request.state, "preview_token", "")
    safe_vp = vp if vp in ("desktop", "tablet", "mobile") else "tablet"
    safe_path = sanitize_student_preview_path(path)
    if safe_vp == "desktop":
        return RedirectResponse(
            url=f"{safe_path}?{PREVIEW_QUERY_PARAM}={token}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    iframe_url = f"{safe_path}?{PREVIEW_QUERY_PARAM}={token}&{PREVIEW_EMBED_PARAM}=1"
    switchable = list_switchable_students(db, current_user)
    return templates.TemplateResponse(
        request=request,
        name="tutor/preview/viewport.html",
        context={
            "vp": safe_vp,
            "preview_path": safe_path,
            "iframe_url": iframe_url,
            "switchable_students": switchable,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/api/tutor/preview/students")
def api_preview_switchable_students(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("students.view_as")),
):
    rows = list_switchable_students(db, current_user, limit=100)
    return {
        "students": [
            {
                "id": str(s.id),
                "full_name": s.full_name,
                "username": s.username,
                "grade": s.grade or "",
            }
            for s in rows
        ]
    }


# ---------------------------------------------------------------------------
# Global Command Palette APIs
# ---------------------------------------------------------------------------

@router.get("/api/command-palette/search")
def api_command_palette_search(
    request: Request,
    q: str = "",
    context_path: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    locale = get_locale_from_request(request)
    # In preview mode, pass the preview_actor so role checks still see preview context safely
    return search_command_palette(
        db,
        request,
        current_user,
        q=q,
        context_path=context_path,
        locale=locale,
    )


@router.get("/api/command-palette/step-students")
def api_command_palette_step_students(
    request: Request,
    action: str = "",
    q: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if getattr(request.state, "is_student_preview", False):
        return {"students": []}
    return {"students": search_step_students(db, current_user, action=action, q=q)}


@router.post("/api/command-palette/track")
async def api_command_palette_track(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if getattr(request.state, "is_student_preview", False):
        return JSONResponse({"ok": False}, status_code=status.HTTP_403_FORBIDDEN)
    try:
        payload: Dict[str, Any] = await request.json()
    except Exception:
        return JSONResponse({"ok": False}, status_code=status.HTTP_400_BAD_REQUEST)
    record_palette_usage(
        db,
        current_user,
        item_key=str(payload.get("key") or ""),
        item_type=str(payload.get("item_type") or "link"),
        title=str(payload.get("title") or ""),
        subtitle=str(payload.get("subtitle") or ""),
        url=str(payload.get("url") or ""),
        icon=str(payload.get("icon") or "⚡"),
    )
    return {"ok": True}


@router.post("/api/command-palette/favorite")
async def api_command_palette_favorite(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if getattr(request.state, "is_student_preview", False):
        return JSONResponse({"ok": False}, status_code=status.HTTP_403_FORBIDDEN)
    try:
        payload: Dict[str, Any] = await request.json()
    except Exception:
        return JSONResponse({"ok": False}, status_code=status.HTTP_400_BAD_REQUEST)
    fav = toggle_palette_favorite(
        db,
        current_user,
        item_key=str(payload.get("key") or ""),
        item_type=str(payload.get("item_type") or "link"),
        title=str(payload.get("title") or ""),
        subtitle=str(payload.get("subtitle") or ""),
        url=str(payload.get("url") or ""),
        icon=str(payload.get("icon") or "⚡"),
    )
    return {"ok": True, "is_favorite": fav}

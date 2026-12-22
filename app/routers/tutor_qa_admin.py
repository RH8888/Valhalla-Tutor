"""Administrator UI router for Academic Q&A analytics, inspection, moderation, reassignment, and settings."""
from __future__ import annotations

import uuid
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import (
    get_current_session,
    get_form_data,
    require_permission,
    require_tutor,
    verify_csrf_token,
)
from app.core.storage import (
    FilePathTraversalError,
    build_safe_attachment_response,
    get_absolute_file_path,
)
from app.core.templates import templates
from app.models.session import UserSession
from app.models.user import User
from app.services.academic_service import list_subjects
from app.services.qa_service import (
    ALL_QA_STATUSES,
    QaConflictError,
    QaError,
    QaNotFoundError,
    QaPermissionError,
    get_admin_qa_analytics_and_list,
    get_attachment_for_user,
    get_or_create_qa_settings,
    get_question_for_user,
    moderate_message,
    reassign_question,
    update_qa_settings,
    update_question_status,
)
from app.services.teacher_service import find_eligible_teachers, list_teachers_with_stats

router = APIRouter(
    prefix="/tutor/admin/qa",
    tags=["tutor-qa-admin"],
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
def get_admin_qa_dashboard(
    request: Request,
    q: str = "",
    status_filter: str = "all",
    subject_id: Optional[str] = None,
    teacher_id: Optional[str] = None,
    overdue: str = "",
    page: int = 1,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("qa.view_all")),
    current_session: UserSession = Depends(get_current_session),
):
    parsed_sid = _parse_uuid(subject_id)
    parsed_tid = _parse_uuid(teacher_id)
    overdue_only = overdue in ("1", "true", "on", "yes")
    data = get_admin_qa_analytics_and_list(
        db,
        current_user,
        status_filter=status_filter,
        subject_id=parsed_sid,
        teacher_id=parsed_tid,
        search=q,
        overdue_only=overdue_only,
        page=page,
    )
    teachers = [t["user"] for t in list_teachers_with_stats(db, per_page=100)["items"]]
    return templates.TemplateResponse(
        request=request,
        name="tutor/admin/qa_dashboard.html",
        context={
            **data,
            "subjects": list_subjects(db),
            "teachers": teachers,
            "all_statuses": ALL_QA_STATUSES,
            "search_query": q,
            "selected_status": status_filter,
            "selected_subject_id": str(parsed_sid) if parsed_sid else "",
            "selected_teacher_id": str(parsed_tid) if parsed_tid else "",
            "overdue_only": overdue_only,
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/settings", response_class=HTMLResponse)
def get_admin_qa_settings(
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("qa.configure")),
    current_session: UserSession = Depends(get_current_session),
):
    cfg = get_or_create_qa_settings(db, commit=True)
    return templates.TemplateResponse(
        request=request,
        name="tutor/admin/qa_settings.html",
        context={
            "qa_settings": cfg,
            "subjects": list_subjects(db),
            "disabled_set": set(cfg.disabled_subject_ids or []),
            "allowed_types_set": set(cfg.allowed_attachment_types or []),
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/settings")
def post_admin_qa_settings(
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("qa.configure")),
):
    def _checked(name: str) -> bool:
        return str(form_data.get(name) or "").lower() in ("1", "true", "on", "yes")

    try:
        update_qa_settings(
            db,
            current_user,
            qa_enabled=_checked("qa_enabled"),
            daily_question_limit_per_student=int(form_data.get("daily_question_limit_per_student") or 5),
            max_open_questions_per_student=int(form_data.get("max_open_questions_per_student") or 5),
            max_attachment_size_mb=int(form_data.get("max_attachment_size_mb") or 10),
            allowed_attachment_types=form_data.getlist("allowed_attachment_types"),
            auto_assignment_enabled=_checked("auto_assignment_enabled"),
            expected_response_hours=int(form_data.get("expected_response_hours") or 24),
            allow_student_reopen=_checked("allow_student_reopen"),
            reopen_window_days=int(form_data.get("reopen_window_days") or 7),
            ratings_enabled=_checked("ratings_enabled"),
            disabled_subject_ids=form_data.getlist("disabled_subject_ids"),
        )
        return _redirect("/tutor/admin/qa/settings", msg="تنظیمات سیستم رفع اشکال ذخیره شد.")
    except (ValueError, QaError) as exc:
        return _redirect("/tutor/admin/qa/settings", err=str(exc))


@router.get("/questions/{question_id}", response_class=HTMLResponse)
def get_admin_qa_question_detail(
    question_id: uuid.UUID,
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("qa.view_all")),
    current_session: UserSession = Depends(get_current_session),
):
    try:
        question, viewer_role = get_question_for_user(db, current_user, question_id)
    except QaNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Question not found.")
    except QaPermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))

    eligible = find_eligible_teachers(
        db,
        student=question.student,
        subject_id=question.subject_id,
        require_available=False,
        respect_capacity=False,
    )
    return templates.TemplateResponse(
        request=request,
        name="tutor/admin/qa_question_detail.html",
        context={
            "question": question,
            "viewer_role": viewer_role,
            "eligible_teachers": eligible,
            "all_statuses": ALL_QA_STATUSES,
            "attachment_url_prefix": "/tutor/admin/qa/attachments",
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/questions/{question_id}/reassign")
def post_admin_reassign_question(
    question_id: uuid.UUID,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("qa.reassign")),
):
    new_tid = _parse_uuid(str(form_data.get("new_teacher_id") or ""))
    if new_tid is None:
        return _redirect(f"/tutor/admin/qa/questions/{question_id}", err="Please select a valid teacher.")
    exp_ver_raw = str(form_data.get("expected_version") or "").strip()
    exp_ver = int(exp_ver_raw) if exp_ver_raw.isdigit() else None
    reason = str(form_data.get("reason") or "")
    try:
        reassign_question(
            db,
            current_user,
            question_id,
            new_teacher_id=new_tid,
            expected_version=exp_ver,
            reason=reason,
        )
        return _redirect(f"/tutor/admin/qa/questions/{question_id}", msg="پرسش با حفظ تاریخچه بازتخصیص یافت.")
    except QaConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except QaError as exc:
        return _redirect(f"/tutor/admin/qa/questions/{question_id}", err=str(exc))


@router.post("/questions/{question_id}/status")
def post_admin_question_status(
    question_id: uuid.UUID,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("qa.moderate")),
):
    new_status = str(form_data.get("status") or "").strip()
    reason = str(form_data.get("reason") or "")
    try:
        update_question_status(db, current_user, question_id, new_status, reason=reason)
        return _redirect(f"/tutor/admin/qa/questions/{question_id}", msg="وضعیت پرسش به‌روزرسانی شد.")
    except QaError as exc:
        return _redirect(f"/tutor/admin/qa/questions/{question_id}", err=str(exc))


@router.post("/questions/{question_id}/messages/{message_id}/moderate")
def post_admin_moderate_message(
    question_id: uuid.UUID,
    message_id: uuid.UUID,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("qa.moderate")),
):
    hide = str(form_data.get("action") or "hide").strip().lower() == "hide"
    reason = str(form_data.get("reason") or "")
    try:
        moderate_message(db, current_user, question_id, message_id, hide=hide, reason=reason)
        return _redirect(
            f"/tutor/admin/qa/questions/{question_id}",
            msg="پیام مخفی شد." if hide else "پیام بازیابی شد.",
        )
    except QaError as exc:
        return _redirect(f"/tutor/admin/qa/questions/{question_id}", err=str(exc))


@router.get("/attachments/{attachment_id}")
def get_admin_qa_attachment(
    attachment_id: uuid.UUID,
    download: int = 0,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("qa.view_all")),
):
    try:
        att = get_attachment_for_user(db, current_user, attachment_id)
    except QaNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attachment not found.")
    except QaPermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))

    try:
        file_path = get_absolute_file_path(att.storage_path)
    except FilePathTraversalError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    if not file_path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File missing on disk.")
    force_dl = bool(download) or att.attachment_kind not in ("image", "voice")
    return build_safe_attachment_response(
        file_path,
        att.original_name,
        media_type=att.mime_type,
        force_download=force_dl,
        cache_control="private, max-age=3600",
    )

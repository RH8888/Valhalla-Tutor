"""Dedicated permission-aware Teacher Dashboard & Q&A response router (/teacher/*)."""
from __future__ import annotations

import uuid
from typing import List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from app.core.database import get_db
from app.core.dependencies import (
    get_current_session,
    get_form_data,
    require_any_permission,
    require_permission,
    require_tutor,
    verify_csrf_token,
)
from app.core.rate_limit import get_client_ip
from app.core.storage import (
    FilePathTraversalError,
    build_safe_attachment_response,
    get_absolute_file_path,
)
from app.core.templates import templates
from app.models.qa import QaBookmark, TeacherSubjectAssignment
from app.models.session import UserSession
from app.models.subject import Subject
from app.models.user import User
from app.services.academic_service import SUPPORTED_GRADES, list_subjects
from app.services.qa_service import (
    QaError,
    QaNotFoundError,
    QaPermissionError,
    add_question_message,
    create_teacher_template,
    delete_teacher_template,
    get_attachment_for_user,
    get_or_create_qa_settings,
    get_question_for_user,
    get_teacher_dashboard_data,
    get_teacher_qa_unread_total,
    list_teacher_templates,
    mark_question_read,
    toggle_bookmark,
    update_question_status,
    update_teacher_template,
)
from app.services.teacher_service import TeacherError, update_teacher_availability

router = APIRouter(
    prefix="/teacher",
    tags=["teacher-qa"],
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


def _teacher_subjects(db: Session, teacher_id: uuid.UUID) -> List[Subject]:
    rows = (
        db.query(Subject)
        .join(TeacherSubjectAssignment, TeacherSubjectAssignment.subject_id == Subject.id)
        .filter(
            TeacherSubjectAssignment.teacher_user_id == teacher_id,
            TeacherSubjectAssignment.is_active.is_(True),
        )
        .order_by(Subject.name.asc())
        .all()
    )
    return rows


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def teacher_root(
    _user: User = Depends(require_any_permission("qa.view_assigned", "qa.answer")),
):
    return RedirectResponse(url="/teacher/dashboard", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/unread-count", response_class=HTMLResponse)
def get_teacher_unread_badge(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_permission("qa.view_assigned", "qa.answer")),
):
    count = get_teacher_qa_unread_total(db, current_user.id)
    if count <= 0:
        return HTMLResponse('<span id="teacher-qa-unread-badge" data-unread-badge="1"></span>')
    display = "99+" if count > 99 else str(count)
    return HTMLResponse(
        '<span id="teacher-qa-unread-badge" data-unread-badge="1" '
        'class="inline-flex items-center justify-center min-w-[20px] h-5 px-1.5 rounded-full '
        'bg-rose-600 text-white text-[10px] font-bold tnum">'
        f"{display}</span>"
    )


@router.get("/dashboard", response_class=HTMLResponse)
def get_teacher_dashboard(
    request: Request,
    tab: str = "new",
    q: str = "",
    subject_id: Optional[str] = None,
    grade: str = "",
    sort_by: str = "latest",
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_permission("qa.view_assigned", "qa.answer")),
    current_session: UserSession = Depends(get_current_session),
):
    parsed_sid = _parse_uuid(subject_id)
    data = get_teacher_dashboard_data(
        db,
        current_user,
        tab=tab,
        search=q,
        subject_id=parsed_sid,
        grade=grade,
        sort_by=sort_by,
    )
    return templates.TemplateResponse(
        request=request,
        name="teacher/dashboard.html",
        context={
            **data,
            "my_subjects": _teacher_subjects(db, current_user.id),
            "supported_grades": SUPPORTED_GRADES,
            "active_tab": tab,
            "search_query": q,
            "selected_subject_id": str(parsed_sid) if parsed_sid else "",
            "selected_grade": grade,
            "selected_sort": sort_by,
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/availability")
def post_teacher_availability(
    request: Request,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("qa.manage_availability")),
):
    is_available = str(form_data.get("is_available") or "").lower() in ("1", "true", "on", "yes")
    update_cap = "daily_capacity" in form_data
    try:
        update_teacher_availability(
            db,
            current_user,
            current_user.id,
            is_available=is_available,
            daily_capacity=form_data.get("daily_capacity"),
            update_capacity=update_cap,
            ip_address=get_client_ip(request),
        )
        return _redirect("/teacher/dashboard", msg="وضعیت در دسترس بودن شما به‌روزرسانی شد.")
    except TeacherError as exc:
        return _redirect("/teacher/dashboard", err=str(exc))


@router.get("/questions/{question_id}", response_class=HTMLResponse)
def get_teacher_question_detail(
    question_id: uuid.UUID,
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_permission("qa.view_assigned", "qa.answer")),
    current_session: UserSession = Depends(get_current_session),
):
    try:
        question, viewer_role = get_question_for_user(db, current_user, question_id)
    except QaNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Question not found.")
    except QaPermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))

    mark_question_read(db, current_user, question)
    is_bookmarked = (
        db.query(QaBookmark)
        .filter(QaBookmark.user_id == current_user.id, QaBookmark.question_id == question.id)
        .first()
        is not None
    )
    cfg = get_or_create_qa_settings(db)
    tpls = list_teacher_templates(db, current_user.id)
    return templates.TemplateResponse(
        request=request,
        name="teacher/question_detail.html",
        context={
            "question": question,
            "viewer_role": viewer_role,
            "is_bookmarked": is_bookmarked,
            "qa_settings": cfg,
            "templates_list": tpls,
            "attachment_url_prefix": "/teacher/attachments",
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/questions/{question_id}/messages")
def post_teacher_reply(
    question_id: uuid.UUID,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("qa.answer")),
):
    content = str(form_data.get("content") or "")
    is_clarif = str(form_data.get("is_clarification") or "").lower() in ("1", "true", "on", "yes")
    uploads: List[UploadFile] = []
    for item in form_data.getlist("attachments"):
        if isinstance(item, UploadFile) and item.filename:
            uploads.append(item)
    voice_item = form_data.get("voice_file")
    if isinstance(voice_item, UploadFile) and voice_item.filename:
        uploads.append(voice_item)
    dur_raw = str(form_data.get("voice_duration_seconds") or "").strip()
    dur = int(dur_raw) if dur_raw.isdigit() else None
    try:
        add_question_message(
            db,
            current_user,
            question_id,
            content=content,
            attachments=uploads,
            voice_duration_seconds=dur,
            is_clarification_request=is_clarif,
        )
        return _redirect(
            f"/teacher/questions/{question_id}",
            msg="درخواست توضیح بیشتر ارسال شد." if is_clarif else "پاسخ شما ثبت و ارسال شد.",
        )
    except QaNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Question not found.")
    except QaPermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except (QaError, HTTPException) as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return _redirect(f"/teacher/questions/{question_id}", err=str(detail))


@router.post("/questions/{question_id}/status")
def post_teacher_status(
    question_id: uuid.UUID,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("qa.answer")),
):
    new_status = str(form_data.get("status") or "").strip()
    try:
        update_question_status(db, current_user, question_id, new_status)
        return _redirect(f"/teacher/questions/{question_id}", msg="وضعیت پرسش تغییر کرد.")
    except QaNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Question not found.")
    except QaPermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except QaError as exc:
        return _redirect(f"/teacher/questions/{question_id}", err=str(exc))


@router.post("/questions/{question_id}/bookmark")
def post_teacher_bookmark(
    question_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_permission("qa.view_assigned", "qa.answer")),
):
    try:
        saved = toggle_bookmark(db, current_user, question_id)
        return _redirect(
            f"/teacher/questions/{question_id}",
            msg="پرسش نشان‌دار شد." if saved else "نشان پرسش برداشته شد.",
        )
    except QaNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Question not found.")
    except QaPermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))


@router.get("/attachments/{attachment_id}")
def get_teacher_qa_attachment(
    attachment_id: uuid.UUID,
    download: int = 0,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_permission("qa.view_assigned", "qa.answer")),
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


@router.get("/templates", response_class=HTMLResponse)
def get_teacher_templates_page(
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("qa.templates")),
    current_session: UserSession = Depends(get_current_session),
):
    my_subjs = _teacher_subjects(db, current_user.id) or list_subjects(db)
    return templates.TemplateResponse(
        request=request,
        name="teacher/templates_list.html",
        context={
            "templates_list": list_teacher_templates(db, current_user.id),
            "subjects": my_subjs,
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/templates")
def post_create_teacher_template(
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("qa.templates")),
):
    try:
        create_teacher_template(
            db,
            current_user,
            title=str(form_data.get("title") or ""),
            content=str(form_data.get("content") or ""),
            subject_id=_parse_uuid(str(form_data.get("subject_id") or "")),
        )
        return _redirect("/teacher/templates", msg="الگوی پاسخ جدید ایجاد شد.")
    except QaError as exc:
        return _redirect("/teacher/templates", err=str(exc))


@router.post("/templates/{template_id}/edit")
def post_edit_teacher_template(
    template_id: uuid.UUID,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("qa.templates")),
):
    try:
        update_teacher_template(
            db,
            current_user,
            template_id,
            title=str(form_data.get("title") or ""),
            content=str(form_data.get("content") or ""),
            subject_id=_parse_uuid(str(form_data.get("subject_id") or "")),
        )
        return _redirect("/teacher/templates", msg="الگوی پاسخ ویرایش شد.")
    except QaPermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except QaError as exc:
        return _redirect("/teacher/templates", err=str(exc))


@router.post("/templates/{template_id}/delete")
def post_delete_teacher_template(
    template_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("qa.templates")),
):
    try:
        delete_teacher_template(db, current_user, template_id)
        return _redirect("/teacher/templates", msg="الگوی پاسخ حذف شد.")
    except QaPermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except QaError as exc:
        return _redirect("/teacher/templates", err=str(exc))

"""Student Academic Q&A router (/student/qa/*)."""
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
    require_student,
    verify_csrf_token,
)
from app.core.storage import (
    FilePathTraversalError,
    build_safe_attachment_response,
    get_absolute_file_path,
)
from app.core.templates import templates
from app.models.qa import QaBookmark, QaQuestionStatus
from app.models.session import UserSession
from app.models.user import User
from app.services.qa_service import (
    ALL_QA_STATUSES,
    QaError,
    QaNotFoundError,
    QaPermissionError,
    add_question_message,
    create_student_question,
    get_attachment_for_user,
    get_or_create_qa_settings,
    get_question_for_user,
    get_student_accessible_references,
    get_student_qa_eligible_subjects,
    get_student_qa_unread_total,
    list_student_questions,
    mark_question_read,
    rate_question,
    toggle_bookmark,
    update_question_status,
)
from app.services.teacher_service import find_eligible_teachers

router = APIRouter(
    prefix="/student/qa",
    tags=["student-qa"],
    dependencies=[Depends(require_student), Depends(verify_csrf_token)],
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


@router.get("/unread-count", response_class=HTMLResponse)
def get_student_qa_unread_badge(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_student),
):
    count = get_student_qa_unread_total(db, current_user.id)
    if count <= 0:
        return HTMLResponse('<span id="student-qa-unread-badge" data-unread-badge="1"></span>')
    display = "99+" if count > 99 else str(count)
    return HTMLResponse(
        '<span id="student-qa-unread-badge" data-unread-badge="1" '
        'class="inline-flex items-center justify-center min-w-[20px] h-5 px-1.5 rounded-full '
        'bg-rose-600 text-white text-[10px] font-bold tnum">'
        f"{display}</span>"
    )


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def get_student_qa_list(
    request: Request,
    q: str = "",
    subject_id: Optional[str] = None,
    status_filter: str = "all",
    bookmarked: str = "",
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_student),
    current_session: UserSession = Depends(get_current_session),
):
    parsed_sid = _parse_uuid(subject_id)
    bk_only = bookmarked in ("1", "true", "on", "yes")
    data = list_student_questions(
        db,
        current_user.id,
        search=q,
        subject_id=parsed_sid,
        status_filter=status_filter,
        bookmarked_only=bk_only,
    )
    return templates.TemplateResponse(
        request=request,
        name="student/qa/list.html",
        context={
            **data,
            "subjects": get_student_qa_eligible_subjects(db, current_user),
            "qa_settings": get_or_create_qa_settings(db),
            "all_statuses": ALL_QA_STATUSES,
            "search_query": q,
            "selected_subject_id": str(parsed_sid) if parsed_sid else "",
            "selected_status": status_filter,
            "bookmarked_only": bk_only,
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/new", response_class=HTMLResponse)
def get_student_qa_new(
    request: Request,
    subject_id: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_student),
    current_session: UserSession = Depends(get_current_session),
):
    subjects = get_student_qa_eligible_subjects(db, current_user)
    cfg = get_or_create_qa_settings(db)
    selected_sid = _parse_uuid(subject_id) or (subjects[0].id if subjects else None)
    teachers = []
    refs = {"assignments": [], "books": [], "practice_exams": []}
    if selected_sid is not None and any(s.id == selected_sid for s in subjects):
        teachers = find_eligible_teachers(
            db,
            student=current_user,
            subject_id=selected_sid,
            require_available=True,
            respect_capacity=True,
        )
        refs = get_student_accessible_references(db, current_user, selected_sid)
    return templates.TemplateResponse(
        request=request,
        name="student/qa/new.html",
        context={
            "subjects": subjects,
            "selected_subject_id": str(selected_sid) if selected_sid else "",
            "eligible_teachers": teachers,
            "references": refs,
            "qa_settings": cfg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/subject-options", response_class=HTMLResponse)
def get_student_qa_subject_options(
    request: Request,
    subject_id: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_student),
):
    sid = _parse_uuid(subject_id)
    subjects = get_student_qa_eligible_subjects(db, current_user)
    cfg = get_or_create_qa_settings(db)
    teachers = []
    refs = {"assignments": [], "books": [], "practice_exams": []}
    if sid is not None and any(s.id == sid for s in subjects):
        teachers = find_eligible_teachers(
            db,
            student=current_user,
            subject_id=sid,
            require_available=True,
            respect_capacity=True,
        )
        refs = get_student_accessible_references(db, current_user, sid)
    return templates.TemplateResponse(
        request=request,
        name="student/qa/subject_options.html",
        context={
            "eligible_teachers": teachers,
            "references": refs,
            "qa_settings": cfg,
            "current_user": current_user,
        },
    )


@router.post("/new")
def post_student_qa_create(
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_student),
):
    sid = _parse_uuid(str(form_data.get("subject_id") or ""))
    if sid is None:
        return _redirect("/student/qa/new", err="لطفاً یک درس معتبر انتخاب کنید.")
    teacher_id = _parse_uuid(str(form_data.get("teacher_id") or ""))
    title = str(form_data.get("title") or "")
    content = str(form_data.get("content") or "")
    ref_type = str(form_data.get("reference_type") or "none")
    ref_assign_id = _parse_uuid(str(form_data.get("reference_assignment_id") or ""))
    ref_book_id = _parse_uuid(str(form_data.get("reference_book_id") or ""))
    ref_chap_id = _parse_uuid(str(form_data.get("reference_chapter_id") or ""))
    ref_exam_id = _parse_uuid(str(form_data.get("reference_practice_exam_id") or ""))
    ref_q_raw = str(form_data.get("reference_question_number") or "").strip()
    ref_q_num = int(ref_q_raw) if ref_q_raw.isdigit() else None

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
        q = create_student_question(
            db,
            current_user,
            subject_id=sid,
            title=title,
            content=content,
            teacher_id=teacher_id,
            assignment_mode="manual" if teacher_id else "auto",
            ref_type=ref_type,
            ref_assignment_id=ref_assign_id,
            ref_book_id=ref_book_id,
            ref_chapter_id=ref_chap_id,
            ref_practice_exam_id=ref_exam_id,
            ref_question_number=ref_q_num,
            attachments=uploads,
            voice_duration_seconds=dur,
        )
        notice = (
            "پرسش ثبت شد و به دبیر تخصیص یافت."
            if q.assigned_teacher_id
            else "پرسش ثبت شد و در انتظار تخصیص دبیر است (مدیر مطلع شد)."
        )
        return _redirect(f"/student/qa/{q.id}", msg=notice)
    except (QaError, HTTPException) as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return _redirect(f"/student/qa/new?subject_id={sid}", err=str(detail))


@router.get("/{question_id}", response_class=HTMLResponse)
def get_student_qa_detail(
    question_id: uuid.UUID,
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_student),
    current_session: UserSession = Depends(get_current_session),
):
    try:
        question, viewer_role = get_question_for_user(db, current_user, question_id)
    except QaNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Question not found.")
    except QaPermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))

    from app.services.student_preview_service import is_student_preview_request

    if not is_student_preview_request(request):
        mark_question_read(db, current_user, question)
    is_bookmarked = (
        db.query(QaBookmark)
        .filter(QaBookmark.user_id == current_user.id, QaBookmark.question_id == question.id)
        .first()
        is not None
    )
    cfg = get_or_create_qa_settings(db)
    return templates.TemplateResponse(
        request=request,
        name="student/qa/detail.html",
        context={
            "question": question,
            "viewer_role": viewer_role,
            "is_bookmarked": is_bookmarked,
            "qa_settings": cfg,
            "attachment_url_prefix": "/student/qa/attachments",
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/{question_id}/messages")
def post_student_followup(
    question_id: uuid.UUID,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_student),
):
    content = str(form_data.get("content") or "")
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
        )
        return _redirect(f"/student/qa/{question_id}", msg="پیام شما ارسال شد.")
    except QaNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Question not found.")
    except QaPermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except (QaError, HTTPException) as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return _redirect(f"/student/qa/{question_id}", err=str(detail))


@router.post("/{question_id}/resolve")
def post_student_resolve(
    question_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_student),
):
    try:
        update_question_status(db, current_user, question_id, QaQuestionStatus.RESOLVED.value)
        return _redirect(f"/student/qa/{question_id}", msg="پرسش به‌عنوان حل‌شده ثبت شد.")
    except QaNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Question not found.")
    except QaPermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except QaError as exc:
        return _redirect(f"/student/qa/{question_id}", err=str(exc))


@router.post("/{question_id}/reopen")
def post_student_reopen(
    question_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_student),
):
    try:
        update_question_status(db, current_user, question_id, QaQuestionStatus.IN_PROGRESS.value)
        return _redirect(f"/student/qa/{question_id}", msg="پرسش مجدداً باز شد.")
    except QaNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Question not found.")
    except QaPermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except QaError as exc:
        return _redirect(f"/student/qa/{question_id}", err=str(exc))


@router.post("/{question_id}/bookmark")
def post_student_bookmark(
    question_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_student),
):
    try:
        saved = toggle_bookmark(db, current_user, question_id)
        return _redirect(
            f"/student/qa/{question_id}",
            msg="پرسش نشان‌دار شد." if saved else "نشان پرسش برداشته شد.",
        )
    except QaNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Question not found.")
    except QaPermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))


@router.post("/{question_id}/rate")
def post_student_rate(
    question_id: uuid.UUID,
    form_data=Depends(get_form_data),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_student),
):
    try:
        rating_val = int(form_data.get("rating") or 0)
        comment = str(form_data.get("comment") or "")
        rate_question(db, current_user, question_id, rating=rating_val, comment=comment)
        return _redirect(f"/student/qa/{question_id}", msg="امتیاز شما ثبت شد. سپاسگزاریم!")
    except QaNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Question not found.")
    except QaPermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except (ValueError, QaError) as exc:
        return _redirect(f"/student/qa/{question_id}", err=str(exc))


@router.get("/attachments/{attachment_id}")
def get_student_qa_attachment(
    attachment_id: uuid.UUID,
    download: int = 0,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_student),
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

import uuid
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import (
    get_current_session,
    get_current_user,
    get_json_or_form,
    require_student,
    verify_csrf_token,
)
from app.core.i18n import get_locale_from_request, translate
from app.core.templates import templates
from app.models.session import UserSession
from app.models.user import User
from app.services.answer_sheet_parser import (
    ANSWER_SHEET_MAX_BYTES,
    AnswerSheetParseError,
    parse_answer_sheet_image,
)
from app.services.exam_analysis_service import (
    ExamAnalysisForbiddenError,
    ExamAnalysisNotFoundError,
    ExamAnalysisValidationError,
    add_manual_analysis_questions,
    build_analysis_workspace_payload,
    delete_manual_analysis_question,
    import_manual_analysis_questions,
    normalize_digits,
    upsert_question_analysis,
    verify_manual_exam_ownership,
)

router = APIRouter(
    prefix="/student/exam-analysis",
    tags=["student-exam-analysis"],
    dependencies=[Depends(require_student), Depends(verify_csrf_token)],
)


def _raise_http_error(exc: Exception) -> None:
    if isinstance(exc, ExamAnalysisNotFoundError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, ExamAnalysisForbiddenError):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    if isinstance(exc, ExamAnalysisValidationError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    raise exc


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return False


@router.get("/{source_type}/{source_id}", response_class=HTMLResponse)
def get_exam_analysis_workshop(
    request: Request,
    source_type: str,
    source_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    locale = get_locale_from_request(request)
    try:
        payload = build_analysis_workspace_payload(
            db=db,
            student=current_user,
            source_type=source_type,
            source_id=source_id,
            locale=locale,
        )
    except (ExamAnalysisNotFoundError, ExamAnalysisForbiddenError, ExamAnalysisValidationError) as exc:
        _raise_http_error(exc)

    return templates.TemplateResponse(
        request=request,
        name="student/exam_analysis/workshop.html",
        context={
            "workspace": payload,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/{source_type}/{source_id}/questions/save")
def post_save_question_analysis(
    request: Request,
    source_type: str,
    source_id: uuid.UUID,
    payload=Depends(get_json_or_form),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    locale = get_locale_from_request(request)
    body, form_data, json_err = payload
    if json_err:
        return JSONResponse(status_code=400, content={"detail": translate("Please check your input and try again.", locale=locale)})

    data: Dict[str, Any]
    if isinstance(body, dict):
        data = body
    elif form_data is not None:
        data = dict(form_data)
        data["mistake_tags"] = form_data.getlist("mistake_tags")
    else:
        return JSONResponse(status_code=400, content={"detail": translate("Please check your input and try again.", locale=locale)})

    analysis_id: Optional[uuid.UUID] = None
    raw_analysis_id = data.get("analysis_id")
    if raw_analysis_id:
        try:
            analysis_id = uuid.UUID(str(raw_analysis_id).strip())
        except ValueError:
            return JSONResponse(status_code=400, content={"detail": translate("ea_err_item_not_found", locale=locale)})

    raw_tags = data.get("mistake_tags")
    if isinstance(raw_tags, str):
        raw_tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
    elif not isinstance(raw_tags, list):
        raw_tags = []

    raw_status = data.get("question_status")
    if raw_status is not None:
        raw_status = str(raw_status).strip() or None

    try:
        saved_item = upsert_question_analysis(
            db=db,
            student=current_user,
            source_type=source_type,
            source_id=source_id,
            question_number=data.get("question_number"),
            mistake_tags=raw_tags,
            note=data.get("note"),
            is_mastered=_parse_bool(data.get("is_mastered")),
            elapsed_seconds=data.get("elapsed_seconds", 0),
            subject_name_raw=data.get("subject_name"),
            question_status=raw_status,
            analysis_id=analysis_id,
            locale=locale,
        )
        return JSONResponse(status_code=200, content={"status": "ok", "item": saved_item})
    except (ExamAnalysisNotFoundError, ExamAnalysisForbiddenError, ExamAnalysisValidationError) as exc:
        status_code = 404 if isinstance(exc, ExamAnalysisNotFoundError) else (403 if isinstance(exc, ExamAnalysisForbiddenError) else 400)
        return JSONResponse(status_code=status_code, content={"detail": str(exc)})


@router.post("/{source_type}/{source_id}/questions/add")
def post_add_manual_questions(
    request: Request,
    source_type: str,
    source_id: uuid.UUID,
    payload=Depends(get_json_or_form),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    locale = get_locale_from_request(request)
    body, form_data, json_err = payload
    if json_err:
        return JSONResponse(status_code=400, content={"detail": translate("Please check your input and try again.", locale=locale)})

    data: Dict[str, Any]
    if isinstance(body, dict):
        data = body
    elif form_data is not None:
        data = dict(form_data)
        data["mistake_tags"] = form_data.getlist("mistake_tags")
    else:
        return JSONResponse(status_code=400, content={"detail": translate("Please check your input and try again.", locale=locale)})

    raw_tags = data.get("mistake_tags")
    if isinstance(raw_tags, str):
        raw_tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
    elif not isinstance(raw_tags, list):
        raw_tags = []

    try:
        res = add_manual_analysis_questions(
            db=db,
            student=current_user,
            source_type=source_type,
            source_id=source_id,
            question_numbers_input=str(data.get("question_numbers") or ""),
            question_status=str(data.get("question_status") or "wrong").strip(),
            subject_id_raw=data.get("subject_id"),
            subject_name_raw=data.get("subject_name"),
            mistake_tags=raw_tags,
            note=data.get("note"),
            locale=locale,
        )
        return JSONResponse(status_code=200, content={"status": "ok", **res})
    except (ExamAnalysisNotFoundError, ExamAnalysisForbiddenError, ExamAnalysisValidationError) as exc:
        status_code = 404 if isinstance(exc, ExamAnalysisNotFoundError) else (403 if isinstance(exc, ExamAnalysisForbiddenError) else 400)
        return JSONResponse(status_code=status_code, content={"detail": str(exc)})


@router.post("/{source_type}/{source_id}/parse-answer-sheet")
def post_parse_answer_sheet(
    request: Request,
    source_type: str,
    source_id: uuid.UUID,
    image: UploadFile = File(...),
    start_question_number: str = Form("1"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    locale = get_locale_from_request(request)

    try:
        verify_manual_exam_ownership(
            db=db,
            student=current_user,
            source_type=source_type,
            source_id=source_id,
            locale=locale,
        )
    except (ExamAnalysisNotFoundError, ExamAnalysisForbiddenError, ExamAnalysisValidationError) as exc:
        status_code = 404 if isinstance(exc, ExamAnalysisNotFoundError) else (403 if isinstance(exc, ExamAnalysisForbiddenError) else 400)
        return JSONResponse(status_code=status_code, content={"detail": str(exc)})
    finally:
        # Release DB transaction before reading upload stream and running OpenCV parsing
        db.rollback()

    norm_start = normalize_digits(start_question_number or "1").strip()
    if not norm_start.isdigit():
        return JSONResponse(
            status_code=400,
            content={"detail": translate("ea_err_qnum_range", locale=locale, max_num=2000)},
        )
    start_q = int(norm_start)

    try:
        image_bytes = image.file.read(ANSWER_SHEET_MAX_BYTES + 1)
    finally:
        try:
            image.file.close()
        except Exception:
            pass

    try:
        parsed = parse_answer_sheet_image(
            image_bytes=image_bytes,
            filename=image.filename,
            content_type=image.content_type,
            start_question_number=start_q,
            locale=locale,
        )
        return JSONResponse(status_code=200, content={"status": "ok", **parsed})
    except AnswerSheetParseError as exc:
        return JSONResponse(status_code=400, content={"detail": str(exc)})


@router.post("/{source_type}/{source_id}/questions/import")
def post_import_reviewed_questions(
    request: Request,
    source_type: str,
    source_id: uuid.UUID,
    payload=Depends(get_json_or_form),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    locale = get_locale_from_request(request)
    body, form_data, json_err = payload
    if json_err:
        return JSONResponse(status_code=400, content={"detail": translate("Please check your input and try again.", locale=locale)})

    if isinstance(body, dict):
        data = body
    elif form_data is not None:
        data = dict(form_data)
    else:
        return JSONResponse(status_code=400, content={"detail": translate("Please check your input and try again.", locale=locale)})

    try:
        res = import_manual_analysis_questions(
            db=db,
            student=current_user,
            source_type=source_type,
            source_id=source_id,
            wrong_numbers_input=str(data.get("wrong_numbers") or ""),
            unanswered_numbers_input=str(data.get("unanswered_numbers") or ""),
            subject_id_raw=data.get("subject_id"),
            subject_name_raw=data.get("subject_name"),
            locale=locale,
        )
        return JSONResponse(status_code=200, content={"status": "ok", **res})
    except (ExamAnalysisNotFoundError, ExamAnalysisForbiddenError, ExamAnalysisValidationError) as exc:
        status_code = 404 if isinstance(exc, ExamAnalysisNotFoundError) else (403 if isinstance(exc, ExamAnalysisForbiddenError) else 400)
        return JSONResponse(status_code=status_code, content={"detail": str(exc)})


@router.post("/{source_type}/{source_id}/questions/{analysis_id}/delete")
def post_delete_manual_question(
    request: Request,
    source_type: str,
    source_id: uuid.UUID,
    analysis_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    locale = get_locale_from_request(request)
    try:
        delete_manual_analysis_question(
            db=db,
            student=current_user,
            source_type=source_type,
            source_id=source_id,
            analysis_id=analysis_id,
            locale=locale,
        )
        return JSONResponse(status_code=200, content={"status": "ok"})
    except (ExamAnalysisNotFoundError, ExamAnalysisForbiddenError, ExamAnalysisValidationError) as exc:
        status_code = 404 if isinstance(exc, ExamAnalysisNotFoundError) else (403 if isinstance(exc, ExamAnalysisForbiddenError) else 400)
        return JSONResponse(status_code=status_code, content={"detail": str(exc)})

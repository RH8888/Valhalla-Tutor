"""Student Comparison Dashboard router (/tutor/compare/* & /api/tutor/compare/*)."""
from __future__ import annotations

import uuid
from typing import List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import (
    get_current_session,
    require_any_permission,
    require_permission,
    require_tutor,
    verify_csrf_token,
)
from app.core.i18n import get_locale_from_request
from app.core.templates import templates
from app.models.session import UserSession
from app.models.subject import Subject
from app.models.user import User
from app.services.student_comparison_service import (
    ComparisonError,
    ComparisonNotFoundError,
    ComparisonPermissionError,
    ComparisonValidationError,
    build_student_comparison,
    create_saved_group,
    delete_saved_group,
    get_comparison_filter_options,
    get_or_create_comparison_settings,
    list_comparable_students,
    resolve_comparison_viewer,
    update_comparison_settings,
)
from app.services.subject_matching_service import (
    SubjectMatchingError,
    delete_subject_family,
    delete_subject_override,
    list_subject_families,
    list_subject_overrides,
    set_subject_override,
    upsert_subject_family,
)

router = APIRouter(
    tags=["student-comparison"],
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


def _parse_student_ids(raw_values: List[str]) -> List[uuid.UUID]:
    out: List[uuid.UUID] = []
    for item in raw_values:
        for part in str(item or "").split(","):
            u = _parse_uuid(part)
            if u is not None and u not in out:
                out.append(u)
    return out


def _viewer_or_403(db: Session, user: User):
    try:
        return resolve_comparison_viewer(db, user)
    except ComparisonPermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))


@router.get("/tutor/compare", response_class=HTMLResponse)
def get_student_comparison_page(
    request: Request,
    students: List[str] = Query(default=[]),
    group_id: Optional[str] = None,
    range_key: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    mode: Optional[str] = None,
    subject_family: Optional[str] = None,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_permission("analytics.view", "qa.view_assigned")),
    current_session: UserSession = Depends(get_current_session),
):
    viewer = _viewer_or_403(db, current_user)
    locale = get_locale_from_request(request)
    cfg = get_or_create_comparison_settings(db)
    filters = get_comparison_filter_options(db, viewer)
    available_students = list_comparable_students(db, viewer, limit=150)

    selected_ids = _parse_student_ids(students)
    eff_range = range_key or cfg.default_range_key
    eff_mode = mode or cfg.default_mode

    gid = _parse_uuid(group_id)
    if gid is not None and not selected_ids:
        matched = next((g for g in filters["groups"] if g["id"] == str(gid)), None)
        if matched:
            selected_ids = _parse_student_ids(matched["student_ids"])
            eff_range = range_key or matched["default_range_key"]
            eff_mode = mode or matched["default_mode"]

    comparison = None
    comp_err = err
    if len(selected_ids) >= 2:
        try:
            comparison = build_student_comparison(
                db,
                viewer,
                selected_ids,
                range_key=eff_range,
                start_date_str=start_date,
                end_date_str=end_date,
                mode=eff_mode,
                subject_family=subject_family,
                locale=locale,
            )
        except ComparisonPermissionError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
        except ComparisonError as exc:
            comp_err = str(exc)

    return templates.TemplateResponse(
        request=request,
        name="tutor/comparison/index.html",
        context={
            "cfg": cfg,
            "filters": filters,
            "available_students": available_students,
            "selected_student_ids": [str(u) for u in selected_ids],
            "selected_group_id": str(gid) if gid else "",
            "range_key": eff_range,
            "start_date": start_date or "",
            "end_date": end_date or "",
            "mode": eff_mode,
            "subject_family": subject_family or "",
            "comparison": comparison,
            "viewer": viewer,
            "msg": msg,
            "err": comp_err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/api/tutor/compare/students")
def api_list_comparable_students(
    q: str = "",
    grade: str = "",
    track_id: Optional[str] = None,
    advisor_id: Optional[str] = None,
    status_filter: str = "all",
    group_id: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_permission("analytics.view", "qa.view_assigned")),
):
    viewer = _viewer_or_403(db, current_user)
    rows = list_comparable_students(
        db,
        viewer,
        q=q,
        grade=grade,
        track_id=_parse_uuid(track_id),
        advisor_id=_parse_uuid(advisor_id),
        status_filter=status_filter,
        group_id=_parse_uuid(group_id),
    )
    return {"students": rows}


@router.get("/api/tutor/compare/data")
def api_get_comparison_data(
    request: Request,
    students: List[str] = Query(default=[]),
    range_key: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    mode: Optional[str] = None,
    subject_family: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_permission("analytics.view", "qa.view_assigned")),
):
    viewer = _viewer_or_403(db, current_user)
    selected_ids = _parse_student_ids(students)
    try:
        return build_student_comparison(
            db,
            viewer,
            selected_ids,
            range_key=range_key,
            start_date_str=start_date,
            end_date_str=end_date,
            mode=mode,
            subject_family=subject_family,
            locale=get_locale_from_request(request),
        )
    except ComparisonPermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ComparisonValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except ComparisonNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.post("/tutor/compare/groups")
def post_save_comparison_group(
    title: str = Form(""),
    description: str = Form(""),
    student_ids: str = Form(""),
    default_range_key: str = Form("30d"),
    default_mode: str = Form("overall"),
    is_shared: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_permission("analytics.view", "qa.view_assigned")),
):
    viewer = _viewer_or_403(db, current_user)
    parsed_ids = _parse_student_ids([student_ids])
    try:
        grp = create_saved_group(
            db,
            viewer,
            title=title,
            description=description,
            student_ids=parsed_ids,
            default_range_key=default_range_key,
            default_mode=default_mode,
            is_shared=bool(is_shared),
        )
        return _redirect(f"/tutor/compare?group_id={grp.id}", msg="Comparison group saved.")
    except ComparisonPermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ComparisonError as exc:
        return _redirect("/tutor/compare", err=str(exc))


@router.post("/tutor/compare/groups/{group_id}/delete")
def post_delete_comparison_group(
    group_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_any_permission("analytics.view", "qa.view_assigned")),
):
    viewer = _viewer_or_403(db, current_user)
    try:
        delete_saved_group(db, viewer, group_id)
        return _redirect("/tutor/compare", msg="Comparison group deleted.")
    except ComparisonPermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ComparisonNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


# ---------------------------------------------------------------------------
# Comparison Settings & Subject Equivalence Management
# ---------------------------------------------------------------------------

@router.get("/tutor/compare/settings", response_class=HTMLResponse)
def get_comparison_settings_page(
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("analytics.configure")),
    current_session: UserSession = Depends(get_current_session),
):
    cfg = get_or_create_comparison_settings(db)
    families = list_subject_families(db)
    overrides = list_subject_overrides(db)
    subjects = db.query(Subject).order_by(Subject.name.asc()).all()
    return templates.TemplateResponse(
        request=request,
        name="tutor/comparison/settings.html",
        context={
            "cfg": cfg,
            "families": families,
            "overrides": overrides,
            "subjects": subjects,
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/tutor/compare/settings")
def post_comparison_settings(
    default_range_key: str = Form("30d"),
    default_mode: str = Form("overall"),
    min_exam_samples: int = Form(2),
    min_study_days: int = Form(5),
    min_questions_for_efficiency: int = Form(20),
    meaningful_diff_score_pct: float = Form(8.0),
    meaningful_diff_hours: float = Form(2.0),
    meaningful_diff_completion_pct: float = Form(12.0),
    weak_subject_threshold: float = Form(60.0),
    strong_subject_threshold: float = Form(80.0),
    enable_composite_score: Optional[str] = Form(None),
    weight_exam_score: float = Form(0.35),
    weight_improvement: float = Form(0.25),
    weight_completion: float = Form(0.20),
    weight_consistency: float = Form(0.20),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("analytics.configure")),
):
    update_comparison_settings(
        db,
        default_range_key=default_range_key,
        default_mode=default_mode,
        min_exam_samples=min_exam_samples,
        min_study_days=min_study_days,
        min_questions_for_efficiency=min_questions_for_efficiency,
        meaningful_diff_score_pct=meaningful_diff_score_pct,
        meaningful_diff_hours=meaningful_diff_hours,
        meaningful_diff_completion_pct=meaningful_diff_completion_pct,
        weak_subject_threshold=weak_subject_threshold,
        strong_subject_threshold=strong_subject_threshold,
        enable_composite_score=bool(enable_composite_score),
        scoring_weights={
            "exam_score": weight_exam_score,
            "improvement": weight_improvement,
            "completion": weight_completion,
            "consistency": weight_consistency,
        },
    )
    return _redirect("/tutor/compare/settings", msg="Comparison settings saved.")


@router.post("/tutor/compare/families")
def post_upsert_subject_family(
    family_id: str = Form(""),
    slug: str = Form(""),
    name_fa: str = Form(""),
    name_en: str = Form(""),
    aliases: str = Form(""),
    description: str = Form(""),
    display_order: int = Form(100),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("analytics.configure")),
):
    try:
        upsert_subject_family(
            db,
            family_id=_parse_uuid(family_id),
            slug=slug,
            name_fa=name_fa,
            name_en=name_en,
            aliases=aliases,
            description=description,
            display_order=display_order,
        )
        return _redirect("/tutor/compare/settings", msg="Subject equivalence family saved.")
    except SubjectMatchingError as exc:
        return _redirect("/tutor/compare/settings", err=str(exc))


@router.post("/tutor/compare/families/{family_id}/delete")
def post_delete_subject_family(
    family_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("analytics.configure")),
):
    try:
        delete_subject_family(db, family_id)
        return _redirect("/tutor/compare/settings", msg="Custom subject family deleted.")
    except SubjectMatchingError as exc:
        return _redirect("/tutor/compare/settings", err=str(exc))


@router.post("/tutor/compare/overrides")
def post_set_subject_override(
    family_id: str = Form(...),
    subject_id: str = Form(""),
    raw_name: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("analytics.configure")),
):
    fid = _parse_uuid(family_id)
    if fid is None:
        return _redirect("/tutor/compare/settings", err="Select a target family.")
    try:
        set_subject_override(
            db,
            family_id=fid,
            subject_id=_parse_uuid(subject_id),
            raw_name=raw_name,
            notes=notes,
        )
        return _redirect("/tutor/compare/settings", msg="Subject mapping override saved.")
    except SubjectMatchingError as exc:
        return _redirect("/tutor/compare/settings", err=str(exc))


@router.post("/tutor/compare/overrides/{override_id}/delete")
def post_delete_subject_override(
    override_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("analytics.configure")),
):
    try:
        delete_subject_override(db, override_id)
        return _redirect("/tutor/compare/settings", msg="Subject mapping override removed.")
    except SubjectMatchingError as exc:
        return _redirect("/tutor/compare/settings", err=str(exc))

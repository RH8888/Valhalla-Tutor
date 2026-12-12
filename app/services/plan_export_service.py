from datetime import timedelta
from typing import Any, Dict, List, Optional
import uuid

from sqlalchemy.orm import Session

from app.core.i18n import format_jalali_short, format_persian_duration, translate, translate_weekday
from app.models.user import User, UserRole
from app.services.academic_service import get_student_effective_subjects
from app.services.appearance_service import (
    PRESET_DEFINITIONS,
    compute_accent_contrast,
    get_effective_mode,
    has_saved_appearance_preferences,
    mix_hex_colors,
    parse_user_preferences,
)
from app.services.exam_service import get_student_external_exams_in_date_range
from app.services.plan_service import (
    get_active_student_plan,
    get_study_plan,
)

# Dedicated sheet palette overrides/metadata for all 12 ThemePresets (light & dark)
# plus default light/dark fallback palettes (14+ total theme configurations).
_ALL_PRESET_KEYS = tuple(PRESET_DEFINITIONS.keys())

SHEET_FIXED_BASE_WIDTH_PX = 1440
SHEET_FIXED_PADDING_PX = 20
SHEET_DAY_COL_WIDTH_PX = 136
SHEET_TOTAL_COL_WIDTH_PX = 112
SHEET_SUBJECT_COL_MIN_WIDTH_PX = 188
SHEET_DEVICE_SCALE_FACTOR = 2


def _build_palette_from_preset(
    preset_key: str,
    mode: str,
    accent_color: Optional[str] = None,
) -> Dict[str, str]:
    """Map an app ThemePreset + ColorMode into a high-contrast study sheet palette."""
    if preset_key not in PRESET_DEFINITIONS:
        preset_key = "clean_light" if mode == "light" else "apple_dark"

    preset_def = PRESET_DEFINITIONS[preset_key]
    resolved_mode = "dark" if mode == "dark" else "light"
    p = preset_def[resolved_mode]
    is_dark = resolved_mode == "dark"

    accent = (accent_color or preset_def.get("recommended_accent") or "#4f46e5").strip()
    if not accent.startswith("#") or len(accent) != 7:
        accent = "#4f46e5"

    accent_contrast = compute_accent_contrast(accent)
    header_bg = (
        mix_hex_colors(p["elevated"], accent, 0.28)
        if is_dark
        else mix_hex_colors(accent, "#0f172a", 0.22)
    )
    header_text = "#f8fafc" if not is_dark else p["text_primary"]

    return {
        "preset": preset_key,
        "mode": resolved_mode,
        "label_fa": str(preset_def.get("label_fa") or preset_key),
        "label_en": str(preset_def.get("label_en") or preset_key),
        "sheet_bg": p["canvas"],
        "card_bg": p["surface"],
        "header_bg": header_bg,
        "header_text": header_text,
        "row_even_bg": p["surface"],
        "row_odd_bg": p["muted"],
        "day_col_bg": p["elevated"],
        "total_col_bg": mix_hex_colors(p["elevated"], accent, 0.16 if is_dark else 0.12),
        "total_col_text": p["text_primary"],
        "border": p["border_subtle"],
        "border_strong": p["border_strong"],
        "text_primary": p["text_primary"],
        "text_secondary": p["text_secondary"],
        "text_muted": p["text_muted"],
        "accent": accent,
        "accent_contrast": accent_contrast,
        "accent_soft": mix_hex_colors(p["surface"], accent, 0.22 if is_dark else 0.14),
        "badge_video_bg": "#1e3a8a" if is_dark else "#dbeafe",
        "badge_video_text": "#dbeafe" if is_dark else "#1e40af",
        "badge_test_bg": "#78350f" if is_dark else "#fef3c7",
        "badge_test_text": "#fef3c7" if is_dark else "#92400e",
        "badge_custom_bg": "#4c1d95" if is_dark else "#f3e8ff",
        "badge_custom_text": "#ede9fe" if is_dark else "#6b21a8",
        "badge_done_bg": "#064e3b" if is_dark else "#d1fae5",
        "badge_done_text": "#d1fae5" if is_dark else "#065f46",
    }


def resolve_sheet_palette(
    user: Optional[User],
    *,
    mode_override: Optional[str] = None,
    preset_override: Optional[str] = None,
) -> Dict[str, str]:
    """
    Resolve the user's current active site theme (across all presets + light/dark defaults)
    into a high-contrast study sheet color palette, with safe fallback for unknown themes.
    """
    clean_mode = mode_override.strip().lower() if isinstance(mode_override, str) else None
    if clean_mode not in ("light", "dark"):
        clean_mode = None

    if preset_override is not None:
        clean_preset = str(preset_override).strip().lower()
        target_mode = clean_mode or (
            PRESET_DEFINITIONS[clean_preset]["default_mode"]
            if clean_preset in PRESET_DEFINITIONS
            else "light"
        )
        return _build_palette_from_preset(clean_preset, target_mode)

    if has_saved_appearance_preferences(user):
        prefs = parse_user_preferences(user)
        target_mode = clean_mode or get_effective_mode(prefs)
        return _build_palette_from_preset(prefs.preset, target_mode, prefs.accent_color)

    default_mode = clean_mode or "light"
    default_preset = "apple_dark" if default_mode == "dark" else "clean_light"
    return _build_palette_from_preset(default_preset, default_mode)


def list_supported_sheet_palettes(mode: str = "light") -> Dict[str, Dict[str, str]]:
    """Return resolved sheet palettes for every ThemePreset in the project."""
    return {
        preset_key: _build_palette_from_preset(preset_key, mode)
        for preset_key in _ALL_PRESET_KEYS
    }


def _format_duration_label(minutes: int, locale: str) -> str:
    if locale == "fa":
        return format_persian_duration(minutes)
    hrs, mins = divmod(max(0, int(minutes or 0)), 60)
    if hrs and mins:
        return f"{hrs}h {mins}m"
    if hrs:
        return f"{hrs}h"
    return f"{mins}m"


def build_plan_export_sheet_data(
    db: Session,
    *,
    viewer_user: User,
    plan_id: Optional[uuid.UUID] = None,
    locale: str = "fa",
    mode_override: Optional[str] = None,
    preset_override: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Query a weekly/14-day study plan directly from the database and assemble
    a structured study matrix sheet (days x subjects + total time) + theme palette.
    Enforces strict role ownership (STUDENT owns their non-draft plan; TUTOR owns their plan).
    """
    if viewer_user.role == UserRole.STUDENT:
        if plan_id is not None:
            plan = get_study_plan(db, plan_id, student_id=viewer_user.id, exclude_drafts=True)
        else:
            plan = get_active_student_plan(db, viewer_user.id)
    elif viewer_user.role == UserRole.TUTOR:
        if plan_id is None:
            return None
        plan = get_study_plan(db, plan_id, tutor_id=viewer_user.id)
    else:
        return None

    if not plan:
        return None

    student = plan.student
    effective_subjects = get_student_effective_subjects(student)
    total_days = max(1, (plan.end_date - plan.start_date).days + 1)
    days = [plan.start_date + timedelta(days=offset) for offset in range(total_days)]

    assignments_by_cell: Dict[tuple, List[Dict[str, Any]]] = {}
    daily_totals: Dict[Any, int] = {d: 0 for d in days}
    subject_totals: Dict[uuid.UUID, int] = {s.id: 0 for s in effective_subjects}
    plan_total_minutes = 0
    completed_count = 0
    total_assignments_count = len(plan.assignments)

    for a in sorted(plan.assignments, key=lambda x: (x.scheduled_date, x.display_order, x.created_at)):
        dur = int(a.recommended_duration_minutes or 0)
        plan_total_minutes += dur
        if a.is_completed:
            completed_count += 1
        if a.scheduled_date in daily_totals:
            daily_totals[a.scheduled_date] += dur
        if a.subject_id in subject_totals:
            subject_totals[a.subject_id] += dur

        meta_parts: List[str] = []
        t_type = getattr(a.task_type, "value", str(a.task_type))
        if t_type == "TEST" and a.test_count:
            meta_parts.append(f"{a.test_count} {translate('Tests', locale=locale)}" if locale == "en" else f"{a.test_count} تست")
        elif t_type == "VIDEO" and a.video_count:
            meta_parts.append(f"{a.video_count} {translate('Videos', locale=locale)}" if locale == "en" else f"{a.video_count} ویدیو")
        if a.book_chapter_title_snapshot:
            meta_parts.append(a.book_chapter_title_snapshot)

        assignments_by_cell.setdefault((a.scheduled_date, a.subject_id), []).append(
            {
                "id": str(a.id),
                "title": a.title,
                "description": a.description,
                "task_type": t_type,
                "duration_minutes": dur,
                "duration_label": _format_duration_label(dur, locale),
                "meta_label": " · ".join(meta_parts) if meta_parts else None,
                "is_completed": bool(a.is_completed),
            }
        )

    ext_exams_raw = get_student_external_exams_in_date_range(db, student, plan.start_date, plan.end_date)
    external_exams_by_day: Dict[Any, List[str]] = {}
    for d, sessions in (ext_exams_raw or {}).items():
        external_exams_by_day[d] = [
            f"{s.exam.title}" + (f" ({s.title})" if s.title else "")
            for s in sessions
            if getattr(s, "exam", None)
        ]

    day_rows = []
    for idx, d in enumerate(days, start=1):
        weekday_str = translate_weekday(d, locale=locale)
        date_str = format_jalali_short(d) if locale == "fa" else d.strftime("%b %d")
        day_rows.append(
            {
                "index": idx,
                "date": d,
                "weekday": weekday_str,
                "date_label": date_str,
                "total_minutes": daily_totals[d],
                "total_label": _format_duration_label(daily_totals[d], locale),
                "cells": [
                    assignments_by_cell.get((d, subj.id), [])
                    for subj in effective_subjects
                ],
                "external_exams": external_exams_by_day.get(d, []),
            }
        )

    subject_columns = [
        {
            "id": str(subj.id),
            "name": subj.name,
            "total_minutes": subject_totals[subj.id],
            "total_label": _format_duration_label(subject_totals[subj.id], locale),
        }
        for subj in effective_subjects
    ]

    palette = resolve_sheet_palette(
        viewer_user,
        mode_override=mode_override,
        preset_override=preset_override,
    )

    start_label = format_jalali_short(plan.start_date) if locale == "fa" else plan.start_date.strftime("%Y-%m-%d")
    end_label = format_jalali_short(plan.end_date) if locale == "fa" else plan.end_date.strftime("%Y-%m-%d")

    subj_count = max(1, len(subject_columns))
    base_table_width = SHEET_FIXED_BASE_WIDTH_PX - (SHEET_FIXED_PADDING_PX * 2)
    available_subj_width = base_table_width - SHEET_DAY_COL_WIDTH_PX - SHEET_TOTAL_COL_WIDTH_PX
    subject_col_width_px = max(SHEET_SUBJECT_COL_MIN_WIDTH_PX, available_subj_width // subj_count)
    table_width_px = SHEET_DAY_COL_WIDTH_PX + SHEET_TOTAL_COL_WIDTH_PX + (subj_count * subject_col_width_px)
    sheet_width_px = table_width_px + (SHEET_FIXED_PADDING_PX * 2)

    return {
        "plan": {
            "id": str(plan.id),
            "title": plan.title,
            "status": getattr(plan.status, "value", str(plan.status)),
            "start_label": start_label,
            "end_label": end_label,
            "total_days": total_days,
            "total_minutes": plan_total_minutes,
            "total_label": _format_duration_label(plan_total_minutes, locale),
            "completed_count": completed_count,
            "total_assignments_count": total_assignments_count,
        },
        "student": {
            "full_name": student.full_name,
            "username": student.username,
            "grade": student.grade,
            "track_name": student.academic_track.name if student.academic_track else None,
        },
        "subject_columns": subject_columns,
        "day_rows": day_rows,
        "palette": palette,
        "layout": {
            "sheet_width_px": sheet_width_px,
            "table_width_px": table_width_px,
            "sheet_padding_px": SHEET_FIXED_PADDING_PX,
            "day_col_width_px": SHEET_DAY_COL_WIDTH_PX,
            "subject_col_width_px": subject_col_width_px,
            "total_col_width_px": SHEET_TOTAL_COL_WIDTH_PX,
            "device_scale_factor": SHEET_DEVICE_SCALE_FACTOR,
        },
        "locale": locale,
        "is_rtl": locale == "fa",
    }

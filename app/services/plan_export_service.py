from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple
import uuid

from sqlalchemy.orm import Session

from app.core.i18n import format_jalali_short, format_persian_duration, to_persian_digits, translate, translate_weekday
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

# Exact Valhalla S+ 14-day portrait canvas geometry (941 x 1672)
SPLUS_CANVAS_W = 941
SPLUS_CANVAS_H = 1672
SPLUS_DEVICE_SCALE_FACTOR = 2
SPLUS_ROW_Y: List[List[int]] = [
    [243, 332], [332, 413], [413, 492], [492, 572],
    [572, 652], [652, 731], [731, 811], [811, 890],
    [890, 969], [969, 1047], [1047, 1127], [1127, 1205],
    [1205, 1283], [1283, 1363],
]
SPLUS_TOTAL_COL = {"x0": 22, "x1": 140, "cx": 81}
SPLUS_DAY_COL = {"x0": 801, "x1": 919, "cx": 860}
SPLUS_SUBJ_AREA_X0 = 140
SPLUS_SUBJ_AREA_X1 = 801
SPLUS_PASTEL_HEADERS: Tuple[str, ...] = (
    "#f7c5be",  # coral peach
    "#dcd0ec",  # lavender
    "#b7d4e6",  # sky blue
    "#eed1be",  # warm apricot
    "#cfe0cf",  # sage green
    "#fae0a6",  # butter yellow
    "#d2e7e5",  # seafoam
    "#f3d1dc",  # blush pink
)


def _build_palette_from_preset(
    preset_key: str,
    mode: str,
    accent_color: Optional[str] = None,
) -> Dict[str, str]:
    """Map an app ThemePreset + ColorMode into a high-contrast S+ study sheet palette."""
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
        "sheet_bg": "#f4f7fb" if (preset_key == "clean_light" and not is_dark) else p["canvas"],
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
        # S+ ink colors matching valhalla-splus-plan-v2 (adapted for high contrast in dark mode)
        "ink_custom": "#e2e8f0" if is_dark else "#1e293b",
        "ink_video": "#60a5fa" if is_dark else "#1d4ed8",
        "ink_test": "#fb7185" if is_dark else "#be123c",
        "ink_done": "#34d399" if is_dark else "#047857",
        "ink_date": "#93c5fd" if is_dark else "#2563eb",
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


def _format_hours_short(minutes: int, locale: str) -> str:
    if not minutes or minutes <= 0:
        return ""
    val = round(minutes / 60.0, 1)
    if float(val).is_integer():
        text = str(int(val))
    else:
        text = str(val).replace(".", "٫") if locale == "fa" else str(val)
    return to_persian_digits(text) if locale == "fa" else text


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
    the S+ 941x1672 study matrix sheet (14 days x subjects + مجموع تایم) + theme palette.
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
        from app.services.rbac_service import can_access_student, user_has_permission

        if not user_has_permission(db, viewer_user, "plans.export"):
            return None
        plan = get_study_plan(db, plan_id)
        if plan and not can_access_student(db, viewer_user, plan.student_id):
            return None
    else:
        return None

    if not plan:
        return None

    student = plan.student
    effective_subjects = get_student_effective_subjects(student)
    total_days = max(1, min(14, (plan.end_date - plan.start_date).days + 1))
    days = [plan.start_date + timedelta(days=offset) for offset in range(total_days)]

    assignments_by_cell: Dict[tuple, List[Dict[str, Any]]] = {}
    cell_minutes_map: Dict[tuple, int] = {}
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

        cell_key = (a.scheduled_date, a.subject_id)
        cell_minutes_map[cell_key] = cell_minutes_map.get(cell_key, 0) + dur

        meta_parts: List[str] = []
        t_type = getattr(a.task_type, "value", str(a.task_type))
        if t_type == "TEST" and a.test_count:
            meta_parts.append(f"{a.test_count} {translate('Tests', locale=locale)}" if locale == "en" else f"{a.test_count} تست")
        elif t_type == "VIDEO" and a.video_count:
            meta_parts.append(f"{a.video_count} {translate('Videos', locale=locale)}" if locale == "en" else f"{a.video_count} ویدیو")
        if a.book_chapter_title_snapshot:
            meta_parts.append(a.book_chapter_title_snapshot)

        assignments_by_cell.setdefault(cell_key, []).append(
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

    palette = resolve_sheet_palette(
        viewer_user,
        mode_override=mode_override,
        preset_override=preset_override,
    )
    is_dark = palette["mode"] == "dark"

    # Distribute S+ subject area (x = 140..801) cleanly across active DB subjects
    subj_count = max(1, len(effective_subjects))
    total_subj_w = SPLUS_SUBJ_AREA_X1 - SPLUS_SUBJ_AREA_X0  # 661px
    subject_columns: List[Dict[str, Any]] = []
    if effective_subjects:
        if locale == "fa":
            # RTL: first subject at right edge (801), proceeding leftward to 140
            cur_x1 = SPLUS_SUBJ_AREA_X1
            for idx_s, subj in enumerate(effective_subjects):
                w = (total_subj_w // subj_count) + (1 if idx_s < (total_subj_w % subj_count) else 0)
                x0 = cur_x1 - w
                x1 = cur_x1
                cur_x1 = x0
                pastel = SPLUS_PASTEL_HEADERS[idx_s % len(SPLUS_PASTEL_HEADERS)]
                if is_dark:
                    pastel = mix_hex_colors(palette["card_bg"], pastel, 0.28)
                subject_columns.append(
                    {
                        "id": str(subj.id),
                        "name": subj.name,
                        "total_minutes": subject_totals[subj.id],
                        "total_label": _format_duration_label(subject_totals[subj.id], locale),
                        "hours_short": _format_hours_short(subject_totals[subj.id], locale),
                        "x0": x0,
                        "x1": x1,
                        "cx": x0 + 20,
                        "pastel_bg": pastel,
                    }
                )
        else:
            # LTR: first subject at left edge (after day col), proceeding rightward
            cur_x0 = SPLUS_SUBJ_AREA_X0
            for idx_s, subj in enumerate(effective_subjects):
                w = (total_subj_w // subj_count) + (1 if idx_s < (total_subj_w % subj_count) else 0)
                x0 = cur_x0
                x1 = cur_x0 + w
                cur_x0 = x1
                pastel = SPLUS_PASTEL_HEADERS[idx_s % len(SPLUS_PASTEL_HEADERS)]
                if is_dark:
                    pastel = mix_hex_colors(palette["card_bg"], pastel, 0.28)
                subject_columns.append(
                    {
                        "id": str(subj.id),
                        "name": subj.name,
                        "total_minutes": subject_totals[subj.id],
                        "total_label": _format_duration_label(subject_totals[subj.id], locale),
                        "hours_short": _format_hours_short(subject_totals[subj.id], locale),
                        "x0": x0,
                        "x1": x1,
                        "cx": x1 - 20,
                        "pastel_bg": pastel,
                    }
                )

    day_rows = []
    for idx, d in enumerate(days):
        y0, y1 = SPLUS_ROW_Y[idx] if idx < len(SPLUS_ROW_Y) else (243 + idx * 80, 243 + (idx + 1) * 80)
        weekday_str = translate_weekday(d, locale=locale)
        date_str = format_jalali_short(d) if locale == "fa" else d.strftime("%b %d")
        day_short = _format_hours_short(daily_totals[d], locale)
        row_cells = []
        for subj in effective_subjects:
            tasks = assignments_by_cell.get((d, subj.id), [])
            c_mins = cell_minutes_map.get((d, subj.id), 0)
            row_cells.append(
                {
                    "tasks": tasks,
                    "cell_minutes": c_mins,
                    "cell_hours_short": _format_hours_short(c_mins, locale),
                }
            )
        day_rows.append(
            {
                "index": idx + 1,
                "y0": y0,
                "y1": y1,
                "row_h": y1 - y0,
                "date": d,
                "weekday": weekday_str,
                "date_label": date_str,
                "total_minutes": daily_totals[d],
                "total_label": _format_duration_label(daily_totals[d], locale),
                "hours_short": f"{day_short}h" if day_short else "",
                "cells": row_cells,
                "external_exams": external_exams_by_day.get(d, []),
            }
        )

    start_label = format_jalali_short(plan.start_date) if locale == "fa" else plan.start_date.strftime("%Y-%m-%d")
    end_label = format_jalali_short(plan.end_date) if locale == "fa" else plan.end_date.strftime("%Y-%m-%d")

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
            "sheet_width_px": SPLUS_CANVAS_W,
            "sheet_height_px": SPLUS_CANVAS_H,
            "device_scale_factor": SPLUS_DEVICE_SCALE_FACTOR,
            "total_col": SPLUS_TOTAL_COL if locale == "fa" else {"x0": 801, "x1": 919, "cx": 860},
            "day_col": SPLUS_DAY_COL if locale == "fa" else {"x0": 22, "x1": 140, "cx": 81},
            "subj_area_x0": SPLUS_SUBJ_AREA_X0,
            "subj_area_x1": SPLUS_SUBJ_AREA_X1,
            "row_y": SPLUS_ROW_Y,
        },
        "locale": locale,
        "is_rtl": locale == "fa",
    }

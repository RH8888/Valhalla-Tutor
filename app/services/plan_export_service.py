from datetime import timedelta
import json
import re
from typing import Any, Dict, List, Optional, Tuple
import uuid

from sqlalchemy.orm import Session

from app.core.i18n import (
    _JALALI_MONTH_NAMES,
    format_jalali_short,
    format_persian_duration,
    gregorian_to_jalali,
    to_persian_digits,
    translate,
    translate_weekday,
)
from app.core.timezone import to_local
from app.models.user import User, UserRole
from app.services.academic_service import get_student_effective_subjects
from app.services.appearance_service import (
    PRESET_DEFINITIONS,
    RETIRED_PRESET_FALLBACK_MAP,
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
    "#dbe9df",  # pine sage
    "#d9ede9",  # sea teal
    "#e5e6f2",  # slate indigo
    "#f6e8cf",  # warm amber
    "#f2e3e6",  # muted plum
    "#dfeaf1",  # dusty blue
    "#e8ecd8",  # soft olive
    "#f3e0d8",  # terracotta blush
)

# S+ editorial subject color tuples: (fg, header_tint, cell_tint, accent)
SPLUS_SUBJECT_TONES: Tuple[Tuple[str, str, str, str], ...] = (
    ("#355e4c", "#dbe9df", "#edf5ef", "#42755b"),  # pine (math / calculus)
    ("#196870", "#d9ede9", "#eff8f7", "#318387"),  # teal (chemistry)
    ("#4f527e", "#e5e6f2", "#f3f3f9", "#67699b"),  # indigo (physics)
    ("#8b541e", "#f6e8cf", "#fcf6eb", "#c18a40"),  # amber (geometry)
    ("#85445d", "#f2e3e6", "#fcf4f6", "#ac607b"),  # plum (stats / discrete)
    ("#465f75", "#dfeaf1", "#f1f6fa", "#6283a2"),  # slate (general)
    ("#4e6132", "#e8ecd8", "#f4f6ec", "#6e8847"),  # olive
    ("#8a4f3a", "#f3e0d8", "#fbf2ee", "#b86f54"),  # terracotta
)


def _pick_subject_icon(name: str) -> str:
    """Map Persian/English subject keywords to clean editorial icon keys."""
    low = str(name or "").strip().lower()
    if any(k in low for k in ("حسابان", "ریاضی", "math", "calc", "algebra")):
        return "math"
    if any(k in low for k in ("شیمی", "chem")):
        return "flask"
    if any(k in low for k in ("فیزیک", "phys")):
        return "atom"
    if any(k in low for k in ("هندسه", "geo")):
        return "geo"
    if any(k in low for k in ("آمار", "احتمال", "گسسته", "stat", "discrete")):
        return "stats"
    return "book"


def _format_clock(minutes: int, locale: str) -> str:
    hrs, mins = divmod(max(0, int(minutes or 0)), 60)
    raw = f"{hrs}:{mins:02d}"
    return to_persian_digits(raw) if locale == "fa" else raw


def _format_pct(value: float, locale: str) -> str:
    raw = f"{max(0.0, float(value or 0.0)):.1f}"
    if locale == "fa":
        return f"{to_persian_digits(raw.replace('.', '٫'))}٪"
    return f"{raw}%"


_GREGORIAN_MONTHS_FA = (
    "",
    "ژانویه",
    "فوریه",
    "مارس",
    "آوریل",
    "مه",
    "ژوئن",
    "ژوئیه",
    "اوت",
    "سپتامبر",
    "اکتبر",
    "نوامبر",
    "دسامبر",
)


def _format_gregorian_range(start_date, end_date, locale: str) -> str:
    if start_date.year == end_date.year and start_date.month == end_date.month:
        return f"{start_date.day} – {end_date.day}  {end_date.strftime('%b %Y').upper()}"
    if start_date.year == end_date.year:
        return f"{start_date.strftime('%d %b').upper()} – {end_date.strftime('%d %b %Y').upper()}"
    return f"{start_date.strftime('%d %b %Y').upper()} – {end_date.strftime('%d %b %Y').upper()}"


def _format_jalali_range(start_date, end_date) -> str:
    sy, sm, sd = gregorian_to_jalali(start_date.year, start_date.month, start_date.day)
    ey, em, ed = gregorian_to_jalali(end_date.year, end_date.month, end_date.day)
    sm_name = _JALALI_MONTH_NAMES[sm] if 1 <= sm <= 12 else str(sm)
    em_name = _JALALI_MONTH_NAMES[em] if 1 <= em <= 12 else str(em)
    if sy == ey:
        return f"{to_persian_digits(sd)} {sm_name} تا {to_persian_digits(ed)} {em_name} {to_persian_digits(ey)}"
    return (
        f"{to_persian_digits(sd)} {sm_name} {to_persian_digits(sy)} تا "
        f"{to_persian_digits(ed)} {em_name} {to_persian_digits(ey)}"
    )


def _format_gregorian_fa_range(start_date, end_date, locale: str) -> str:
    if locale != "fa":
        if start_date.year == end_date.year and start_date.month == end_date.month:
            return f"{start_date.day} – {end_date.day} {end_date.strftime('%b %Y')}"
        if start_date.year == end_date.year:
            return f"{start_date.strftime('%d %b')} – {end_date.strftime('%d %b %Y')}"
        return f"{start_date.strftime('%d %b %Y')} – {end_date.strftime('%d %b %Y')}"
    sm_name = _GREGORIAN_MONTHS_FA[start_date.month]
    em_name = _GREGORIAN_MONTHS_FA[end_date.month]
    if start_date.year == end_date.year and start_date.month == end_date.month:
        return f"{to_persian_digits(start_date.day)} تا {to_persian_digits(end_date.day)} {em_name} {to_persian_digits(end_date.year)}"
    if start_date.year == end_date.year:
        return f"{to_persian_digits(start_date.day)} {sm_name} تا {to_persian_digits(end_date.day)} {em_name} {to_persian_digits(end_date.year)}"
    return (
        f"{to_persian_digits(start_date.day)} {sm_name} {to_persian_digits(start_date.year)} تا "
        f"{to_persian_digits(end_date.day)} {em_name} {to_persian_digits(end_date.year)}"
    )


def _format_completion_stamp(completed_at, locale: str) -> Optional[str]:
    if not completed_at:
        return None
    local_dt = to_local(completed_at)
    if locale == "fa":
        jy, jm, jd = gregorian_to_jalali(local_dt.year, local_dt.month, local_dt.day)
        jm_name = _JALALI_MONTH_NAMES[jm] if 1 <= jm <= 12 else str(jm)
        return (
            f"{to_persian_digits(jd)} {jm_name} {to_persian_digits(jy)} "
            f"{to_persian_digits(f'{local_dt.hour:02d}:{local_dt.minute:02d}')}"
        )
    return local_dt.strftime("%Y-%m-%d %H:%M")


def _safe_file_slug(raw: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", str(raw or "")).strip(" .-")
    cleaned = re.sub(r"\s+", "-", cleaned)
    return cleaned[:80] if cleaned else "SPlus-14-Day-Plan"


def _build_palette_from_preset(
    preset_key: str,
    mode: str,
    accent_color: Optional[str] = None,
) -> Dict[str, str]:
    """Map an app ThemePreset + ColorMode into a high-contrast S+ study sheet palette."""
    if preset_key in RETIRED_PRESET_FALLBACK_MAP:
        preset_key = RETIRED_PRESET_FALLBACK_MAP[preset_key][0]
    if preset_key not in PRESET_DEFINITIONS:
        preset_key = "clean_light" if mode == "light" else "apple_dark"

    preset_def = PRESET_DEFINITIONS[preset_key]
    resolved_mode = "dark" if mode == "dark" else "light"
    p = preset_def[resolved_mode]
    is_dark = resolved_mode == "dark"

    accent = (accent_color or p.get("accent") or preset_def.get("recommended_accent") or "#4f46e5").strip()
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
        # S+ editorial forest-pine & burnished-gold tokens (additive)
        "pine": "#4f8c6a" if is_dark else "#254934",
        "pine_dark": "#1a2f24" if is_dark else "#1e3b2b",
        "gold": "#d4af63" if is_dark else "#cca354",
        "gold_dark": "#e4c47f" if is_dark else "#94681e",
        "foil": "#f2d592",
        "cream": mix_hex_colors(p["surface"], "#3d3625", 0.28) if is_dark else "#fbf8ef",
        "rest_bg": mix_hex_colors(p["surface"], "#4a3d20", 0.32) if is_dark else "#fcf5e3",
        "rest_badge_bg": "#d4af63" if is_dark else "#dfbd70",
        "day_col_tint": p["elevated"] if is_dark else "#f3f6ef",
        "total_col_tint": mix_hex_colors(p["elevated"], "#3d3625", 0.22) if is_dark else "#f8f6ee",
        "grid_line": p["border_subtle"] if is_dark else "#ced8cf",
        "dash_line": p["border_strong"] if is_dark else "#a4b8a9",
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
        resolved_preset = (
            RETIRED_PRESET_FALLBACK_MAP[clean_preset][0]
            if clean_preset in RETIRED_PRESET_FALLBACK_MAP
            else clean_preset
        )
        target_mode = clean_mode or (
            PRESET_DEFINITIONS[resolved_preset]["default_mode"]
            if resolved_preset in PRESET_DEFINITIONS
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
        if plan and not can_access_student(db, viewer_user, plan.student_id, permission_key="plans.export"):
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
        test_count_val = int(a.test_count) if a.test_count else None
        actual_test_val = int(a.actual_test_count) if a.actual_test_count is not None else None
        video_count_val = int(a.video_count) if a.video_count else None
        actual_dur_val = int(a.actual_duration_minutes) if a.actual_duration_minutes is not None else None
        tests_label = ""
        if t_type == "TEST" and test_count_val:
            if actual_test_val is not None:
                tests_label = (
                    f"{to_persian_digits(actual_test_val)} از {to_persian_digits(test_count_val)} تست"
                    if locale == "fa"
                    else f"{actual_test_val}/{test_count_val} tests"
                )
            else:
                tests_label = (
                    f"{to_persian_digits(test_count_val)} تست"
                    if locale == "fa"
                    else f"{test_count_val} tests"
                )
            meta_parts.append(tests_label)
        elif t_type == "VIDEO" and video_count_val:
            tests_label = (
                f"{to_persian_digits(video_count_val)} ویدیو"
                if locale == "fa"
                else f"{video_count_val} videos"
            )
            meta_parts.append(tests_label)
        if a.book_chapter_title_snapshot:
            meta_parts.append(a.book_chapter_title_snapshot)

        actual_dur_label = None
        if actual_dur_val is not None and actual_dur_val != dur:
            actual_dur_label = (
                f"ثبت‌شده {_format_duration_label(actual_dur_val, locale)}"
                if locale == "fa"
                else f"Logged {_format_duration_label(actual_dur_val, locale)}"
            )

        assignments_by_cell.setdefault(cell_key, []).append(
            {
                "id": str(a.id),
                "title": a.title,
                "description": a.description,
                "task_type": t_type,
                "duration_minutes": dur,
                "duration_label": _format_duration_label(dur, locale),
                "clock_label": _format_clock(dur, locale),
                "actual_duration_minutes": actual_dur_val,
                "actual_duration_label": actual_dur_label,
                "test_count": test_count_val,
                "actual_test_count": actual_test_val,
                "tests_label": tests_label or None,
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
                tone_fg, tone_hdr, tone_tint, tone_accent = SPLUS_SUBJECT_TONES[idx_s % len(SPLUS_SUBJECT_TONES)]
                if is_dark:
                    pastel = mix_hex_colors(palette["card_bg"], pastel, 0.28)
                    tone_fg = mix_hex_colors(tone_accent, "#f8fafc", 0.45)
                    tone_tint = mix_hex_colors(palette["card_bg"], tone_accent, 0.16)
                    tone_accent = mix_hex_colors(tone_accent, "#e2e8f0", 0.22)
                subj_mins = subject_totals[subj.id]
                share_pct = round((subj_mins / plan_total_minutes) * 100.0, 1) if plan_total_minutes > 0 else 0.0
                subject_columns.append(
                    {
                        "id": str(subj.id),
                        "name": subj.name,
                        "total_minutes": subj_mins,
                        "total_label": _format_duration_label(subj_mins, locale),
                        "clock_label": _format_clock(subj_mins, locale),
                        "hours_short": _format_hours_short(subj_mins, locale),
                        "share_pct": share_pct,
                        "share_pct_label": _format_pct(share_pct, locale),
                        "tone_fg": tone_fg,
                        "tone_tint": tone_tint,
                        "tone_accent": tone_accent,
                        "icon_key": _pick_subject_icon(subj.name),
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
                tone_fg, tone_hdr, tone_tint, tone_accent = SPLUS_SUBJECT_TONES[idx_s % len(SPLUS_SUBJECT_TONES)]
                if is_dark:
                    pastel = mix_hex_colors(palette["card_bg"], pastel, 0.28)
                    tone_fg = mix_hex_colors(tone_accent, "#f8fafc", 0.45)
                    tone_tint = mix_hex_colors(palette["card_bg"], tone_accent, 0.16)
                    tone_accent = mix_hex_colors(tone_accent, "#e2e8f0", 0.22)
                subj_mins = subject_totals[subj.id]
                share_pct = round((subj_mins / plan_total_minutes) * 100.0, 1) if plan_total_minutes > 0 else 0.0
                subject_columns.append(
                    {
                        "id": str(subj.id),
                        "name": subj.name,
                        "total_minutes": subj_mins,
                        "total_label": _format_duration_label(subj_mins, locale),
                        "clock_label": _format_clock(subj_mins, locale),
                        "hours_short": _format_hours_short(subj_mins, locale),
                        "share_pct": share_pct,
                        "share_pct_label": _format_pct(share_pct, locale),
                        "tone_fg": tone_fg,
                        "tone_tint": tone_tint,
                        "tone_accent": tone_accent,
                        "icon_key": _pick_subject_icon(subj.name),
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
                "clock_label": _format_clock(daily_totals[d], locale),
                "hours_short": f"{day_short}h" if day_short else "",
                "is_rest_day": daily_totals[d] == 0 and all(len(c["tasks"]) == 0 for c in row_cells),
                "cells": row_cells,
                "external_exams": external_exams_by_day.get(d, []),
            }
        )

    start_label = format_jalali_short(plan.start_date) if locale == "fa" else plan.start_date.strftime("%Y-%m-%d")
    end_label = format_jalali_short(plan.end_date) if locale == "fa" else plan.end_date.strftime("%Y-%m-%d")
    completion_pct = round((completed_count / total_assignments_count) * 100.0, 1) if total_assignments_count > 0 else 0.0
    greg_range = _format_gregorian_range(plan.start_date, plan.end_date, locale)

    # Build exact SPlus-14-Day-Plan.html payload for client-side SVG/Canvas/A4-PDF renderer
    subject_idx_by_id = {subj.id: idx_s for idx_s, subj in enumerate(effective_subjects)}
    sorted_all_assignments = sorted(plan.assignments, key=lambda x: (x.scheduled_date, x.display_order, x.created_at))
    assignments_by_day: Dict[Any, List[Any]] = {d: [] for d in days}
    for a in sorted_all_assignments:
        if a.scheduled_date in assignments_by_day and a.subject_id in subject_idx_by_id:
            assignments_by_day[a.scheduled_date].append(a)

    splus_subjects: List[Dict[str, Any]] = [
        {
            "name": subj.name,
            "mins": int(subject_totals.get(subj.id, 0)),
            "icon": _pick_subject_icon(subj.name),
        }
        for subj in effective_subjects
    ]

    splus_days: List[Dict[str, Any]] = []
    exam_notes: List[str] = []
    next_task_id = 1
    for idx, d in enumerate(days):
        weekday_str = translate_weekday(d, locale=locale)
        date_str = format_jalali_short(d) if locale == "fa" else d.strftime("%b %d")
        if locale == "fa":
            jy, _, _ = gregorian_to_jalali(d.year, d.month, d.day)
            full_date_str = f"{date_str} {to_persian_digits(jy)}"
        else:
            full_date_str = d.strftime("%b %d, %Y")
        day_exams = external_exams_by_day.get(d, [])
        if day_exams:
            exam_notes.append(f"{date_str}: " + "، ".join(day_exams) if locale == "fa" else f"{date_str}: " + ", ".join(day_exams))

        day_tasks: List[Dict[str, Any]] = []
        day_items = sorted(
            assignments_by_day.get(d, []),
            key=lambda x: (subject_idx_by_id.get(x.subject_id, 999), x.display_order, x.created_at),
        )
        for a in day_items:
            t_type = getattr(a.task_type, "value", str(a.task_type))
            desc_text = (a.description or "").strip() or None
            day_tasks.append(
                {
                    "id": next_task_id,
                    "sub": subject_idx_by_id[a.subject_id],
                    "title": a.title,
                    "desc": desc_text,
                    "mins": int(a.recommended_duration_minutes or 0),
                    "tests": int(a.test_count) if a.test_count else None,
                    "videos": int(a.video_count) if a.video_count else None,
                    "done": bool(a.is_completed),
                    "type": t_type,
                    "stamp": _format_completion_stamp(a.completed_at, locale),
                    "actual": int(a.actual_duration_minutes) if a.actual_duration_minutes is not None else None,
                    "solved": int(a.actual_test_count) if a.actual_test_count is not None else None,
                }
            )
            next_task_id += 1

        splus_days.append(
            {
                "id": idx + 1,
                "week": weekday_str,
                "date": date_str,
                "fullDate": full_date_str,
                "mins": int(daily_totals.get(d, 0)),
                "exams": day_exams,
                "tasks": day_tasks,
            }
        )

    grade_parts: List[str] = []
    if student.grade:
        grade_parts.append(f"پایهٔ {to_persian_digits(student.grade)}" if locale == "fa" else f"Grade {student.grade}")
    if student.academic_track and student.academic_track.name:
        grade_parts.append(student.academic_track.name)
    grade_track_label = " ".join(grade_parts).strip()

    default_title = (
        f"برنامه مطالعاتی {to_persian_digits(total_days)} روزه من"
        if locale == "fa"
        else f"My {total_days}-Day Study Plan"
    )
    plan_title = (plan.title or "").strip() or default_title
    date_range_label = (
        _format_jalali_range(plan.start_date, plan.end_date)
        if locale == "fa"
        else f"{start_label} – {end_label}"
    )
    footnote_text = ""
    if exam_notes:
        prefix = "آزمون‌های این بازه: " if locale == "fa" else "Exams in this period: "
        sep = "  ·  "
        footnote_text = prefix + sep.join(exam_notes)

    splus_payload: Dict[str, Any] = {
        "planId": str(plan.id),
        "locale": locale,
        "title": plan_title,
        "name": student.full_name,
        "grade": grade_track_label,
        "dateRange": date_range_label,
        "greg": _format_gregorian_fa_range(plan.start_date, plan.end_date, locale),
        "gregFooter": f"S+   /   {greg_range}",
        "footnote": footnote_text,
        "fileSlug": _safe_file_slug(f"SPlus-{total_days}-Day-Plan-{student.full_name}"),
        "subjects": splus_subjects,
        "days": splus_days,
    }
    splus_payload_json = (
        json.dumps(splus_payload, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )

    return {
        "plan": {
            "id": str(plan.id),
            "title": plan.title,
            "status": getattr(plan.status, "value", str(plan.status)),
            "start_label": start_label,
            "end_label": end_label,
            "gregorian_range": greg_range,
            "gregorian_footer": greg_range,
            "total_days": total_days,
            "total_minutes": plan_total_minutes,
            "total_label": _format_duration_label(plan_total_minutes, locale),
            "clock_label": _format_clock(plan_total_minutes, locale),
            "completed_count": completed_count,
            "total_assignments_count": total_assignments_count,
            "completion_pct": completion_pct,
            "completion_pct_label": _format_pct(completion_pct, locale),
            "subject_count": len(subject_columns),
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
        "splus_payload": splus_payload,
        "splus_payload_json": splus_payload_json,
        "locale": locale,
        "is_rtl": locale == "fa",
    }

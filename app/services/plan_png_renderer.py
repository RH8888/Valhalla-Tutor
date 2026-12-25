"""Editorial S+ Pillow PNG renderer for 14-day study plan sheets (941x1672 @ 2x -> 1882x3344)."""
from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Tuple

import arabic_reshaper
from bidi.algorithm import get_display
from PIL import Image, ImageDraw, ImageFont

_STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
_FONTS_DIR = _STATIC_DIR / "fonts"
_FONT_REGULAR_PATH = _FONTS_DIR / "Vazirmatn-Regular.ttf"
_FONT_BOLD_PATH = _FONTS_DIR / "Vazirmatn-Bold.ttf"

_PERSIAN_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def _to_fa_digits(val: Any) -> str:
    return str(val).translate(_PERSIAN_DIGITS)


def _load_font(bold: bool, size: int) -> ImageFont.FreeTypeFont:
    path = _FONT_BOLD_PATH if bold else _FONT_REGULAR_PATH
    if not path.is_file():
        path = _FONT_REGULAR_PATH if _FONT_REGULAR_PATH.is_file() else _FONT_BOLD_PATH
    return ImageFont.truetype(str(path), size=max(8, int(size)))


def _shape_text(text: str, is_rtl: bool) -> str:
    if not text:
        return ""
    cleaned = str(text)
    if is_rtl:
        cleaned = _to_fa_digits(cleaned)
    reshaped = arabic_reshaper.reshape(cleaned)
    return get_display(reshaped, base_dir="R" if is_rtl else "L")


def _measure_text_w(draw: ImageDraw.ImageDraw, shaped: str, font: ImageFont.FreeTypeFont) -> int:
    if not shaped:
        return 0
    box = draw.textbbox((0, 0), shaped, font=font)
    return max(0, int(box[2] - box[0]))


def _wrap_logical_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    max_width: int,
    is_rtl: bool,
    max_lines: int = 2,
) -> List[str]:
    raw = " ".join(str(text or "").split())
    if not raw:
        return []
    words = raw.split(" ")
    lines: List[str] = []
    current = ""

    for word in words:
        candidate = f"{current} {word}".strip() if current else word
        if _measure_text_w(draw, _shape_text(candidate, is_rtl), font) <= max_width:
            current = candidate
            continue
        if current:
            lines.append(current)
            if len(lines) >= max_lines:
                break
            current = word
        else:
            clipped = word
            while len(clipped) > 1 and _measure_text_w(draw, _shape_text(clipped + "…", is_rtl), font) > max_width:
                clipped = clipped[:-1]
            lines.append(clipped + "…")
            current = ""
            if len(lines) >= max_lines:
                break

    if current and len(lines) < max_lines:
        lines.append(current)

    if len(lines) == max_lines and len(" ".join(lines)) < len(raw):
        last = lines[-1]
        while len(last) > 1 and _measure_text_w(draw, _shape_text(last + "…", is_rtl), font) > max_width:
            last = last[:-1].rstrip()
        if not last.endswith("…"):
            lines[-1] = last + "…"

    return [_shape_text(ln, is_rtl) for ln in lines]


def _draw_text(
    draw: ImageDraw.ImageDraw,
    xy: Tuple[int, int],
    shaped_text: str,
    font: ImageFont.FreeTypeFont,
    fill: str,
    anchor: str = "mm",
) -> None:
    if shaped_text:
        draw.text(xy, shaped_text, font=font, fill=fill, anchor=anchor)


def _draw_diamond(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int, fill: str) -> None:
    draw.polygon([(cx, cy - r), (cx + r, cy), (cx, cy + r), (cx - r, cy)], fill=fill)


def _draw_gold_ornament(draw: ImageDraw.ImageDraw, x: int, y: int, length: int, color: str, s: int, direction: int = 1) -> None:
    """Subtle editorial gold rule with diamond tip and leaf flourish."""
    x_end = x + direction * length
    draw.line((x, y, x_end, y), fill=color, width=max(1, s))
    _draw_diamond(draw, x_end + direction * 6 * s, y, max(2, 3 * s), color)
    # Minimal leaf teardrop at origin
    lx = x + direction * 9 * s
    draw.polygon(
        [
            (x, y),
            (lx, y - 4 * s),
            (x + direction * 17 * s, y),
            (lx, y + 4 * s),
        ],
        fill=color,
    )


def _draw_dashed_hline(draw: ImageDraw.ImageDraw, x0: int, x1: int, y: int, color: str, dash: int, gap: int, width: int) -> None:
    cur = x0
    while cur < x1:
        draw.line((cur, y, min(cur + dash, x1), y), fill=color, width=width)
        cur += dash + gap


def _draw_outer_frame(draw: ImageDraw.ImageDraw, w: int, h: int, pine: str, gold: str, s: int) -> None:
    m = 16 * s
    draw.rounded_rectangle((m, m, w - m, h - m), radius=14 * s, outline=gold, width=max(2, int(1.5 * s)))
    # Crisp editorial pine corner brackets
    c_len = 38 * s
    cw = max(2, 2 * s)
    for (cx, cy, dx, dy) in (
        (m, m, 1, 1),
        (w - m, m, -1, 1),
        (m, h - m, 1, -1),
        (w - m, h - m, -1, -1),
    ):
        draw.line((cx, cy + dy * 12 * s, cx, cy + dy * c_len), fill=pine, width=cw)
        draw.line((cx + dx * 12 * s, cy, cx + dx * c_len, cy), fill=pine, width=cw)
        _draw_diamond(draw, cx + dx * 7 * s, cy + dy * 7 * s, 4 * s, gold)


def _draw_splus_crest(draw: ImageDraw.ImageDraw, cx: int, cy: int, size: int, pine: str, gold: str, bg: str, s: int) -> None:
    r = size // 2
    draw.rounded_rectangle((cx - r, cy - r, cx + r, cy + r), radius=16 * s, fill=bg, outline=gold, width=max(2, 2 * s))
    draw.rounded_rectangle((cx - r + 5 * s, cy - r + 5 * s, cx + r - 5 * s, cy + r - 5 * s), radius=12 * s, outline=pine, width=max(1, s))
    f_logo = _load_font(True, 34 * s)
    f_plus = _load_font(True, 20 * s)
    _draw_text(draw, (cx - 4 * s, cy + 2 * s), "S", f_logo, pine, "mm")
    _draw_text(draw, (cx + 16 * s, cy - 12 * s), "+", f_plus, gold, "mm")


def _draw_book_crest(draw: ImageDraw.ImageDraw, cx: int, cy: int, size: int, pine: str, gold: str, bg: str, s: int) -> None:
    r = size // 2
    draw.rounded_rectangle((cx - r, cy - r, cx + r, cy + r), radius=16 * s, fill=bg, outline=gold, width=max(2, int(1.5 * s)))
    # Minimal open book icon
    bw, bh = 22 * s, 16 * s
    lw = max(2, 2 * s)
    draw.polygon([(cx, cy - bh // 2), (cx - bw, cy - bh // 2 - 3 * s), (cx - bw, cy + bh // 2), (cx, cy + bh // 2 + 3 * s)], outline=pine, width=lw)
    draw.polygon([(cx, cy - bh // 2), (cx + bw, cy - bh // 2 - 3 * s), (cx + bw, cy + bh // 2), (cx, cy + bh // 2 + 3 * s)], outline=pine, width=lw)
    draw.line((cx, cy - bh // 2, cx, cy + bh // 2 + 3 * s), fill=gold, width=lw)


def _draw_checkbox(draw: ImageDraw.ImageDraw, x: int, y: int, size: int, checked: bool, pine: str, border: str, card_bg: str, s: int) -> None:
    if checked:
        draw.rounded_rectangle((x, y, x + size, y + size), radius=3 * s, fill=pine)
        # Crisp white checkmark
        lw = max(2, int(1.8 * s))
        draw.line((x + int(size * 0.22), y + int(size * 0.54), x + int(size * 0.44), y + int(size * 0.76)), fill="#ffffff", width=lw)
        draw.line((x + int(size * 0.44), y + int(size * 0.76), x + int(size * 0.80), y + int(size * 0.26)), fill="#ffffff", width=lw)
    else:
        draw.rounded_rectangle((x, y, x + size, y + size), radius=3 * s, fill=card_bg, outline=border, width=max(1, s))


def _draw_ribbon_badge(draw: ImageDraw.ImageDraw, cx: int, cy: int, w: int, h: int, fill: str, label: str, fg: str, font: ImageFont.FreeTypeFont, s: int) -> None:
    x0, y0 = cx - w // 2, cy - h // 2
    x1, y1 = x0 + w, y0 + h
    notch = 5 * s
    draw.polygon([(x0, y0), (x1, y0), (x1, y1), (cx, y1 - notch), (x0, y1)], fill=fill)
    _draw_text(draw, (cx, cy - 1 * s), label, font, fg, "mm")


def render_study_plan_png_bytes(sheet: Dict[str, Any]) -> bytes:
    """Render the DB-backed study plan as an editorial S+ PNG (941x1672 @ 2x -> 1882x3344)."""
    s = max(2, int(sheet["layout"].get("device_scale_factor", 2) or 2))
    is_rtl = bool(sheet.get("is_rtl", True))
    palette = sheet["palette"]
    plan = sheet["plan"]
    student = sheet["student"]
    subject_cols: List[Dict[str, Any]] = sheet["subject_columns"]
    day_rows: List[Dict[str, Any]] = sheet["day_rows"]
    layout = sheet["layout"]
    is_dark = palette.get("mode") == "dark"

    canvas_w = int(layout["sheet_width_px"]) * s   # 1882
    canvas_h = int(layout["sheet_height_px"]) * s  # 3344

    sheet_bg = palette["sheet_bg"]
    card_bg = palette["card_bg"]
    pine = palette.get("pine", "#254934")
    pine_dark = palette.get("pine_dark", "#1e3b2b")
    gold = palette.get("gold", "#cca354")
    gold_dark = palette.get("gold_dark", "#94681e")
    foil = palette.get("foil", "#f2d592")
    cream = palette.get("cream", "#fbf8ef")
    rest_bg = palette.get("rest_bg", "#fcf5e3")
    rest_badge_bg = palette.get("rest_badge_bg", "#dfbd70")
    day_col_tint = palette.get("day_col_tint", "#f3f6ef")
    total_col_tint = palette.get("total_col_tint", "#f8f6ee")
    grid_line = palette.get("grid_line", "#ced8cf")
    dash_line = palette.get("dash_line", "#a4b8a9")
    text_primary = palette["text_primary"]
    text_muted = palette["text_secondary"]

    img = Image.new("RGB", (canvas_w, canvas_h), card_bg if not is_dark else sheet_bg)
    draw = ImageDraw.Draw(img)

    # Outer frame
    _draw_outer_frame(draw, canvas_w, canvas_h, pine, gold, s)

    # Fonts
    f_eyebrow = _load_font(True, 11 * s)
    f_title = _load_font(True, 26 * s)
    f_meta = _load_font(True, 12 * s)
    f_kpi_lbl = _load_font(False, 10 * s)
    f_kpi_val = _load_font(True, 15 * s)
    f_kpi_pct = _load_font(True, 19 * s)
    f_sec = _load_font(True, 12 * s)
    f_legend = _load_font(False, 9 * s)
    f_th = _load_font(True, 11 * s)
    f_th_sub = _load_font(False, 9 * s)
    f_day_num = _load_font(True, 11 * s)
    f_day_name = _load_font(True, 11 * s)
    f_day_date = _load_font(False, 9 * s)
    f_total_val = _load_font(True, 12 * s)
    f_task_1 = _load_font(True, 10 * s)
    f_task_2 = _load_font(True, 9 * s)
    f_task_3 = _load_font(True, 8 * s)
    f_task_meta = _load_font(False, 8 * s)
    f_rest = _load_font(True, 14 * s)
    f_share_name = _load_font(True, 11 * s)
    f_share_val = _load_font(True, 11 * s)
    f_share_pct = _load_font(False, 10 * s)
    f_note_lbl = _load_font(True, 12 * s)
    f_footer = _load_font(True, 10 * s)

    # 1. Editorial Header (y = 32..145)
    mid_x = canvas_w // 2
    _draw_text(draw, (mid_x, 48 * s), "STUDY PLANNER", f_eyebrow, gold_dark, "mm")
    _draw_gold_ornament(draw, mid_x - 74 * s, 48 * s, 58 * s, gold, s, direction=-1)
    _draw_gold_ornament(draw, mid_x + 74 * s, 48 * s, 58 * s, gold, s, direction=1)

    _draw_splus_crest(draw, (canvas_w - 86 * s) if is_rtl else (86 * s), 86 * s, 72 * s, pine, gold, cream, s)
    _draw_book_crest(draw, (86 * s) if is_rtl else (canvas_w - 86 * s), 86 * s, 72 * s, pine, gold, cream, s)

    plan_title_lines = _wrap_logical_text(draw, plan["title"], f_title, 540 * s, is_rtl, max_lines=1)
    if plan_title_lines:
        _draw_text(draw, (mid_x, 86 * s), plan_title_lines[0], f_title, pine if not is_dark else text_primary, "mm")

    grade_disp = ""
    if student.get("grade"):
        g_raw = str(student["grade"]).strip()
        if g_raw.lower() in ("konkur", "graduate"):
            grade_disp = "فارغ‌التحصیل" if is_rtl else "Graduate"
        else:
            grade_disp = f"پایه {g_raw}" if is_rtl else f"Grade {g_raw}"
    meta_pieces = [student["full_name"]]
    if grade_disp:
        meta_pieces.append(grade_disp)
    if student.get("track_name"):
        meta_pieces.append(student["track_name"])
    subj_cnt = int(plan.get("subject_count", len(subject_cols)))
    meta_pieces.append(f"{subj_cnt} درس" if is_rtl else f"{subj_cnt} subjects")
    meta_text = _shape_text("  ◆  ".join(meta_pieces), is_rtl)
    _draw_text(draw, (mid_x, 122 * s), meta_text, f_meta, text_muted, "mm")

    # 2. Warm Cream KPI Strip (y = 148..224)
    bx0, by0, bx1, by1 = 30 * s, 148 * s, canvas_w - 30 * s, 224 * s
    bcy = (by0 + by1) // 2
    draw.rectangle((bx0, by0, bx1, by1), fill=cream)
    draw.line((bx0, by0, bx1, by0), fill=gold, width=max(2, int(1.5 * s)))
    draw.line((bx0, by1, bx1, by1), fill=gold, width=max(2, int(1.5 * s)))

    div1_x = bx0 + int((bx1 - bx0) * 0.34)
    div2_x = bx0 + int((bx1 - bx0) * 0.66)
    for vx in (div1_x, div2_x):
        draw.line((vx, by0 + 10 * s, vx, bcy - 6 * s), fill=gold, width=max(1, s))
        _draw_diamond(draw, vx, bcy, 3 * s, gold)
        draw.line((vx, bcy + 6 * s, vx, by1 - 10 * s), fill=gold, width=max(1, s))

    # Right KPI (Date Range in RTL) / Left KPI (in LTR)
    date_cx = (div2_x + bx1) // 2 if is_rtl else (bx0 + div1_x) // 2
    time_cx = (div1_x + div2_x) // 2
    comp_x0 = (bx0 + 16 * s) if is_rtl else (div2_x + 16 * s)
    comp_x1 = (div1_x - 16 * s) if is_rtl else (bx1 - 16 * s)

    _draw_text(draw, (date_cx, by0 + 20 * s), _shape_text("بازه مطالعه" if is_rtl else "Study Range", is_rtl), f_kpi_lbl, text_muted, "mm")
    _draw_text(draw, (date_cx, by0 + 48 * s), _shape_text(f"{plan['start_label']} تا {plan['end_label']}" if is_rtl else f"{plan['start_label']} — {plan['end_label']}", is_rtl), f_kpi_val, pine if not is_dark else text_primary, "mm")

    _draw_text(draw, (time_cx, by0 + 20 * s), _shape_text("مجموع زمان مطالعه" if is_rtl else "Total Study Time", is_rtl), f_kpi_lbl, text_muted, "mm")
    _draw_text(draw, (time_cx, by0 + 48 * s), _shape_text(plan["total_label"], is_rtl), f_kpi_val, pine if not is_dark else text_primary, "mm")

    comp_pct = float(plan.get("completion_pct", 0.0))
    comp_pct_lbl = _shape_text(plan.get("completion_pct_label", "0%"), is_rtl)
    comp_frac = _shape_text(
        f"{plan['completed_count']} از {plan['total_assignments_count']}" if is_rtl else f"{plan['completed_count']} / {plan['total_assignments_count']}",
        is_rtl,
    )
    if is_rtl:
        _draw_text(draw, (comp_x1, by0 + 19 * s), _shape_text("تکالیف تکمیل‌شده", True), f_kpi_lbl, text_muted, "rm")
        _draw_text(draw, (comp_x1, by0 + 42 * s), comp_frac, f_kpi_val, pine if not is_dark else text_primary, "rm")
        _draw_text(draw, (comp_x0, by0 + 36 * s), comp_pct_lbl, f_kpi_pct, pine if not is_dark else text_primary, "lm")
    else:
        _draw_text(draw, (comp_x0, by0 + 19 * s), "Completed Tasks", f_kpi_lbl, text_muted, "lm")
        _draw_text(draw, (comp_x0, by0 + 42 * s), comp_frac, f_kpi_val, pine if not is_dark else text_primary, "lm")
        _draw_text(draw, (comp_x1, by0 + 36 * s), comp_pct_lbl, f_kpi_pct, pine if not is_dark else text_primary, "rm")

    # Progress bar inside completion KPI
    bar_y0, bar_y1 = by1 - 14 * s, by1 - 9 * s
    bar_w = max(40 * s, comp_x1 - comp_x0)
    fill_w = int(bar_w * max(0.0, min(1.0, comp_pct / 100.0)))
    draw.rounded_rectangle((comp_x0, bar_y0, comp_x1, bar_y1), radius=3 * s, fill=grid_line)
    if fill_w > 0:
        if is_rtl:
            draw.rounded_rectangle((comp_x1 - fill_w, bar_y0, comp_x1, bar_y1), radius=3 * s, fill=pine)
            draw.ellipse((comp_x1 - fill_w - 4 * s, bar_y0 - 2 * s, comp_x1 - fill_w + 4 * s, bar_y1 + 2 * s), fill=gold)
        else:
            draw.rounded_rectangle((comp_x0, bar_y0, comp_x0 + fill_w, bar_y1), radius=3 * s, fill=pine)
            draw.ellipse((comp_x0 + fill_w - 4 * s, bar_y0 - 2 * s, comp_x0 + fill_w + 4 * s, bar_y1 + 2 * s), fill=gold)

    # 3. Section Bar & Legend (y = 234..256)
    if is_rtl:
        _draw_text(draw, (bx1, 245 * s), _shape_text("برنامه روزانه", True), f_sec, pine if not is_dark else text_primary, "rm")
        _draw_checkbox(draw, bx0 + 185 * s, 239 * s, 12 * s, True, pine, dash_line, card_bg, s)
        _draw_text(draw, (bx0 + 178 * s, 245 * s), _shape_text("تکمیل شد", True), f_legend, text_muted, "rm")
        _draw_checkbox(draw, bx0 + 95 * s, 239 * s, 12 * s, False, pine, dash_line, card_bg, s)
        _draw_text(draw, (bx0 + 88 * s, 245 * s), _shape_text("در انتظار", True), f_legend, text_muted, "rm")
    else:
        _draw_text(draw, (bx0, 245 * s), "Daily Schedule", f_sec, pine if not is_dark else text_primary, "lm")
        _draw_checkbox(draw, bx1 - 150 * s, 239 * s, 12 * s, True, pine, dash_line, card_bg, s)
        _draw_text(draw, (bx1 - 134 * s, 245 * s), "Completed", f_legend, text_muted, "lm")
        _draw_checkbox(draw, bx1 - 66 * s, 239 * s, 12 * s, False, pine, dash_line, card_bg, s)
        _draw_text(draw, (bx1 - 50 * s, 245 * s), "Pending", f_legend, text_muted, "lm")

    # 4. Main Study Matrix (y = 262..1404)
    gx0, gy0, gx1, gy1 = 30 * s, 262 * s, canvas_w - 30 * s, 1404 * s
    head_h = 68 * s
    head_y1 = gy0 + head_h
    day_w = 104 * s
    tot_w = 78 * s
    subj_area_w = (gx1 - gx0) - day_w - tot_w

    if is_rtl:
        day_x0, day_x1 = gx1 - day_w, gx1
        tot_x0, tot_x1 = gx0, gx0 + tot_w
        subj_left, subj_right = tot_x1, day_x0
    else:
        day_x0, day_x1 = gx0, gx0 + day_w
        tot_x0, tot_x1 = gx1 - tot_w, gx1
        subj_left, subj_right = day_x1, tot_x0

    # Compute subject column bounds
    n_subj = max(1, len(subject_cols))
    col_bounds: List[Tuple[int, int]] = []
    if is_rtl:
        cur_r = subj_right
        for idx_c in range(n_subj):
            cw = (subj_area_w // n_subj) + (1 if idx_c < (subj_area_w % n_subj) else 0)
            col_bounds.append((cur_r - cw, cur_r))
            cur_r -= cw
    else:
        cur_l = subj_left
        for idx_c in range(n_subj):
            cw = (subj_area_w // n_subj) + (1 if idx_c < (subj_area_w % n_subj) else 0)
            col_bounds.append((cur_l, cur_l + cw))
            cur_l += cw

    # Table header background
    draw.rectangle((gx0, gy0, gx1, head_y1), fill=pine)
    draw.rectangle((day_x0, gy0, day_x1, head_y1), fill=pine_dark)
    draw.rectangle((tot_x0, gy0, tot_x1, head_y1), fill=pine_dark)
    draw.line((gx0, head_y1, gx1, head_y1), fill=gold, width=3 * s)

    _draw_text(draw, ((day_x0 + day_x1) // 2, gy0 + 34 * s), _shape_text("روز و تاریخ" if is_rtl else "Day & Date", is_rtl), f_th, "#ffffff", "mm")
    _draw_text(draw, ((tot_x0 + tot_x1) // 2, gy0 + 34 * s), _shape_text("جمع روز" if is_rtl else "Total", is_rtl), f_th, "#ffffff", "mm")

    for idx_c, col in enumerate(subject_cols):
        cx0, cx1 = col_bounds[idx_c]
        ccx = (cx0 + cx1) // 2
        s_lines = _wrap_logical_text(draw, col["name"], f_th, (cx1 - cx0) - 8 * s, is_rtl, max_lines=2)
        sy = gy0 + (18 * s if len(s_lines) > 1 else 26 * s)
        for sl in s_lines:
            _draw_text(draw, (ccx, sy), sl, f_th, "#ffffff", "mm")
            sy += 14 * s
        if col.get("total_label"):
            _draw_text(draw, (ccx, head_y1 - 14 * s), _shape_text(col["total_label"], is_rtl), f_th_sub, foil, "mm")

    # Dynamically size row heights to fit 1..14 rows cleanly with rest rows slightly shorter
    rows_to_draw = day_rows[:14]
    avail_rows_h = gy1 - head_y1
    weights = [0.68 if r.get("is_rest_day") else 1.0 for r in rows_to_draw]
    total_w = sum(weights) or 1.0
    cur_y = head_y1

    for r_idx, row in enumerate(rows_to_draw):
        rh = (gy1 - cur_y) if r_idx == len(rows_to_draw) - 1 else int(round(avail_rows_h * (weights[r_idx] / total_w)))
        ry0, ry1 = cur_y, cur_y + rh
        rcy = (ry0 + ry1) // 2
        cur_y = ry1
        is_rest = bool(row.get("is_rest_day"))

        row_bg = rest_bg if is_rest else (card_bg if r_idx % 2 == 0 else (sheet_bg if is_dark else "#fbfcfa"))
        draw.rectangle((gx0, ry0, gx1, ry1), fill=row_bg)
        draw.rectangle((day_x0, ry0, day_x1, ry1), fill=rest_bg if is_rest else day_col_tint)
        draw.rectangle((tot_x0, ry0, tot_x1, ry1), fill=rest_bg if is_rest else total_col_tint)

        # Day ribbon badge + weekday + Jalali date
        badge_w = 24 * s
        badge_h = min(rh - 12 * s, 32 * s)
        badge_cx = (day_x1 - 18 * s) if is_rtl else (day_x0 + 18 * s)
        _draw_ribbon_badge(
            draw,
            badge_cx,
            rcy,
            badge_w,
            badge_h,
            rest_badge_bg if is_rest else pine,
            _shape_text(str(row["index"]), is_rtl),
            pine if is_rest else "#ffffff",
            f_day_num,
            s,
        )
        txt_x = (day_x1 - 36 * s) if is_rtl else (day_x0 + 36 * s)
        txt_anc = "rm" if is_rtl else "lm"
        _draw_text(draw, (txt_x, rcy - 7 * s), _shape_text(row["weekday"], is_rtl), f_day_name, text_primary, txt_anc)
        _draw_text(draw, (txt_x, rcy + 10 * s), _shape_text(row["date_label"], is_rtl), f_day_date, text_muted, txt_anc)

        # Daily total HH:MM
        tot_lbl = _shape_text(row.get("clock_label", "0:00"), is_rtl)
        _draw_text(draw, ((tot_x0 + tot_x1) // 2, rcy), tot_lbl, f_total_val, gold_dark if is_rest else (pine if not is_dark else text_primary), "mm")

        if is_rest:
            rest_cx = (subj_left + subj_right) // 2
            _draw_gold_ornament(draw, rest_cx - 72 * s, rcy, 76 * s, gold, s, direction=-1)
            _draw_gold_ornament(draw, rest_cx + 72 * s, rcy, 76 * s, gold, s, direction=1)
            _draw_text(draw, (rest_cx, rcy), _shape_text("روز استراحت" if is_rtl else "Rest Day", is_rtl), f_rest, pine if not is_dark else gold, "mm")
        else:
            for idx_c, col_meta in enumerate(subject_cols):
                cx0, cx1 = col_bounds[idx_c]
                cell_data = row["cells"][idx_c]
                tasks: List[Dict[str, Any]] = cell_data["tasks"]
                if not tasks:
                    continue
                tone_fg = col_meta.get("tone_fg", pine)
                tone_tint = col_meta.get("tone_tint", row_bg)
                tone_accent = col_meta.get("tone_accent", pine)
                draw.rectangle((cx0, ry0, cx1, ry1), fill=tone_tint)

                sub_h = rh / min(len(tasks), 3)
                for t_idx, task in enumerate(tasks[:3]):
                    ty0 = int(ry0 + t_idx * sub_h)
                    ty1 = int(ry0 + (t_idx + 1) * sub_h)
                    if t_idx > 0:
                        _draw_dashed_hline(draw, cx0 + 7 * s, cx1 - 7 * s, ty0, dash_line, 3 * s, 3 * s, max(1, s))
                    # Vertical accent bar on start edge
                    bar_x = (cx1 - 3 * s) if is_rtl else cx0
                    draw.rectangle((bar_x, ty0 + 4 * s, bar_x + 3 * s, max(ty0 + 10 * s, ty1 - 4 * s)), fill=tone_accent)

                    t_font = f_task_3 if len(tasks) >= 3 else (f_task_2 if len(tasks) == 2 else f_task_1)
                    avail_w = (cx1 - cx0) - 16 * s
                    t_lines = _wrap_logical_text(draw, task["title"], t_font, avail_w, is_rtl, max_lines=1 if len(tasks) >= 3 else 2)
                    line_y = ty0 + 6 * s
                    line_step = 11 * s if len(tasks) >= 3 else 12 * s
                    for tl in t_lines:
                        if line_y + line_step > ty1 - 14 * s:
                            break
                        _draw_text(
                            draw,
                            ((cx1 - 8 * s) if is_rtl else (cx0 + 8 * s), line_y),
                            tl,
                            t_font,
                            text_primary,
                            "ra" if is_rtl else "la",
                        )
                        line_y += line_step

                    # Bottom metadata line: checkbox + time + tests
                    meta_y = ty1 - 9 * s
                    chk_sz = 10 * s
                    chk_x = (cx0 + 6 * s) if is_rtl else (cx1 - 6 * s - chk_sz)
                    _draw_checkbox(draw, chk_x, meta_y - chk_sz // 2, chk_sz, bool(task["is_completed"]), pine, dash_line, card_bg, s)
                    bits = [task.get("clock_label") or ""]
                    if task.get("tests_label"):
                        bits.append(task["tests_label"])
                    meta_str = " | ".join(b for b in bits if b)
                    if meta_str:
                        _draw_text(
                            draw,
                            ((cx1 - 8 * s) if is_rtl else (cx0 + 8 * s), meta_y),
                            _shape_text(meta_str, is_rtl),
                            f_task_meta,
                            tone_fg,
                            "rm" if is_rtl else "lm",
                        )

        draw.line((gx0, ry1, gx1, ry1), fill=grid_line, width=max(1, s))

    # Crisp table border & vertical column dividers
    draw.rectangle((gx0, gy0, gx1, gy1), outline=grid_line, width=max(1, s))
    for vx in [day_x0, day_x1, tot_x0, tot_x1] + [cb[0] for cb in col_bounds]:
        if gx0 < vx < gx1:
            draw.line((vx, head_y1, vx, gy1), fill=grid_line, width=max(1, s))

    # 5. Subject Share Section (y = 1424..1524)
    sh_y = 1438 * s
    _draw_text(draw, (mid_x, sh_y), _shape_text("سهم هر درس از زمان مطالعه" if is_rtl else "Study Time Share by Subject", is_rtl), f_sec, pine if not is_dark else text_primary, "mm")
    _draw_gold_ornament(draw, mid_x - 115 * s, sh_y, 240 * s, gold, s, direction=-1)
    _draw_gold_ornament(draw, mid_x + 115 * s, sh_y, 240 * s, gold, s, direction=1)

    share_w = (gx1 - gx0) // max(1, len(subject_cols))
    for idx_c, col in enumerate(subject_cols):
        if is_rtl:
            scx = gx1 - int((idx_c + 0.5) * share_w)
        else:
            scx = gx0 + int((idx_c + 0.5) * share_w)
        bar_hw = min(64 * s, (share_w // 2) - 12 * s)
        sx0, sx1 = scx - bar_hw, scx + bar_hw
        s_name = _wrap_logical_text(draw, col["name"], f_share_name, bar_hw * 2, is_rtl, max_lines=1)
        if s_name:
            _draw_text(draw, (scx, sh_y + 26 * s), s_name[0], f_share_name, text_primary, "mm")
        _draw_text(draw, (sx1 if is_rtl else sx0, sh_y + 46 * s), _shape_text(col.get("clock_label", "0:00"), is_rtl), f_share_val, col.get("tone_fg", pine), "rm" if is_rtl else "lm")
        _draw_text(draw, (sx0 if is_rtl else sx1, sh_y + 46 * s), _shape_text(col.get("share_pct_label", "0%"), is_rtl), f_share_pct, text_muted, "lm" if is_rtl else "rm")
        draw.rounded_rectangle((sx0, sh_y + 58 * s, sx1, sh_y + 64 * s), radius=3 * s, fill=grid_line)
        fill_len = int((sx1 - sx0) * max(0.0, min(1.0, float(col.get("share_pct", 0.0)) / 100.0)))
        if fill_len > 0:
            if is_rtl:
                draw.rounded_rectangle((sx1 - fill_len, sh_y + 58 * s, sx1, sh_y + 64 * s), radius=3 * s, fill=col.get("tone_accent", pine))
            else:
                draw.rounded_rectangle((sx0, sh_y + 58 * s, sx0 + fill_len, sh_y + 64 * s), radius=3 * s, fill=col.get("tone_accent", pine))
        if idx_c < len(subject_cols) - 1:
            sep_x = (gx1 - (idx_c + 1) * share_w) if is_rtl else (gx0 + (idx_c + 1) * share_w)
            draw.line((sep_x, sh_y + 18 * s, sep_x, sh_y + 68 * s), fill=grid_line, width=max(1, s))

    # 6. Lined Notes Area (y = 1524..1606)
    ny0 = 1536 * s
    _draw_text(draw, (bx1 if is_rtl else bx0, ny0 + 14 * s), _shape_text("یادداشت" if is_rtl else "Notes", is_rtl), f_note_lbl, pine if not is_dark else text_primary, "rm" if is_rtl else "lm")
    line_div = (bx1 - 90 * s) if is_rtl else (bx0 + 90 * s)
    draw.line((line_div, ny0 + 2 * s, line_div, ny0 + 62 * s), fill=gold, width=max(1, s))
    if is_rtl:
        left_end, right_end = bx0 + 8 * s, line_div - 14 * s
    else:
        left_end, right_end = line_div + 14 * s, bx1 - 8 * s
    half_gap = 20 * s
    mid_note = (left_end + right_end) // 2
    for row_l in (ny0 + 20 * s, ny0 + 52 * s):
        _draw_dashed_hline(draw, left_end, mid_note - half_gap // 2, row_l, dash_line, 3 * s, 4 * s, max(1, s))
        _draw_dashed_hline(draw, mid_note + half_gap // 2, right_end, row_l, dash_line, 3 * s, 4 * s, max(1, s))

    # 7. Footer Rule
    fy = canvas_h - 44 * s
    draw.line((bx0, fy - 18 * s, bx1, fy - 18 * s), fill=gold, width=max(1, s))
    from app.services.branding_service import get_brand_app_name, is_branding_customized
    _export_label = get_brand_app_name("en").upper() if is_branding_customized() else "VALHALLA S+"
    footer_brand = f"{_export_label}  /  {plan.get('gregorian_footer', '')}"
    _draw_text(draw, (bx0, fy), footer_brand, f_footer, pine if not is_dark else gold, "lm")
    _draw_text(draw, (bx1, fy), _shape_text(f"{student['full_name']} • {palette['label_fa'] if is_rtl else palette['label_en']}", is_rtl), f_footer, text_muted, "rm")

    buf = BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()

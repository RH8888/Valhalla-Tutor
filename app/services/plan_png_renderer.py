from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Tuple

import arabic_reshaper
from bidi.algorithm import get_display
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps

_STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
_FONTS_DIR = _STATIC_DIR / "fonts"
_FONT_REGULAR_PATH = _FONTS_DIR / "Vazirmatn-Regular.ttf"
_FONT_BOLD_PATH = _FONTS_DIR / "Vazirmatn-Bold.ttf"
_SPLUS_TEMPLATE_JPG = _STATIC_DIR / "img" / "splus-plan-template.jpg"

_PERSIAN_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def _to_fa_digits(val: Any) -> str:
    return str(val).translate(_PERSIAN_DIGITS)


def _load_font(bold: bool, size: int) -> ImageFont.FreeTypeFont:
    path = _FONT_BOLD_PATH if bold else _FONT_REGULAR_PATH
    if not path.is_file():
        path = _FONT_REGULAR_PATH if _FONT_REGULAR_PATH.is_file() else _FONT_BOLD_PATH
    return ImageFont.truetype(str(path), size=size)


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
            if len(lines) >= max_lines:
                current = ""
                break
            current = ""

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
    anchor: str,
) -> None:
    if shaped_text:
        draw.text(xy, shaped_text, font=font, fill=fill, anchor=anchor)


def _draw_dashed_circle(
    draw: ImageDraw.ImageDraw,
    cx: int,
    cy: int,
    r: int,
    outline: str,
    fill: str,
    width: int,
    segments: int = 24,
) -> None:
    import math

    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=fill)
    step = 360.0 / segments
    for i in range(0, segments, 2):
        start_deg = i * step
        end_deg = (i + 1) * step
        draw.arc((cx - r, cy - r, cx + r, cy + r), start=start_deg, end=end_deg, fill=outline, width=width)
    # Subtle inner solid ring matching S+ total-time circle
    r_inner = max(2, r - max(3, width * 2))
    draw.ellipse((cx - r_inner, cy - r_inner, cx + r_inner, cy + r_inner), outline=outline, width=max(1, width // 2))
    _ = math.pi


def _draw_calendar_icon(draw: ImageDraw.ImageDraw, cx: int, cy: int, s: int, fg: str, accent: str) -> None:
    w, h = 44 * s, 40 * s
    x0, y0 = cx - w // 2, cy - h // 2
    x1, y1 = x0 + w, y0 + h
    draw.rounded_rectangle((x0, y0 + 4 * s, x1, y1), radius=6 * s, outline=fg, width=2 * s)
    draw.rectangle((x0, y0 + 4 * s, x1, y0 + 15 * s), fill=fg)
    # Binding rings
    for rx in (cx - 12 * s, cx, cx + 12 * s):
        draw.line((rx, y0, rx, y0 + 7 * s), fill=accent, width=3 * s)
    # Grid dots
    for gx in range(x0 + 8 * s, x1 - 6 * s, 9 * s):
        for gy in (y0 + 21 * s, y0 + 29 * s):
            draw.rectangle((gx, gy, gx + 4 * s, gy + 4 * s), fill=fg)


def _draw_brush_pill(draw: ImageDraw.ImageDraw, x0: int, y0: int, x1: int, y1: int, fill: str, s: int) -> None:
    """Soft S+-style pastel watercolor header pill behind subject titles."""
    draw.rounded_rectangle((x0, y0 + 2 * s, x1, y1), radius=10 * s, fill=fill)
    draw.rounded_rectangle((x0 + 4 * s, y0, x1 - 3 * s, y1 - 2 * s), radius=9 * s, fill=fill)


def _composite_botanical_frame(img: Image.Image, palette: Dict[str, str], s: int) -> None:
    """Apply top botanical/S+ header and bottom botanical/bird footer from splus-plan-template.jpg."""
    if not _SPLUS_TEMPLATE_JPG.is_file():
        return
    tpl = Image.open(_SPLUS_TEMPLATE_JPG).convert("RGB")
    w, h = img.size
    tpl_scaled = tpl.resize((w, h), Image.Resampling.LANCZOS)

    top_h = 136 * s
    bot_y0 = 1368 * s

    if palette["mode"] == "light":
        top_crop = tpl_scaled.crop((0, 0, w, top_h))
        bot_crop = tpl_scaled.crop((0, bot_y0, w, h))
        # Subtle multiply blend with sheet_bg if preset has a tinted light canvas
        if palette["sheet_bg"].lower() != "#f4f7fb":
            bg_tint = Image.new("RGB", top_crop.size, palette["sheet_bg"])
            top_crop = ImageChops.blend(top_crop, ImageChops.multiply(top_crop, bg_tint), 0.35)
            bg_tint_b = Image.new("RGB", bot_crop.size, palette["sheet_bg"])
            bot_crop = ImageChops.blend(bot_crop, ImageChops.multiply(bot_crop, bg_tint_b), 0.35)
        img.paste(top_crop, (0, 0))
        img.paste(bot_crop, (0, bot_y0))
    else:
        # Dark themes: invert luminance softly and screen-tint onto dark sheet_bg so leaves/S+/bird remain crisp
        top_inv = ImageOps.invert(tpl_scaled.crop((0, 0, w, top_h)))
        bot_inv = ImageOps.invert(tpl_scaled.crop((0, bot_y0, w, h)))
        top_bg = Image.new("RGB", top_inv.size, palette["sheet_bg"])
        bot_bg = Image.new("RGB", bot_inv.size, palette["sheet_bg"])
        img.paste(ImageChops.screen(top_bg, top_inv), (0, 0))
        img.paste(ImageChops.screen(bot_bg, bot_inv), (0, bot_y0))


def render_study_plan_png_bytes(sheet: Dict[str, Any]) -> bytes:
    """
    Render the DB-backed study plan directly onto the exact Valhalla S+ 941x1672
    2x high-DPI canvas (1882x3344) with bundled Vazirmatn fonts and the user's active theme.
    """
    s = max(2, int(sheet["layout"].get("device_scale_factor", 2) or 2))
    is_rtl = bool(sheet.get("is_rtl", True))
    palette = sheet["palette"]
    plan = sheet["plan"]
    student = sheet["student"]
    subject_cols: List[Dict[str, Any]] = sheet["subject_columns"]
    day_rows: List[Dict[str, Any]] = sheet["day_rows"]
    layout = sheet["layout"]

    canvas_w = int(layout["sheet_width_px"]) * s   # 1882
    canvas_h = int(layout["sheet_height_px"]) * s  # 3344

    img = Image.new("RGB", (canvas_w, canvas_h), palette["sheet_bg"])
    _composite_botanical_frame(img, palette, s)
    draw = ImageDraw.Draw(img)

    # Fonts scaled to 2x S+ proportions
    f_banner_head = _load_font(True, 11 * s)
    f_banner_badge = _load_font(True, 10 * s)
    f_banner_sub = _load_font(True, 10 * s)
    f_subj_head = _load_font(True, 14 * s)
    f_subj_sub = _load_font(True, 9 * s)
    f_day_date = _load_font(True, 10 * s)
    f_day_name = _load_font(True, 14 * s)
    f_total_head = _load_font(True, 12 * s)
    f_total_val = _load_font(True, 14 * s)
    f_cell_time = _load_font(True, 9 * s)
    f_task_1 = _load_font(True, 10 * s)
    f_task_2 = _load_font(True, 9 * s)
    f_task_3 = _load_font(True, 8 * s)
    f_task_desc = _load_font(False, 8 * s)
    f_note = _load_font(True, 11 * s)

    # 1. Top Info Banner (top: 20, left: 248, width: 558, height: 84 in 1x S+ coordinates)
    ban_x0, ban_y0 = 248 * s, 20 * s
    ban_x1, ban_y1 = (248 + 558) * s, (20 + 84) * s
    draw.rounded_rectangle(
        (ban_x0, ban_y0, ban_x1, ban_y1),
        radius=14 * s,
        fill=palette["card_bg"],
        outline=palette["accent"],
        width=max(2, int(1.5 * s)),
    )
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
    meta_pieces.append(plan["title"])

    banner_title = _shape_text("  •  ".join(meta_pieces), is_rtl)
    banner_badge = _shape_text(
        f"مجموع: {plan['total_label']}" if is_rtl else f"Total: {plan['total_label']}",
        is_rtl,
    )
    badge_w = _measure_text_w(draw, banner_badge, f_banner_badge) + 18 * s
    badge_h = 20 * s
    if is_rtl:
        draw.rounded_rectangle(
            (ban_x0 + 12 * s, ban_y0 + 10 * s, ban_x0 + 12 * s + badge_w, ban_y0 + 10 * s + badge_h),
            radius=10 * s,
            fill=palette["ink_test"],
        )
        _draw_text(draw, (ban_x0 + 12 * s + badge_w // 2, ban_y0 + 10 * s + badge_h // 2), banner_badge, f_banner_badge, "#ffffff", "mm")
        max_bw = (ban_x1 - 14 * s) - (ban_x0 + 20 * s + badge_w)
        b_lines = _wrap_logical_text(draw, "  •  ".join(meta_pieces), f_banner_head, max_bw, is_rtl, max_lines=1)
        if b_lines:
            _draw_text(draw, (ban_x1 - 14 * s, ban_y0 + 20 * s), b_lines[0], f_banner_head, palette["text_primary"], "rm")
    else:
        draw.rounded_rectangle(
            (ban_x1 - 12 * s - badge_w, ban_y0 + 10 * s, ban_x1 - 12 * s, ban_y0 + 10 * s + badge_h),
            radius=10 * s,
            fill=palette["ink_test"],
        )
        _draw_text(draw, (ban_x1 - 12 * s - badge_w // 2, ban_y0 + 10 * s + badge_h // 2), banner_badge, f_banner_badge, "#ffffff", "mm")
        max_bw = (ban_x1 - 20 * s - badge_w) - (ban_x0 + 14 * s)
        b_lines = _wrap_logical_text(draw, "  •  ".join(meta_pieces), f_banner_head, max_bw, is_rtl, max_lines=1)
        if b_lines:
            _draw_text(draw, (ban_x0 + 14 * s, ban_y0 + 20 * s), b_lines[0], f_banner_head, palette["text_primary"], "lm")

    draw.line((ban_x0 + 14 * s, ban_y0 + 36 * s, ban_x1 - 14 * s, ban_y0 + 36 * s), fill=palette["border"], width=s)
    sub_stats = (
        f"بازه: {plan['start_label']} تا {plan['end_label']}   |   تکالیف تکمیل‌شده: {plan['completed_count']} از {plan['total_assignments_count']}   |   تم: {palette['label_fa']}"
        if is_rtl
        else f"Range: {plan['start_label']} — {plan['end_label']}   |   Completed: {plan['completed_count']}/{plan['total_assignments_count']}   |   Theme: {palette['label_en']}"
    )
    _draw_text(draw, ((ban_x0 + ban_x1) // 2, ban_y0 + 59 * s), _shape_text(sub_stats, is_rtl), f_banner_sub, palette["text_secondary"], "mm")

    # 2. Main S+ 14-Row Study Matrix (x = 22..919, y = 140..1363)
    gx0, gy0 = 22 * s, 140 * s
    gx1, gy1 = 919 * s, 1363 * s
    head_y1 = 243 * s

    draw.rounded_rectangle((gx0, gy0, gx1, gy1), radius=18 * s, fill=palette["card_bg"], outline=palette["border_strong"], width=2 * s)
    draw.line((gx0, head_y1, gx1, head_y1), fill=palette["border_strong"], width=max(2, s))

    day_col = layout["day_col"]
    total_col = layout["total_col"]

    # Header: Day column calendar icon
    _draw_calendar_icon(draw, int(day_col["cx"]) * s, (gy0 + head_y1) // 2, s, palette["text_primary"], palette["accent"])

    # Header: مجموع تایم dashed circle
    tot_h_cx = int(total_col["cx"]) * s
    tot_h_cy = (gy0 + head_y1) // 2
    _draw_dashed_circle(draw, tot_h_cx, tot_h_cy, 34 * s, outline=palette["border_strong"], fill=palette["day_col_bg"], width=max(2, s))
    if is_rtl:
        _draw_text(draw, (tot_h_cx, tot_h_cy - 10 * s), _shape_text("مجموع", True), f_total_head, palette["text_primary"], "mm")
        _draw_text(draw, (tot_h_cx, tot_h_cy + 10 * s), _shape_text("تایم", True), f_total_head, palette["text_primary"], "mm")
    else:
        _draw_text(draw, (tot_h_cx, tot_h_cy - 9 * s), "Total", f_total_head, palette["text_primary"], "mm")
        _draw_text(draw, (tot_h_cx, tot_h_cy + 9 * s), "Time", f_total_head, palette["text_primary"], "mm")

    # Header: Subject pastel watercolor pills
    for col in subject_cols:
        cx0 = int(col["x0"]) * s
        cx1 = int(col["x1"]) * s
        pill_x0 = cx0 + 8 * s
        pill_x1 = cx1 - 8 * s
        pill_y0 = gy0 + 28 * s
        pill_y1 = head_y1 - 28 * s
        _draw_brush_pill(draw, pill_x0, pill_y0, pill_x1, pill_y1, col["pastel_bg"], s)

        subj_lines = _wrap_logical_text(draw, col["name"], f_subj_head, (pill_x1 - pill_x0) - 8 * s, is_rtl, max_lines=2)
        sy = (pill_y0 + pill_y1) // 2 - (7 * s if len(subj_lines) > 1 else 0)
        for sl in subj_lines:
            _draw_text(draw, ((cx0 + cx1) // 2, sy), sl, f_subj_head, palette["text_primary"], "mm")
            sy += 16 * s
        if col.get("hours_short"):
            h_lbl = _shape_text(f"{col['hours_short']}h", is_rtl)
            _draw_text(draw, ((cx0 + cx1) // 2, head_y1 - 12 * s), h_lbl, f_subj_sub, palette["text_muted"], "mm")

    # Rows 1..14
    for r_idx, row in enumerate(day_rows[:14]):
        ry0 = int(row["y0"]) * s
        ry1 = int(row["y1"]) * s
        row_h = ry1 - ry0

        if r_idx > 0:
            draw.line((gx0, ry0, gx1, ry0), fill=palette["border"], width=s)

        # Day column: blue date badge above + weekday name + olive divider line
        dx0 = int(day_col["x0"]) * s
        dx1 = int(day_col["x1"]) * s
        dcx = (dx0 + dx1) // 2
        _draw_text(draw, (dcx, ry0 + 13 * s), _shape_text(row["date_label"], is_rtl), f_day_date, palette["ink_date"], "mm")
        _draw_text(draw, (dcx, ry0 + row_h // 2 - 2 * s), _shape_text(row["weekday"], is_rtl), f_day_name, palette["text_primary"], "mm")
        # Decorative twig line under weekday
        draw.line((dcx - 28 * s, ry1 - 14 * s, dcx + 28 * s, ry1 - 14 * s), fill=palette["border_strong"], width=s)
        for ex in (row.get("external_exams") or [])[:1]:
            ex_lines = _wrap_logical_text(draw, f"📝 {ex}", f_task_3, (dx1 - dx0) - 10 * s, is_rtl, max_lines=1)
            if ex_lines:
                _draw_text(draw, (dcx, ry1 - 7 * s), ex_lines[0], f_task_3, palette["ink_test"], "mm")

        # مجموع تایم dashed double-ring circle in left column
        tcx = int(total_col["cx"]) * s
        tcy = ry0 + row_h // 2
        _draw_dashed_circle(draw, tcx, tcy, 29 * s, outline=palette["border_strong"], fill=palette["total_col_bg"], width=max(2, s))
        if row.get("hours_short"):
            _draw_text(draw, (tcx, tcy), _shape_text(row["hours_short"], is_rtl), f_total_val, palette["total_col_text"], "mm")

        # Subject Cells
        for col_meta, cell_data in zip(subject_cols, row["cells"]):
            cx0 = int(col_meta["x0"]) * s
            cx1 = int(col_meta["x1"]) * s
            tasks: List[Dict[str, Any]] = cell_data["tasks"]
            task_count = len(tasks)

            if task_count >= 3:
                t_font = f_task_3
                t_lh = 11 * s
                d_lh = 9 * s
                max_t_lines = 1
            elif task_count == 2:
                t_font = f_task_2
                t_lh = 12 * s
                d_lh = 10 * s
                max_t_lines = 2
            else:
                t_font = f_task_1
                t_lh = 14 * s
                d_lh = 11 * s
                max_t_lines = 2

            ty = ry0 + 6 * s
            max_cell_y = ry1 - 6 * s
            # Reserve horizontal space for the 24px circle at bottom-left
            circle_cx = int(col_meta["cx"]) * s
            circle_cy = ry1 - 18 * s
            circle_r = 12 * s

            for t_idx, task in enumerate(tasks[:3]):
                if ty >= max_cell_y - 10 * s:
                    break
                if t_idx > 0:
                    # Subtle dashed horizontal divider between tasks
                    for dx_dash in range(cx0 + 8 * s, cx1 - 8 * s, 6 * s):
                        draw.line((dx_dash, ty, min(dx_dash + 3 * s, cx1 - 8 * s), ty), fill=palette["border"], width=s)
                    ty += 3 * s

                t_type = task["task_type"]
                if task["is_completed"]:
                    t_color = palette["ink_done"]
                elif t_type == "TEST":
                    t_color = palette["ink_test"]
                elif t_type == "VIDEO":
                    t_color = palette["ink_video"]
                else:
                    t_color = palette["ink_custom"]

                avail_w = (cx1 - cx0) - 24 * s
                prefix = "✓ " if task["is_completed"] else ""
                title_lines = _wrap_logical_text(draw, f"{prefix}{task['title']}", t_font, avail_w, is_rtl, max_lines=max_t_lines)
                for tl in title_lines:
                    if ty + t_lh > max_cell_y:
                        break
                    tx = (cx1 - 7 * s) if is_rtl else (cx0 + 7 * s)
                    t_anch = "ra" if is_rtl else "la"
                    _draw_text(draw, (tx, ty), tl, t_font, t_color, t_anch)
                    if task["is_completed"]:
                        tw = _measure_text_w(draw, tl, t_font)
                        strike_y = ty + (t_lh // 2)
                        if is_rtl:
                            draw.line((tx - tw, strike_y, tx, strike_y), fill=t_color, width=s)
                        else:
                            draw.line((tx, strike_y, tx + tw, strike_y), fill=t_color, width=s)
                    ty += t_lh

                if task.get("description") and task_count <= 2 and ty + d_lh <= max_cell_y:
                    d_lines = _wrap_logical_text(draw, task["description"], f_task_desc, avail_w, is_rtl, max_lines=1)
                    if d_lines:
                        tx = (cx1 - 7 * s) if is_rtl else (cx0 + 7 * s)
                        _draw_text(draw, (tx, ty), d_lines[0], f_task_desc, palette["text_muted"], "ra" if is_rtl else "la")
                        ty += d_lh

            # Small circular hour indicator at bottom-left (cx, y1 - 18) of every cell
            draw.ellipse(
                (circle_cx - circle_r, circle_cy - circle_r, circle_cx + circle_r, circle_cy + circle_r),
                fill=palette["card_bg"],
                outline=palette["border_strong"],
                width=max(1, s),
            )
            if cell_data.get("cell_hours_short"):
                _draw_text(
                    draw,
                    (circle_cx, circle_cy),
                    _shape_text(cell_data["cell_hours_short"], is_rtl),
                    f_cell_time,
                    palette["text_primary"],
                    "mm",
                )

    # Vertical grid dividers inside the matrix
    for vx in [int(day_col["x0"]) * s, int(day_col["x1"]) * s, int(total_col["x0"]) * s, int(total_col["x1"]) * s] + [
        int(c["x0"]) * s for c in subject_cols
    ] + [int(c["x1"]) * s for c in subject_cols]:
        if gx0 < vx < gx1:
            draw.line((vx, gy0, vx, gy1), fill=palette["border_strong"], width=s)

    # 3. Bottom 3 Summary Note Lines inside S+ footer box (y = 1450, 1496, 1544)
    note_x = (136 + 670) * s if is_rtl else 136 * s
    note_anchor = "ra" if is_rtl else "la"
    line1_txt = (
        f"بازه برنامه: {plan['start_label']} — {plan['end_label']}   |   مجموع کل: {plan['total_label']}   |   تکمیل‌شده: {plan['completed_count']} / {plan['total_assignments_count']}"
        if is_rtl
        else f"Range: {plan['start_label']} — {plan['end_label']}   |   Total: {plan['total_label']}   |   Completed: {plan['completed_count']} / {plan['total_assignments_count']}"
    )
    subj_bits = [
        f"{c['name']}: {c['hours_short']}h"
        for c in subject_cols
        if c["total_minutes"] > 0 and c.get("hours_short")
    ]
    line2_txt = (
        ("سهم دروس: " + " • ".join(subj_bits)) if subj_bits else "سهم دروس: هنوز ساعتی ثبت نشده است"
        if is_rtl
        else (("Subjects: " + " • ".join(subj_bits)) if subj_bits else "Subjects: No hours recorded yet")
    )
    line3_txt = (
        f"دانش‌آموز: {student['full_name']}" + (f" ({grade_disp})" if grade_disp else "") + f"   •   {palette['label_fa']}"
        if is_rtl
        else f"Student: {student['full_name']}" + (f" ({grade_disp})" if grade_disp else "") + f"   •   {palette['label_en']}"
    )

    _draw_text(draw, (note_x, 1458 * s), _shape_text(line1_txt, is_rtl), f_note, palette["text_primary"], note_anchor)
    _draw_text(draw, (note_x, 1504 * s), _shape_text(line2_txt, is_rtl), f_note, palette["text_primary"], note_anchor)
    _draw_text(draw, (note_x, 1552 * s), _shape_text(line3_txt, is_rtl), f_note, palette["text_secondary"], note_anchor)

    buf = BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()

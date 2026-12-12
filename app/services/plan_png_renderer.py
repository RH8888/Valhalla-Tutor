from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Tuple

import arabic_reshaper
from bidi.algorithm import get_display
from PIL import Image, ImageDraw, ImageFont

_FONTS_DIR = Path(__file__).resolve().parent.parent / "static" / "fonts"
_FONT_REGULAR_PATH = _FONTS_DIR / "Vazirmatn-Regular.ttf"
_FONT_BOLD_PATH = _FONTS_DIR / "Vazirmatn-Bold.ttf"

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
    """Wrap logical text by word count/width, then return visually shaped lines."""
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
            # Single long token: truncate safely with ellipsis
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


def render_study_plan_png_bytes(sheet: Dict[str, Any]) -> bytes:
    """
    Render a database-backed weekly/14-day study plan matrix directly to a
    high-DPI (2x) fixed-geometry PNG image using Pillow and bundled Vazirmatn fonts.
    """
    s = max(2, int(sheet["layout"].get("device_scale_factor", 2) or 2))
    is_rtl = bool(sheet.get("is_rtl", True))
    palette = sheet["palette"]
    plan = sheet["plan"]
    student = sheet["student"]
    subject_cols: List[Dict[str, Any]] = sheet["subject_columns"]
    day_rows: List[Dict[str, Any]] = sheet["day_rows"]
    layout = sheet["layout"]

    sheet_w = int(layout["sheet_width_px"]) * s
    pad = int(layout["sheet_padding_px"]) * s
    table_w = int(layout["table_width_px"]) * s
    day_col_w = int(layout["day_col_width_px"]) * s
    subj_col_w = int(layout["subject_col_width_px"]) * s
    total_col_w = int(layout["total_col_width_px"]) * s

    # Fonts at 2x scale
    f_brand = _load_font(True, 11 * s)
    f_title = _load_font(True, 22 * s)
    f_subtitle = _load_font(False, 13 * s)
    f_stat_label = _load_font(True, 11 * s)
    f_stat_val = _load_font(True, 16 * s)
    f_head = _load_font(True, 13 * s)
    f_head_badge = _load_font(True, 11 * s)
    f_day_num = _load_font(True, 13 * s)
    f_day_date = _load_font(False, 11 * s)
    f_exam = _load_font(True, 10 * s)
    f_task_title = _load_font(True, 12 * s)
    f_task_desc = _load_font(False, 10 * s)
    f_task_meta = _load_font(True, 10 * s)
    f_total_cell = _load_font(True, 13 * s)
    f_footer = _load_font(True, 11 * s)

    # Scratch draw context for exact text measurement & wrapping
    scratch_img = Image.new("RGB", (sheet_w, 200), palette["sheet_bg"])
    scratch = ImageDraw.Draw(scratch_img)

    hero_h = 104 * s
    hero_gap = 14 * s
    col_head_h = 48 * s
    footer_h = 34 * s

    cell_pad_x = 7 * s
    cell_pad_y = 7 * s
    card_pad_x = 8 * s
    card_pad_y = 6 * s
    card_gap = 5 * s
    line_h_title = 17 * s
    line_h_desc = 14 * s
    meta_h = 15 * s
    min_row_h = 74 * s

    circle_d = 12 * s
    circle_gap = 6 * s

    # Pre-calculate wrapped task cards and exact row heights
    prepared_rows: List[Dict[str, Any]] = []
    for row in day_rows:
        exam_lines: List[str] = []
        for ex in row.get("external_exams") or []:
            wrapped_ex = _wrap_logical_text(scratch, ex, f_exam, day_col_w - 22 * s, is_rtl, max_lines=2)
            exam_lines.extend(wrapped_ex)

        day_needed_h = (2 * cell_pad_y) + (38 * s) + (len(exam_lines) * 18 * s if exam_lines else 0)
        row_h = max(min_row_h, day_needed_h)

        prepared_cells: List[List[Dict[str, Any]]] = []
        for cell in row.get("cells") or []:
            cell_cards: List[Dict[str, Any]] = []
            cell_h = cell_pad_y * 2
            max_title_w = max(40 * s, subj_col_w - (cell_pad_x * 2) - (card_pad_x * 2) - circle_d - circle_gap - 6 * s)
            max_desc_w = max(40 * s, subj_col_w - (cell_pad_x * 2) - (card_pad_x * 2) - 6 * s)

            for idx_t, task in enumerate(cell):
                title_lines = _wrap_logical_text(scratch, task["title"], f_task_title, max_title_w, is_rtl, max_lines=2)
                desc_lines = (
                    _wrap_logical_text(scratch, task["description"], f_task_desc, max_desc_w, is_rtl, max_lines=1)
                    if task.get("description")
                    else []
                )
                card_h = (
                    card_pad_y * 2
                    + max(1, len(title_lines)) * line_h_title
                    + (len(desc_lines) * line_h_desc + 2 * s if desc_lines else 0)
                    + meta_h
                    + 4 * s
                )
                if idx_t > 0:
                    cell_h += card_gap
                cell_h += card_h
                cell_cards.append(
                    {
                        "task": task,
                        "title_lines": title_lines,
                        "desc_lines": desc_lines,
                        "card_h": card_h,
                    }
                )
            if not cell_cards:
                cell_h = min_row_h
            row_h = max(row_h, cell_h)
            prepared_cells.append(cell_cards)

        prepared_rows.append(
            {
                "row": row,
                "row_h": row_h,
                "exam_lines": exam_lines,
                "cells": prepared_cells,
            }
        )

    total_rows_h = sum(pr["row_h"] for pr in prepared_rows)
    canvas_h = pad + hero_h + hero_gap + col_head_h + total_rows_h + footer_h + pad

    img = Image.new("RGB", (sheet_w, canvas_h), palette["sheet_bg"])
    draw = ImageDraw.Draw(img)

    # Outer frame border
    frame_rect = (4 * s, 4 * s, sheet_w - 4 * s, canvas_h - 4 * s)
    draw.rounded_rectangle(frame_rect, radius=18 * s, fill=palette["sheet_bg"], outline=palette["border_strong"], width=2 * s)

    # 1. Hero Header Card
    table_x0 = pad
    table_x1 = pad + table_w
    hero_y0 = pad
    hero_y1 = hero_y0 + hero_h
    draw.rounded_rectangle(
        (table_x0, hero_y0, table_x1, hero_y1),
        radius=14 * s,
        fill=palette["card_bg"],
        outline=palette["border"],
        width=max(1, int(1.5 * s)),
    )
    # Top accent bar inside hero card
    draw.rounded_rectangle(
        (table_x0 + 12 * s, hero_y0, table_x1 - 12 * s, hero_y0 + 5 * s),
        radius=3 * s,
        fill=palette["accent"],
    )

    brand_txt = _shape_text("والهالا تیوتر" if is_rtl else "Valhalla Tutor", is_rtl)
    title_txt = _shape_text(plan["title"], is_rtl)

    sub_parts = [student["full_name"]]
    if student.get("grade"):
        grade_disp = (
            "فارغ‌التحصیل"
            if str(student["grade"]).strip().lower() in ("konkur", "graduate") and is_rtl
            else ("Graduate" if str(student["grade"]).strip().lower() in ("konkur", "graduate") else (f"پایه {student['grade']}" if is_rtl else f"Grade {student['grade']}"))
        )
        sub_parts.append(grade_disp)
    if student.get("track_name"):
        sub_parts.append(student["track_name"])
    sub_parts.append(f"{plan['start_label']} — {plan['end_label']}")
    subtitle_txt = _shape_text("  •  ".join(sub_parts), is_rtl)

    stat_w = 148 * s
    stat_h = 68 * s
    stat_gap = 12 * s
    stat_y0 = hero_y0 + (hero_h - stat_h) // 2
    stat_y1 = stat_y0 + stat_h

    if is_rtl:
        # Text anchored on the right of hero card; stat cards on the left
        text_anchor = "ra"
        text_x = table_x1 - 22 * s
        stat_total_x0 = table_x0 + 18 * s
        stat_done_x0 = stat_total_x0 + stat_w + stat_gap
    else:
        text_anchor = "la"
        text_x = table_x0 + 22 * s
        stat_total_x0 = table_x1 - 18 * s - stat_w
        stat_done_x0 = stat_total_x0 - stat_gap - stat_w

    # Brand pill
    brand_w = _measure_text_w(draw, brand_txt, f_brand) + 20 * s
    brand_h = 22 * s
    brand_y0 = hero_y0 + 14 * s
    brand_x0 = (text_x - brand_w) if is_rtl else text_x
    draw.rounded_rectangle(
        (brand_x0, brand_y0, brand_x0 + brand_w, brand_y0 + brand_h),
        radius=11 * s,
        fill=palette["accent_soft"],
        outline=palette["border"],
        width=s,
    )
    _draw_text(draw, (brand_x0 + brand_w // 2, brand_y0 + brand_h // 2), brand_txt, f_brand, palette["text_primary"], "mm")

    _draw_text(draw, (text_x, hero_y0 + 44 * s), title_txt, f_title, palette["text_primary"], text_anchor)
    _draw_text(draw, (text_x, hero_y0 + 75 * s), subtitle_txt, f_subtitle, palette["text_secondary"], text_anchor)

    # Stat Card 1: Completed tasks
    draw.rounded_rectangle(
        (stat_done_x0, stat_y0, stat_done_x0 + stat_w, stat_y1),
        radius=12 * s,
        fill=palette["accent_soft"],
        outline=palette["border"],
        width=s,
    )
    done_lbl = _shape_text("تکالیف تکمیل‌شده" if is_rtl else "Completed Tasks", is_rtl)
    done_val = _shape_text(f"{plan['completed_count']} / {plan['total_assignments_count']}", is_rtl)
    _draw_text(draw, (stat_done_x0 + stat_w // 2, stat_y0 + 20 * s), done_lbl, f_stat_label, palette["text_muted"], "mm")
    _draw_text(draw, (stat_done_x0 + stat_w // 2, stat_y0 + 47 * s), done_val, f_stat_val, palette["text_primary"], "mm")

    # Stat Card 2: Total Time (مجموع تایم)
    draw.rounded_rectangle(
        (stat_total_x0, stat_y0, stat_total_x0 + stat_w, stat_y1),
        radius=12 * s,
        fill=palette["header_bg"],
        outline=palette["border_strong"],
        width=s,
    )
    tot_lbl = _shape_text("مجموع تایم" if is_rtl else "Total Time", is_rtl)
    tot_val = _shape_text(plan["total_label"], is_rtl)
    _draw_text(draw, (stat_total_x0 + stat_w // 2, stat_y0 + 20 * s), tot_lbl, f_stat_label, palette["header_text"], "mm")
    _draw_text(draw, (stat_total_x0 + stat_w // 2, stat_y0 + 47 * s), tot_val, f_stat_val, palette["header_text"], "mm")

    # 2. Compute exact column X bounds (RTL: Day on right, Subjects middle, مجموع تایم on left)
    subj_boxes: List[Tuple[int, int]] = []
    if is_rtl:
        day_box = (table_x1 - day_col_w, table_x1)
        cursor_x = day_box[0]
        for _ in subject_cols:
            subj_boxes.append((cursor_x - subj_col_w, cursor_x))
            cursor_x -= subj_col_w
        total_box = (table_x0, table_x0 + total_col_w)
    else:
        day_box = (table_x0, table_x0 + day_col_w)
        cursor_x = day_box[1]
        for _ in subject_cols:
            subj_boxes.append((cursor_x, cursor_x + subj_col_w))
            cursor_x += subj_col_w
        total_box = (table_x1 - total_col_w, table_x1)

    grid_y0 = hero_y1 + hero_gap
    head_y1 = grid_y0 + col_head_h
    grid_y1 = head_y1 + total_rows_h

    # Column Header Band
    draw.rounded_rectangle(
        (table_x0, grid_y0, table_x1, head_y1),
        radius=10 * s,
        fill=palette["header_bg"],
        outline=palette["border_strong"],
        width=s,
    )
    # Square off bottom corners of header bar for clean table join
    draw.rectangle((table_x0, head_y1 - 10 * s, table_x1, head_y1), fill=palette["header_bg"])

    # Accent fill for مجموع تایم header cell
    draw.rectangle((total_box[0] + 1, grid_y0 + 1, total_box[1] - 1, head_y1), fill=palette["accent"])

    day_head_txt = _shape_text("روز و تاریخ" if is_rtl else "Day & Date", is_rtl)
    _draw_text(
        draw,
        ((day_box[0] + day_box[1]) // 2, grid_y0 + col_head_h // 2),
        day_head_txt,
        f_head,
        palette["header_text"],
        "mm",
    )

    total_head_txt = _shape_text("مجموع تایم" if is_rtl else "Total Time", is_rtl)
    _draw_text(
        draw,
        ((total_box[0] + total_box[1]) // 2, grid_y0 + col_head_h // 2),
        total_head_txt,
        f_head,
        palette["accent_contrast"],
        "mm",
    )

    for col_meta, (cx0, cx1) in zip(subject_cols, subj_boxes):
        badge_txt = _shape_text(col_meta["total_label"], is_rtl)
        badge_w = _measure_text_w(draw, badge_txt, f_head_badge) + 14 * s
        badge_h = 20 * s
        badge_y0 = grid_y0 + (col_head_h - badge_h) // 2
        max_name_w = max(30 * s, (cx1 - cx0) - badge_w - 24 * s)
        name_lines = _wrap_logical_text(draw, col_meta["name"], f_head, max_name_w, is_rtl, max_lines=1)
        name_txt = name_lines[0] if name_lines else ""

        if is_rtl:
            badge_x0 = cx0 + 8 * s
            name_x = cx1 - 10 * s
            name_anchor = "rm"
        else:
            badge_x0 = cx1 - 8 * s - badge_w
            name_x = cx0 + 10 * s
            name_anchor = "lm"

        draw.rounded_rectangle(
            (badge_x0, badge_y0, badge_x0 + badge_w, badge_y0 + badge_h),
            radius=10 * s,
            fill=palette["accent_soft"],
            outline=palette["border"],
            width=s,
        )
        _draw_text(draw, (badge_x0 + badge_w // 2, badge_y0 + badge_h // 2), badge_txt, f_head_badge, palette["text_primary"], "mm")
        _draw_text(draw, (name_x, grid_y0 + col_head_h // 2), name_txt, f_head, palette["header_text"], name_anchor)

    # 3. Day Rows
    cur_y = head_y1
    for r_idx, pr in enumerate(prepared_rows):
        row = pr["row"]
        rh = pr["row_h"]
        ry0 = cur_y
        ry1 = cur_y + rh
        row_bg = palette["row_even_bg"] if r_idx % 2 == 0 else palette["row_odd_bg"]

        # Row background
        draw.rectangle((table_x0, ry0, table_x1, ry1), fill=row_bg)
        # Day column tint
        draw.rectangle((day_box[0], ry0, day_box[1], ry1), fill=palette["day_col_bg"])
        # Total time column tint
        draw.rectangle((total_box[0], ry0, total_box[1], ry1), fill=palette["total_col_bg"])

        # Horizontal row border
        draw.line((table_x0, ry0, table_x1, ry0), fill=palette["border_strong"] if r_idx == 0 else palette["border"], width=s)

        # Day cell text
        day_lbl = _shape_text(f"روز {row['index']}" if is_rtl else f"Day {row['index']}", is_rtl)
        date_lbl = _shape_text(f"{row['weekday']} · {row['date_label']}", is_rtl)
        dx_anchor = "ra" if is_rtl else "la"
        dx = (day_box[1] - 10 * s) if is_rtl else (day_box[0] + 10 * s)
        _draw_text(draw, (dx, ry0 + 12 * s), day_lbl, f_day_num, palette["text_primary"], dx_anchor)
        _draw_text(draw, (dx, ry0 + 31 * s), date_lbl, f_day_date, palette["text_secondary"], dx_anchor)

        # Optional external exam pills in day column
        ex_y = ry0 + 50 * s
        for ex_line in pr["exam_lines"]:
            pill_h = 16 * s
            draw.rounded_rectangle(
                (day_box[0] + 7 * s, ex_y, day_box[1] - 7 * s, ex_y + pill_h),
                radius=5 * s,
                fill=palette["badge_custom_bg"],
                outline=palette["border"],
                width=s,
            )
            _draw_text(draw, ((day_box[0] + day_box[1]) // 2, ex_y + pill_h // 2), ex_line, f_exam, palette["badge_custom_text"], "mm")
            ex_y += pill_h + 3 * s

        # Subject Cells
        for (cx0, cx1), cell_cards in zip(subj_boxes, pr["cells"]):
            if not cell_cards:
                dash = _shape_text("—", is_rtl)
                _draw_text(draw, ((cx0 + cx1) // 2, ry0 + rh // 2), dash, f_day_date, palette["text_muted"], "mm")
                continue

            cy = ry0 + cell_pad_y
            for c_info in cell_cards:
                task = c_info["task"]
                ch = c_info["card_h"]
                kx0 = cx0 + cell_pad_x
                kx1 = cx1 - cell_pad_x
                ky0 = cy
                ky1 = cy + ch

                t_type = task["task_type"]
                if task["is_completed"]:
                    c_bg, c_fg = palette["badge_done_bg"], palette["badge_done_text"]
                elif t_type == "VIDEO":
                    c_bg, c_fg = palette["badge_video_bg"], palette["badge_video_text"]
                elif t_type == "TEST":
                    c_bg, c_fg = palette["badge_test_bg"], palette["badge_test_text"]
                else:
                    c_bg, c_fg = palette["badge_custom_bg"], palette["badge_custom_text"]

                draw.rounded_rectangle((kx0, ky0, kx1, ky1), radius=8 * s, fill=c_bg, outline=palette["border"], width=s)
                # Accent stripe on inline-start edge
                if is_rtl:
                    draw.rectangle((kx1 - 4 * s, ky0 + 4 * s, kx1 - 1 * s, ky1 - 4 * s), fill=c_fg)
                    circle_cx = kx1 - card_pad_x - (circle_d // 2) - 3 * s
                    title_x = circle_cx - (circle_d // 2) - circle_gap
                    t_anchor = "ra"
                    meta_x0 = kx0 + card_pad_x
                    meta_x1 = kx1 - card_pad_x - 3 * s
                else:
                    draw.rectangle((kx0 + 1 * s, ky0 + 4 * s, kx0 + 4 * s, ky1 - 4 * s), fill=c_fg)
                    circle_cx = kx0 + card_pad_x + (circle_d // 2) + 3 * s
                    title_x = circle_cx + (circle_d // 2) + circle_gap
                    t_anchor = "la"
                    meta_x0 = kx0 + card_pad_x + 3 * s
                    meta_x1 = kx1 - card_pad_x

                # Completion circle indicator (drawn precisely with ellipse + checkmark)
                circle_cy = ky0 + card_pad_y + (circle_d // 2) + 2 * s
                cr = circle_d // 2
                if task["is_completed"]:
                    draw.ellipse((circle_cx - cr, circle_cy - cr, circle_cx + cr, circle_cy + cr), fill=c_fg)
                    # Crisp white/contrast checkmark inside circle
                    draw.line(
                        [
                            (circle_cx - 3 * s, circle_cy),
                            (circle_cx - 1 * s, circle_cy + 3 * s),
                            (circle_cx + 4 * s, circle_cy - 3 * s),
                        ],
                        fill=c_bg,
                        width=max(2, int(1.6 * s)),
                    )
                else:
                    draw.ellipse(
                        (circle_cx - cr, circle_cy - cr, circle_cx + cr, circle_cy + cr),
                        outline=c_fg,
                        width=max(1, int(1.4 * s)),
                    )

                # Task title lines
                ty = ky0 + card_pad_y
                for t_line in c_info["title_lines"]:
                    _draw_text(draw, (title_x, ty), t_line, f_task_title, c_fg, t_anchor)
                    ty += line_h_title

                # Optional task description line
                desc_x = (kx1 - card_pad_x - 3 * s) if is_rtl else (kx0 + card_pad_x + 3 * s)
                for d_line in c_info["desc_lines"]:
                    _draw_text(draw, (desc_x, ty + 1 * s), d_line, f_task_desc, c_fg, t_anchor)
                    ty += line_h_desc

                # Bottom meta row (duration + meta)
                meta_y = ky1 - card_pad_y - 2 * s
                dur_txt = _shape_text(task["duration_label"], is_rtl)
                if is_rtl:
                    _draw_text(draw, (meta_x1, meta_y), dur_txt, f_task_meta, c_fg, "rd")
                    if task.get("meta_label"):
                        m_lines = _wrap_logical_text(draw, task["meta_label"], f_task_meta, max(20 * s, (meta_x1 - meta_x0) - _measure_text_w(draw, dur_txt, f_task_meta) - 8 * s), is_rtl, max_lines=1)
                        if m_lines:
                            _draw_text(draw, (meta_x0, meta_y), m_lines[0], f_task_meta, c_fg, "ld")
                else:
                    _draw_text(draw, (meta_x0, meta_y), dur_txt, f_task_meta, c_fg, "ld")
                    if task.get("meta_label"):
                        m_lines = _wrap_logical_text(draw, task["meta_label"], f_task_meta, max(20 * s, (meta_x1 - meta_x0) - _measure_text_w(draw, dur_txt, f_task_meta) - 8 * s), is_rtl, max_lines=1)
                        if m_lines:
                            _draw_text(draw, (meta_x1, meta_y), m_lines[0], f_task_meta, c_fg, "rd")

                cy += ch + card_gap

        # مجموع تایم badge pill in Total Time column
        row_tot_txt = _shape_text(row["total_label"], is_rtl)
        pill_w = total_col_w - 16 * s
        pill_h = 30 * s
        px0 = total_box[0] + 8 * s
        py0 = ry0 + (rh - pill_h) // 2
        draw.rounded_rectangle(
            (px0, py0, px0 + pill_w, py0 + pill_h),
            radius=9 * s,
            fill=palette["card_bg"] if row["total_minutes"] > 0 else palette["row_odd_bg"],
            outline=palette["border_strong"] if row["total_minutes"] > 0 else palette["border"],
            width=s,
        )
        _draw_text(
            draw,
            (px0 + pill_w // 2, py0 + pill_h // 2),
            row_tot_txt,
            f_total_cell,
            palette["total_col_text"] if row["total_minutes"] > 0 else palette["text_muted"],
            "mm",
        )

        cur_y = ry1

    # Outer table border & crisp vertical column dividers across header + rows
    draw.rectangle((table_x0, grid_y0, table_x1, grid_y1), outline=palette["border_strong"], width=max(2, s))
    for vx in sorted({day_box[0], day_box[1], total_box[0], total_box[1], *[b[0] for b in subj_boxes], *[b[1] for b in subj_boxes]}):
        if table_x0 < vx < table_x1:
            draw.line((vx, grid_y0, vx, grid_y1), fill=palette["border_strong"], width=s)

    # 4. Footer strip
    footer_y = grid_y1 + (footer_h // 2) + 2 * s
    theme_lbl = palette["label_fa"] if is_rtl else palette["label_en"]
    footer_left = _shape_text(theme_lbl, is_rtl)
    footer_right = _shape_text("برنامه مطالعاتی شخصی • والهالا تیوتر" if is_rtl else "Personal Study Plan • Valhalla Tutor", is_rtl)
    if is_rtl:
        _draw_text(draw, (table_x1 - 4 * s, footer_y), footer_right, f_footer, palette["text_muted"], "rm")
        _draw_text(draw, (table_x0 + 4 * s, footer_y), footer_left, f_footer, palette["text_muted"], "lm")
    else:
        _draw_text(draw, (table_x0 + 4 * s, footer_y), footer_right, f_footer, palette["text_muted"], "lm")
        _draw_text(draw, (table_x1 - 4 * s, footer_y), footer_left, f_footer, palette["text_muted"], "rm")

    buf = BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()

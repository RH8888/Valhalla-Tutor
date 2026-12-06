import math
import os
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np

from app.core.i18n import DEFAULT_LOCALE, translate
from app.core.storage import validate_magic_bytes

ANSWER_SHEET_ALLOWED_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
ANSWER_SHEET_ALLOWED_MIMES = {
    "image/png",
    "image/jpeg",
    "image/webp",
}
ANSWER_SHEET_MAX_BYTES = 10 * 1024 * 1024  # 10 MB
_MAX_IMAGE_DIM = 8000
_MAX_IMAGE_PIXELS = 32_000_000
_MIN_IMAGE_DIM = 80


class AnswerSheetParseError(Exception):
    """Raised when an uploaded answer-sheet image cannot be validated or parsed."""


@dataclass
class _RowBand:
    y1: int
    y2: int

    @property
    def cy(self) -> float:
        return (self.y1 + self.y2) / 2.0

    @property
    def h(self) -> int:
        return max(1, self.y2 - self.y1)


@dataclass
class _ColumnRegion:
    x1: int
    x2: int
    rows: List[_RowBand]


def validate_and_decode_answer_sheet(
    image_bytes: bytes,
    filename: Optional[str] = None,
    content_type: Optional[str] = None,
    locale: str = DEFAULT_LOCALE,
) -> np.ndarray:
    """Validate uploaded image signature, size, and dimensions, then decode to BGR ndarray."""
    ext = os.path.splitext(filename or "")[1].lower()
    if ext not in ANSWER_SHEET_ALLOWED_EXTENSIONS:
        raise AnswerSheetParseError(translate("ea_parse_err_invalid_format", locale=locale))

    ctype = (content_type or "").lower()
    if ctype and ctype not in ANSWER_SHEET_ALLOWED_MIMES and "application/octet-stream" not in ctype:
        raise AnswerSheetParseError(translate("ea_parse_err_invalid_format", locale=locale))

    if not image_bytes or len(image_bytes) > ANSWER_SHEET_MAX_BYTES:
        raise AnswerSheetParseError(translate("ea_parse_err_file_size", locale=locale))

    if not validate_magic_bytes(image_bytes[:1024], ext):
        raise AnswerSheetParseError(translate("ea_parse_err_invalid_signature", locale=locale))

    buf = np.frombuffer(image_bytes, dtype=np.uint8)
    bgr = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    if bgr is None or bgr.size == 0:
        raise AnswerSheetParseError(translate("ea_parse_err_decode_failed", locale=locale))

    h, w = bgr.shape[:2]
    if h < _MIN_IMAGE_DIM or w < _MIN_IMAGE_DIM:
        raise AnswerSheetParseError(translate("ea_parse_err_too_small", locale=locale))
    if h > _MAX_IMAGE_DIM or w > _MAX_IMAGE_DIM or (h * w) > _MAX_IMAGE_PIXELS:
        raise AnswerSheetParseError(translate("ea_parse_err_too_large", locale=locale))

    return bgr


def _normalize_image_scale(bgr: np.ndarray) -> np.ndarray:
    """Normalize sheet width into a consistent scale range for thresholds & morphology."""
    h, w = bgr.shape[:2]
    if w > 1800:
        scale = 1800.0 / float(w)
        return cv2.resize(bgr, (int(round(w * scale)), int(round(h * scale))), interpolation=cv2.INTER_AREA)
    if w < 900:
        scale = min(2.0, 1050.0 / float(w))
        return cv2.resize(bgr, (int(round(w * scale)), int(round(h * scale))), interpolation=cv2.INTER_CUBIC)
    return bgr


def _find_1d_segments(signal: np.ndarray, min_gap: int, min_len: int, threshold: int = 2) -> List[Tuple[int, int]]:
    """Split a 1D projection into active [start, end] segments separated by gaps >= min_gap."""
    active = np.where(signal >= threshold)[0]
    if active.size == 0:
        return []

    segments: List[Tuple[int, int]] = []
    seg_start = int(active[0])
    prev = int(active[0])
    for idx in active[1:]:
        idx_i = int(idx)
        if (idx_i - prev) > min_gap:
            if (prev - seg_start + 1) >= min_len:
                segments.append((seg_start, prev))
            seg_start = idx_i
        prev = idx_i
    if (prev - seg_start + 1) >= min_len:
        segments.append((seg_start, prev))
    return segments


def _detect_columns(
    gray: np.ndarray,
    hsv_s: np.ndarray,
    red_mask: np.ndarray,
    green_mask: np.ndarray,
) -> List[_ColumnRegion]:
    """Detect vertical column blocks via ink projection, attaching adjacent digit/icon strips."""
    img_h, img_w = gray.shape[:2]
    # High-pass background subtraction captures faint pill/circle outlines even on light UI cards
    local_bg = cv2.GaussianBlur(gray, (21, 21), 0)
    high_pass = cv2.subtract(local_bg, gray) > 11
    col_ink = (gray < 215) | (hsv_s > 35) | high_pass
    col_proj = np.sum(col_ink, axis=0)

    # Bridge intra-row bubble spacing (~<=2.6% of width) while keeping inter-column corridors split
    min_col_gap = max(26, int(img_w * 0.026))
    raw_segments = _find_1d_segments(col_proj, min_gap=min_col_gap, min_len=6, threshold=2)
    if not raw_segments:
        return []

    primary_min_w = max(85, int(img_w * 0.09))
    primary_segs: List[List[int]] = [[s[0], s[1]] for s in raw_segments if (s[1] - s[0] + 1) >= primary_min_w]
    narrow_segs: List[Tuple[int, int]] = [s for s in raw_segments if (s[1] - s[0] + 1) < primary_min_w]

    if not primary_segs:
        return []

    # Attach narrow adjacent question-number or icon strips to their nearest primary block
    attach_limit = max(65, int(img_w * 0.08))
    for nx1, nx2 in narrow_segs:
        best_idx = None
        best_dist = attach_limit + 1
        for idx, (px1, px2) in enumerate(primary_segs):
            if nx2 < px1:
                dist = px1 - nx2
            elif nx1 > px2:
                dist = nx1 - px2
            else:
                dist = 0
            if dist <= attach_limit and dist < best_dist:
                best_dist = dist
                best_idx = idx
        if best_idx is not None:
            primary_segs[best_idx][0] = min(primary_segs[best_idx][0], nx1)
            primary_segs[best_idx][1] = max(primary_segs[best_idx][1], nx2)

    # Sort left-to-right and merge any accidentally overlapping segments
    primary_segs.sort(key=lambda s: s[0])
    x_segments: List[Tuple[int, int]] = []
    for px1, px2 in primary_segs:
        if x_segments and px1 <= x_segments[-1][1] + 4:
            x_segments[-1] = (x_segments[-1][0], max(x_segments[-1][1], px2))
        else:
            x_segments.append((px1, px2))

    row_ink = (gray < 195) | (red_mask > 0) | (green_mask > 0)
    columns: List[_ColumnRegion] = []

    for x1, x2 in x_segments:
        pad_x1 = max(0, x1 - 4)
        pad_x2 = min(img_w, x2 + 5)
        y_proj = np.sum(row_ink[:, pad_x1:pad_x2], axis=1)
        y_segments = _find_1d_segments(y_proj, min_gap=10, min_len=6, threshold=2)
        if not y_segments:
            continue

        # Merge split fragments belonging to the same row (e.g. tall red X + text)
        heights = [y2 - y1 + 1 for y1, y2 in y_segments]
        med_h = float(np.median(heights)) if heights else 16.0
        merge_gap = max(8, int(med_h * 0.45))

        merged_rows: List[_RowBand] = [_RowBand(y1=y_segments[0][0], y2=y_segments[0][1])]
        for y1, y2 in y_segments[1:]:
            if (y1 - merged_rows[-1].y2) <= merge_gap:
                merged_rows[-1].y2 = y2
            else:
                merged_rows.append(_RowBand(y1=y1, y2=y2))

        # Filter obvious hairline dividers or noise blobs
        cleaned_rows = [r for r in merged_rows if r.h >= 5]
        if cleaned_rows:
            columns.append(_ColumnRegion(x1=pad_x1, x2=pad_x2, rows=cleaned_rows))

    return columns


def _infer_column_order_ltr_or_rtl(
    columns: List[_ColumnRegion],
    gray: np.ndarray,
    green_mask: np.ndarray,
) -> str:
    """
    Determine whether columns flow left-to-right or right-to-left.
    Checks column completion asymmetry first, then per-column digit/badge layout.
    """
    if len(columns) <= 1:
        return "rtl"

    left_count = len(columns[0].rows)
    right_count = len(columns[-1].rows)
    if left_count > right_count:
        return "ltr"
    if right_count > left_count:
        return "rtl"

    # Equal-height columns: check which edge inside a column holds question digits vs options
    # If green status/answer pills exist and digits sit at the left edge of each column -> LTR;
    # otherwise if digits sit at the right edge (traditional RTL bubble sheet) -> RTL.
    left_edge_dark = 0
    right_edge_dark = 0
    for col in columns:
        w = max(1, col.x2 - col.x1)
        edge_w = max(8, int(w * 0.16))
        for r in col.rows:
            left_patch = gray[r.y1 : r.y2 + 1, col.x1 : col.x1 + edge_w]
            right_patch = gray[r.y1 : r.y2 + 1, col.x2 - edge_w : col.x2]
            left_edge_dark += int(np.count_nonzero(left_patch < 140))
            right_edge_dark += int(np.count_nonzero(right_patch < 140))

    has_green_pills = int(np.count_nonzero(green_mask)) > 150 * len(columns)
    if has_green_pills and left_edge_dark > right_edge_dark * 1.1:
        return "ltr"
    return "rtl"


def _split_column_into_cards(rows: List[_RowBand]) -> List[List[_RowBand]]:
    """Split a column's rows into separate cards/blocks when vertical spacing jumps."""
    if len(rows) <= 2:
        return [rows]

    dys = [rows[i].cy - rows[i - 1].cy for i in range(1, len(rows))]
    # Use lower 60% of step deltas as normal intra-card row pitch so card breaks don't skew median
    sorted_dys = sorted(dys)
    base_slice = sorted_dys[: max(1, int(len(sorted_dys) * 0.65))]
    base_dy = float(np.median(base_slice))
    break_threshold = max(base_dy * 1.28, base_dy + 8.0)

    cards: List[List[_RowBand]] = [[rows[0]]]
    for i in range(1, len(rows)):
        if (rows[i].cy - rows[i - 1].cy) > break_threshold:
            cards.append([rows[i]])
        else:
            cards[-1].append(rows[i])
    return cards


def _has_filled_dark_option_bubble(
    row_struct: np.ndarray,
    row_solid_dark: np.ndarray,
    row_h: int,
) -> bool:
    """
    For monochrome/B&W scanned answer sheets without colored pills:
    detect whether at least one option bubble box in the row is dark-filled.
    """
    if row_struct.size == 0 or row_solid_dark.size == 0:
        return False
    contours, _ = cv2.findContours(row_struct, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    min_dim = max(8, int(row_h * 0.50))
    max_dim = max(14, int(row_h * 1.85))

    for cnt in contours:
        x, y, w, h = cv2.boundingRect(cnt)
        if w < min_dim or h < min_dim or w > max_dim or h > max_dim:
            continue
        aspect = w / float(h)
        if aspect < 0.60 or aspect > 2.4:
            continue
        pad_x = max(2, int(w * 0.20))
        pad_y = max(2, int(h * 0.20))
        ix1, iy1 = x + pad_x, y + pad_y
        ix2, iy2 = x + w - pad_x, y + h - pad_y
        if ix2 <= ix1 or iy2 <= iy1:
            continue
        patch = row_solid_dark[iy1:iy2, ix1:ix2]
        if patch.size > 0 and (float(np.count_nonzero(patch)) / float(patch.size)) >= 0.42:
            return True
    return False


def _has_hollow_unanswered_circle(
    row_struct: np.ndarray,
    row_solid_dark: np.ndarray,
    row_h: int,
) -> bool:
    """Detect an enclosing hollow circular marker (around question number or margin badge)."""
    if row_struct.size == 0:
        return False
    contours, _ = cv2.findContours(row_struct, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    min_dim = max(12, int(row_h * 0.78))
    max_dim = max(18, int(row_h * 1.9))

    for cnt in contours:
        x, y, w, h = cv2.boundingRect(cnt)
        if w < min_dim or h < min_dim or w > max_dim or h > max_dim:
            continue
        aspect = w / float(h)
        if aspect < 0.78 or aspect > 1.28:
            continue
        perim = cv2.arcLength(cnt, True)
        if perim <= 0:
            continue
        area = cv2.contourArea(cnt)
        circularity = (4.0 * math.pi * area) / (perim * perim)
        extent = area / float(w * h)
        # Distinguish genuine circles (pi/4 ~ 0.785 extent, high circularity) from rectangles (extent ~ 0.95+)
        if circularity < 0.80 or extent > 0.86:
            continue

        ix1 = x + max(2, int(w * 0.25))
        iy1 = y + max(2, int(h * 0.25))
        ix2 = x + w - max(2, int(w * 0.25))
        iy2 = y + h - max(2, int(h * 0.25))
        if ix2 > ix1 and iy2 > iy1:
            inner = row_solid_dark[iy1:iy2, ix1:ix2]
            if inner.size > 0 and (float(np.count_nonzero(inner)) / float(inner.size)) < 0.30:
                return True
    return False


def parse_answer_sheet_image(
    image_bytes: bytes,
    filename: Optional[str] = None,
    content_type: Optional[str] = None,
    start_question_number: int = 1,
    locale: str = DEFAULT_LOCALE,
) -> Dict[str, Any]:
    """
    Parse a multi-column answer-sheet image using OpenCV + NumPy.

    Supports both digital portal sheets (colored filled options + right-side status icons +
    card blocks) and traditional RTL bubble sheets (right-aligned numbers, options 1-4,
    red error marks, and hollow unanswered circle markers / empty bubbles).
    Never writes files to disk or accesses the database.
    """
    if start_question_number < 1 or start_question_number > 2000:
        raise AnswerSheetParseError(translate("ea_err_qnum_range", locale=locale, max_num=2000))

    raw_bgr = validate_and_decode_answer_sheet(
        image_bytes=image_bytes,
        filename=filename,
        content_type=content_type,
        locale=locale,
    )
    bgr = _normalize_image_scale(raw_bgr)
    img_h, img_w = bgr.shape[:2]

    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    lower_red = cv2.inRange(hsv, np.array([0, 65, 50], dtype=np.uint8), np.array([15, 255, 255], dtype=np.uint8))
    upper_red = cv2.inRange(hsv, np.array([165, 65, 50], dtype=np.uint8), np.array([180, 255, 255], dtype=np.uint8))
    red_mask = cv2.bitwise_or(lower_red, upper_red)
    kernel = np.ones((3, 3), dtype=np.uint8)
    red_mask = cv2.morphologyEx(red_mask, cv2.MORPH_CLOSE, kernel)

    green_mask = cv2.inRange(hsv, np.array([35, 50, 50], dtype=np.uint8), np.array([92, 255, 255], dtype=np.uint8))
    # Eroding green with 5x5 cleanly removes thin 1-3px outline checkmarks while preserving solid green option pills
    green_core_mask = cv2.erode(green_mask, np.ones((5, 5), dtype=np.uint8))

    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    columns = _detect_columns(gray=gray, hsv_s=hsv[:, :, 1], red_mask=red_mask, green_mask=green_mask)

    if not columns:
        raise AnswerSheetParseError(translate("ea_parse_err_no_grid", locale=locale))

    direction = _infer_column_order_ltr_or_rtl(columns=columns, gray=gray, green_mask=green_mask)
    ordered_cols = columns if direction == "ltr" else list(reversed(columns))

    # Split columns into logical decade/card blocks (e.g. 1..10, 11..18, 21..30, ...)
    col_cards: List[List[_RowBand]] = []
    for col in ordered_cols:
        cards = _split_column_into_cards(col.rows)
        for card in cards:
            col_cards.append(card)

    max_card_len = max((len(card) for card in col_cards), default=1)
    # Standard decade card padding (e.g. 10-row cards with trailing 8-row subjects -> stride 10)
    if len(col_cards) > 1 and 7 <= max_card_len <= 10 and any(len(c) != max_card_len for c in col_cards):
        card_stride = 10
    else:
        card_stride = max_card_len

    # Neutralize red ink before building monochrome B&W structural masks
    gray_no_red = gray.copy()
    gray_no_red[red_mask > 0] = 245
    struct_bin = cv2.adaptiveThreshold(
        gray_no_red,
        255,
        cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY_INV,
        25,
        12,
    )
    solid_dark_mask = ((gray_no_red < 135).astype(np.uint8)) * 255

    # Map each column's split cards back to its x bounds
    card_entries: List[Tuple[_ColumnRegion, List[_RowBand]]] = []
    for col in ordered_cols:
        for card in _split_column_into_cards(col.rows):
            card_entries.append((col, card))

    is_color_portal_sheet = int(np.count_nonzero(green_core_mask)) > 100 * len(ordered_cols)

    wrong_questions: List[int] = []
    unanswered_questions: List[int] = []
    total_rows_scanned = 0

    for card_idx, (col, card_rows) in enumerate(card_entries):
        # Compute uniform row window height inside this card
        if len(card_rows) >= 2:
            med_row_h = max(16, int(np.median([r.h for r in card_rows])))
        else:
            med_row_h = max(16, card_rows[0].h)
        half_win = max(12, int(med_row_h * 0.62))

        for row_idx, row in enumerate(card_rows):
            # When all cards are uniform size or single continuous column, sequential numbering matches card_stride
            if len(col_cards) > 1 and any(len(c) != max_card_len for c in col_cards):
                q_num = start_question_number + (card_idx * card_stride) + row_idx
            else:
                q_num = start_question_number + total_rows_scanned
            total_rows_scanned += 1

            yc = int(round(row.cy))
            y1 = max(0, min(row.y1 - 3, yc - half_win))
            y2 = min(img_h, max(row.y2 + 3, yc + half_win))
            x1, x2 = col.x1, col.x2

            roi_area = max(1, (y2 - y1) * (x2 - x1))
            red_px = int(np.count_nonzero(red_mask[y1:y2, x1:x2]))
            green_core_px = int(np.count_nonzero(green_core_mask[y1:y2, x1:x2]))

            min_red_px = max(20, int(roi_area * 0.012))
            if red_px >= min_red_px:
                wrong_questions.append(q_num)
                continue

            if is_color_portal_sheet:
                # Solid green filled pill retains a dense interior core; outline checkmarks vanish under erosion
                min_green_core_px = max(30, int(roi_area * 0.010))
                if green_core_px < min_green_core_px:
                    unanswered_questions.append(q_num)
            else:
                # Monochrome/traditional RTL sheet: check dark-filled option box vs hollow circle/unfilled
                row_struct = struct_bin[y1:y2, x1:x2]
                row_dark = solid_dark_mask[y1:y2, x1:x2]
                has_filled = _has_filled_dark_option_bubble(row_struct, row_dark, row_h=med_row_h)
                col_w = max(1, x2 - x1)
                margin_w = max(24, int(col_w * 0.26))
                has_circle = (
                    _has_hollow_unanswered_circle(
                        struct_bin[y1:y2, x1 : min(x2, x1 + margin_w)],
                        solid_dark_mask[y1:y2, x1 : min(x2, x1 + margin_w)],
                        row_h=med_row_h,
                    )
                    or _has_hollow_unanswered_circle(
                        struct_bin[y1:y2, max(x1, x2 - margin_w) : x2],
                        solid_dark_mask[y1:y2, max(x1, x2 - margin_w) : x2],
                        row_h=med_row_h,
                    )
                )
                if (not has_filled) or has_circle:
                    unanswered_questions.append(q_num)

    warnings: List[str] = []
    if total_rows_scanned < 3:
        warnings.append(translate("ea_parse_warn_few_rows", locale=locale))

    return {
        "wrong_questions": wrong_questions,
        "unanswered_questions": unanswered_questions,
        "detected_columns": len(ordered_cols),
        "total_rows_scanned": total_rows_scanned,
        "start_question_number": start_question_number,
        "warnings": warnings,
    }

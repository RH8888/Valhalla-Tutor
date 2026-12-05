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
class _CellBox:
    x: int
    y: int
    w: int
    h: int

    @property
    def x2(self) -> int:
        return self.x + self.w

    @property
    def y2(self) -> int:
        return self.y + self.h

    @property
    def cx(self) -> float:
        return self.x + self.w / 2.0

    @property
    def cy(self) -> float:
        return self.y + self.h / 2.0


@dataclass
class _RowCluster:
    cells: List[_CellBox]
    opts_x1: int
    opts_x2: int
    y1: int
    y2: int

    @property
    def opts_cx(self) -> float:
        return (self.opts_x1 + self.opts_x2) / 2.0

    @property
    def cy(self) -> float:
        return (self.y1 + self.y2) / 2.0

    @property
    def h(self) -> int:
        return max(1, self.y2 - self.y1)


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
    """Normalize sheet width into an ideal processing range for contour stability."""
    h, w = bgr.shape[:2]
    if w > 2000:
        scale = 2000.0 / float(w)
        return cv2.resize(bgr, (int(round(w * scale)), int(round(h * scale))), interpolation=cv2.INTER_AREA)
    if w < 900:
        scale = min(2.0, 1100.0 / float(w))
        return cv2.resize(bgr, (int(round(w * scale)), int(round(h * scale))), interpolation=cv2.INTER_CUBIC)
    return bgr


def _deduplicate_cells(cells: List[_CellBox]) -> List[_CellBox]:
    """Merge nearly identical nested/overlapping contours from box outlines vs fills."""
    if not cells:
        return []
    ordered = sorted(cells, key=lambda c: c.w * c.h, reverse=True)
    kept: List[_CellBox] = []
    for cand in ordered:
        duplicate = False
        for existing in kept:
            ix1 = max(cand.x, existing.x)
            iy1 = max(cand.y, existing.y)
            ix2 = min(cand.x2, existing.x2)
            iy2 = min(cand.y2, existing.y2)
            if ix2 > ix1 and iy2 > iy1:
                inter = (ix2 - ix1) * (iy2 - iy1)
                min_area = min(cand.w * cand.h, existing.w * existing.h)
                if min_area > 0 and (inter / float(min_area)) >= 0.45:
                    duplicate = True
                    break
        if not duplicate:
            kept.append(cand)
    return kept


def _extract_option_cells(struct_bin: np.ndarray, img_w: int, img_h: int) -> List[_CellBox]:
    """Detect candidate answer bubble / box contours across the sheet."""
    contours, _ = cv2.findContours(struct_bin, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    raw: List[_CellBox] = []
    min_side = max(9, int(min(img_w, img_h) * 0.008))
    max_w = int(img_w * 0.085)
    max_h = int(img_h * 0.065)

    for cnt in contours:
        x, y, w, h = cv2.boundingRect(cnt)
        if w < min_side or h < min_side or w > max_w or h > max_h:
            continue
        aspect = w / float(h)
        if aspect < 0.65 or aspect > 2.6:
            continue
        area = cv2.contourArea(cnt)
        rect_area = float(w * h)
        if rect_area <= 0 or (area / rect_area) < 0.35:
            continue
        raw.append(_CellBox(x=x, y=y, w=w, h=h))

    if len(raw) < 4:
        return []

    deduped = _deduplicate_cells(raw)
    if len(deduped) < 4:
        return []

    # Filter size outliers against median bubble height/width so stray borders are dropped
    med_w = float(np.median([c.w for c in deduped]))
    med_h = float(np.median([c.h for c in deduped]))
    filtered = [
        c
        for c in deduped
        if (0.55 * med_w <= c.w <= 1.75 * med_w) and (0.55 * med_h <= c.h <= 1.75 * med_h)
    ]
    return filtered


def _group_cells_into_rows(cells: List[_CellBox]) -> List[_RowCluster]:
    """Cluster aligned option cells into per-question horizontal rows (3-4 bubbles each)."""
    if not cells:
        return []

    med_w = float(np.median([c.w for c in cells]))
    med_h = float(np.median([c.h for c in cells]))
    y_tol = max(6.0, med_h * 0.65)
    max_x_gap = max(14.0, med_w * 2.8)

    # Sort top-to-bottom first, cluster into horizontal bands
    by_y = sorted(cells, key=lambda c: c.cy)
    y_bands: List[List[_CellBox]] = [[by_y[0]]]
    band_anchor_y = by_y[0].cy
    for cell in by_y[1:]:
        if abs(cell.cy - band_anchor_y) <= y_tol:
            y_bands[-1].append(cell)
            band_anchor_y = float(np.mean([c.cy for c in y_bands[-1]]))
        else:
            y_bands.append([cell])
            band_anchor_y = cell.cy

    rows: List[_RowCluster] = []
    for band in y_bands:
        # Within a horizontal band, split separate RTL columns by horizontal gap
        by_x = sorted(band, key=lambda c: c.x)
        subgroups: List[List[_CellBox]] = [[by_x[0]]]
        for cell in by_x[1:]:
            prev = subgroups[-1][-1]
            gap = cell.x - prev.x2
            if gap <= max_x_gap:
                subgroups[-1].append(cell)
            else:
                subgroups.append([cell])

        for grp in subgroups:
            if not (3 <= len(grp) <= 5):
                continue
            # Sort right-to-left (Option 1 rightmost -> Option 4 leftmost)
            rtl_cells = sorted(grp, key=lambda c: c.cx, reverse=True)
            if len(rtl_cells) == 5:
                # Drop far-right stray box (often enclosed question-number box) if 5 matched
                rtl_cells = rtl_cells[1:]
            rows.append(
                _RowCluster(
                    cells=rtl_cells,
                    opts_x1=min(c.x for c in rtl_cells),
                    opts_x2=max(c.x2 for c in rtl_cells),
                    y1=min(c.y for c in rtl_cells),
                    y2=max(c.y2 for c in rtl_cells),
                )
            )
    return rows


def _cluster_rows_into_rtl_columns(rows: List[_RowCluster]) -> List[List[_RowCluster]]:
    """Group question rows into vertical columns ordered strictly Right-to-Left, top-to-bottom."""
    if not rows:
        return []

    med_opts_w = float(np.median([r.opts_x2 - r.opts_x1 for r in rows]))
    col_tol = max(20.0, med_opts_w * 0.55)

    # Sort right-to-left by option-cluster center x descending
    by_x_desc = sorted(rows, key=lambda r: r.opts_cx, reverse=True)
    cols: List[List[_RowCluster]] = [[by_x_desc[0]]]
    col_anchor_x = by_x_desc[0].opts_cx

    for row in by_x_desc[1:]:
        if abs(row.opts_cx - col_anchor_x) <= col_tol:
            cols[-1].append(row)
            col_anchor_x = float(np.mean([r.opts_cx for r in cols[-1]]))
        else:
            cols.append([row])
            col_anchor_x = row.opts_cx

    # Sort columns strictly right-to-left, and each column top-to-bottom
    cols.sort(key=lambda col: float(np.mean([r.opts_cx for r in col])), reverse=True)
    for col in cols:
        col.sort(key=lambda r: r.cy)
    return cols


def _has_hollow_circle_marker(
    struct_roi: np.ndarray,
    solid_dark_roi: np.ndarray,
    row_h: int,
) -> bool:
    """Detect hollow circular markers around question numbers or in the margin zone."""
    if struct_roi.size == 0:
        return False
    contours, _ = cv2.findContours(struct_roi, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    min_dim = max(10, int(row_h * 0.72))
    max_dim = int(row_h * 1.9)

    for cnt in contours:
        x, y, w, h = cv2.boundingRect(cnt)
        if w < min_dim or h < min_dim or w > max_dim or h > max_dim:
            continue
        aspect = w / float(h)
        if aspect < 0.70 or aspect > 1.42:
            continue
        perimeter = cv2.arcLength(cnt, True)
        if perimeter <= 0:
            continue
        area = cv2.contourArea(cnt)
        circularity = (4.0 * math.pi * area) / (perimeter * perimeter)
        if circularity < 0.50:
            continue

        # Ensure it's a hollow ring/circle marker rather than a solid filled dot
        ix1 = x + max(2, int(w * 0.25))
        iy1 = y + max(2, int(h * 0.25))
        ix2 = x + w - max(2, int(w * 0.25))
        iy2 = y + h - max(2, int(h * 0.25))
        if ix2 > ix1 and iy2 > iy1:
            inner_patch = solid_dark_roi[iy1:iy2, ix1:ix2]
            inner_fill = float(np.count_nonzero(inner_patch)) / float(inner_patch.size)
            if inner_fill < 0.35:
                return True
    return False


def _count_filled_options(cells: List[_CellBox], solid_dark_mask: np.ndarray) -> int:
    """Count how many option cells in the row are dark-filled by the student."""
    filled = 0
    for cell in cells:
        pad_x = max(2, int(cell.w * 0.18))
        pad_y = max(2, int(cell.h * 0.18))
        ix1 = cell.x + pad_x
        iy1 = cell.y + pad_y
        ix2 = cell.x2 - pad_x
        iy2 = cell.y2 - pad_y
        if ix2 <= ix1 or iy2 <= iy1:
            continue
        patch = solid_dark_mask[iy1:iy2, ix1:ix2]
        fill_ratio = float(np.count_nonzero(patch)) / float(patch.size)
        if fill_ratio >= 0.30:
            filled += 1
    return filled


def parse_answer_sheet_image(
    image_bytes: bytes,
    filename: Optional[str] = None,
    content_type: Optional[str] = None,
    start_question_number: int = 1,
    locale: str = DEFAULT_LOCALE,
) -> Dict[str, Any]:
    """
    Parse an RTL multi-column answer-sheet image using OpenCV + NumPy.

    Detects right-aligned question rows (options 1-4 RTL), red error markings (wrong),
    and hollow unanswered circle markers or empty bubble rows (unanswered).
    Never stores image files or accesses the database.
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

    # 1. Red error marks mask (dual HSV red band)
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    lower_red = cv2.inRange(hsv, np.array([0, 65, 50], dtype=np.uint8), np.array([12, 255, 255], dtype=np.uint8))
    upper_red = cv2.inRange(hsv, np.array([165, 65, 50], dtype=np.uint8), np.array([180, 255, 255], dtype=np.uint8))
    red_mask = cv2.bitwise_or(lower_red, upper_red)
    kernel = np.ones((3, 3), dtype=np.uint8)
    red_mask = cv2.morphologyEx(red_mask, cv2.MORPH_CLOSE, kernel)

    # 2. Clean grayscale structural & dark-ink masks (neutralize red marks so red ink
    # doesn't masquerade as a dark filled choice or hollow black unanswered circle)
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    gray_clean = gray.copy()
    gray_clean[red_mask > 0] = 245

    struct_bin = cv2.adaptiveThreshold(
        gray_clean,
        255,
        cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY_INV,
        25,
        12,
    )
    solid_dark_mask = ((gray_clean < 135).astype(np.uint8)) * 255

    # 3. Extract option cells -> row clusters -> RTL columns
    cells = _extract_option_cells(struct_bin, img_w=img_w, img_h=img_h)
    rows = _group_cells_into_rows(cells)
    columns = _cluster_rows_into_rtl_columns(rows)

    if not columns:
        raise AnswerSheetParseError(translate("ea_parse_err_no_grid", locale=locale))

    # Precompute column right boundaries so right-aligned number zones stay isolated per column
    col_means = [float(np.mean([r.opts_cx for r in col])) for col in columns]
    col_opts_max_x = [max(r.opts_x2 for r in col) for col in columns]
    col_opts_min_x = [min(r.opts_x1 for r in col) for col in columns]

    wrong_questions: List[int] = []
    unanswered_questions: List[int] = []
    q_num = start_question_number

    for col_idx, col_rows in enumerate(columns):
        # In RTL order: col_idx == 0 is rightmost; col_idx - 1 sits to its right
        if col_idx == 0:
            right_limit = img_w
        else:
            # Stop strictly before the neighboring column's option cluster on the right
            right_limit = max(col_opts_max_x[col_idx] + 10, col_opts_min_x[col_idx - 1] - 4)
        _ = col_means[col_idx]

        for row in col_rows:
            pad_y = max(3, int(row.h * 0.22))
            pad_x = max(4, int(row.h * 0.22))
            y1 = max(0, row.y1 - pad_y)
            y2 = min(img_h, row.y2 + pad_y)
            x1 = max(0, row.opts_x1 - pad_x)
            num_zone_max = min(right_limit, row.opts_x2 + max(24, int(row.h * 2.8)))

            row_red_roi = red_mask[y1:y2, x1:num_zone_max]
            red_pixels = int(np.count_nonzero(row_red_roi))
            min_red_pixels = max(20, int(0.01 * max(1, row_red_roi.size)))

            if red_pixels >= min_red_pixels:
                wrong_questions.append(q_num)
            else:
                filled_count = _count_filled_options(row.cells, solid_dark_mask)
                num_x1 = min(num_zone_max, max(0, row.opts_x2 - 4))
                has_circle = _has_hollow_circle_marker(
                    struct_bin[y1:y2, num_x1:num_zone_max],
                    solid_dark_mask[y1:y2, num_x1:num_zone_max],
                    row_h=row.h,
                )
                if filled_count == 0 or has_circle:
                    unanswered_questions.append(q_num)

            q_num += 1

    total_rows_scanned = q_num - start_question_number
    warnings: List[str] = []
    if total_rows_scanned < 3:
        warnings.append(translate("ea_parse_warn_few_rows", locale=locale))

    return {
        "wrong_questions": wrong_questions,
        "unanswered_questions": unanswered_questions,
        "detected_columns": len(columns),
        "total_rows_scanned": total_rows_scanned,
        "start_question_number": start_question_number,
        "warnings": warnings,
    }

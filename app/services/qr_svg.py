"""Minimal pure-Python ISO/IEC 18004 QR Code SVG generator (Byte mode, ECC Level L, Versions 1-10)."""

from typing import List, Optional, Tuple

# (version, total_data_codewords, ec_per_block, group1_blocks, group1_data, group2_blocks, group2_data)
_VERSION_L_SPECS: List[Tuple[int, int, int, int, int, int, int]] = [
    (1, 19, 7, 1, 19, 0, 0),
    (2, 34, 10, 1, 34, 0, 0),
    (3, 55, 15, 1, 55, 0, 0),
    (4, 80, 20, 1, 80, 0, 0),
    (5, 108, 26, 1, 108, 0, 0),
    (6, 136, 18, 2, 68, 0, 0),
    (7, 156, 20, 2, 78, 0, 0),
    (8, 194, 24, 2, 97, 0, 0),
    (9, 232, 30, 2, 116, 0, 0),
    (10, 274, 18, 2, 68, 2, 69),
]

_ALIGNMENT_POSITIONS: dict[int, List[int]] = {
    1: [],
    2: [6, 18],
    3: [6, 22],
    4: [6, 26],
    5: [6, 30],
    6: [6, 34],
    7: [6, 22, 38],
    8: [6, 24, 42],
    9: [6, 26, 46],
    10: [6, 28, 50],
}

_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator_poly(degree: int) -> List[int]:
    poly = [1]
    for i in range(degree):
        root = _GF_EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, coeff in enumerate(poly):
            nxt[j] ^= coeff
            nxt[j + 1] ^= _gf_mul(coeff, root)
        poly = nxt
    return poly


def _rs_remainder(data: List[int], ec_len: int) -> List[int]:
    gen = _rs_generator_poly(ec_len)
    rem = list(data) + [0] * ec_len
    for i in range(len(data)):
        factor = rem[i]
        if factor != 0:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], factor)
    return rem[len(data) :]


def _select_version(byte_len: int) -> Tuple[int, int, int, int, int, int, int]:
    for spec in _VERSION_L_SPECS:
        ver, total_data, *_ = spec
        count_bits = 8 if ver <= 9 else 16
        needed_bits = 4 + count_bits + (byte_len * 8)
        if needed_bits <= total_data * 8:
            return spec
    raise ValueError("Payload too long for QR Version 1-10")


def _encode_codewords(payload: bytes, spec: Tuple[int, int, int, int, int, int, int]) -> List[int]:
    ver, total_data, ec_per_block, g1_cnt, g1_len, g2_cnt, g2_len = spec
    bits: List[int] = []

    def push_bits(val: int, length: int) -> None:
        for shift in range(length - 1, -1, -1):
            bits.append((val >> shift) & 1)

    push_bits(0b0100, 4)  # Byte mode
    push_bits(len(payload), 8 if ver <= 9 else 16)
    for b in payload:
        push_bits(b, 8)

    max_bits = total_data * 8
    term_len = min(4, max_bits - len(bits))
    push_bits(0, term_len)
    while len(bits) % 8 != 0:
        bits.append(0)

    data_cw = [0] * (len(bits) // 8)
    for idx, bit in enumerate(bits):
        data_cw[idx // 8] = (data_cw[idx // 8] << 1) | bit

    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(data_cw) < total_data:
        data_cw.append(pad_bytes[pad_idx % 2])
        pad_idx += 1

    data_blocks: List[List[int]] = []
    ec_blocks: List[List[int]] = []
    offset = 0
    for _ in range(g1_cnt):
        blk = data_cw[offset : offset + g1_len]
        offset += g1_len
        data_blocks.append(blk)
        ec_blocks.append(_rs_remainder(blk, ec_per_block))
    for _ in range(g2_cnt):
        blk = data_cw[offset : offset + g2_len]
        offset += g2_len
        data_blocks.append(blk)
        ec_blocks.append(_rs_remainder(blk, ec_per_block))

    interleaved: List[int] = []
    max_data_len = max(len(b) for b in data_blocks)
    for i in range(max_data_len):
        for blk in data_blocks:
            if i < len(blk):
                interleaved.append(blk[i])
    for i in range(ec_per_block):
        for ec in ec_blocks:
            interleaved.append(ec[i])
    return interleaved


def _build_base_matrix(version: int) -> Tuple[List[List[Optional[bool]]], List[List[bool]]]:
    size = 21 + 4 * (version - 1)
    mat: List[List[Optional[bool]]] = [[None] * size for _ in range(size)]
    func: List[List[bool]] = [[False] * size for _ in range(size)]

    def set_fn(r: int, c: int, val: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            mat[r][c] = val
            func[r][c] = True

    def place_finder(top: int, left: int) -> None:
        for r in range(-1, 8):
            for c in range(-1, 8):
                rr, cc = top + r, left + c
                if not (0 <= rr < size and 0 <= cc < size):
                    continue
                if r in (-1, 7) or c in (-1, 7):
                    set_fn(rr, cc, False)
                elif r in (0, 6) or c in (0, 6) or (2 <= r <= 4 and 2 <= c <= 4):
                    set_fn(rr, cc, True)
                else:
                    set_fn(rr, cc, False)

    place_finder(0, 0)
    place_finder(0, size - 7)
    place_finder(size - 7, 0)

    # Alignment patterns (placed before timing patterns so timing-row centers like (6, 22) are not skipped)
    centers = _ALIGNMENT_POSITIONS[version]
    for r_c in centers:
        for c_c in centers:
            if mat[r_c][c_c] is not None:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    val = abs(dr) == 2 or abs(dc) == 2 or (dr == 0 and dc == 0)
                    set_fn(r_c + dr, c_c + dc, val)

    # Timing patterns
    for i in range(8, size - 8):
        bit = i % 2 == 0
        if not func[6][i]:
            set_fn(6, i, bit)
        if not func[i][6]:
            set_fn(i, 6, bit)

    # Dark module
    set_fn(4 * version + 9, 8, True)

    # Reserve format info modules
    for i in range(9):
        if i != 6:
            func[8][i] = True
            func[i][8] = True
    for i in range(8):
        func[8][size - 1 - i] = True
        if i < 7:
            func[size - 1 - i][8] = True

    # Version info for v >= 7
    if version >= 7:
        v_bits = version << 12
        rem = v_bits
        for i in range(17, 11, -1):
            if (rem >> i) & 1:
                rem ^= 0x1F25 << (i - 12)
        ver_code = v_bits | rem
        for i in range(18):
            bit = bool((ver_code >> i) & 1)
            r = i // 3
            c = size - 11 + (i % 3)
            set_fn(r, c, bit)
            set_fn(c, r, bit)

    return mat, func


def _place_data(mat: List[List[Optional[bool]]], func: List[List[bool]], codewords: List[int]) -> None:
    size = len(mat)
    bits: List[bool] = []
    for cw in codewords:
        for shift in range(7, -1, -1):
            bits.append(bool((cw >> shift) & 1))

    bit_idx = 0
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        row_range = range(size - 1, -1, -1) if upward else range(size)
        for row in row_range:
            for dc in (0, -1):
                c = col + dc
                if not func[row][c]:
                    mat[row][c] = bits[bit_idx] if bit_idx < len(bits) else False
                    bit_idx += 1
        upward = not upward
        col -= 2


def _mask_fn(mask_id: int, r: int, c: int) -> bool:
    if mask_id == 0:
        return (r + c) % 2 == 0
    if mask_id == 1:
        return r % 2 == 0
    if mask_id == 2:
        return c % 3 == 0
    if mask_id == 3:
        return (r + c) % 3 == 0
    if mask_id == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask_id == 5:
        return ((r * c) % 2) + ((r * c) % 3) == 0
    if mask_id == 6:
        return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0


def _apply_format_info(grid: List[List[bool]], mask_id: int) -> None:
    size = len(grid)
    # ECC Level L (01) + 3-bit mask_id -> 5-bit data, BCH(15,5), masked with 0x5412.
    # MSB is bit 14, LSB is bit 0 (ISO/IEC 18004 Section 7.9).
    data = (0b01 << 3) | mask_id
    rem = data << 10
    for i in range(14, 9, -1):
        if (rem >> i) & 1:
            rem ^= 0x537 << (i - 10)
    fmt = ((data << 10) | rem) ^ 0x5412

    def b(bit_pos: int) -> bool:
        return bool((fmt >> bit_pos) & 1)

    # Copy 1 (top-left around finder): bit 14 at (8, 0) .. bit 0 at (0, 8)
    for i in range(6):
        grid[8][i] = b(14 - i)
        grid[i][8] = b(i)
    grid[8][7] = b(8)
    grid[8][8] = b(7)
    grid[7][8] = b(6)

    # Copy 2 (bottom-left vertical bits 14..8, top-right horizontal bits 7..0)
    for i in range(7):
        grid[size - 1 - i][8] = b(14 - i)
    for i in range(8):
        grid[8][size - 8 + i] = b(7 - i)


def _penalty_score(grid: List[List[bool]]) -> int:
    size = len(grid)
    score = 0

    # N1: 5+ consecutive same-color modules in row or column
    for r in range(size):
        run = 1
        for c in range(1, size):
            if grid[r][c] == grid[r][c - 1]:
                run += 1
            else:
                if run >= 5:
                    score += 3 + (run - 5)
                run = 1
        if run >= 5:
            score += 3 + (run - 5)

    for c in range(size):
        run = 1
        for r in range(1, size):
            if grid[r][c] == grid[r - 1][c]:
                run += 1
            else:
                if run >= 5:
                    score += 3 + (run - 5)
                run = 1
        if run >= 5:
            score += 3 + (run - 5)

    # N2: 2x2 same-color blocks
    for r in range(size - 1):
        for c in range(size - 1):
            v = grid[r][c]
            if grid[r][c + 1] == v and grid[r + 1][c] == v and grid[r + 1][c + 1] == v:
                score += 3

    # N3: finder-like 1:1:3:1:1 patterns
    pat1 = (True, False, True, True, True, False, True, False, False, False, False)
    pat2 = (False, False, False, False, True, False, True, True, True, False, True)
    for r in range(size):
        for c in range(size - 10):
            seg = tuple(grid[r][c + k] for k in range(11))
            if seg == pat1 or seg == pat2:
                score += 40
    for c in range(size):
        for r in range(size - 10):
            seg = tuple(grid[r + k][c] for k in range(11))
            if seg == pat1 or seg == pat2:
                score += 40

    # N4: dark ratio balance
    dark = sum(1 for row in grid for cell in row if cell)
    pct = (dark * 100) / (size * size)
    score += int(abs(pct - 50) // 5) * 10
    return score


def generate_qr_matrix(text: str) -> List[List[bool]]:
    """Encode `text` into a QR Code boolean matrix (True = dark module)."""
    payload = text.encode("utf-8")
    spec = _select_version(len(payload))
    version = spec[0]
    codewords = _encode_codewords(payload, spec)
    base, func = _build_base_matrix(version)
    _place_data(base, func, codewords)

    size = len(base)
    best_grid: Optional[List[List[bool]]] = None
    best_score = 10**9

    for mask_id in range(8):
        grid: List[List[bool]] = [[False] * size for _ in range(size)]
        for r in range(size):
            for c in range(size):
                val = bool(base[r][c])
                if not func[r][c] and _mask_fn(mask_id, r, c):
                    val = not val
                grid[r][c] = val
        _apply_format_info(grid, mask_id)
        sc = _penalty_score(grid)
        if sc < best_score:
            best_score = sc
            best_grid = grid

    assert best_grid is not None
    return best_grid


def render_qr_svg(text: str, *, border: int = 3) -> str:
    """Render `text` as a compact, crisp inline SVG QR code with white quiet zone."""
    matrix = generate_qr_matrix(text)
    size = len(matrix)
    total = size + (border * 2)
    paths: List[str] = []
    for r, row in enumerate(matrix):
        c = 0
        while c < size:
            if row[c]:
                start = c
                while c < size and row[c]:
                    c += 1
                width = c - start
                paths.append(f"M{start + border},{r + border}h{width}v1h-{width}z")
            else:
                c += 1
    d = "".join(paths)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'width="192" height="192" '
        f'class="w-48 h-48 rounded-xl border border-slate-200 shadow-xs block shrink-0" '
        f'role="img" aria-label="2FA QR Code" shape-rendering="crispEdges">'
        f'<rect width="{total}" height="{total}" fill="#ffffff"/>'
        f'<path d="{d}" fill="#000000"/>'
        f"</svg>"
    )

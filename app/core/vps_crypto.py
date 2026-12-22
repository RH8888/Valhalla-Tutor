"""Pure-Python RFC 8032 Ed25519 signing, verification, and canonical approval envelopes.

Zero external dependencies: relies solely on Python stdlib (`hashlib`, `hmac`,
`json`, `secrets`, and arbitrary-precision integers).

Key encoding:
    - Private key: ``ed25519:<64 lowercase hex chars>`` (32-byte seed)
    - Public key:  ``ed25519:<64 lowercase hex chars>`` (32-byte compressed point)
    - Signature:   ``<128 lowercase hex chars>`` (64-byte RFC 8032 signature)
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from typing import Any, Dict, Optional, Tuple

KEY_PREFIX = "ed25519:"
_REQUEST_CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"

# ---------------------------------------------------------------------------
# RFC 8032 Ed25519 Curve Parameters
# ---------------------------------------------------------------------------

_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_I = pow(2, (_P - 1) // 4, _P)  # sqrt(-1) mod p

_Point = Tuple[int, int, int, int]  # Extended Twisted Edwards coordinates (X, Y, Z, T)


def _modp_inv(x: int) -> int:
    return pow(x % _P, _P - 2, _P)


def _recover_x(y: int, sign: int) -> Optional[int]:
    if y >= _P:
        return None
    x2 = ((y * y - 1) * _modp_inv(_D * y * y + 1)) % _P
    if x2 == 0:
        return 0 if sign == 0 else None
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = (x * _I) % _P
    if (x * x - x2) % _P != 0:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


_GY = (4 * _modp_inv(5)) % _P
_GX = _recover_x(_GY, 0)
assert _GX is not None
_G: _Point = (_GX, _GY, 1, (_GX * _GY) % _P)
_NEUTRAL: _Point = (0, 1, 1, 0)


def _point_add(p: _Point, q: _Point) -> _Point:
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = ((y1 - x1) * (y2 - x2)) % _P
    b = ((y1 + x1) * (y2 + x2)) % _P
    c = (2 * _D * t1 * t2) % _P
    d = (2 * z1 * z2) % _P
    e = (b - a) % _P
    f = (d - c) % _P
    g = (d + c) % _P
    h = (b + a) % _P
    return ((e * f) % _P, (g * h) % _P, (f * g) % _P, (e * h) % _P)


def _point_mul(s: int, p: _Point) -> _Point:
    res = _NEUTRAL
    cur = p
    k = s
    while k > 0:
        if k & 1:
            res = _point_add(res, cur)
        cur = _point_add(cur, cur)
        k >>= 1
    return res


def _point_equal(p: _Point, q: _Point) -> bool:
    # Check X1*Z2 == X2*Z1 and Y1*Z2 == Y2*Z1 (mod p)
    return ((p[0] * q[2] - q[0] * p[2]) % _P == 0) and ((p[1] * q[2] - q[1] * p[2]) % _P == 0)


def _point_compress(p: _Point) -> bytes:
    zinv = _modp_inv(p[2])
    x = (p[0] * zinv) % _P
    y = (p[1] * zinv) % _P
    return int.to_bytes(y | ((x & 1) << 255), 32, "little")


def _point_decompress(data: bytes) -> Optional[_Point]:
    if len(data) != 32:
        return None
    y = int.from_bytes(data, "little")
    sign = (y >> 255) & 1
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, (x * y) % _P)


def _secret_expand(seed: bytes) -> Tuple[int, bytes]:
    if len(seed) != 32:
        raise ValueError("Ed25519 private seed must be exactly 32 bytes.")
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a, h[32:]


def _decode_prefixed_hex(key: str, *, expected_bytes: int = 32) -> bytes:
    raw = (key or "").strip()
    if raw.startswith(KEY_PREFIX):
        raw = raw[len(KEY_PREFIX):]
    if len(raw) != expected_bytes * 2:
        raise ValueError(f"Expected {expected_bytes * 2} hex characters.")
    data = bytes.fromhex(raw)
    if len(data) != expected_bytes:
        raise ValueError(f"Expected {expected_bytes} raw bytes.")
    return data


# ---------------------------------------------------------------------------
# Public Keypair, Sign & Verify API
# ---------------------------------------------------------------------------

def generate_ed25519_keypair() -> Tuple[str, str]:
    """Generate a fresh RFC 8032 Ed25519 keypair as ``(private_key, public_key)``."""
    seed = secrets.token_bytes(32)
    priv = KEY_PREFIX + seed.hex()
    pub = derive_ed25519_public_key(priv)
    return priv, pub


def derive_ed25519_public_key(private_key: str) -> str:
    """Derive the compressed Ed25519 public key from a 32-byte private seed."""
    seed = _decode_prefixed_hex(private_key, expected_bytes=32)
    a, _ = _secret_expand(seed)
    pub_bytes = _point_compress(_point_mul(a, _G))
    return KEY_PREFIX + pub_bytes.hex()


def sign_ed25519(private_key: str, message: bytes) -> str:
    """Sign ``message`` with ``private_key`` and return a 128-char lowercase hex signature."""
    seed = _decode_prefixed_hex(private_key, expected_bytes=32)
    a, prefix = _secret_expand(seed)
    pub_bytes = _point_compress(_point_mul(a, _G))

    r_hash = hashlib.sha512(prefix + message).digest()
    r = int.from_bytes(r_hash, "little") % _L
    big_r = _point_compress(_point_mul(r, _G))

    k_hash = hashlib.sha512(big_r + pub_bytes + message).digest()
    k = int.from_bytes(k_hash, "little") % _L
    s = (r + k * a) % _L
    return (big_r + int.to_bytes(s, 32, "little")).hex()


def verify_ed25519(public_key: str, message: bytes, signature_hex: str) -> bool:
    """Verify an RFC 8032 Ed25519 signature strictly (canonical ``s < L``, valid curve points)."""
    try:
        pub_bytes = _decode_prefixed_hex(public_key, expected_bytes=32)
        sig_clean = (signature_hex or "").strip()
        if len(sig_clean) != 128:
            return False
        sig_bytes = bytes.fromhex(sig_clean)
        if len(sig_bytes) != 64:
            return False

        big_a = _point_decompress(pub_bytes)
        if big_a is None:
            return False
        r_bytes = sig_bytes[:32]
        big_r = _point_decompress(r_bytes)
        if big_r is None:
            return False
        s = int.from_bytes(sig_bytes[32:], "little")
        if s < 0 or s >= _L:
            return False

        k_hash = hashlib.sha512(r_bytes + pub_bytes + message).digest()
        k = int.from_bytes(k_hash, "little") % _L
        lhs = _point_mul(s, _G)
        rhs = _point_add(big_r, _point_mul(k, big_a))
        return hmac.compare_digest(_point_compress(lhs), _point_compress(rhs))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Canonical Approval Envelopes
# ---------------------------------------------------------------------------

def canonical_json(payload: Dict[str, Any]) -> str:
    """Serialize a dictionary canonically for deterministic SHA-256 hashing."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_payload_sha256(operation_type: str, payload: Dict[str, Any]) -> str:
    """Compute SHA-256 hex digest binding ``operation_type`` to ``canonical_json(payload)``."""
    material = f"v1|{operation_type}|{canonical_json(payload)}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def build_approval_signing_message(
    *,
    request_id: str,
    operation_type: str,
    payload_sha256: str,
    nonce: str,
    expires_at_epoch: int,
    decision: str = "approve",
) -> bytes:
    """Build the canonical byte message signed on the VPS host."""
    clean_decision = (decision or "").strip().lower()
    if clean_decision not in ("approve", "reject"):
        raise ValueError(f"Unsupported VPS approval decision: {decision!r}")
    return (
        f"valhalla-vps-approval:v1:{clean_decision}:{request_id}:{operation_type}:"
        f"{payload_sha256}:{nonce}:{int(expires_at_epoch)}"
    ).encode("utf-8")


def generate_request_code() -> str:
    """Generate a human-friendly unambiguous request code like ``VHA-7K9P-3M2Q``."""
    chars = [secrets.choice(_REQUEST_CODE_ALPHABET) for _ in range(8)]
    return f"VHA-{''.join(chars[:4])}-{''.join(chars[4:])}"


def generate_nonce() -> str:
    """Generate a 256-bit hex nonce for single-use approval binding."""
    return secrets.token_hex(32)

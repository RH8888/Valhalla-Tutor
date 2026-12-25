import base64
import hashlib
import hmac
import json
import secrets
import struct
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from fastapi import Request, Response, status
from fastapi.responses import RedirectResponse
from markupsafe import Markup
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.crypto import decrypt_secret, encrypt_secret
from app.core.rate_limit import two_factor_account_limiter
from app.models.user import User

TOTP_ISSUER = "Valhalla Tutor"
TOTP_STEP_SECONDS = 30
TOTP_DIGITS = 6
TOTP_WINDOW = 1
RECOVERY_CODE_COUNT = 8
PENDING_2FA_COOKIE_NAME = "valhalla_2fa_pending"
PENDING_2FA_TTL_SECONDS = 300
RECOVERY_FLASH_COOKIE_NAME = "valhalla_2fa_codes"

_RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_DIGIT_TRANSLATION = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def generate_totp_secret() -> str:
    """Generate a 160-bit Base32 TOTP secret without padding."""
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _decode_base32_secret(secret: str) -> bytes:
    normalized = secret.strip().replace(" ", "").upper()
    pad_len = (-len(normalized)) % 8
    return base64.b32decode(normalized + ("=" * pad_len), casefold=True)


def compute_totp_code(
    secret: str,
    *,
    for_time: Optional[int] = None,
    step: int = TOTP_STEP_SECONDS,
    digits: int = TOTP_DIGITS,
) -> str:
    """Compute a standard RFC 6238 HMAC-SHA1 TOTP code."""
    ts = int(time.time()) if for_time is None else int(for_time)
    counter = ts // step
    key = _decode_base32_secret(secret)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (
        ((digest[offset] & 0x7F) << 24)
        | ((digest[offset + 1] & 0xFF) << 16)
        | ((digest[offset + 2] & 0xFF) << 8)
        | (digest[offset + 3] & 0xFF)
    )
    return str(code_int % (10**digits)).zfill(digits)


def verify_totp_code(
    secret: str,
    code: Optional[str],
    *,
    window: int = TOTP_WINDOW,
    for_time: Optional[int] = None,
) -> bool:
    """Verify a 6-digit TOTP code allowing ±window time steps."""
    if not secret or not code:
        return False
    cleaned = code.translate(_DIGIT_TRANSLATION).strip().replace(" ", "").replace("-", "")
    if len(cleaned) != TOTP_DIGITS or not cleaned.isdigit() or not cleaned.isascii():
        return False

    ts = int(time.time()) if for_time is None else int(for_time)
    try:
        for delta in range(-window, window + 1):
            candidate = compute_totp_code(secret, for_time=ts + (delta * TOTP_STEP_SECONDS))
            if hmac.compare_digest(candidate, cleaned):
                return True
    except Exception:
        return False
    return False


def build_otpauth_uri(secret: str, username: str, issuer: str = TOTP_ISSUER) -> str:
    """Build an otpauth://totp/... URI compatible with standard authenticator apps."""
    label = quote(f"{issuer}:{username}", safe=":")
    q_issuer = quote(issuer, safe="")
    return (
        f"otpauth://totp/{label}"
        f"?secret={secret}&issuer={q_issuer}&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_STEP_SECONDS}"
    )


def format_secret_for_display(secret: str) -> str:
    """Group Base32 secret into 4-character chunks for manual entry."""
    cleaned = secret.strip().upper()
    return " ".join(cleaned[i : i + 4] for i in range(0, len(cleaned), 4))


def generate_recovery_codes(count: int = RECOVERY_CODE_COUNT) -> List[str]:
    """Generate `count` readable one-time recovery codes (XXXX-XXXX)."""
    codes: List[str] = []
    for _ in range(count):
        part1 = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(4))
        part2 = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(4))
        codes.append(f"{part1}-{part2}")
    return codes


def _normalize_recovery_code(code: str) -> str:
    return "".join(ch for ch in code.strip().upper() if ch.isalnum())


def hash_recovery_code(code: str) -> str:
    """Hash a normalized recovery code with SHA-256."""
    normalized = _normalize_recovery_code(code)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _load_recovery_hashes(user: User) -> List[str]:
    raw = user.totp_recovery_codes_hash
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(x) for x in parsed if isinstance(x, str)]
    except Exception:
        pass
    return []


def get_remaining_recovery_code_count(user: User) -> int:
    return len(_load_recovery_hashes(user))


def get_pending_two_factor_secret(user: User) -> Optional[str]:
    if not user.totp_pending_secret_encrypted:
        return None
    try:
        secret = decrypt_secret(user.totp_pending_secret_encrypted)
        return secret or None
    except Exception:
        return None


def get_active_two_factor_secret(user: User) -> Optional[str]:
    if not user.totp_enabled or not user.totp_secret_encrypted:
        return None
    try:
        secret = decrypt_secret(user.totp_secret_encrypted)
        return secret or None
    except Exception:
        return None


def start_two_factor_setup(db: Session, user: User) -> str:
    """Generate and persist a pending encrypted TOTP secret for `user`."""
    secret = generate_totp_secret()
    user.totp_pending_secret_encrypted = encrypt_secret(secret)
    db.commit()
    db.refresh(user)
    return secret


def cancel_two_factor_setup(db: Session, user: User) -> None:
    """Discard any unconfirmed pending TOTP secret."""
    if user.totp_pending_secret_encrypted is not None:
        user.totp_pending_secret_encrypted = None
        db.commit()
        db.refresh(user)


def confirm_two_factor_setup(
    db: Session,
    user: User,
    code: str,
    *,
    for_time: Optional[int] = None,
) -> Optional[List[str]]:
    """Verify `code` against the pending secret, activate 2FA, and return recovery codes."""
    pending_secret = get_pending_two_factor_secret(user)
    if not pending_secret:
        return None
    if not verify_totp_code(pending_secret, code, for_time=for_time):
        return None

    recovery_codes = generate_recovery_codes()
    user.totp_secret_encrypted = encrypt_secret(pending_secret)
    user.totp_pending_secret_encrypted = None
    user.totp_enabled = True
    user.totp_recovery_codes_hash = json.dumps([hash_recovery_code(c) for c in recovery_codes])
    db.commit()
    db.refresh(user)
    return recovery_codes


def verify_user_two_factor_code(
    db: Session,
    user: User,
    code: Optional[str],
    *,
    for_time: Optional[int] = None,
) -> bool:
    """Verify either an active TOTP code or a single-use recovery code (consuming it)."""
    if not user.totp_enabled or not code:
        return False

    secret = get_active_two_factor_secret(user)
    if secret and verify_totp_code(secret, code, for_time=for_time):
        return True

    hashes = _load_recovery_hashes(user)
    if not hashes:
        return False

    normalized = _normalize_recovery_code(code)
    if len(normalized) < 6:
        return False
    candidate_hash = hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    matched_idx: Optional[int] = None
    for idx, stored in enumerate(hashes):
        if hmac.compare_digest(stored, candidate_hash):
            matched_idx = idx
            break

    if matched_idx is None:
        return False

    remaining = [h for i, h in enumerate(hashes) if i != matched_idx]
    user.totp_recovery_codes_hash = json.dumps(remaining)
    db.commit()
    db.refresh(user)
    return True


def regenerate_recovery_codes(
    db: Session,
    user: User,
    code: str,
    *,
    for_time: Optional[int] = None,
) -> Optional[List[str]]:
    """Regenerate recovery codes after verifying a current TOTP code."""
    secret = get_active_two_factor_secret(user)
    if not secret or not verify_totp_code(secret, code, for_time=for_time):
        return None
    recovery_codes = generate_recovery_codes()
    user.totp_recovery_codes_hash = json.dumps([hash_recovery_code(c) for c in recovery_codes])
    db.commit()
    db.refresh(user)
    return recovery_codes


def disable_two_factor(
    db: Session,
    user: User,
    code: str,
    *,
    for_time: Optional[int] = None,
) -> bool:
    """Disable 2FA for `user` after verifying a TOTP or recovery code."""
    if not verify_user_two_factor_code(db, user, code, for_time=for_time):
        return False
    user.totp_enabled = False
    user.totp_secret_encrypted = None
    user.totp_pending_secret_encrypted = None
    user.totp_recovery_codes_hash = None
    db.commit()
    db.refresh(user)
    return True


def reset_user_two_factor(db: Session, user: User) -> bool:
    """Admin/Tutor reset: clear all 2FA state for `user` without needing a TOTP code."""
    had_any = bool(
        user.totp_enabled
        or user.totp_secret_encrypted
        or user.totp_pending_secret_encrypted
        or user.totp_recovery_codes_hash
    )
    user.totp_enabled = False
    user.totp_secret_encrypted = None
    user.totp_pending_secret_encrypted = None
    user.totp_recovery_codes_hash = None
    db.commit()
    db.refresh(user)
    two_factor_account_limiter.clear_key(f"user:{user.id}")
    return had_any


def get_two_factor_context(
    user: User,
    *,
    new_recovery_codes: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Build template context for rendering `partials/two_factor_card.html`."""
    pending_secret = None if user.totp_enabled else get_pending_two_factor_secret(user)
    from app.services.branding_service import get_brand_app_name
    _totp_issuer = get_brand_app_name("en") or TOTP_ISSUER
    pending_uri = build_otpauth_uri(pending_secret, user.username, issuer=_totp_issuer) if pending_secret else None
    pending_qr_svg = None
    if pending_uri:
        try:
            from app.services.qr_svg import render_qr_svg

            pending_qr_svg = Markup(render_qr_svg(pending_uri, border=4))
        except Exception:
            pending_qr_svg = None
    return {
        "totp_enabled": bool(user.totp_enabled),
        "pending_secret": pending_secret,
        "pending_secret_formatted": format_secret_for_display(pending_secret) if pending_secret else None,
        "pending_otpauth_uri": pending_uri,
        "pending_qr_svg": pending_qr_svg,
        "recovery_codes_remaining": get_remaining_recovery_code_count(user) if user.totp_enabled else 0,
        "new_recovery_codes": new_recovery_codes or [],
    }


def _sign_pending_payload(payload_b64: str) -> str:
    key = hashlib.sha256(f"valhalla-2fa-pending:{settings.SECRET_KEY}".encode("utf-8")).digest()
    return hmac.new(key, payload_b64.encode("ascii"), hashlib.sha256).hexdigest()


def create_pending_2fa_token(
    user_id: uuid.UUID,
    remember_me: bool,
    *,
    now: Optional[int] = None,
) -> str:
    """Create a short-lived HMAC-signed pending-2FA token for the login challenge step."""
    ts = int(time.time()) if now is None else int(now)
    payload = {
        "uid": str(user_id),
        "rem": bool(remember_me),
        "exp": ts + PENDING_2FA_TTL_SECONDS,
        "nonce": secrets.token_hex(8),
    }
    raw_json = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(raw_json).decode("ascii").rstrip("=")
    sig = _sign_pending_payload(payload_b64)
    return f"{payload_b64}.{sig}"


def verify_pending_2fa_challenge(
    token: Optional[str],
    *,
    now: Optional[int] = None,
) -> Optional[Tuple[uuid.UUID, bool, str]]:
    """Verify pending-2FA token signature & expiry. Returns (user_id, remember_me, challenge_nonce) or None."""
    if not token or "." not in token:
        return None
    try:
        payload_b64, sig = token.split(".", 1)
        expected_sig = _sign_pending_payload(payload_b64)
        if not hmac.compare_digest(sig, expected_sig):
            return None
        pad_len = (-len(payload_b64)) % 4
        raw = base64.urlsafe_b64decode(payload_b64 + ("=" * pad_len))
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            return None
        exp = int(data.get("exp", 0))
        ts = int(time.time()) if now is None else int(now)
        if ts > exp:
            return None
        uid = uuid.UUID(str(data.get("uid")))
        rem = bool(data.get("rem", True))
        nonce = data.get("nonce")
        if not isinstance(nonce, str) or not nonce.strip():
            return None
        return uid, rem, nonce.strip()
    except Exception:
        return None


def verify_pending_2fa_token(
    token: Optional[str],
    *,
    now: Optional[int] = None,
) -> Optional[Tuple[uuid.UUID, bool]]:
    """Verify pending-2FA token signature & expiry. Returns (user_id, remember_me) or None."""
    parsed = verify_pending_2fa_challenge(token, now=now)
    if parsed is None:
        return None
    uid, rem, _ = parsed
    return uid, rem


def pop_flash_recovery_codes(request: Request) -> Tuple[List[str], bool]:
    """Read encrypted one-time recovery codes flash cookie. Returns (codes, should_clear_cookie)."""
    raw = request.cookies.get(RECOVERY_FLASH_COOKIE_NAME)
    if not raw:
        return [], False
    try:
        decrypted = decrypt_secret(raw)
        parsed = json.loads(decrypted)
        if isinstance(parsed, list):
            return [str(c) for c in parsed], True
    except Exception:
        pass
    return [], True


def _set_flash_recovery_codes(resp: Response, codes: List[str]) -> None:
    resp.set_cookie(
        key=RECOVERY_FLASH_COOKIE_NAME,
        value=encrypt_secret(json.dumps(codes)),
        max_age=60,
        httponly=True,
        samesite="lax",
        secure=True,
        path="/",
    )


def clear_flash_recovery_codes(resp: Response) -> None:
    resp.delete_cookie(key=RECOVERY_FLASH_COOKIE_NAME, path="/", httponly=True, samesite="lax", secure=True)


def handle_2fa_setup_redirect(db: Session, user: User, redirect_base: str) -> RedirectResponse:
    start_two_factor_setup(db, user)
    return RedirectResponse(
        url=f"{redirect_base}?msg={quote('Scan or enter the setup key in your authenticator app and verify with a 6-digit code.')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


def handle_2fa_cancel_redirect(db: Session, user: User, redirect_base: str) -> RedirectResponse:
    cancel_two_factor_setup(db, user)
    return RedirectResponse(
        url=f"{redirect_base}?msg={quote('Two-factor authentication setup cancelled.')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


def handle_2fa_enable_redirect(db: Session, user: User, code: str, redirect_base: str) -> RedirectResponse:
    codes = confirm_two_factor_setup(db, user, code)
    if codes is None:
        return RedirectResponse(
            url=f"{redirect_base}?err={quote('Invalid 6-digit verification code. Please try again.')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    resp = RedirectResponse(
        url=f"{redirect_base}?msg={quote('Two-factor authentication enabled. Save your recovery codes now.')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )
    _set_flash_recovery_codes(resp, codes)
    return resp


def handle_2fa_regenerate_redirect(db: Session, user: User, code: str, redirect_base: str) -> RedirectResponse:
    codes = regenerate_recovery_codes(db, user, code)
    if codes is None:
        return RedirectResponse(
            url=f"{redirect_base}?err={quote('Invalid 6-digit verification code. Could not regenerate recovery codes.')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    resp = RedirectResponse(
        url=f"{redirect_base}?msg={quote('New recovery codes generated. Previous codes are no longer valid.')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )
    _set_flash_recovery_codes(resp, codes)
    return resp


def handle_2fa_disable_redirect(db: Session, user: User, code: str, redirect_base: str) -> RedirectResponse:
    if not disable_two_factor(db, user, code):
        return RedirectResponse(
            url=f"{redirect_base}?err={quote('Invalid verification or recovery code. Two-factor authentication was not disabled.')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    return RedirectResponse(
        url=f"{redirect_base}?msg={quote('Two-factor authentication disabled.')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )

import logging
from typing import Any, Mapping, Optional, Tuple

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.timezone import now_utc
from app.models.settings import CaptchaSettings
from app.services.telegram_backup_service import (
    decrypt_secret,
    encrypt_secret,
    mask_bot_token,
)

logger = logging.getLogger(__name__)

CAPTCHA_PROVIDERS = ("off", "hcaptcha", "recaptcha")
HCAPTCHA_VERIFY_URL = "https://api.hcaptcha.com/siteverify"
RECAPTCHA_VERIFY_URL = "https://www.google.com/recaptcha/api/siteverify"
CAPTCHA_HTTP_TIMEOUT_SECONDS = 5.0


class CaptchaValidationError(ValueError):
    """Raised when submitted captcha configuration is invalid or incomplete."""


def _fetch_captcha_row(db: Session) -> Optional[CaptchaSettings]:
    return db.execute(
        select(CaptchaSettings).where(CaptchaSettings.id == 1)
    ).scalar_one_or_none()


def get_captcha_settings(db: Session) -> CaptchaSettings:
    """Return the singleton CaptchaSettings row (id=1), creating it with defaults if missing."""
    rec = _fetch_captcha_row(db)
    if rec is not None:
        return rec
    rec = CaptchaSettings(id=1, provider="off", updated_at=now_utc())
    db.add(rec)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = _fetch_captcha_row(db)
        if existing is not None:
            return existing
        raise
    db.refresh(rec)
    return rec


def get_active_login_captcha(db: Session) -> Tuple[str, Optional[str]]:
    """
    Read the active login captcha configuration directly from the database.
    Returns (provider, site_key), where provider is 'off', 'hcaptcha', or 'recaptcha'.
    """
    rec = _fetch_captcha_row(db)
    if rec is None:
        return "off", None
    provider = (rec.provider or "off").strip().lower()
    if provider == "hcaptcha":
        return "hcaptcha", rec.hcaptcha_site_key
    if provider == "recaptcha":
        return "recaptcha", rec.recaptcha_site_key
    return "off", None


def update_captcha_settings(
    db: Session,
    *,
    provider: str,
    hcaptcha_site_key: Optional[str] = None,
    hcaptcha_secret_key: Optional[str] = None,
    clear_hcaptcha_secret: bool = False,
    recaptcha_site_key: Optional[str] = None,
    recaptcha_secret_key: Optional[str] = None,
    clear_recaptcha_secret: bool = False,
) -> CaptchaSettings:
    """Validate and persist captcha provider and encrypted provider keys."""
    clean_provider = (provider or "off").strip().lower()
    if clean_provider not in CAPTCHA_PROVIDERS:
        raise CaptchaValidationError("Invalid captcha provider.")

    rec = get_captcha_settings(db)

    clean_h_site = (hcaptcha_site_key or "").strip() or None
    clean_r_site = (recaptcha_site_key or "").strip() or None

    if clear_hcaptcha_secret:
        next_h_secret_enc = None
        next_h_secret_mask = None
    elif hcaptcha_secret_key is not None and hcaptcha_secret_key.strip():
        clean_h_sec = hcaptcha_secret_key.strip()
        next_h_secret_enc = encrypt_secret(clean_h_sec)
        next_h_secret_mask = mask_bot_token(clean_h_sec)
    else:
        next_h_secret_enc = rec.hcaptcha_secret_key_encrypted
        next_h_secret_mask = rec.hcaptcha_secret_key_mask

    if clear_recaptcha_secret:
        next_r_secret_enc = None
        next_r_secret_mask = None
    elif recaptcha_secret_key is not None and recaptcha_secret_key.strip():
        clean_r_sec = recaptcha_secret_key.strip()
        next_r_secret_enc = encrypt_secret(clean_r_sec)
        next_r_secret_mask = mask_bot_token(clean_r_sec)
    else:
        next_r_secret_enc = rec.recaptcha_secret_key_encrypted
        next_r_secret_mask = rec.recaptcha_secret_key_mask

    if clean_provider == "hcaptcha":
        if not clean_h_site or not next_h_secret_enc:
            raise CaptchaValidationError(
                "hCaptcha requires both a Site Key and a Secret Key."
            )
    elif clean_provider == "recaptcha":
        if not clean_r_site or not next_r_secret_enc:
            raise CaptchaValidationError(
                "Google reCAPTCHA requires both a Site Key and a Secret Key."
            )

    rec.provider = clean_provider
    rec.hcaptcha_site_key = clean_h_site
    rec.hcaptcha_secret_key_encrypted = next_h_secret_enc
    rec.hcaptcha_secret_key_mask = next_h_secret_mask
    rec.recaptcha_site_key = clean_r_site
    rec.recaptcha_secret_key_encrypted = next_r_secret_enc
    rec.recaptcha_secret_key_mask = next_r_secret_mask
    rec.updated_at = now_utc()

    db.commit()
    db.refresh(rec)
    return rec


def disable_captcha(db: Session) -> CaptchaSettings:
    """Emergency helper to set login captcha provider to 'off' while preserving saved keys."""
    rec = get_captcha_settings(db)
    rec.provider = "off"
    rec.updated_at = now_utc()
    db.commit()
    db.refresh(rec)
    return rec


def verify_login_captcha(
    db: Session,
    form_data: Mapping[str, Any],
    remote_ip: Optional[str] = None,
    client: Optional[httpx.Client] = None,
) -> Tuple[bool, Optional[str]]:
    """
    Verify the login form's captcha response against the configured provider.
    Always reads fresh DB state and fails closed on network, HTTP, or decryption errors.
    """
    rec = _fetch_captcha_row(db)
    provider = ((rec.provider if rec else "off") or "off").strip().lower()

    if provider == "off":
        return True, None

    if provider == "hcaptcha":
        token = str(form_data.get("h-captcha-response") or "").strip()
        if not token:
            return False, "missing"
        if not rec or not rec.hcaptcha_site_key or not rec.hcaptcha_secret_key_encrypted:
            logger.warning("Login captcha verification failed: hCaptcha keys are incomplete.")
            return False, "misconfigured"
        try:
            secret = decrypt_secret(rec.hcaptcha_secret_key_encrypted)
        except Exception:
            logger.warning("Login captcha verification failed: unable to decrypt hCaptcha secret key.")
            return False, "decrypt_error"

        verify_url = HCAPTCHA_VERIFY_URL
        payload: dict[str, str] = {
            "secret": secret,
            "response": token,
            "sitekey": rec.hcaptcha_site_key,
        }
    elif provider == "recaptcha":
        token = str(form_data.get("g-recaptcha-response") or "").strip()
        if not token:
            return False, "missing"
        if not rec or not rec.recaptcha_site_key or not rec.recaptcha_secret_key_encrypted:
            logger.warning("Login captcha verification failed: reCAPTCHA keys are incomplete.")
            return False, "misconfigured"
        try:
            secret = decrypt_secret(rec.recaptcha_secret_key_encrypted)
        except Exception:
            logger.warning("Login captcha verification failed: unable to decrypt reCAPTCHA secret key.")
            return False, "decrypt_error"

        verify_url = RECAPTCHA_VERIFY_URL
        payload = {
            "secret": secret,
            "response": token,
        }
    else:
        logger.warning("Login captcha verification failed: unsupported provider configured.")
        return False, "invalid_provider"

    if remote_ip:
        payload["remoteip"] = remote_ip

    own_client = client is None
    http_client = client or httpx.Client(timeout=CAPTCHA_HTTP_TIMEOUT_SECONDS)
    try:
        resp = http_client.post(verify_url, data=payload)
        if resp.status_code != 200:
            logger.warning(
                "Captcha provider '%s' verification returned HTTP %s.",
                provider,
                resp.status_code,
            )
            return False, "http_error"

        data = resp.json()
        if isinstance(data, dict) and data.get("success") is True:
            return True, None

        error_codes = data.get("error-codes") if isinstance(data, dict) else None
        logger.warning(
            "Captcha provider '%s' rejected challenge (error_codes=%s).",
            provider,
            error_codes,
        )
        return False, "failed"
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        logger.warning(
            "Captcha provider '%s' verification error: %s",
            provider,
            type(exc).__name__,
        )
        return False, "error"
    finally:
        if own_client:
            http_client.close()

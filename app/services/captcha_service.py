from dataclasses import dataclass
import logging
import math
from typing import Any, Mapping, Optional, Tuple

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.database import release_db_connection
from app.core.timezone import now_utc
from app.models.settings import CaptchaSettings
from app.services.telegram_backup_service import (
    decrypt_secret,
    encrypt_secret,
    mask_bot_token,
)

logger = logging.getLogger(__name__)

CAPTCHA_PROVIDERS = ("off", "hcaptcha", "recaptcha")
RECAPTCHA_VERSIONS = ("v2", "v3")
HCAPTCHA_VERIFY_URL = "https://api.hcaptcha.com/siteverify"
RECAPTCHA_VERIFY_URL = "https://www.google.com/recaptcha/api/siteverify"
CAPTCHA_HTTP_TIMEOUT_SECONDS = 5.0
DEFAULT_RECAPTCHA_V3_MIN_SCORE = 0.5
RECAPTCHA_V3_EXPECTED_ACTION = "login"


@dataclass(frozen=True)
class ActiveCaptchaConfig:
    provider: str
    site_key: Optional[str]
    recaptcha_version: str = "v2"
    recaptcha_v3_min_score: float = DEFAULT_RECAPTCHA_V3_MIN_SCORE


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
    rec = CaptchaSettings(
        id=1,
        provider="off",
        recaptcha_version="v2",
        recaptcha_v3_min_score=DEFAULT_RECAPTCHA_V3_MIN_SCORE,
        updated_at=now_utc(),
    )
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


def get_active_login_captcha_config(db: Session) -> ActiveCaptchaConfig:
    """Read the active login captcha configuration directly from the database."""
    rec = _fetch_captcha_row(db)
    if rec is None:
        return ActiveCaptchaConfig(provider="off", site_key=None)
    provider = (rec.provider or "off").strip().lower()
    if provider == "hcaptcha":
        return ActiveCaptchaConfig(provider="hcaptcha", site_key=rec.hcaptcha_site_key)
    if provider == "recaptcha":
        version = (rec.recaptcha_version or "v2").strip().lower()
        if version not in RECAPTCHA_VERSIONS:
            version = "v2"
        min_score = (
            float(rec.recaptcha_v3_min_score)
            if rec.recaptcha_v3_min_score is not None
            else DEFAULT_RECAPTCHA_V3_MIN_SCORE
        )
        return ActiveCaptchaConfig(
            provider="recaptcha",
            site_key=rec.recaptcha_site_key,
            recaptcha_version=version,
            recaptcha_v3_min_score=min_score,
        )
    return ActiveCaptchaConfig(provider="off", site_key=None)


def get_active_login_captcha(db: Session) -> Tuple[str, Optional[str]]:
    """Return (provider, site_key) for the active login captcha configuration."""
    cfg = get_active_login_captcha_config(db)
    return cfg.provider, cfg.site_key


def update_captcha_settings(
    db: Session,
    *,
    provider: str,
    hcaptcha_site_key: Optional[str] = None,
    hcaptcha_secret_key: Optional[str] = None,
    clear_hcaptcha_secret: bool = False,
    recaptcha_version: str = "v2",
    recaptcha_v3_min_score: float = DEFAULT_RECAPTCHA_V3_MIN_SCORE,
    recaptcha_site_key: Optional[str] = None,
    recaptcha_secret_key: Optional[str] = None,
    clear_recaptcha_secret: bool = False,
) -> CaptchaSettings:
    """Validate and persist captcha provider, reCAPTCHA version/threshold, and encrypted keys."""
    clean_provider = (provider or "off").strip().lower()
    if clean_provider not in CAPTCHA_PROVIDERS:
        raise CaptchaValidationError("Invalid captcha provider.")

    clean_version = (recaptcha_version or "v2").strip().lower()
    if clean_version not in RECAPTCHA_VERSIONS:
        raise CaptchaValidationError("Invalid reCAPTCHA version.")

    try:
        parsed_score = float(recaptcha_v3_min_score)
    except (TypeError, ValueError):
        raise CaptchaValidationError("Minimum score must be a number between 0.0 and 1.0.")
    if not math.isfinite(parsed_score) or not (0.0 <= parsed_score <= 1.0):
        raise CaptchaValidationError("Minimum score must be a number between 0.0 and 1.0.")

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
    rec.recaptcha_version = clean_version
    rec.recaptcha_v3_min_score = round(parsed_score, 2)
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

    recaptcha_version = "v2"
    recaptcha_min_score = DEFAULT_RECAPTCHA_V3_MIN_SCORE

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

        recaptcha_version = (rec.recaptcha_version or "v2").strip().lower()
        if recaptcha_version not in RECAPTCHA_VERSIONS:
            recaptcha_version = "v2"
        recaptcha_min_score = (
            float(rec.recaptcha_v3_min_score)
            if rec.recaptcha_v3_min_score is not None
            else DEFAULT_RECAPTCHA_V3_MIN_SCORE
        )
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

    release_db_connection(db)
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
        if not isinstance(data, dict) or data.get("success") is not True:
            error_codes = data.get("error-codes") if isinstance(data, dict) else None
            logger.warning(
                "Captcha provider '%s' rejected challenge (error_codes=%s).",
                provider,
                error_codes,
            )
            return False, "failed"

        if provider == "recaptcha" and recaptcha_version == "v3":
            action = data.get("action")
            if action != RECAPTCHA_V3_EXPECTED_ACTION:
                logger.warning(
                    "reCAPTCHA v3 action mismatch (expected=%s, got=%s).",
                    RECAPTCHA_V3_EXPECTED_ACTION,
                    action,
                )
                return False, "action_mismatch"
            try:
                score = float(data.get("score"))
            except (TypeError, ValueError):
                logger.warning("reCAPTCHA v3 response missing valid score.")
                return False, "failed"
            if not math.isfinite(score) or score < recaptcha_min_score:
                logger.warning(
                    "reCAPTCHA v3 score %.2f below minimum threshold %.2f.",
                    score,
                    recaptcha_min_score,
                )
                return False, "low_score"

        return True, None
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

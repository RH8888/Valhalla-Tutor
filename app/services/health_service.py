import hashlib
import logging
import os
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import httpx
from fastapi import Request
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import release_db_connection
from app.core.db_runtime import is_migration_in_progress
from app.services.telegram_backup_service import (
    TELEGRAM_API_BASE,
    _get_decrypted_token,
    get_or_create_telegram_settings,
    sanitize_telegram_error,
)

logger = logging.getLogger(__name__)

STORAGE_DISK_MAX_PERCENT = 95.0
TELEGRAM_HEALTH_TIMEOUT_SECONDS = 3.0
TELEGRAM_HEALTH_CACHE_TTL_SECONDS = 15.0

_tg_cache_lock = threading.Lock()
_tg_health_cache: Optional[Tuple[str, float, int, Dict[str, Any]]] = None


def clear_telegram_health_cache() -> None:
    """Clear the cached Telegram getMe health result (used in tests)."""
    global _tg_health_cache
    with _tg_cache_lock:
        _tg_health_cache = None


def classify_db_failure_reason(error_msg: Optional[str]) -> str:
    """Classify DB error text into a safe machine-readable reason code."""
    text = (error_msg or "").lower()
    if "schema incompatible" in text or "schema mismatch" in text:
        return "schema_incompatible"
    schema_markers = (
        "schema not ready",
        "no such table",
        "does not exist",
        "undefinedtable",
        "programmingerror",
        "alembic",
        "unknown column",
        "no such column",
    )
    if any(marker in text for marker in schema_markers):
        return "schema_not_ready"
    return "db_unreachable"


def check_deploy_lifecycle_subsystem() -> Tuple[int, Dict[str, Any]]:
    """Fail closed when restore or deployment/DB migration markers are active."""
    data_dir = Path(settings.DATA_DIR)
    if (data_dir / ".restore-in-progress").exists():
        return 503, {"status": "error", "reason": "restore_in_progress"}
    if (data_dir / ".deploy-migration-in-progress").exists():
        return 503, {"status": "error", "reason": "deploy_migration_in_progress"}
    if is_migration_in_progress():
        return 503, {"status": "error", "reason": "db_migration_in_progress"}
    return 200, {"status": "ok"}


def _probe_dir_writable(target_dir: Path) -> None:
    if not target_dir.exists() or not target_dir.is_dir():
        raise FileNotFoundError(f"Directory does not exist: {target_dir}")
    probe_path = target_dir / f".health_probe_{uuid.uuid4().hex}"
    try:
        with open(probe_path, "wb") as f:
            f.write(b"ok")
            f.flush()
    finally:
        if probe_path.exists():
            try:
                probe_path.unlink()
            except OSError:
                pass


def check_storage_subsystem() -> Tuple[int, Dict[str, Any]]:
    """Verify uploads directory exists, is writable, and disk usage <= 95%."""
    started = time.perf_counter()
    upload_dir = Path(settings.UPLOAD_DIR)
    data_dir = Path(settings.DATA_DIR)

    try:
        _probe_dir_writable(upload_dir)
        # Check app data dir if it exists (or temp dir as fallback)
        if data_dir.exists():
            _probe_dir_writable(data_dir)
        else:
            _probe_dir_writable(Path(tempfile.gettempdir()))
    except Exception as exc:
        logger.error("Storage health check failed: %s", exc)
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        return 503, {
            "status": "error",
            "reason": "storage_not_writable",
            "latency_ms": latency_ms,
        }

    try:
        usage = shutil.disk_usage(upload_dir)
        used_pct = round((usage.used / usage.total) * 100.0, 2) if usage.total > 0 else 0.0
    except Exception as exc:
        logger.error("Storage disk_usage check failed: %s", exc)
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        return 503, {
            "status": "error",
            "reason": "storage_not_writable",
            "latency_ms": latency_ms,
        }

    latency_ms = round((time.perf_counter() - started) * 1000, 2)
    if used_pct > STORAGE_DISK_MAX_PERCENT:
        logger.error("Storage disk usage exceeded threshold: %.2f%%", used_pct)
        return 503, {
            "status": "error",
            "reason": "disk_full",
            "disk_used_percent": used_pct,
            "free_bytes": usage.free,
            "latency_ms": latency_ms,
        }

    return 200, {
        "status": "ok",
        "writable": True,
        "disk_used_percent": used_pct,
        "free_bytes": usage.free,
        "latency_ms": latency_ms,
    }


def _resolve_active_telegram_token(db: Optional[Session]) -> Tuple[bool, Optional[str]]:
    if db is not None:
        try:
            rec = get_or_create_telegram_settings(db)
            token = _get_decrypted_token(rec)
            if rec.enabled and token:
                return True, token
            if not rec.enabled:
                return False, None
        except Exception as exc:
            logger.warning("Could not load Telegram settings from DB: %s", exc)

    env_tok = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    if env_tok:
        return True, env_tok
    return False, None


def check_telegram_subsystem(
    db: Optional[Session],
    *,
    client: Optional[httpx.Client] = None,
    use_cache: bool = True,
    resolved_config: Optional[Tuple[bool, Optional[str]]] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Check Telegram Bot API getMe when configured, or report disabled (200)."""
    global _tg_health_cache
    started = time.perf_counter()
    if resolved_config is not None:
        enabled, token = resolved_config
    else:
        enabled, token = _resolve_active_telegram_token(db)
        release_db_connection(db)
    if not enabled or not token:
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        return 200, {
            "status": "disabled",
            "configured": False,
            "latency_ms": latency_ms,
        }

    token_digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
    now_mono = time.monotonic()
    if use_cache and client is None:
        with _tg_cache_lock:
            if _tg_health_cache is not None:
                cached_digest, expires_at, cached_code, cached_payload = _tg_health_cache
                if cached_digest == token_digest and now_mono < expires_at:
                    out = dict(cached_payload)
                    out["cached"] = True
                    return cached_code, out

    url = f"{TELEGRAM_API_BASE}/bot{token}/getMe"
    status_code = 503
    payload: Dict[str, Any]
    try:
        if client is not None:
            resp = client.get(url, timeout=TELEGRAM_HEALTH_TIMEOUT_SECONDS)
        else:
            with httpx.Client(timeout=TELEGRAM_HEALTH_TIMEOUT_SECONDS) as owned_client:
                resp = owned_client.get(url, timeout=TELEGRAM_HEALTH_TIMEOUT_SECONDS)
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        if resp.status_code == 200:
            body = resp.json()
            if isinstance(body, dict) and body.get("ok") is True:
                bot_info = body.get("result") or {}
                status_code = 200
                payload = {
                    "status": "ok",
                    "configured": True,
                    "bot_username": bot_info.get("username"),
                    "latency_ms": latency_ms,
                }
            else:
                logger.error("Telegram getMe returned ok!=true")
                payload = {
                    "status": "error",
                    "configured": True,
                    "reason": "telegram_api_error",
                    "latency_ms": latency_ms,
                }
        else:
            logger.error("Telegram getMe failed with HTTP %s", resp.status_code)
            payload = {
                "status": "error",
                "configured": True,
                "reason": "telegram_api_error",
                "latency_ms": latency_ms,
            }
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        logger.error("Telegram getMe unreachable: %s", sanitize_telegram_error(str(exc), token))
        payload = {
            "status": "error",
            "configured": True,
            "reason": "telegram_unreachable",
            "latency_ms": latency_ms,
        }

    if use_cache and client is None:
        with _tg_cache_lock:
            _tg_health_cache = (
                token_digest,
                time.monotonic() + TELEGRAM_HEALTH_CACHE_TTL_SECONDS,
                status_code,
                dict(payload),
            )
    return status_code, payload


def get_static_dir_path() -> Path:
    return Path(__file__).resolve().parent.parent / "static"


def check_ui_subsystem(request: Request) -> Tuple[int, Dict[str, Any]]:
    """Verify static assets exist and Jinja2 compiles & renders auth/login.html cleanly."""
    from app.core.templates import templates

    started = time.perf_counter()
    static_dir = get_static_dir_path()
    try:
        if not static_dir.exists() or not static_dir.is_dir():
            raise FileNotFoundError("Static directory missing")
        css_file = static_dir / "css" / "persian-ui.css"
        js_file = static_dir / "js" / "i18n.js"
        if not css_file.is_file() or not js_file.is_file():
            raise FileNotFoundError("Required static assets missing")

        tpl = templates.env.get_template("auth/login.html")
        rendered = tpl.render(
            request=request,
            error=None,
            identifier=None,
            remember_me=True,
            captcha_provider="none",
            captcha_site_key=None,
            captcha_variant=None,
        )
        if not rendered or "<form" not in rendered:
            raise ValueError("Rendered login template missing expected form markup")
    except Exception as exc:
        logger.error("UI health check failed: %s", exc)
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        return 503, {
            "status": "error",
            "reason": "ui_assets_broken",
            "latency_ms": latency_ms,
        }

    latency_ms = round((time.perf_counter() - started) * 1000, 2)
    return 200, {
        "status": "ok",
        "templates_ok": True,
        "static_assets_ok": True,
        "latency_ms": latency_ms,
    }

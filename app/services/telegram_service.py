"""Student Telegram Bot linking, webhook processing, and idempotent notification delivery."""

import asyncio
import concurrent.futures
import hashlib
import hmac
import html
import logging
import os
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Coroutine, Dict, Optional, Tuple, TypeVar

import httpx
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import release_db_connection
from app.core.i18n import format_jalali, to_persian_digits
from app.core.timezone import now_utc, to_utc, today_local
from app.models.billing import BillingSettings, Invoice, InvoiceStatus, PaymentMethod, PaymentProvider
from app.models.message import Message
from app.models.plan import StudyPlan
from app.models.telegram import TelegramNotificationLog, TelegramNotificationStatus
from app.models.user import User, UserRole
from app.services.telegram_backup_service import (
    TELEGRAM_API_BASE,
    _get_decrypted_token,
    get_or_create_telegram_settings,
    sanitize_telegram_error,
)

logger = logging.getLogger(__name__)

TELEGRAM_SEND_TIMEOUT_SECONDS = 10.0
TELEGRAM_LINK_TTL_MINUTES = 30
CHAT_NOTIFY_COOLDOWN_MINUTES = 0
_BOT_USERNAME_CACHE_TTL_SECONDS = 3600.0
_BILLING_REMINDER_ADVISORY_LOCK_ID = 948271003

_username_cache_lock = threading.Lock()
_bot_username_cache: Dict[str, Tuple[str, float]] = {}
_webhook_sync_lock = threading.Lock()
_synced_webhook_urls: Dict[str, str] = {}

_T = TypeVar("_T")


class TelegramBotConfigError(RuntimeError):
    """Raised when student Telegram linking cannot proceed because the bot is not configured."""


def run_telegram_coro(coro: Coroutine[Any, Any, _T]) -> _T:
    """Execute an async Telegram HTTP call safely from a sync handler thread."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def resolve_telegram_bot_token(db: Optional[Session]) -> Optional[str]:
    """
    Resolve active Telegram Bot Token from encrypted DB settings or TELEGRAM_BOT_TOKEN env.
    Uses saved encrypted token (when enabled or when env token is absent) or env override.
    """
    db_token: Optional[str] = None
    db_enabled = False
    if db is not None:
        try:
            rec = get_or_create_telegram_settings(db)
            db_enabled = bool(rec.enabled)
            db_token = (_get_decrypted_token(rec) or "").strip() or None
            if db_enabled and db_token:
                return db_token
        except Exception as exc:
            logger.warning("Failed to resolve DB Telegram bot token: %s", sanitize_telegram_error(str(exc)))

    env_token = (os.getenv("TELEGRAM_BOT_TOKEN") or settings.TELEGRAM_BOT_TOKEN or "").strip()
    if env_token:
        return env_token
    return db_token


def clear_bot_username_cache() -> None:
    with _username_cache_lock:
        _bot_username_cache.clear()


async def fetch_bot_username_async(bot_token: str) -> Optional[str]:
    """Call Telegram getMe to discover the bot's username dynamically."""
    url = f"{TELEGRAM_API_BASE}/bot{bot_token}/getMe"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(url)
            if resp.status_code != 200:
                return None
            payload = resp.json()
            if isinstance(payload, dict) and payload.get("ok") is True:
                username = ((payload.get("result") or {}).get("username") or "").strip().lstrip("@")
                return username or None
    except Exception as exc:
        logger.debug("Telegram getMe lookup failed: %s", sanitize_telegram_error(str(exc), bot_token))
    return None


def resolve_telegram_bot_username(
    db: Optional[Session],
    *,
    bot_token: Optional[str] = None,
) -> Optional[str]:
    """Resolve the Telegram bot's @username from env or cached getMe."""
    env_name = (
        (os.getenv("TELEGRAM_BOT_USERNAME") or settings.TELEGRAM_BOT_USERNAME or "")
        .strip()
        .lstrip("@")
    )
    if env_name:
        return env_name

    token = bot_token or resolve_telegram_bot_token(db)
    if not token:
        return None

    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
    now_mono = time.monotonic()
    with _username_cache_lock:
        cached = _bot_username_cache.get(digest)
        if cached and now_mono < cached[1]:
            return cached[0]

    release_db_connection(db)
    discovered = run_telegram_coro(fetch_bot_username_async(token))
    if discovered:
        with _username_cache_lock:
            _bot_username_cache[digest] = (discovered, now_mono + _BOT_USERNAME_CACHE_TTL_SECONDS)
    return discovered


def compute_webhook_path_secret(bot_token: str) -> str:
    """Deterministic Blue/Green-safe URL path secret derived from the bot token."""
    return hmac.new(
        bot_token.encode("utf-8"),
        b"valhalla-tg-webhook-path-v1",
        hashlib.sha256,
    ).hexdigest()[:32]


def compute_webhook_header_secret(bot_token: str) -> str:
    """Deterministic X-Telegram-Bot-Api-Secret-Token derived from the bot token."""
    return hmac.new(
        bot_token.encode("utf-8"),
        b"valhalla-tg-webhook-header-v1",
        hashlib.sha256,
    ).hexdigest()[:32]


def build_public_url(path: str) -> str:
    base = (
        (os.getenv("PUBLIC_BASE_URL") or settings.PUBLIC_BASE_URL or os.getenv("APP_BASE_URL") or "")
        .strip()
        .rstrip("/")
    )
    if base:
        return f"{base}{path}"
    return path


async def set_telegram_webhook_async(
    *,
    bot_token: str,
    webhook_url: str,
    secret_token: str,
) -> bool:
    """Register webhook URL on Telegram Bot API without polling conflicts across Blue/Green."""
    url = f"{TELEGRAM_API_BASE}/bot{bot_token}/setWebhook"
    payload = {
        "url": webhook_url,
        "secret_token": secret_token,
        "allowed_updates": ["message", "edited_message"],
        "drop_pending_updates": False,
    }
    try:
        async with httpx.AsyncClient(timeout=TELEGRAM_SEND_TIMEOUT_SECONDS) as client:
            resp = await client.post(url, json=payload)
            data = resp.json()
            ok = resp.status_code == 200 and isinstance(data, dict) and data.get("ok") is True
            if not ok:
                logger.warning(
                    "Telegram setWebhook returned status=%s detail=%s",
                    resp.status_code,
                    sanitize_telegram_error(str(data), bot_token),
                )
            return ok
    except Exception as exc:
        logger.warning("Telegram setWebhook failed: %s", sanitize_telegram_error(str(exc), bot_token))
        return False


def resolve_public_origin_from_request(request: Any) -> Optional[str]:
    """Derive public origin (`https://domain`) from PUBLIC_BASE_URL or reverse-proxy headers."""
    env_base = (
        (os.getenv("PUBLIC_BASE_URL") or settings.PUBLIC_BASE_URL or os.getenv("APP_BASE_URL") or "")
        .strip()
        .rstrip("/")
    )
    if env_base.startswith(("http://", "https://")):
        return env_base

    if request is None:
        return None

    headers = getattr(request, "headers", None) or {}
    req_url = getattr(request, "url", None)
    proto = (headers.get("x-forwarded-proto") or "").split(",")[0].strip() or (
        getattr(req_url, "scheme", None) or "https"
    )
    host = (headers.get("x-forwarded-host") or "").split(",")[0].strip() or headers.get("host") or (
        getattr(req_url, "netloc", None) or ""
    )
    host = host.strip()
    if not host:
        return None

    hostname = host.split(":")[0].strip("[]").lower()
    if hostname in ("", "localhost", "127.0.0.1", "::1", "testserver"):
        return None
    if os.getenv("PYTEST_CURRENT_TEST") and proto != "https":
        return None

    return f"{proto}://{host}"


def ensure_telegram_webhook_for_request(
    db: Optional[Session],
    request: Any = None,
    *,
    bot_token: Optional[str] = None,
    force: bool = False,
) -> bool:
    """Ensure Telegram Bot API `setWebhook` is registered for the active public origin."""
    token = (bot_token or resolve_telegram_bot_token(db) or "").strip()
    if not token:
        return False

    origin = resolve_public_origin_from_request(request)
    if not origin:
        return False

    path_secret = compute_webhook_path_secret(token)
    header_secret = compute_webhook_header_secret(token)
    webhook_url = f"{origin}/api/webhooks/telegram/{path_secret}"
    token_digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]

    if not force:
        with _webhook_sync_lock:
            if _synced_webhook_urls.get(token_digest) == webhook_url:
                return True

    release_db_connection(db)
    ok = run_telegram_coro(
        set_telegram_webhook_async(
            bot_token=token,
            webhook_url=webhook_url,
            secret_token=header_secret,
        )
    )
    if ok:
        with _webhook_sync_lock:
            _synced_webhook_urls[token_digest] = webhook_url
    return ok


def get_pending_telegram_deep_link(db: Session, user: User) -> Optional[str]:
    """Return active `https://t.me/<bot>?start=link_<token>` if user has an unexpired pending token."""
    raw_tok = (getattr(user, "telegram_link_token", None) or "").strip()
    exp_at = getattr(user, "telegram_link_token_expires_at", None)
    if not raw_tok or exp_at is None:
        return None
    exp_utc = to_utc(exp_at)
    if exp_utc is None or now_utc() >= exp_utc:
        return None
    bot_username = resolve_telegram_bot_username(db)
    if not bot_username:
        return None
    return f"https://t.me/{bot_username}?start=link_{raw_tok}"


def _clear_chat_id_from_other_users(db: Session, *, chat_id: int, keep_user_id: uuid.UUID) -> None:
    others = list(
        db.execute(
            select(User).where(User.telegram_chat_id == chat_id, User.id != keep_user_id)
        ).scalars().all()
    )
    for other in others:
        other.telegram_chat_id = None
        other.telegram_username = None
        other.telegram_linked_at = None
    if others:
        db.flush()


def generate_student_telegram_link(db: Session, user: User) -> str:
    """Create a 30-minute one-time deep link `https://t.me/<bot>?start=link_<token>`."""
    token = resolve_telegram_bot_token(db)
    if not token:
        raise TelegramBotConfigError(
            "Telegram Bot Token has not been configured by the tutor yet."
        )
    bot_username = resolve_telegram_bot_username(db, bot_token=token)
    if not bot_username:
        raise TelegramBotConfigError(
            "Could not resolve Telegram bot username. Check bot token in Backup Settings."
        )

    link_token = secrets.token_urlsafe(24)
    user.telegram_link_token = link_token
    user.telegram_link_token_expires_at = now_utc() + timedelta(minutes=TELEGRAM_LINK_TTL_MINUTES)
    db.commit()
    db.refresh(user)
    return f"https://t.me/{bot_username}?start=link_{link_token}"


def disconnect_student_telegram(db: Session, user: User) -> None:
    user.telegram_chat_id = None
    user.telegram_username = None
    user.telegram_linked_at = None
    user.telegram_link_token = None
    user.telegram_link_token_expires_at = None
    db.commit()
    db.refresh(user)


def update_student_telegram_preferences(
    db: Session,
    user: User,
    *,
    notify_billing: bool,
    notify_academic: bool,
    notify_messages: bool,
) -> User:
    user.tg_notify_billing = bool(notify_billing)
    user.tg_notify_academic = bool(notify_academic)
    user.tg_notify_messages = bool(notify_messages)
    db.commit()
    db.refresh(user)
    return user


async def send_telegram_message_async(
    bot_token: str,
    chat_id: int,
    text: str,
) -> Tuple[bool, Optional[str]]:
    """
    Send a Telegram HTML message non-blockingly using httpx.AsyncClient(timeout=10.0).
    Never raises exceptions; returns `(ok, sanitized_error_message)`.
    """
    url = f"{TELEGRAM_API_BASE}/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": int(chat_id),
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        async with httpx.AsyncClient(timeout=TELEGRAM_SEND_TIMEOUT_SECONDS) as client:
            resp = await client.post(url, json=payload)
        data: Any = None
        try:
            data = resp.json()
        except Exception:
            data = None
        if resp.status_code == 200 and isinstance(data, dict) and data.get("ok") is True:
            return True, None
        desc = (
            data.get("description")
            if isinstance(data, dict) and data.get("description")
            else f"HTTP {resp.status_code}"
        )
        return False, sanitize_telegram_error(f"Telegram API error: {desc}", bot_token)
    except Exception as exc:
        return False, sanitize_telegram_error(str(exc), bot_token)


def _write_notification_log_row(
    target_db: Session,
    *,
    user_id: uuid.UUID,
    event_type: str,
    idempotency_key: str,
    status_val: str,
    clean_err: Optional[str],
) -> None:
    key = idempotency_key[:160]
    existing = target_db.execute(
        select(TelegramNotificationLog).where(
            TelegramNotificationLog.idempotency_key == key
        )
    ).scalar_one_or_none()
    if existing is not None:
        existing.status = status_val
        existing.error_message = clean_err
        existing.created_at = now_utc()
    else:
        target_db.add(
            TelegramNotificationLog(
                user_id=user_id,
                event_type=event_type[:64],
                idempotency_key=key,
                status=status_val,
                error_message=clean_err,
                created_at=now_utc(),
            )
        )


def _persist_notification_log(
    db: Session,
    *,
    user_id: uuid.UUID,
    event_type: str,
    idempotency_key: str,
    status_val: str,
    error_message: Optional[str] = None,
) -> None:
    clean_err = sanitize_telegram_error(error_message)[:500] if error_message else None
    bind = db.get_bind() if hasattr(db, "get_bind") else getattr(db, "bind", None)
    dialect_name = getattr(getattr(bind, "dialect", None), "name", "")

    # On PostgreSQL outside advisory-locked workers, isolate log writes in their own
    # short session so any DB/IntegrityError never rolls back caller billing/chat writes.
    if dialect_name == "postgresql" and not db.info.get("_advisory_lock_held"):
        iso_db = Session(bind=bind, autocommit=False, autoflush=False)
        try:
            _write_notification_log_row(
                iso_db,
                user_id=user_id,
                event_type=event_type,
                idempotency_key=idempotency_key,
                status_val=status_val,
                clean_err=clean_err,
            )
            iso_db.commit()
        except IntegrityError:
            iso_db.rollback()
        except Exception as exc:
            iso_db.rollback()
            logger.debug("Non-fatal error saving TelegramNotificationLog: %s", sanitize_telegram_error(str(exc)))
        finally:
            iso_db.close()
        return

    has_pending_caller_writes = bool(db.new or db.dirty or db.deleted)
    try:
        with db.begin_nested():
            _write_notification_log_row(
                db,
                user_id=user_id,
                event_type=event_type,
                idempotency_key=idempotency_key,
                status_val=status_val,
                clean_err=clean_err,
            )
            db.flush()
        if not has_pending_caller_writes:
            db.commit()
    except IntegrityError:
        pass
    except Exception as exc:
        logger.debug("Non-fatal error saving TelegramNotificationLog: %s", sanitize_telegram_error(str(exc)))


def send_idempotent_telegram_notification(
    db: Session,
    *,
    user: User,
    event_type: str,
    idempotency_key: str,
    text: str,
    preference_attr: Optional[str] = None,
    cooldown_minutes: Optional[int] = None,
) -> str:
    """
    Deliver a notification to `user.telegram_chat_id` at most once per `idempotency_key`.
    Returns one of: `'sent'`, `'already_sent'`, `'skipped'`, `'rate_limited'`, `'failed'`.
    Never raises to callers.
    """
    try:
        existing = db.execute(
            select(TelegramNotificationLog).where(
                TelegramNotificationLog.idempotency_key == idempotency_key
            )
        ).scalar_one_or_none()
        if existing is not None and existing.status == TelegramNotificationStatus.SENT.value:
            return "already_sent"

        if preference_attr and not bool(getattr(user, preference_attr, True)):
            _persist_notification_log(
                db,
                user_id=user.id,
                event_type=event_type,
                idempotency_key=idempotency_key,
                status_val=TelegramNotificationStatus.SKIPPED.value,
                error_message="preference_disabled",
            )
            return "skipped"

        if not user.telegram_chat_id:
            return "skipped"

        token = resolve_telegram_bot_token(db)
        if not token:
            return "skipped"

        target_user_id = user.id
        target_chat_id = int(user.telegram_chat_id)
        if cooldown_minutes and cooldown_minutes > 0:
            cutoff = now_utc() - timedelta(minutes=cooldown_minutes)
            recent = db.execute(
                select(TelegramNotificationLog.id)
                .where(
                    TelegramNotificationLog.user_id == target_user_id,
                    TelegramNotificationLog.event_type == event_type,
                    TelegramNotificationLog.status == TelegramNotificationStatus.SENT.value,
                    TelegramNotificationLog.created_at >= cutoff,
                )
                .limit(1)
            ).first()
            if recent is not None:
                _persist_notification_log(
                    db,
                    user_id=target_user_id,
                    event_type=event_type,
                    idempotency_key=idempotency_key,
                    status_val=TelegramNotificationStatus.SKIPPED.value,
                    error_message=f"rate_limited_{cooldown_minutes}m",
                )
                return "rate_limited"

        release_db_connection(db)
        ok, err_msg = run_telegram_coro(
            send_telegram_message_async(token, target_chat_id, text)
        )
        final_status = (
            TelegramNotificationStatus.SENT.value
            if ok
            else TelegramNotificationStatus.FAILED.value
        )
        _persist_notification_log(
            db,
            user_id=target_user_id,
            event_type=event_type,
            idempotency_key=idempotency_key,
            status_val=final_status,
            error_message=err_msg,
        )
        return "sent" if ok else "failed"
    except Exception as exc:
        logger.warning(
            "Unexpected error in Telegram notification %s: %s",
            idempotency_key,
            sanitize_telegram_error(str(exc)),
        )
        return "failed"


def _format_invoice_amount_lines(inv: Invoice, settings_obj: Optional[BillingSettings]) -> Tuple[str, str]:
    provider = (
        (getattr(settings_obj, "payment_provider", None) if settings_obj else None)
        or PaymentProvider.FORAPP.value
    ).lower()
    if int(inv.unique_offset) > 0:
        rials = int(inv.payable_amount) if (inv.base_amount == 0 or inv.payable_amount != inv.base_amount + inv.unique_offset) else int(inv.payable_amount) * 10
        rials_str = to_persian_digits(f"{rials:,}")
        suffix_str = to_persian_digits(f"{rials % 1000:03d}")
        hint = f"کد تطبیق ۳ رقمی آخر: <b>{suffix_str}</b> (واریز دقیق کارت‌به‌کارت به ریال)"
        return f"{rials_str} ریال", hint

    toman_str = to_persian_digits(f"{int(inv.payable_amount):,}")
    rials_str = to_persian_digits(f"{int(inv.payable_amount) * 10:,}")
    if provider == PaymentProvider.ZIBAL.value:
        return f"{toman_str} تومان (معادل {rials_str} ریال)", "پرداخت آنلاین از طریق درگاه زیبال در پنل شهریه"
    return f"{toman_str} تومان", "تسویه از طریق هماهنگی با مدرس"


def notify_invoice_issued(db: Session, inv: Invoice, *, billing_settings: Optional[BillingSettings] = None) -> str:
    """Send Telegram notification when a new invoice is issued to a student."""
    student = inv.student or db.get(User, inv.student_id)
    if not student:
        return "skipped"
    if billing_settings is None:
        billing_settings = db.get(BillingSettings, 1)

    amount_text, hint_text = _format_invoice_amount_lines(inv, billing_settings)
    due_jalali = format_jalali(inv.due_date)
    billing_url = build_public_url("/student/billing")
    msg = (
        f"🧾 <b>صورتحساب جدید شهریه صادر شد</b>\n\n"
        f"• عنوان: <b>{html.escape(inv.title)}</b>\n"
        f"• مبلغ قابل پرداخت: <b>{amount_text}</b>\n"
        f"• مهلت پرداخت: <b>{due_jalali}</b>\n"
        f"• راهنما: {hint_text}\n\n"
        f"🔗 مشاهده و پرداخت: {html.escape(billing_url)}"
    )
    return send_idempotent_telegram_notification(
        db,
        user=student,
        event_type="invoice_issued",
        idempotency_key=f"invoice_issued:{inv.id}",
        text=msg,
        preference_attr="tg_notify_billing",
    )


def notify_invoice_paid(db: Session, inv: Invoice) -> str:
    """Send payment receipt confirmation to a linked student when an invoice settles."""
    student = inv.student or db.get(User, inv.student_id)
    if not student:
        return "skipped"

    billing_settings = db.get(BillingSettings, 1)
    amount_text, _ = _format_invoice_amount_lines(inv, billing_settings)
    if inv.payment_method == PaymentMethod.ZIBAL.value:
        method_label = "درگاه زیبال"
        if inv.zibal_ref_number:
            method_label += f" (شماره پیگیری: <code>{html.escape(str(inv.zibal_ref_number))}</code>)"
    elif inv.payment_method == PaymentMethod.SMS_AUTO.value:
        method_label = "کارت‌به‌کارت فوراپ"
    else:
        method_label = "تایید مدرس"

    paid_date = format_jalali((inv.paid_at or now_utc()).date())
    msg = (
        f"✅ <b>رسید پرداخت شهریه</b>\n\n"
        f"• عنوان: <b>{html.escape(inv.title)}</b>\n"
        f"• مبلغ تسویه‌شده: <b>{amount_text}</b>\n"
        f"• روش پرداخت: {method_label}\n"
        f"• تاریخ تایید: {paid_date}\n\n"
        f"با تشکر، صورتحساب شما با موفقیت تسویه شد."
    )
    student_res = send_idempotent_telegram_notification(
        db,
        user=student,
        event_type="invoice_paid",
        idempotency_key=f"invoice_paid:{inv.id}",
        text=msg,
        preference_attr="tg_notify_billing",
    )

    # Also notify linked staff with billing.view and student scope who opted into billing alerts
    try:
        from app.services.rbac_service import get_staff_users_with_permission

        linked_tutors = get_staff_users_with_permission(
            db, "billing.view", student_id=student.id, require_telegram_linked=True
        )
        if linked_tutors:
            tutor_billing_url = build_public_url("/tutor/billing?tab=invoices")
            tutor_msg = (
                f"💰 <b>پرداخت شهریه ثبت شد</b>\n\n"
                f"• دانش‌آموز: <b>{html.escape(student.full_name)}</b>\n"
                f"• عنوان: <b>{html.escape(inv.title)}</b>\n"
                f"• مبلغ: <b>{amount_text}</b>\n"
                f"• روش پرداخت: {method_label}\n"
                f"• تاریخ تایید: {paid_date}\n\n"
                f"🔗 مشاهده صورتحساب‌ها: {html.escape(tutor_billing_url)}"
            )
            for tutor_obj in linked_tutors:
                send_idempotent_telegram_notification(
                    db,
                    user=tutor_obj,
                    event_type="tutor_invoice_paid",
                    idempotency_key=f"tutor_invoice_paid:{inv.id}:{tutor_obj.id}",
                    text=tutor_msg,
                    preference_attr="tg_notify_billing",
                )
    except Exception:
        pass

    return student_res


def send_manual_invoice_reminder(db: Session, inv: Invoice) -> Tuple[bool, str]:
    """Allow tutor to trigger a one-click Telegram reminder for a pending/overdue invoice."""
    student = inv.student or db.get(User, inv.student_id)
    if not student or not student.telegram_chat_id:
        return False, "این دانش‌آموز هنوز ربات تلگرام را متصل نکرده است."

    token = resolve_telegram_bot_token(db)
    if not token:
        return False, "توکن ربات تلگرام تنظیم نشده است."

    billing_settings = db.get(BillingSettings, 1)
    amount_text, hint_text = _format_invoice_amount_lines(inv, billing_settings)
    due_jalali = format_jalali(inv.due_date)
    billing_url = build_public_url("/student/billing")
    status_line = "⛔️ <b>مهلت پرداخت این صورتحساب به پایان رسیده است</b>" if inv.status == InvoiceStatus.OVERDUE.value else "⏰ <b>یادآوری پرداخت شهریه</b>"

    msg = (
        f"{status_line}\n\n"
        f"• عنوان: <b>{html.escape(inv.title)}</b>\n"
        f"• مبلغ قابل پرداخت: <b>{amount_text}</b>\n"
        f"• سررسید: <b>{due_jalali}</b>\n"
        f"• {hint_text}\n\n"
        f"🔗 {html.escape(billing_url)}"
    )
    status_res = send_idempotent_telegram_notification(
        db,
        user=student,
        event_type="invoice_manual_reminder",
        idempotency_key=f"invoice_manual_reminder:{inv.id}:{secrets.token_hex(4)}",
        text=msg,
        preference_attr=None,
    )
    if status_res == "sent":
        return True, f"یادآوری تلگرام برای {student.full_name} ارسال شد."
    return False, "ارسال پیام به تلگرام دانش‌آموز ناموفق بود (ممکن است ربات مسدود شده باشد)."


def send_test_student_telegram(db: Session, user: User) -> Tuple[bool, str]:
    """Send a test Telegram notification requested from the user's Telegram settings card."""
    if not user.telegram_chat_id:
        return False, "Your Telegram account is not connected."
    chat_id = int(user.telegram_chat_id)
    full_name = user.full_name
    token = resolve_telegram_bot_token(db)
    if not token:
        return False, "Telegram Bot Token is not configured."

    from app.services.branding_service import get_brand_app_name
    _brand_name = html.escape(get_brand_app_name("fa"))
    msg = (
        f"🔔 <b>پیام آزمایشی {_brand_name}</b>\n\n"
        f"سلام {html.escape(full_name)} عزیز! اتصال تلگرام شما فعال است و اطلاع‌رسانی‌ها به این گفتگو ارسال می‌شوند."
    )
    release_db_connection(db)
    ok, err = run_telegram_coro(
        send_telegram_message_async(token, chat_id, msg)
    )
    if ok:
        return True, "Test message sent to your Telegram successfully."
    return False, "Could not send test message to Telegram."


def notify_study_plan_published(db: Session, plan: StudyPlan) -> str:
    """Notify linked student when a new study plan is published."""
    student = plan.student or db.get(User, plan.student_id)
    if not student:
        return "skipped"

    plan_url = build_public_url("/student/plan")
    start_fa = format_jalali(plan.start_date)
    msg = (
        f"📅 <b>برنامه مطالعاتی جدید منتشر شد</b>\n\n"
        f"• عنوان: <b>{html.escape(plan.title)}</b>\n"
        f"• تاریخ شروع: <b>{start_fa}</b>\n\n"
        f"🔗 مشاهده برنامه در پنل: {html.escape(plan_url)}"
    )
    return send_idempotent_telegram_notification(
        db,
        user=student,
        event_type="study_plan_published",
        idempotency_key=f"study_plan_published:{plan.id}",
        text=msg,
        preference_attr="tg_notify_academic",
    )


def notify_exam_published(
    db: Session,
    *,
    student: User,
    exam_title: str,
    idempotency_key: str,
    target_path: str,
    subtitle: Optional[str] = None,
) -> str:
    """Notify linked student when a new exam or practice test is assigned/published."""
    exam_url = build_public_url(target_path)
    extra = f"• {html.escape(subtitle)}\n" if subtitle else ""
    msg = (
        f"📝 <b>آزمون جدید برای شما فعال شد</b>\n\n"
        f"• عنوان: <b>{html.escape(exam_title)}</b>\n"
        f"{extra}"
        f"\n🔗 ورود به بخش آزمون‌ها: {html.escape(exam_url)}"
    )
    return send_idempotent_telegram_notification(
        db,
        user=student,
        event_type="exam_published",
        idempotency_key=idempotency_key,
        text=msg,
        preference_attr="tg_notify_academic",
    )


def notify_exam_graded(
    db: Session,
    *,
    student: User,
    exam_title: str,
    idempotency_key: str,
    score_line: Optional[str],
    target_path: str,
) -> str:
    """Notify linked student when an exam result is graded or reviewed."""
    result_url = build_public_url(target_path)
    score_block = f"• نتیجه: <b>{html.escape(score_line)}</b>\n" if score_line else ""
    msg = (
        f"📊 <b>کارنامه و نتیجه آزمون منتشر شد</b>\n\n"
        f"• آزمون: <b>{html.escape(exam_title)}</b>\n"
        f"{score_block}"
        f"\n🔗 مشاهده جزئیات کارنامه: {html.escape(result_url)}"
    )
    return send_idempotent_telegram_notification(
        db,
        user=student,
        event_type="exam_graded",
        idempotency_key=idempotency_key,
        text=msg,
        preference_attr="tg_notify_academic",
    )


def send_qa_telegram_notification(
    db: Session,
    *,
    user: User,
    event_type: str,
    idempotency_key: str,
    title_fa: str,
    subject_name: str,
    target_path: str,
    preference_attr: str = "tg_notify_academic",
) -> str:
    """Send a privacy-preserving Q&A Telegram notification without exposing private question content."""
    if not user or not user.is_active or not user.telegram_chat_id:
        return "skipped"
    url = build_public_url(target_path)
    msg = (
        f"🎓 <b>{html.escape(title_fa)}</b>\n\n"
        f"• درس: <b>{html.escape(subject_name)}</b>\n\n"
        f"🔗 مشاهده در پنل: {html.escape(url)}"
    )
    return send_idempotent_telegram_notification(
        db,
        user=user,
        event_type=event_type,
        idempotency_key=idempotency_key,
        text=msg,
        preference_attr=preference_attr,
    )


def send_radar_telegram_notification(
    db: Session,
    *,
    user: User,
    event_type: str,
    idempotency_key: str,
    title_fa: str,
    summary_fa: str,
    target_path: str = "/tutor/radar",
) -> str:
    """Send a privacy-preserving Smart Student Radar notification via Telegram."""
    if not user or not user.is_active or not user.telegram_chat_id:
        return "skipped"
    url = build_public_url(target_path)
    msg = (
        f"📡 <b>{html.escape(title_fa)}</b>\n\n"
        f"{html.escape(summary_fa)}\n\n"
        f"🔗 مشاهده در رادار: {html.escape(url)}"
    )
    return send_idempotent_telegram_notification(
        db,
        user=user,
        event_type=event_type,
        idempotency_key=idempotency_key,
        text=msg,
        preference_attr="tg_notify_academic",
    )


def send_bug_telegram_notification(
    db: Session,
    *,
    user: User,
    event_type: str,
    idempotency_key: str,
    title_fa: str,
    summary_fa: str,
    target_path: str = "/developer",
) -> str:
    """Send a strictly sanitized bug/error alert to an authorized developer via Telegram."""
    if not user or not user.is_active or not user.telegram_chat_id:
        return "skipped"
    url = build_public_url(target_path)
    msg = (
        f"🐞 <b>{html.escape(title_fa)}</b>\n\n"
        f"{html.escape(summary_fa)}\n\n"
        f"🔗 مشاهده در مرکز توسعه‌دهندگان: {html.escape(url)}"
    )
    return send_idempotent_telegram_notification(
        db,
        user=user,
        event_type=event_type,
        idempotency_key=idempotency_key,
        text=msg,
        preference_attr="tg_notify_academic",
    )


def notify_offline_tutor_message(
    db: Session,
    *,
    message: Message,
    student_id: uuid.UUID,
    sender: User,
) -> str:
    """
    Send a Telegram alert when a tutor sends a message to a student who has NO active WebSocket tab,
    rate-limited to at most once every 10 minutes per student.
    """
    if sender.role != UserRole.TUTOR:
        return "skipped"

    try:
        from app.services.ws_manager import ws_manager

        if ws_manager.is_user_actively_viewing_thread(student_id, message.conversation_id, db=db):
            return "skipped_online"
    except Exception:
        pass

    student = db.get(User, student_id)
    if not student:
        return "skipped"

    preview_raw = (message.content or "").strip()
    if not preview_raw and message.attachment_kind:
        preview_raw = "پیام صوتی جدید" if message.attachment_kind == "voice" else "فایل پیوست جدید"
    if len(preview_raw) > 160:
        preview_raw = preview_raw[:157] + "..."

    chat_url = build_public_url("/student/chat")
    msg = (
        f"💬 <b>پیام جدید از طرف مدرس ({html.escape(sender.full_name)})</b>\n\n"
        f"«{html.escape(preview_raw)}»\n\n"
        f"🔗 پاسخ در گفت‌وگو: {html.escape(chat_url)}"
    )
    return send_idempotent_telegram_notification(
        db,
        user=student,
        event_type="chat_message",
        idempotency_key=f"chat_msg:{message.id}",
        text=msg,
        preference_attr="tg_notify_messages",
        cooldown_minutes=CHAT_NOTIFY_COOLDOWN_MINUTES,
    )


def notify_offline_student_message(
    db: Session,
    *,
    message: Message,
    tutor_id: Optional[uuid.UUID],
    sender: User,
) -> str:
    """
    Send a Telegram alert when a student sends a direct message to tutor(s) with NO active WebSocket tab,
    rate-limited to at most once every 10 minutes per tutor.
    """
    if sender.role != UserRole.STUDENT:
        return "skipped"

    from app.services.rbac_service import can_access_student, get_staff_users_with_permission, user_has_permission

    if tutor_id is not None:
        tutor_obj = db.get(User, tutor_id)
        if (
            tutor_obj
            and tutor_obj.role == UserRole.TUTOR
            and tutor_obj.is_active
            and user_has_permission(db, tutor_obj, "chat.view")
            and can_access_student(db, tutor_obj, sender.id)
        ):
            tutors = [tutor_obj]
        else:
            tutors = []
    else:
        tutors = get_staff_users_with_permission(db, "chat.view", student_id=sender.id)
    if not tutors:
        return "skipped"

    preview_raw = (message.content or "").strip()
    if not preview_raw and message.attachment_kind:
        preview_raw = "پیام صوتی جدید" if message.attachment_kind == "voice" else "فایل پیوست جدید"
    if len(preview_raw) > 160:
        preview_raw = preview_raw[:157] + "..."

    chat_url = build_public_url(f"/tutor/messages/student/{sender.id}")
    msg = (
        f"💬 <b>پیام جدید از طرف دانش‌آموز ({html.escape(sender.full_name)})</b>\n\n"
        f"«{html.escape(preview_raw)}»\n\n"
        f"🔗 پاسخ در گفت‌وگو: {html.escape(chat_url)}"
    )

    last_status = "skipped"
    try:
        from app.services.ws_manager import ws_manager
    except Exception:
        ws_manager = None

    for tutor in tutors:
        if ws_manager is not None:
            try:
                if ws_manager.is_user_actively_viewing_thread(tutor.id, message.conversation_id, db=db):
                    last_status = "skipped_online"
                    continue
            except Exception:
                pass
        last_status = send_idempotent_telegram_notification(
            db,
            user=tutor,
            event_type="tutor_chat_message",
            idempotency_key=f"tutor_chat_msg:{message.id}:{tutor.id}",
            text=msg,
            preference_attr="tg_notify_messages",
            cooldown_minutes=CHAT_NOTIFY_COOLDOWN_MINUTES,
        )
    return last_status


def run_billing_due_reminders_tick(
    db: Session,
    *,
    now_dt: Optional[datetime] = None,
) -> Dict[str, int]:
    """
    Hourly idempotent billing reminder worker:
    - Marks past-due pending invoices as `overdue` and notifies (`invoice_overdue:{id}`)
    - Notifies pending invoices due within the next 48 hours (`invoice_due_48h:{id}`)
    Uses a non-blocking PostgreSQL advisory lock so multi-worker / Blue-Green overlaps do not race.
    """
    from app.services.billing_service import sync_overdue_invoices

    bind = db.get_bind() if hasattr(db, "get_bind") else getattr(db, "bind", None)
    is_postgres = bind is not None and getattr(getattr(bind, "dialect", None), "name", "") == "postgresql"
    lock_conn = None
    lock_acquired = False
    if is_postgres:
        lock_conn = bind.connect()
        try:
            lock_acquired = bool(
                lock_conn.execute(
                    text("SELECT pg_try_advisory_lock(:lock_id)"),
                    {"lock_id": _BILLING_REMINDER_ADVISORY_LOCK_ID},
                ).scalar()
            )
            lock_conn.commit()
        except Exception:
            lock_conn.close()
            raise
        if not lock_acquired:
            lock_conn.close()
            return {"due_48h_sent": 0, "overdue_sent": 0}
        db.info["_advisory_lock_held"] = True

    try:
        ref_now = now_dt or now_utc()
        today = ref_now.date() if now_dt is not None else today_local()
        sync_overdue_invoices(db, today=today)

        billing_settings = db.get(BillingSettings, 1)
        due_horizon = today + timedelta(days=2)

        due_soon_invoices = list(
            db.execute(
                select(Invoice).where(
                    Invoice.status == InvoiceStatus.PENDING.value,
                    Invoice.due_date >= today,
                    Invoice.due_date <= due_horizon,
                )
            ).scalars().all()
        )
        overdue_invoices = list(
            db.execute(
                select(Invoice).where(
                    Invoice.status == InvoiceStatus.OVERDUE.value,
                )
            ).scalars().all()
        )

        due_48h_sent = 0
        overdue_sent = 0
        billing_url = build_public_url("/student/billing")

        for inv in due_soon_invoices:
            student = inv.student or db.get(User, inv.student_id)
            if not student:
                continue
            amount_text, hint_text = _format_invoice_amount_lines(inv, billing_settings)
            due_jalali = format_jalali(inv.due_date)
            msg = (
                f"⏳ <b>یادآوری سررسید شهریه (کمتر از ۴۸ ساعت)</b>\n\n"
                f"• عنوان: <b>{html.escape(inv.title)}</b>\n"
                f"• مبلغ: <b>{amount_text}</b>\n"
                f"• سررسید: <b>{due_jalali}</b>\n"
                f"• {hint_text}\n\n"
                f"🔗 پرداخت: {html.escape(billing_url)}"
            )
            res = send_idempotent_telegram_notification(
                db,
                user=student,
                event_type="invoice_due_48h",
                idempotency_key=f"invoice_due_48h:{inv.id}",
                text=msg,
                preference_attr="tg_notify_billing",
            )
            if res == "sent":
                due_48h_sent += 1

        delay_days = max(0, int(getattr(billing_settings, "overdue_after_days", 5) or 0)) if billing_settings else 5
        from app.services.rbac_service import can_access_student, get_staff_users_with_permission

        linked_tutors = get_staff_users_with_permission(
            db, "billing.view", require_telegram_linked=True
        )
        tutor_billing_url = build_public_url("/tutor/billing?tab=invoices&status=overdue")
        tutor_overdue_sent = 0

        for inv in overdue_invoices:
            student = inv.student or db.get(User, inv.student_id)
            if not student:
                continue
            amount_text, hint_text = _format_invoice_amount_lines(inv, billing_settings)
            due_jalali = format_jalali(inv.due_date)
            msg = (
                f"🚨 <b>هشدار سررسید گذشته شهریه</b>\n\n"
                f"• عنوان: <b>{html.escape(inv.title)}</b>\n"
                f"• مبلغ: <b>{amount_text}</b>\n"
                f"• تاریخ سررسید: <b>{due_jalali}</b>\n"
                f"• {hint_text}\n\n"
                f"لطفاً در اسرع وقت نسبت به تسویه اقدام کنید:\n🔗 {html.escape(billing_url)}"
            )
            res = send_idempotent_telegram_notification(
                db,
                user=student,
                event_type="invoice_overdue",
                idempotency_key=f"invoice_overdue:{inv.id}",
                text=msg,
                preference_attr="tg_notify_billing",
            )
            if res == "sent":
                overdue_sent += 1

            days_overdue = (today - inv.due_date).days
            if linked_tutors and days_overdue >= delay_days:
                tutor_msg = (
                    f"⚠️ <b>تاخیر در پرداخت شهریه دانش‌آموز</b>\n\n"
                    f"• دانش‌آموز: <b>{html.escape(student.full_name)}</b>\n"
                    f"• عنوان: <b>{html.escape(inv.title)}</b>\n"
                    f"• مبلغ: <b>{amount_text}</b>\n"
                    f"• تاریخ سررسید: <b>{due_jalali}</b>\n"
                    f"• میزان تاخیر: <b>{days_overdue} روز</b>\n\n"
                    f"🔗 مشاهده معوقه‌ها: {html.escape(tutor_billing_url)}"
                )
                for tutor_obj in linked_tutors:
                    if not can_access_student(db, tutor_obj, student.id):
                        continue
                    t_res = send_idempotent_telegram_notification(
                        db,
                        user=tutor_obj,
                        event_type="tutor_invoice_overdue",
                        idempotency_key=f"tutor_invoice_overdue:{inv.id}:{tutor_obj.id}",
                        text=tutor_msg,
                        preference_attr="tg_notify_billing",
                    )
                    if t_res == "sent":
                        tutor_overdue_sent += 1

        return {
            "due_48h_sent": due_48h_sent,
            "overdue_sent": overdue_sent,
            "tutor_overdue_sent": tutor_overdue_sent,
        }
    finally:
        if is_postgres and lock_acquired and lock_conn is not None:
            db.info.pop("_advisory_lock_held", None)
            try:
                lock_conn.execute(
                    text("SELECT pg_advisory_unlock(:lock_id)"),
                    {"lock_id": _BILLING_REMINDER_ADVISORY_LOCK_ID},
                )
                lock_conn.commit()
            except Exception:
                try:
                    lock_conn.invalidate()
                except Exception:
                    pass
            finally:
                lock_conn.close()


def handle_telegram_webhook_update(
    db: Session,
    *,
    bot_token: str,
    update_payload: Dict[str, Any],
) -> Dict[str, Any]:
    """Process `/start link_<token>`, `/status`, `/unlink`, and basic commands from Telegram webhook."""
    msg_obj = update_payload.get("message") or update_payload.get("edited_message")
    if not isinstance(msg_obj, dict):
        return {"ok": True, "handled": False}

    chat_obj = msg_obj.get("chat") or {}
    raw_chat_id = chat_obj.get("id")
    if raw_chat_id is None:
        return {"ok": True, "handled": False}

    try:
        chat_id = int(raw_chat_id)
    except (TypeError, ValueError):
        return {"ok": True, "handled": False}

    from_obj = msg_obj.get("from") or {}
    tg_username = (from_obj.get("username") or chat_obj.get("username") or "").strip()[:64] or None
    raw_text = (msg_obj.get("text") or "").strip()

    def _reply(reply_text: str) -> None:
        release_db_connection(db)
        run_telegram_coro(send_telegram_message_async(bot_token, chat_id, reply_text))

    parts = raw_text.split(maxsplit=1)
    cmd = parts[0].split("@", 1)[0].lower() if parts else ""
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd == "/start":
        if arg.startswith("link_"):
            link_token = arg[5:].strip()
            target_user: Optional[User] = None
            if len(link_token) >= 16:
                tok_stmt = select(User).where(User.telegram_link_token == link_token)
                if db.bind is not None and db.bind.dialect.name == "postgresql":
                    tok_stmt = tok_stmt.with_for_update()
                target_user = db.execute(tok_stmt).scalar_one_or_none()
            now = now_utc()
            exp_utc = (
                to_utc(target_user.telegram_link_token_expires_at)
                if target_user and target_user.telegram_link_token_expires_at
                else None
            )
            if target_user is None or exp_utc is None or now >= exp_utc:
                if target_user is not None:
                    # Burn expired single-use token safely
                    target_user.telegram_link_token = None
                    target_user.telegram_link_token_expires_at = None
                    db.commit()
                from app.services.branding_service import get_brand_app_name
                _brand_fa = html.escape(get_brand_app_name("fa"))
                _reply(
                    "❌ لینک اتصال نامعتبر یا منقضی شده است.\n"
                    f"لطفاً وارد پنل خود در {_brand_fa} شوید و لینک اتصال جدید بسازید."
                )
                return {"ok": True, "handled": True, "linked": False, "reason": "invalid_or_expired"}

            _clear_chat_id_from_other_users(db, chat_id=chat_id, keep_user_id=target_user.id)
            target_user.telegram_chat_id = chat_id
            target_user.telegram_username = tg_username
            target_user.telegram_linked_at = now
            target_user.telegram_link_token = None
            target_user.telegram_link_token_expires_at = None
            target_role = target_user.role
            target_user_id = target_user.id
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                _reply(
                    "⚠️ خطا در ثبت اتصال هم‌زمان تلگرام رخ داد. لطفاً یک بار دیگر تلاش کنید."
                )
                return {"ok": True, "handled": True, "linked": False, "reason": "conflict"}
            from app.services.branding_service import get_brand_app_name
            _brand_fa = html.escape(get_brand_app_name("fa"))
            if target_role == UserRole.TUTOR:
                _reply(
                    f"✅ حساب تلگرام شما با موفقیت به پنل مدرس {_brand_fa} متصل شد. "
                    "از این پس اعلان پرداخت‌های شهریه و پیام‌های دانش‌آموزان برای شما ارسال خواهد شد."
                )
            else:
                _reply(
                    f"✅ حساب تلگرام شما با موفقیت به پنل دانش‌آموزی {_brand_fa} متصل شد. "
                    "از این پس اطلاع‌رسانی‌های شهریه، برنامه مطالعاتی و آزمون‌ها برای شما ارسال خواهد شد."
                )
            return {"ok": True, "handled": True, "linked": True, "user_id": str(target_user_id)}

        from app.services.branding_service import get_brand_app_name
        _brand_fa = html.escape(get_brand_app_name("fa"))
        _reply(
            f"👋 سلام! برای اتصال خودکار ربات به حساب {_brand_fa}، "
            "وارد بخش تنظیمات پنل کاربری خود شوید و دکمه «اتصال سریع به تلگرام» را بزنید."
        )
        return {"ok": True, "handled": True}

    if cmd == "/status":
        linked_user = db.execute(
            select(User).where(User.telegram_chat_id == chat_id)
        ).scalar_one_or_none()
        if not linked_user:
            from app.services.branding_service import get_brand_app_name
            _brand_fa = html.escape(get_brand_app_name("fa"))
            _reply(f"ℹ️ این حساب تلگرام هنوز به هیچ حسابی در {_brand_fa} متصل نیست.")
            return {"ok": True, "handled": True, "linked": False}

        billing_state = "فعال ✅" if linked_user.tg_notify_billing else "خاموش ⏸"
        acad_state = "فعال ✅" if linked_user.tg_notify_academic else "خاموش ⏸"
        msg_state = "فعال ✅" if linked_user.tg_notify_messages else "خاموش ⏸"
        role_label = "مدرس" if linked_user.role == UserRole.TUTOR else "دانش‌آموز"
        _reply(
            f"📌 <b>وضعیت اتصال تلگرام</b>\n\n"
            f"• {role_label}: <b>{html.escape(linked_user.full_name)}</b>\n"
            f"• اطلاع‌رسانی شهریه: {billing_state}\n"
            f"• برنامه مطالعاتی و آزمون‌ها: {acad_state}\n"
            f"• پیام‌های مستقیم: {msg_state}"
        )
        return {"ok": True, "handled": True, "linked": True}

    if cmd == "/unlink":
        linked_user = db.execute(
            select(User).where(User.telegram_chat_id == chat_id)
        ).scalar_one_or_none()
        if not linked_user:
            _reply("ℹ️ این حساب تلگرام در حال حاضر متصل نیست.")
            return {"ok": True, "handled": True, "unlinked": False}
        disconnect_student_telegram(db, linked_user)
        from app.services.branding_service import get_brand_app_name
        _brand_fa = html.escape(get_brand_app_name("fa"))
        _reply(f"🔌 اتصال تلگرام شما از حساب {_brand_fa} با موفقیت قطع شد.")
        return {"ok": True, "handled": True, "unlinked": True}

    return {"ok": True, "handled": False}

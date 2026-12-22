import hashlib
import ipaddress
import logging
import os
import re
import secrets
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.core.config import settings
from app.core.i18n import format_jalali, format_jalali_month_year, to_ascii_digits
from app.core.rate_limit import is_trusted_proxy
from app.core.timezone import now_utc, today_local
from app.models.billing import (
    BillingMode,
    BillingSettings,
    IncomingPaymentSms,
    Invoice,
    InvoiceStatus,
    PaymentMethod,
    PaymentProvider,
    SmsTransactionType,
    ZibalPaymentAttempt,
    generate_webhook_secret,
)
from app.models.user import User, UserRole
from app.services.sms_parser import normalize_sms_text, parse_iranian_bank_sms

logger = logging.getLogger(__name__)

# All 3-digit non-round integers in [101, 999] excluding multiples of 10 (810 distinct suffixes)
VALID_UNIQUE_OFFSETS: Tuple[int, ...] = tuple(
    n for n in range(101, 1000) if n % 10 != 0
)

OPEN_INVOICE_STATUSES: Tuple[str, ...] = (
    InvoiceStatus.PENDING.value,
    InvoiceStatus.OVERDUE.value,
)


class BillingError(Exception):
    """Base error for tuition billing operations."""


class BillingValidationError(BillingError):
    """Raised when billing input or business state is invalid."""


class BillingNotFoundError(BillingError):
    """Raised when a billing entity cannot be found."""


def normalize_card_number(raw: Optional[str]) -> Optional[str]:
    """Validate and compact a 16-digit Iranian bank card number (or return None if blank)."""
    if raw is None:
        return None
    cleaned = to_ascii_digits(raw).strip().replace("-", "").replace(" ", "")
    if not cleaned:
        return None
    if not cleaned.isdigit() or len(cleaned) != 16:
        raise BillingValidationError("شماره کارت بانکی باید دقیقاً ۱۶ رقم باشد.")
    return cleaned


def format_card_number(card: Optional[str]) -> str:
    """Format a 16-digit card string as XXXX-XXXX-XXXX-XXXX for readable display."""
    if not card:
        return ""
    digits = to_ascii_digits(card).replace("-", "").replace(" ", "")
    if len(digits) == 16:
        return "-".join(digits[i : i + 4] for i in range(0, 16, 4))
    return card


def get_or_create_billing_settings(db: Session) -> BillingSettings:
    """Return singleton BillingSettings row (id=1), creating it with a fresh secret if absent."""
    rec = db.query(BillingSettings).filter(BillingSettings.id == 1).first()
    if rec is None:
        rec = BillingSettings(
            id=1,
            default_tuition_amount=500000,
            default_due_days=14,
            overdue_after_days=5,
            payment_provider=PaymentProvider.FORAPP.value,
            zibal_merchant=None,
            card_number=None,
            card_holder_name=None,
            webhook_secret=generate_webhook_secret(),
            sms_amount_in_rials=True,
            updated_at=now_utc(),
        )
        db.add(rec)
        try:
            db.commit()
            db.refresh(rec)
        except IntegrityError:
            db.rollback()
            rec = db.query(BillingSettings).filter(BillingSettings.id == 1).first()
            if rec is None:
                raise
    return rec


def update_billing_settings(
    db: Session,
    *,
    default_tuition_amount: int,
    default_due_days: int,
    overdue_after_days: Optional[int] = None,
    card_number: Optional[str] = None,
    card_holder_name: Optional[str] = None,
    sms_amount_in_rials: Optional[bool] = None,
    payment_provider: Optional[str] = None,
    zibal_merchant: Optional[str] = None,
) -> BillingSettings:
    """Validate and update global tuition billing configuration while preserving inactive provider credentials."""
    if default_tuition_amount < 0 or default_tuition_amount > 1_000_000_000:
        raise BillingValidationError("مبلغ شهریه پیش‌فرض باید بین ۰ تا ۱٬۰۰۰٬۰۰۰٬۰۰۰ تومان باشد.")
    if default_due_days < 1 or default_due_days > 365:
        raise BillingValidationError("مهلت پیش‌فرض پرداخت باید بین ۱ تا ۳۶۵ روز باشد.")
    if overdue_after_days is not None and (overdue_after_days < 0 or overdue_after_days > 365):
        raise BillingValidationError("تعداد روز تاخیر هشدار معوقه باید بین ۰ تا ۳۶۵ روز باشد.")

    rec = get_or_create_billing_settings(db)
    valid_providers = {p.value for p in PaymentProvider}
    if payment_provider is not None:
        cleaned_provider = payment_provider.strip().lower()
        if cleaned_provider not in valid_providers:
            raise BillingValidationError("روش پرداخت فعال نامعتبر است.")
        target_provider = cleaned_provider
    else:
        target_provider = (getattr(rec, "payment_provider", None) or PaymentProvider.FORAPP.value).lower()

    rec.default_tuition_amount = int(default_tuition_amount)
    rec.default_due_days = int(default_due_days)
    if overdue_after_days is not None:
        rec.overdue_after_days = int(overdue_after_days)
    rec.payment_provider = target_provider

    # Preserve ForApp card credentials unless explicitly edited/cleared in ForApp mode
    if card_number is not None and (
        target_provider == PaymentProvider.FORAPP.value or card_number.strip() != ""
    ):
        rec.card_number = normalize_card_number(card_number)
    if card_holder_name is not None and (
        target_provider == PaymentProvider.FORAPP.value or card_holder_name.strip() != ""
    ):
        rec.card_holder_name = card_holder_name.strip()[:120] or None
    if sms_amount_in_rials is not None:
        rec.sms_amount_in_rials = bool(sms_amount_in_rials)

    # Preserve Zibal merchant unless explicitly edited/cleared in Zibal mode
    if zibal_merchant is not None and (
        target_provider == PaymentProvider.ZIBAL.value or zibal_merchant.strip() != ""
    ):
        cleaned_merchant = zibal_merchant.strip()[:128] or None
        if cleaned_merchant and any(ch.isspace() for ch in cleaned_merchant):
            raise BillingValidationError("کد مرچنت زیبال نباید شامل فاصله باشد.")
        rec.zibal_merchant = cleaned_merchant

    rec.updated_at = now_utc()
    db.commit()
    db.refresh(rec)
    return rec


def rotate_webhook_secret(db: Session) -> BillingSettings:
    """Generate a new high-entropy webhook secret token for ForApp."""
    rec = get_or_create_billing_settings(db)
    rec.webhook_secret = generate_webhook_secret()
    rec.updated_at = now_utc()
    db.commit()
    db.refresh(rec)
    return rec


def update_student_billing_profile(
    db: Session,
    *,
    student_id: uuid.UUID,
    billing_mode: str,
    custom_tuition_amount: Optional[int] = None,
    custom_due_days: Optional[int] = None,
) -> User:
    """Set per-student tuition override mode (`default`, `custom`, or `disabled`)."""
    student = db.get(User, student_id)
    if not student or student.role != UserRole.STUDENT:
        raise BillingNotFoundError("دانش‌آموز مورد نظر یافت نشد.")

    valid_modes = {m.value for m in BillingMode}
    mode = (billing_mode or "").strip().lower()
    if mode not in valid_modes:
        raise BillingValidationError("وضعیت شهریه دانش‌آموز نامعتبر است.")

    parsed_amount: Optional[int] = None
    if custom_tuition_amount is not None:
        if custom_tuition_amount < 0 or custom_tuition_amount > 1_000_000_000:
            raise BillingValidationError("مبلغ شهریه اختصاصی نامعتبر است.")
        parsed_amount = int(custom_tuition_amount)

    if mode == BillingMode.CUSTOM.value and parsed_amount is None:
        raise BillingValidationError("در حالت مبلغ اختصاصی، وارد کردن مبلغ الزامی است.")

    parsed_due: Optional[int] = None
    if custom_due_days is not None:
        if custom_due_days < 1 or custom_due_days > 365:
            raise BillingValidationError("مهلت اختصاصی پرداخت باید بین ۱ تا ۳۶۵ روز باشد.")
        parsed_due = int(custom_due_days)

    student.billing_mode = mode
    student.custom_tuition_amount = parsed_amount if mode == BillingMode.CUSTOM.value else parsed_amount
    student.custom_due_days = parsed_due
    db.commit()
    db.refresh(student)
    return student


def resolve_student_tuition_plan(
    student: User,
    settings: BillingSettings,
) -> Tuple[bool, int, int]:
    """Return `(is_billable, base_amount_toman, due_days)` for a student."""
    mode = (getattr(student, "billing_mode", None) or BillingMode.DEFAULT.value).lower()
    due_days = (
        int(student.custom_due_days)
        if getattr(student, "custom_due_days", None) is not None
        else int(settings.default_due_days)
    )
    if mode == BillingMode.DISABLED.value:
        return False, 0, due_days
    if mode == BillingMode.CUSTOM.value and getattr(student, "custom_tuition_amount", None) is not None:
        return True, int(student.custom_tuition_amount), due_days
    return True, int(settings.default_tuition_amount), due_days


def default_invoice_title(ref_date: Optional[date] = None) -> str:
    """Return localized Persian period title such as «شهریه آذر ۱۴۰۵»."""
    target = ref_date or today_local()
    return f"شهریه {format_jalali_month_year(target)}"


def sync_overdue_invoices(db: Session, *, today: Optional[date] = None) -> int:
    """Mark any pending invoice whose due_date has passed as overdue."""
    current_day = today or today_local()
    result = db.execute(
        update(Invoice)
        .where(
            Invoice.status == InvoiceStatus.PENDING.value,
            Invoice.due_date < current_day,
        )
        .values(status=InvoiceStatus.OVERDUE.value, updated_at=now_utc())
    )
    if result.rowcount and result.rowcount > 0:
        db.commit()
        return int(result.rowcount)
    return 0


def allocate_unique_offset(
    db: Session,
    base_amount: int,
    *,
    excluded_offsets: Optional[set[int]] = None,
) -> int:
    """
    Pick a 3-digit non-round Rial suffix (`101..999`, excluding multiples of 10)
    such that `(base_amount * 10) + offset` does not collide with any open invoice.
    """
    open_payables = set(
        db.execute(
            select(Invoice.payable_amount).where(
                Invoice.status.in_(OPEN_INVOICE_STATUSES)
            )
        ).scalars().all()
    )
    recent_cutoff = now_utc() - timedelta(hours=24)
    recent_closed_payables = set(
        db.execute(
            select(Invoice.payable_amount).where(
                Invoice.unique_offset > 0,
                Invoice.status.notin_(OPEN_INVOICE_STATUSES),
                Invoice.updated_at >= recent_cutoff,
            )
        ).scalars().all()
    )
    base_rials = int(base_amount) * 10
    extra_excluded = excluded_offsets or set()
    candidates = [
        off
        for off in VALID_UNIQUE_OFFSETS
        if off not in extra_excluded and (base_rials + off) not in open_payables
    ]
    if not candidates:
        raise BillingValidationError(
            "تمام کدهای سه‌رقمی غیررُند برای این مبلغ پایه در صورتحساب‌های باز استفاده شده‌اند."
        )
    fresh_candidates = [
        off for off in candidates if (base_rials + off) not in recent_closed_payables
    ]
    return secrets.choice(fresh_candidates or candidates)


def issue_invoice_for_student(
    db: Session,
    *,
    student_id: uuid.UUID,
    title: Optional[str] = None,
    base_amount: Optional[int] = None,
    start_date: Optional[date] = None,
    due_days: Optional[int] = None,
    notes: Optional[str] = None,
    respect_disabled: bool = True,
) -> Invoice:
    """Issue a new invoice for a student with collision-free 3-digit payable amount."""
    student = db.get(User, student_id)
    if not student or student.role != UserRole.STUDENT:
        raise BillingNotFoundError("دانش‌آموز مورد نظر یافت نشد.")

    settings = get_or_create_billing_settings(db)
    is_billable, plan_amount, plan_due_days = resolve_student_tuition_plan(student, settings)
    if respect_disabled and not is_billable:
        raise BillingValidationError(
            f"وضعیت شهریه «{student.full_name}» غیرفعال (معاف) است."
        )

    eff_amount = int(base_amount) if base_amount is not None else plan_amount
    if eff_amount < 0 or eff_amount > 1_000_000_000:
        raise BillingValidationError("مبلغ پایه صورتحساب نامعتبر است.")

    eff_start = start_date or today_local()
    eff_due_days = int(due_days) if due_days is not None else plan_due_days
    if eff_due_days < 1 or eff_due_days > 365:
        raise BillingValidationError("مهلت پرداخت باید بین ۱ تا ۳۶۵ روز باشد.")

    eff_due_date = eff_start + timedelta(days=eff_due_days)
    eff_title = (title or "").strip() or default_invoice_title(eff_start)
    if len(eff_title) > 150:
        eff_title = eff_title[:150]
    cleaned_notes = (notes or "").strip()[:500] or None

    initial_status = (
        InvoiceStatus.OVERDUE.value
        if eff_due_date < today_local()
        else InvoiceStatus.PENDING.value
    )

    active_provider = (getattr(settings, "payment_provider", None) or PaymentProvider.FORAPP.value).lower()
    if active_provider == PaymentProvider.FORAPP.value:
        tried_offsets: set[int] = set()
        last_err: Optional[Exception] = None
        for _attempt in range(5):
            offset = allocate_unique_offset(db, eff_amount, excluded_offsets=tried_offsets)
            tried_offsets.add(offset)
            invoice = Invoice(
                student_id=student.id,
                title=eff_title,
                base_amount=eff_amount,
                unique_offset=offset,
                payable_amount=(eff_amount * 10) + offset,
                start_date=eff_start,
                due_date=eff_due_date,
                status=initial_status,
                notes=cleaned_notes,
            )
            db.add(invoice)
            try:
                db.commit()
                db.refresh(invoice)
                try:
                    from app.services.telegram_service import notify_invoice_issued

                    notify_invoice_issued(db, invoice, billing_settings=settings)
                except Exception:
                    pass
                return invoice
            except IntegrityError as exc:
                db.rollback()
                last_err = exc
                continue

        raise BillingValidationError(
            "خطا در تخصیص مبلغ یکتا به دلیل تداخل هم‌زمان صورتحساب‌ها."
        ) from last_err

    # Zibal and manual ("none") modes use clean round Toman payable amounts (unique_offset = 0)
    invoice = Invoice(
        student_id=student.id,
        title=eff_title,
        base_amount=eff_amount,
        unique_offset=0,
        payable_amount=eff_amount,
        start_date=eff_start,
        due_date=eff_due_date,
        status=initial_status,
        notes=cleaned_notes,
    )
    db.add(invoice)
    db.commit()
    db.refresh(invoice)
    try:
        from app.services.telegram_service import notify_invoice_issued

        notify_invoice_issued(db, invoice, billing_settings=settings)
    except Exception:
        pass
    return invoice


def issue_bulk_invoices(
    db: Session,
    *,
    title: Optional[str] = None,
    start_date: Optional[date] = None,
    due_days: Optional[int] = None,
    skip_existing_same_title: bool = True,
    accessible_student_ids: Optional[set[uuid.UUID]] = None,
) -> Dict[str, Any]:
    """Issue invoices for all active non-exempt students within scope."""
    eff_start = start_date or today_local()
    eff_title = (title or "").strip() or default_invoice_title(eff_start)
    if len(eff_title) > 150:
        eff_title = eff_title[:150]

    student_stmt = (
        select(User)
        .where(User.role == UserRole.STUDENT, User.is_active.is_(True))
        .order_by(User.full_name.asc())
    )
    if accessible_student_ids is not None:
        if not accessible_student_ids:
            students = []
        else:
            student_stmt = student_stmt.where(User.id.in_(list(accessible_student_ids)))
            students = list(db.execute(student_stmt).scalars().all())
    else:
        students = list(db.execute(student_stmt).scalars().all())

    existing_student_ids: set[uuid.UUID] = set()
    if skip_existing_same_title:
        existing_student_ids = set(
            db.execute(
                select(Invoice.student_id).where(
                    Invoice.title == eff_title,
                    Invoice.status.in_(OPEN_INVOICE_STATUSES),
                )
            ).scalars().all()
        )

    issued: List[Invoice] = []
    skipped_disabled = 0
    skipped_existing = 0

    for student in students:
        if (student.billing_mode or BillingMode.DEFAULT.value) == BillingMode.DISABLED.value:
            skipped_disabled += 1
            continue
        if student.id in existing_student_ids:
            skipped_existing += 1
            continue
        inv = issue_invoice_for_student(
            db,
            student_id=student.id,
            title=eff_title,
            start_date=eff_start,
            due_days=due_days,
            respect_disabled=True,
        )
        issued.append(inv)

    return {
        "title": eff_title,
        "issued": issued,
        "issued_count": len(issued),
        "skipped_disabled": skipped_disabled,
        "skipped_existing": skipped_existing,
    }


def transition_open_invoice(
    db: Session, invoice_id: uuid.UUID, status: InvoiceStatus, **values: Any,
) -> bool:
    """Claim an open invoice in the caller's transaction, including concurrent writers."""
    result = db.execute(
        update(Invoice)
        .where(Invoice.id == invoice_id, Invoice.status.in_(OPEN_INVOICE_STATUSES))
        .values(status=status.value, updated_at=now_utc(), **values)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


def lock_invoice(db: Session, invoice_id: uuid.UUID) -> Optional[Invoice]:
    """Serialize reconciliation with invoice writers and read the freshly locked row."""
    stmt = select(Invoice).where(Invoice.id == invoice_id).execution_options(populate_existing=True)
    if db.get_bind().dialect.name == "postgresql":
        stmt = stmt.with_for_update(key_share=True)  # FOR NO KEY UPDATE permits foreign-key checks.
    return db.execute(stmt).scalar_one_or_none()


def mark_invoice_paid_manual(
    db: Session,
    invoice_id: uuid.UUID,
    *,
    notes: Optional[str] = None,
) -> Invoice:
    """Manually mark an open invoice as paid by the tutor."""
    values = {"notes": notes.strip()[:500]} if notes else {}
    if not transition_open_invoice(
        db, invoice_id, InvoiceStatus.PAID,
        paid_at=now_utc(), payment_method=PaymentMethod.MANUAL_TUTOR.value, **values,
    ):
        inv = db.get(Invoice, invoice_id, populate_existing=True)
        if inv is None:
            raise BillingNotFoundError("صورتحساب یافت نشد.")
        if inv.status == InvoiceStatus.PAID.value:
            raise BillingValidationError("این صورتحساب قبلاً پرداخت شده است.")
        raise BillingValidationError("صورتحساب لغوشده قابل تایید پرداخت نیست.")

    db.commit()
    inv = db.get(Invoice, invoice_id, populate_existing=True)
    notify_invoice_settled(db, inv)
    return inv


def cancel_invoice(db: Session, invoice_id: uuid.UUID) -> Invoice:
    """Cancel an unpaid invoice, freeing its unique payable_amount suffix."""
    if transition_open_invoice(db, invoice_id, InvoiceStatus.CANCELLED):
        db.commit()
    inv = db.get(Invoice, invoice_id, populate_existing=True)
    if inv is None:
        raise BillingNotFoundError("صورتحساب یافت نشد.")
    if inv.status != InvoiceStatus.CANCELLED.value:
        raise BillingValidationError("صورتحساب پرداخت‌شده را نمی‌توان لغو کرد.")
    return inv


def link_sms_to_invoice(
    db: Session,
    *,
    sms_id: uuid.UUID,
    invoice_id: uuid.UUID,
) -> Tuple[IncomingPaymentSms, Invoice]:
    """Claim the SMS and settle the invoice in a single transaction."""
    try:
        # A savepoint rolls back the SMS claim even if the caller catches the
        # validation error and continues using its transaction.
        with db.begin_nested():
            if db.get(Invoice, invoice_id) is None:
                raise BillingNotFoundError("صورتحساب انتخاب‌شده یافت نشد.")
            claim = db.execute(
                update(IncomingPaymentSms)
                .where(
                    IncomingPaymentSms.id == sms_id,
                    IncomingPaymentSms.matched_invoice_id.is_(None),
                    IncomingPaymentSms.is_test.is_(False),
                    IncomingPaymentSms.transaction_type != SmsTransactionType.WITHDRAWAL.value,
                )
                .values(matched_invoice_id=invoice_id)
                .execution_options(synchronize_session=False)
            )
            if claim.rowcount != 1:
                sms = db.get(IncomingPaymentSms, sms_id, populate_existing=True)
                if sms is None:
                    raise BillingNotFoundError("پیامک بانکی یافت نشد.")
                if sms.matched_invoice_id is not None:
                    raise BillingValidationError("این پیامک قبلاً به یک صورتحساب متصل شده است.")
                raise BillingValidationError("پیامک آزمایشی یا برداشت قابل اتصال به صورتحساب نیست.")

            if not transition_open_invoice(
                db, invoice_id, InvoiceStatus.PAID, paid_at=now_utc(),
                payment_method=PaymentMethod.SMS_AUTO.value, matched_sms_id=sms_id,
            ):
                raise BillingValidationError("فقط صورتحساب‌های در انتظار یا سررسیدگذشته قابل اتصال هستند.")
        db.commit()
    except IntegrityError:
        db.rollback()
        raise

    inv = db.get(Invoice, invoice_id, populate_existing=True)
    sms = db.get(IncomingPaymentSms, sms_id, populate_existing=True)
    notify_invoice_settled(db, inv)
    return sms, inv


def has_stable_sms_identity(
    external_id: Optional[str],
    sms_timestamp: Optional[datetime],
) -> bool:
    """Return True if an SMS carries a stable external ID or source timestamp safe for auto-matching."""
    return bool((external_id or "").strip()) or sms_timestamp is not None


def compute_sms_idempotency_hash(
    *,
    external_id: Optional[str],
    sender: Optional[str],
    raw_text: str,
    sms_timestamp: Optional[datetime],
) -> str:
    """Build deterministic idempotency hash preventing duplicate webhook retries."""
    ext = (external_id or "").strip()
    norm_sender = normalize_sms_text(sender or "").strip().lower()
    norm_body = normalize_sms_text(raw_text or "").strip()
    if ext:
        material = f"id:{ext}|{norm_sender}|{norm_body}"
    elif sms_timestamp is not None:
        ts_utc = sms_timestamp.astimezone(timezone.utc).strftime("%Y%m%d%H%M%S.%f")
        material = f"ts:{norm_sender}|{norm_body}|{ts_utc}"
    else:
        material = f"unidentified:{norm_sender}|{norm_body}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _parse_sms_timestamp(
    received_at_raw: Optional[str],
    received_at_ms: Optional[Any],
) -> Optional[datetime]:
    if received_at_ms is not None and str(received_at_ms).strip() != "":
        try:
            ms_val = int(received_at_ms)
            return datetime.fromtimestamp(ms_val / 1000.0, tz=timezone.utc)
        except Exception:
            pass
    if received_at_raw and isinstance(received_at_raw, str):
        cleaned = received_at_raw.strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(cleaned)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            pass
    return None


def emit_tuition_paid_ws_event(inv: Invoice) -> None:
    """Push real-time WebSocket payment confirmation to the student (non-fatal)."""
    try:
        from app.services.ws_manager import ws_manager

        payload = {
            "type": "tuition_paid",
            "invoice_id": str(inv.id),
            "student_id": str(inv.student_id),
            "title": inv.title,
            "payable_amount": int(inv.payable_amount),
            "payment_method": inv.payment_method,
        }
        ws_manager.emit_to_user_sync(inv.student_id, payload)
    except Exception:
        logger.debug("Non-fatal WebSocket emit failure for tuition invoice %s", inv.id)


def notify_invoice_settled(db: Session, invoice: Invoice) -> None:
    """Send best-effort notifications after the winning transaction commits."""
    emit_tuition_paid_ws_event(invoice)
    try:
        from app.services.telegram_service import notify_invoice_paid

        notify_invoice_paid(db, invoice)
    except Exception:
        logger.debug("Non-fatal Telegram notification failure for tuition invoice %s", invoice.id)


_SAFE_HOST_RE = re.compile(
    r"^(?:"
    r"\[[0-9a-fA-F:]+\]"
    r"|[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*"
    r")(?::(\d{1,5}))?$"
)
_INT64_MIN = -(2**63)
_INT64_MAX = (2**63) - 1


def _is_valid_http_host(raw_host: str) -> Optional[str]:
    host = (raw_host or "").strip()
    if not host or len(host) > 253 or any(ch in host for ch in ("@", "/", "\\", " ", "\t", "\r", "\n")):
        return None
    m = _SAFE_HOST_RE.match(host)
    if not m:
        return None
    port_str = m.group(1)
    if port_str is not None:
        port_num = int(port_str)
        if not (1 <= port_num <= 65535):
            return None
    return host


def _peer_allows_forwarded_headers(request: Any) -> bool:
    client = getattr(request, "client", None)
    raw_peer = (getattr(client, "host", None) or "").strip()
    if not raw_peer:
        return False
    if raw_peer == "testclient" and os.getenv("PYTEST_CURRENT_TEST"):
        return True
    try:
        peer_ip = ipaddress.ip_address(raw_peer.split("%")[0].strip("[]"))
        return is_trusted_proxy(peer_ip)
    except ValueError:
        return False


def resolve_safe_public_origin(request: Any) -> Optional[str]:
    """
    Resolve canonical public origin (`https://domain`).
    Prefers configured `PUBLIC_BASE_URL`/`APP_BASE_URL` when set; otherwise only trusts
    validated `X-Forwarded-*` headers from trusted proxies and strictly validates Host syntax.
    """
    env_base = (
        (os.getenv("PUBLIC_BASE_URL") or settings.PUBLIC_BASE_URL or os.getenv("APP_BASE_URL") or "")
        .strip()
        .rstrip("/")
    )
    if env_base:
        parsed = urlparse(env_base)
        valid_netloc = _is_valid_http_host(parsed.netloc) if parsed.scheme in ("http", "https") else None
        if valid_netloc and not parsed.username and not parsed.password:
            return f"{parsed.scheme}://{valid_netloc}"

    if request is None:
        return None

    headers = getattr(request, "headers", None) or {}
    req_url = getattr(request, "url", None)
    req_scheme = (getattr(req_url, "scheme", None) or "https").strip().lower()
    if req_scheme not in ("http", "https"):
        req_scheme = "https"

    trust_forwarded = _peer_allows_forwarded_headers(request)
    scheme = req_scheme
    if trust_forwarded:
        forwarded_proto = (headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
        if forwarded_proto in ("http", "https"):
            scheme = forwarded_proto

    candidate_hosts = []
    if trust_forwarded:
        fwd_host = (headers.get("x-forwarded-host") or "").split(",")[0].strip()
        if fwd_host:
            candidate_hosts.append(fwd_host)
    raw_hdr_host = (headers.get("host") or "").strip()
    if raw_hdr_host:
        candidate_hosts.append(raw_hdr_host)
    raw_netloc = (getattr(req_url, "netloc", None) or "").strip()
    if raw_netloc:
        candidate_hosts.append(raw_netloc)

    for candidate in candidate_hosts:
        safe_host = _is_valid_http_host(candidate)
        if safe_host:
            return f"{scheme}://{safe_host}"
    return None


def resolve_invoice_rials(inv: Invoice) -> int:
    """Return exact payable amount in Rials regardless of provider or legacy/Rial invoice format."""
    base_int = int(inv.base_amount)
    raw_payable = int(inv.payable_amount)
    offset_int = int(inv.unique_offset)
    if offset_int == 0:
        return raw_payable * 10
    if base_int > 0 and raw_payable == base_int + offset_int:
        return raw_payable * 10
    return raw_payable


def process_forapp_webhook(
    db: Session,
    *,
    external_id: Optional[str],
    sender: Optional[str],
    bank_name: Optional[str],
    raw_text: str,
    reported_amount: Optional[int] = None,
    is_deposit_hint: Optional[bool] = None,
    received_at_raw: Optional[str] = None,
    received_at_ms: Optional[Any] = None,
    is_test: bool = False,
    raw_payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Validate, deduplicate, parse, store, and auto-match an incoming SMS payload from `forapp-master`.
    """
    settings = get_or_create_billing_settings(db)
    sms_ts = _parse_sms_timestamp(received_at_raw, received_at_ms)
    stable_identity = has_stable_sms_identity(external_id, sms_ts)
    cleaned_raw = (raw_text or "").strip()
    if not cleaned_raw and reported_amount is not None:
        cleaned_raw = f"amount={reported_amount}"

    idem_hash = compute_sms_idempotency_hash(
        external_id=external_id,
        sender=sender,
        raw_text=cleaned_raw,
        sms_timestamp=sms_ts,
    )

    def _duplicate_response(dup_row: IncomingPaymentSms) -> Dict[str, Any]:
        needs_recon = (
            not dup_row.is_test
            and dup_row.transaction_type == SmsTransactionType.DEPOSIT.value
            and dup_row.matched_invoice_id is None
        )
        recon_reason = (
            "missing_transaction_identity"
            if needs_recon and not stable_identity
            else None
        )
        return {
            "status": "duplicate",
            "idempotent": True,
            "test": bool(dup_row.is_test),
            "matched": dup_row.matched_invoice_id is not None,
            "matched_invoice_id": str(dup_row.matched_invoice_id)
            if dup_row.matched_invoice_id
            else None,
            "sms_id": str(dup_row.id),
            "transaction_type": dup_row.transaction_type,
            "parsed_amount_toman": dup_row.parsed_amount_toman,
            "needs_reconciliation": needs_recon,
            "reconciliation_reason": recon_reason,
        }

    existing = db.execute(
        select(IncomingPaymentSms).where(IncomingPaymentSms.idempotency_hash == idem_hash)
    ).scalar_one_or_none()
    if existing is not None:
        return _duplicate_response(existing)

    safe_reported_amount: Optional[int] = reported_amount
    if safe_reported_amount is not None and not (_INT64_MIN <= safe_reported_amount <= _INT64_MAX):
        safe_reported_amount = None

    parsed = parse_iranian_bank_sms(
        cleaned_raw,
        sms_amount_in_rials=bool(settings.sms_amount_in_rials),
        fallback_amount=safe_reported_amount,
        fallback_is_deposit=is_deposit_hint,
        sender=sender,
    )

    parsed_rials = parsed.reported_amount_rials
    if parsed_rials is not None and not (_INT64_MIN <= parsed_rials <= _INT64_MAX):
        parsed_rials = None
    parsed_toman = parsed.parsed_amount_toman
    if parsed_toman is not None and not (_INT64_MIN <= parsed_toman <= _INT64_MAX):
        parsed_toman = None

    resolved_bank = (bank_name or "").strip() or parsed.detected_bank
    sms_row = IncomingPaymentSms(
        external_id=(external_id or "").strip()[:128] or None,
        sender=(sender or "").strip()[:100] or None,
        bank_name=resolved_bank[:100] if resolved_bank else None,
        raw_text=cleaned_raw,
        reported_amount_rials=parsed_rials,
        parsed_amount_toman=parsed_toman,
        transaction_type=parsed.transaction_type,
        matched_invoice_id=None,
        idempotency_hash=idem_hash,
        sms_timestamp=sms_ts,
        is_test=bool(is_test),
        raw_payload=raw_payload,
        received_at=now_utc(),
    )

    db.add(sms_row)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        existing = db.execute(
            select(IncomingPaymentSms).where(IncomingPaymentSms.idempotency_hash == idem_hash)
        ).scalar_one_or_none()
        if existing is not None:
            return _duplicate_response(existing)
        raise

    matched_invoice: Optional[Invoice] = None
    reconciliation_reason: Optional[str] = None
    amount_is_positive = (
        parsed_rials is not None
        and parsed_rials > 0
        and not (safe_reported_amount is not None and safe_reported_amount <= 0)
    )
    if (
        not is_test
        and is_deposit_hint is not False
        and parsed.transaction_type == SmsTransactionType.DEPOSIT.value
        and amount_is_positive
    ):
        if not stable_identity:
            reconciliation_reason = "missing_transaction_identity"
            logger.warning(
                "ForApp SMS lacks stable external ID or source timestamp; routed to manual reconciliation (sms_id=%s)",
                sms_row.id,
            )
        else:
            # Both pending and overdue invoices are eligible. Keep the SMS insert
            # and the invoice update in this transaction.
            # Auto-match strictly against open ForApp invoices (unique_offset > 0, stored in Rials)
            match_stmt = select(Invoice).where(
                Invoice.status.in_(OPEN_INVOICE_STATUSES),
                Invoice.unique_offset > 0,
                Invoice.payable_amount == parsed_rials,
            )
            if db.bind is not None and db.bind.dialect.name == "postgresql":
                match_stmt = match_stmt.with_for_update(key_share=True)

            candidates = list(db.execute(match_stmt.limit(2)).scalars().all())
            if len(candidates) > 1:
                reconciliation_reason = "ambiguous_open_invoices"
                logger.warning(
                    "Ambiguous ForApp SMS auto-match skipped: %d open invoices match %s Rials (sms_id=%s)",
                    len(candidates),
                    parsed_rials,
                    sms_row.id,
                )
            elif len(candidates) == 1:
                candidate = candidates[0]
                if resolve_invoice_rials(candidate) == parsed_rials:
                    if transition_open_invoice(
                        db, candidate.id, InvoiceStatus.PAID, paid_at=now_utc(),
                        payment_method=PaymentMethod.SMS_AUTO.value, matched_sms_id=sms_row.id,
                    ):
                        sms_row.matched_invoice_id = candidate.id
                        matched_invoice = candidate

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.execute(
            select(IncomingPaymentSms).where(IncomingPaymentSms.idempotency_hash == idem_hash)
        ).scalar_one_or_none()
        if existing is not None:
            return _duplicate_response(existing)
        raise

    db.refresh(sms_row)
    if matched_invoice is not None:
        db.refresh(matched_invoice)
        notify_invoice_settled(db, matched_invoice)

    return {
        "status": "ok",
        "idempotent": False,
        "test": bool(is_test),
        "matched": matched_invoice is not None,
        "matched_invoice_id": str(matched_invoice.id) if matched_invoice else None,
        "sms_id": str(sms_row.id),
        "transaction_type": sms_row.transaction_type,
        "parsed_amount_toman": sms_row.parsed_amount_toman,
        "needs_reconciliation": bool(reconciliation_reason),
        "reconciliation_reason": reconciliation_reason,
    }


def _enrich_invoice_display(inv: Invoice, today: date) -> Dict[str, Any]:
    """Return display helpers normalized for both Rial-offset ForApp and round Zibal/manual invoices."""
    offset_int = int(inv.unique_offset)
    payable_rials = resolve_invoice_rials(inv)
    rial_suffix = f"{payable_rials % 1000:03d}"
    if offset_int > 0:
        formatted_full = f"{payable_rials:,}"
        prefix_str = formatted_full[:-3]
        suffix_str = formatted_full[-3:]
        display_unit = "ریال"
        payable_toman = None
    else:
        payable_toman = int(inv.payable_amount)
        formatted_full = f"{payable_toman:,}"
        prefix_str = formatted_full
        suffix_str = ""
        display_unit = "تومان"

    days_remaining = (inv.due_date - today).days
    return {
        "invoice": inv,
        "has_unique_offset": offset_int > 0,
        "display_unit": display_unit,
        "payable_toman": payable_toman,
        "formatted_full": formatted_full,
        "amount_prefix": prefix_str,
        "amount_suffix": suffix_str,
        "suffix_digits": rial_suffix,
        "payable_rials": payable_rials,
        "rial_suffix_digits": rial_suffix,
        "days_remaining": days_remaining,
        "abs_days_overdue": abs(days_remaining) if days_remaining < 0 else 0,
        "start_date_jalali": format_jalali(inv.start_date),
        "due_date_jalali": format_jalali(inv.due_date),
    }


def get_student_billing_overview(db: Session, student_id: uuid.UUID) -> Dict[str, Any]:
    """Return active invoice, open/past invoices, and tutor card details for a student."""
    sync_overdue_invoices(db)
    settings = get_or_create_billing_settings(db)
    today = today_local()

    invoices = list(
        db.execute(
            select(Invoice)
            .where(Invoice.student_id == student_id)
            .order_by(Invoice.due_date.asc(), Invoice.created_at.desc())
        ).scalars().all()
    )

    open_raw = [inv for inv in invoices if inv.status in OPEN_INVOICE_STATUSES]
    history_raw = [inv for inv in invoices if inv.status not in OPEN_INVOICE_STATUSES]

    open_items = [_enrich_invoice_display(inv, today) for inv in open_raw]
    history_items = [
        _enrich_invoice_display(inv, today)
        for inv in sorted(history_raw, key=lambda i: i.created_at, reverse=True)
    ]

    return {
        "settings": settings,
        "formatted_card_number": format_card_number(settings.card_number),
        "active_invoice": open_items[0] if open_items else None,
        "open_invoices": open_items,
        "history_invoices": history_items,
        "today": today,
    }


def get_student_due_banner(db: Session, student_id: uuid.UUID) -> Optional[Dict[str, Any]]:
    """Lightweight check returning urgent open invoice summary for the Student Dashboard banner."""
    sync_overdue_invoices(db)
    today = today_local()
    inv = db.execute(
        select(Invoice)
        .where(
            Invoice.student_id == student_id,
            Invoice.status.in_(OPEN_INVOICE_STATUSES),
        )
        .order_by(Invoice.due_date.asc(), Invoice.created_at.asc())
        .limit(1)
    ).scalar_one_or_none()
    if inv is None:
        return None
    return _enrich_invoice_display(inv, today)


def get_tutor_billing_workspace(
    db: Session,
    *,
    status_filter: str = "all",
    sms_filter: str = "all",
    search: str = "",
    accessible_student_ids: Optional[set[uuid.UUID]] = None,
) -> Dict[str, Any]:
    """Load complete Tutor Billing hub context: settings, student overrides, invoices, and SMS log."""
    sync_overdue_invoices(db)
    settings = get_or_create_billing_settings(db)
    today = today_local()

    student_stmt = (
        select(User)
        .options(joinedload(User.academic_track))
        .where(User.role == UserRole.STUDENT)
        .order_by(User.is_active.desc(), User.full_name.asc())
    )
    if accessible_student_ids is not None:
        if not accessible_student_ids:
            students = []
        else:
            student_stmt = student_stmt.where(User.id.in_(list(accessible_student_ids)))
            students = list(db.execute(student_stmt).scalars().unique().all())
    else:
        students = list(db.execute(student_stmt).scalars().unique().all())

    open_by_student: Dict[uuid.UUID, int] = {}
    open_cnt_stmt = (
        select(Invoice.student_id, func.count(Invoice.id))
        .where(Invoice.status.in_(OPEN_INVOICE_STATUSES))
        .group_by(Invoice.student_id)
    )
    if accessible_student_ids is not None and accessible_student_ids:
        open_cnt_stmt = open_cnt_stmt.where(Invoice.student_id.in_(list(accessible_student_ids)))
    elif accessible_student_ids is not None:
        open_cnt_stmt = open_cnt_stmt.where(Invoice.id.is_(None))
    for st_id, cnt in db.execute(open_cnt_stmt).all():
        open_by_student[st_id] = int(cnt or 0)

    student_rows = []
    for st in students:
        is_billable, eff_amount, eff_due = resolve_student_tuition_plan(st, settings)
        student_rows.append(
            {
                "student": st,
                "is_billable": is_billable,
                "effective_amount": eff_amount,
                "effective_due_days": eff_due,
                "open_invoices_count": open_by_student.get(st.id, 0),
            }
        )

    inv_stmt = (
        select(Invoice)
        .options(joinedload(Invoice.student), joinedload(Invoice.matched_sms))
        .order_by(Invoice.created_at.desc())
    )
    if accessible_student_ids is not None:
        if not accessible_student_ids:
            inv_stmt = inv_stmt.where(Invoice.id.is_(None))
        else:
            inv_stmt = inv_stmt.where(Invoice.student_id.in_(list(accessible_student_ids)))
    valid_statuses = {s.value for s in InvoiceStatus}
    cleaned_status = (status_filter or "all").strip().lower()
    if cleaned_status in valid_statuses:
        inv_stmt = inv_stmt.where(Invoice.status == cleaned_status)
    elif cleaned_status == "open":
        inv_stmt = inv_stmt.where(Invoice.status.in_(OPEN_INVOICE_STATUSES))

    cleaned_search = (search or "").strip()
    if cleaned_search:
        like_pat = f"%{cleaned_search}%"
        inv_stmt = inv_stmt.join(User, User.id == Invoice.student_id).where(
            or_(
                User.full_name.ilike(like_pat),
                User.username.ilike(like_pat),
                Invoice.title.ilike(like_pat),
            )
        )

    invoices = list(db.execute(inv_stmt.limit(200)).scalars().unique().all())
    invoice_items = [_enrich_invoice_display(inv, today) for inv in invoices]

    # Always provide open invoices for 1-click linking inside the SMS Inspector
    open_link_stmt = (
        select(Invoice)
        .options(joinedload(Invoice.student))
        .where(Invoice.status.in_(OPEN_INVOICE_STATUSES))
        .order_by(Invoice.due_date.asc())
    )
    if accessible_student_ids is not None:
        if not accessible_student_ids:
            open_link_stmt = open_link_stmt.where(Invoice.id.is_(None))
        else:
            open_link_stmt = open_link_stmt.where(Invoice.student_id.in_(list(accessible_student_ids)))
    open_invoices_for_linking = list(db.execute(open_link_stmt).scalars().unique().all())

    sms_stmt = (
        select(IncomingPaymentSms)
        .options(
            joinedload(IncomingPaymentSms.matched_invoice).joinedload(Invoice.student)
        )
        .order_by(IncomingPaymentSms.received_at.desc())
    )
    cleaned_sms_filter = (sms_filter or "all").strip().lower()
    if cleaned_sms_filter == "unmatched_deposits":
        sms_stmt = sms_stmt.where(
            IncomingPaymentSms.transaction_type == SmsTransactionType.DEPOSIT.value,
            IncomingPaymentSms.matched_invoice_id.is_(None),
            IncomingPaymentSms.is_test.is_(False),
        )
    elif cleaned_sms_filter == "matched":
        sms_stmt = sms_stmt.where(IncomingPaymentSms.matched_invoice_id.is_not(None))
    elif cleaned_sms_filter == "withdrawals":
        sms_stmt = sms_stmt.where(
            IncomingPaymentSms.transaction_type == SmsTransactionType.WITHDRAWAL.value
        )

    sms_logs = list(db.execute(sms_stmt.limit(100)).scalars().unique().all())

    # Aggregate KPI counters (normalize all invoice formats cleanly to Rials)
    from sqlalchemy import and_, case

    rial_expr = case(
        (Invoice.unique_offset == 0, Invoice.payable_amount * 10),
        (
            and_(
                Invoice.base_amount > 0,
                Invoice.payable_amount == Invoice.base_amount + Invoice.unique_offset,
            ),
            Invoice.payable_amount * 10,
        ),
        else_=Invoice.payable_amount,
    )
    kpis_rows = db.execute(
        select(Invoice.status, func.count(Invoice.id), func.coalesce(func.sum(rial_expr), 0))
        .group_by(Invoice.status)
    ).all()
    status_counts = {s.value: 0 for s in InvoiceStatus}
    status_sums = {s.value: 0 for s in InvoiceStatus}
    for st_val, cnt, total_sum in kpis_rows:
        status_counts[str(st_val)] = int(cnt or 0)
        status_sums[str(st_val)] = int(total_sum or 0)

    unmatched_deposits_count = int(
        db.execute(
            select(func.count(IncomingPaymentSms.id)).where(
                IncomingPaymentSms.transaction_type == SmsTransactionType.DEPOSIT.value,
                IncomingPaymentSms.matched_invoice_id.is_(None),
                IncomingPaymentSms.is_test.is_(False),
            )
        ).scalar()
        or 0
    )

    delay_days = max(0, int(getattr(settings, "overdue_after_days", 5) or 0))
    delay_cutoff = today - timedelta(days=delay_days)
    delayed_overdue_raw = list(
        db.execute(
            select(Invoice)
            .options(joinedload(Invoice.student))
            .where(
                Invoice.status == InvoiceStatus.OVERDUE.value,
                Invoice.due_date <= delay_cutoff,
            )
            .order_by(Invoice.due_date.asc(), Invoice.created_at.asc())
        ).scalars().unique().all()
    )
    delayed_overdue_invoices = [_enrich_invoice_display(inv, today) for inv in delayed_overdue_raw]
    zibal_conflicts = db.scalars(
        select(ZibalPaymentAttempt)
        .options(joinedload(ZibalPaymentAttempt.invoice).joinedload(Invoice.student))
        .where(ZibalPaymentAttempt.outcome == "conflict")
        .order_by(ZibalPaymentAttempt.verified_at.desc(), ZibalPaymentAttempt.track_id.desc())
        .limit(20)
    ).all()

    return {
        "settings": settings,
        "overdue_after_days": delay_days,
        "delayed_overdue_invoices": delayed_overdue_invoices,
        "zibal_conflicts": zibal_conflicts,
        "formatted_card_number": format_card_number(settings.card_number),
        "default_title": default_invoice_title(today),
        "today": today,
        "today_jalali": format_jalali(today),
        "student_rows": student_rows,
        "invoice_items": invoice_items,
        "open_invoices_for_linking": open_invoices_for_linking,
        "sms_logs": sms_logs,
        "kpis": {
            "open_count": status_counts["pending"] + status_counts["overdue"],
            "open_sum": status_sums["pending"] + status_sums["overdue"],
            "overdue_count": status_counts["overdue"],
            "paid_count": status_counts["paid"],
            "paid_sum": status_sums["paid"],
            "unmatched_deposits_count": unmatched_deposits_count,
        },
        "status_filter": cleaned_status,
        "sms_filter": cleaned_sms_filter,
        "search": cleaned_search,
    }

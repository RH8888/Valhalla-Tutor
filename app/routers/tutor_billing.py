import uuid
from datetime import date
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import (
    enforce_student_scope,
    get_current_session,
    get_current_user,
    require_permission,
    require_tutor,
    verify_csrf_token,
)
from app.services.rbac_service import get_accessible_student_ids
from app.core.i18n import to_ascii_digits
from app.core.templates import templates
from app.models.session import UserSession
from app.models.user import User
from app.services.billing_service import (
    BillingError,
    cancel_invoice,
    get_tutor_billing_workspace,
    issue_bulk_invoices,
    issue_invoice_for_student,
    link_sms_to_invoice,
    mark_invoice_paid_manual,
    resolve_safe_public_origin,
    rotate_webhook_secret,
    update_billing_settings,
    update_student_billing_profile,
)

router = APIRouter(
    prefix="/tutor/billing",
    tags=["tutor_billing"],
    dependencies=[Depends(require_tutor), Depends(verify_csrf_token)],
)


def _resolve_public_origin(request: Request) -> Optional[str]:
    """Compute canonical public origin cleanly without Host/X-Forwarded-Host poisoning."""
    return resolve_safe_public_origin(request)


def _resolve_webhook_url(request: Request) -> str:
    """Compute public ForApp webhook URL honoring reverse-proxy headers."""
    origin = _resolve_public_origin(request)
    if origin:
        return f"{origin}/api/webhooks/forapp-sms"
    return str(request.url_for("receive_forapp_sms_webhook"))


def _resolve_zibal_callback_url(request: Request) -> str:
    """Compute public Zibal callback URL honoring reverse-proxy headers."""
    origin = _resolve_public_origin(request)
    if origin:
        return f"{origin}/student/billing/zibal/callback"
    return str(request.url_for("zibal_payment_callback"))


def _parse_int_field(raw: Optional[str]) -> Optional[int]:
    if raw is None:
        return None
    cleaned = to_ascii_digits(raw).replace(",", "").replace("٬", "").strip()
    if not cleaned:
        return None
    try:
        return int(cleaned)
    except ValueError as exc:
        raise ValueError("مقدار عددی نامعتبر است.") from exc


def _parse_date_field(raw: Optional[str]) -> Optional[date]:
    if not raw or not raw.strip():
        return None
    cleaned = to_ascii_digits(raw).strip()
    try:
        return date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError("فرمت تاریخ نامعتبر است (YYYY-MM-DD).") from exc


def _billing_redirect(tab: str = "students", *, msg: Optional[str] = None, err: Optional[str] = None) -> RedirectResponse:
    params = [f"tab={quote(tab)}"]
    if msg:
        params.append(f"msg={quote(msg)}")
    if err:
        params.append(f"err={quote(err)}")
    return RedirectResponse(
        url=f"/tutor/billing?{'&'.join(params)}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("", response_class=HTMLResponse, include_in_schema=False)
@router.get("/", response_class=HTMLResponse)
def get_tutor_billing_page(
    request: Request,
    tab: str = "students",
    status_filter: str = "all",
    sms_filter: str = "all",
    search: str = "",
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("billing.view")),
    current_session: UserSession = Depends(get_current_session),
):
    valid_tabs = ("students", "invoices", "sms", "settings")
    active_tab = tab if tab in valid_tabs else "students"
    accessible_ids = get_accessible_student_ids(db, current_user, permission_key="billing.view")
    workspace = get_tutor_billing_workspace(
        db,
        status_filter=status_filter,
        sms_filter=sms_filter,
        search=search,
        accessible_student_ids=accessible_ids,
    )
    webhook_url = _resolve_webhook_url(request)
    zibal_callback_url = _resolve_zibal_callback_url(request)
    return templates.TemplateResponse(
        request=request,
        name="tutor/billing.html",
        context={
            **workspace,
            "active_tab": active_tab,
            "webhook_url": webhook_url,
            "zibal_callback_url": zibal_callback_url,
            "zibal_sandbox_merchant": "zibal",
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/settings")
def post_save_billing_settings(
    default_tuition_amount: str = Form(...),
    default_due_days: str = Form("14"),
    overdue_after_days: Optional[str] = Form(None),
    payment_provider: Optional[str] = Form(None),
    zibal_merchant: Optional[str] = Form(None),
    card_number: Optional[str] = Form(None),
    card_holder_name: Optional[str] = Form(None),
    sms_amount_in_rials: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("billing.configure")),
):
    try:
        parsed_amount = _parse_int_field(default_tuition_amount)
        parsed_due_days = _parse_int_field(default_due_days)
        parsed_overdue_after_days = _parse_int_field(overdue_after_days)
        if parsed_amount is None or parsed_due_days is None:
            return _billing_redirect("settings", err="مبلغ پیش‌فرض و مهلت پرداخت الزامی هستند.")
        is_rials: Optional[bool]
        if sms_amount_in_rials is not None:
            is_rials = sms_amount_in_rials in ("1", "true", "on", "yes")
        elif (payment_provider or "").strip().lower() == "forapp":
            is_rials = False
        else:
            is_rials = None
        update_billing_settings(
            db,
            default_tuition_amount=parsed_amount,
            default_due_days=parsed_due_days,
            overdue_after_days=parsed_overdue_after_days,
            card_number=card_number,
            card_holder_name=card_holder_name,
            sms_amount_in_rials=is_rials,
            payment_provider=payment_provider,
            zibal_merchant=zibal_merchant,
        )
    except (BillingError, ValueError) as exc:
        return _billing_redirect("settings", err=str(exc))

    return _billing_redirect("settings", msg="تنظیمات روش پرداخت و شهریه با موفقیت ذخیره شد.")


@router.post("/settings/rotate-secret")
def post_rotate_webhook_secret(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("billing.configure")),
):
    rotate_webhook_secret(db)
    return _billing_redirect(
        "settings",
        msg="توکن امنیتی جدید وبهوک تولید شد. لطفاً کلید جدید را در اپلیکیشن فوراپ وارد کنید.",
    )


@router.post("/students/{student_id}/override")
def post_update_student_billing_override(
    student_id: uuid.UUID,
    billing_mode: str = Form(...),
    custom_tuition_amount: Optional[str] = Form(None),
    custom_due_days: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("billing.issue")),
):
    enforce_student_scope(db, current_user, student_id, permission_key="billing.issue")
    try:
        parsed_amount = _parse_int_field(custom_tuition_amount)
        parsed_due = _parse_int_field(custom_due_days)
        student = update_student_billing_profile(
            db,
            student_id=student_id,
            billing_mode=billing_mode,
            custom_tuition_amount=parsed_amount,
            custom_due_days=parsed_due,
        )
    except (BillingError, ValueError) as exc:
        return _billing_redirect("students", err=str(exc))

    return _billing_redirect(
        "students",
        msg=f"تعرفه شهریه برای «{student.full_name}» بروزرسانی شد.",
    )


@router.post("/invoices/issue-single")
def post_issue_single_invoice(
    student_id: uuid.UUID = Form(...),
    title: Optional[str] = Form(None),
    base_amount: Optional[str] = Form(None),
    due_days: Optional[str] = Form(None),
    start_date: Optional[str] = Form(None),
    notes: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("billing.issue")),
):
    enforce_student_scope(db, current_user, student_id, permission_key="billing.issue")
    try:
        parsed_amount = _parse_int_field(base_amount)
        parsed_due = _parse_int_field(due_days)
        parsed_start = _parse_date_field(start_date)
        inv = issue_invoice_for_student(
            db,
            student_id=student_id,
            title=title,
            base_amount=parsed_amount,
            start_date=parsed_start,
            due_days=parsed_due,
            notes=notes,
            respect_disabled=True,
        )
    except (BillingError, ValueError) as exc:
        return _billing_redirect("students", err=str(exc))

    return _billing_redirect(
        "invoices",
        msg=f"صورتحساب «{inv.title}» با مبلغ قابل پرداخت {inv.payable_amount:,} ریال صادر شد.",
    )


@router.post("/invoices/issue-bulk")
def post_issue_bulk_invoices(
    title: Optional[str] = Form(None),
    due_days: Optional[str] = Form(None),
    start_date: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("billing.issue")),
):
    try:
        parsed_due = _parse_int_field(due_days)
        parsed_start = _parse_date_field(start_date)
        accessible_ids = get_accessible_student_ids(db, current_user, permission_key="billing.issue")
        res = issue_bulk_invoices(
            db,
            title=title,
            start_date=parsed_start,
            due_days=parsed_due,
            skip_existing_same_title=True,
            accessible_student_ids=accessible_ids,
        )
    except (BillingError, ValueError) as exc:
        return _billing_redirect("students", err=str(exc))

    msg = (
        f"{res['issued_count']} صورتحساب جدید برای «{res['title']}» صادر شد"
        f" ({res['skipped_disabled']} معاف، {res['skipped_existing']} دارای صورتحساب باز)."
    )
    return _billing_redirect("invoices", msg=msg)


@router.post("/invoices/{invoice_id}/mark-paid")
def post_mark_invoice_paid_manual(
    invoice_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("billing.settle")),
):
    from app.models.billing import Invoice

    inv_row = db.get(Invoice, invoice_id)
    if inv_row is not None:
        enforce_student_scope(db, current_user, inv_row.student_id, permission_key="billing.settle")
    try:
        inv = mark_invoice_paid_manual(db, invoice_id)
    except BillingError as exc:
        return _billing_redirect("invoices", err=str(exc))
    return _billing_redirect("invoices", msg=f"پرداخت صورتحساب «{inv.title}» به صورت دستی تایید شد.")


@router.post("/invoices/{invoice_id}/cancel")
def post_cancel_invoice(
    invoice_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("billing.cancel")),
):
    from app.models.billing import Invoice

    inv_row = db.get(Invoice, invoice_id)
    if inv_row is not None:
        enforce_student_scope(db, current_user, inv_row.student_id, permission_key="billing.cancel")
    try:
        inv = cancel_invoice(db, invoice_id)
    except BillingError as exc:
        return _billing_redirect("invoices", err=str(exc))
    return _billing_redirect("invoices", msg=f"صورتحساب «{inv.title}» لغو شد.")


@router.post("/invoices/{invoice_id}/remind")
def post_remind_invoice_telegram(
    invoice_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("billing.settle")),
):
    from app.models.billing import Invoice, InvoiceStatus
    from app.services.telegram_service import send_manual_invoice_reminder

    inv = db.get(Invoice, invoice_id)
    if inv is None:
        return _billing_redirect("invoices", err="صورتحساب یافت نشد.")
    enforce_student_scope(db, current_user, inv.student_id, permission_key="billing.settle")
    if inv.status not in (InvoiceStatus.PENDING.value, InvoiceStatus.OVERDUE.value):
        return _billing_redirect("invoices", err="فقط برای صورتحساب‌های باز می‌توان یادآوری ارسال کرد.")
    ok, feedback = send_manual_invoice_reminder(db, inv)
    if ok:
        return _billing_redirect("invoices", msg=feedback)
    return _billing_redirect("invoices", err=feedback)


@router.post("/sms/{sms_id}/link")
def post_link_sms_to_invoice(
    sms_id: uuid.UUID,
    invoice_id: uuid.UUID = Form(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("billing.settle")),
):
    from app.models.billing import Invoice

    inv_row = db.get(Invoice, invoice_id)
    if inv_row is not None:
        enforce_student_scope(db, current_user, inv_row.student_id, permission_key="billing.settle")
    try:
        _, inv = link_sms_to_invoice(db, sms_id=sms_id, invoice_id=invoice_id)
    except BillingError as exc:
        return _billing_redirect("sms", err=str(exc))
    return _billing_redirect(
        "sms",
        msg=f"پیامک بانکی با موفقیت به صورتحساب «{inv.title}» متصل و پرداخت تایید شد.",
    )

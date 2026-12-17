import logging
import uuid
from typing import Any, Optional, Tuple
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from app.core.database import get_db, release_db_connection, session_scope
from app.core.dependencies import (
    SESSION_COOKIE_NAME,
    get_current_session,
    get_current_user,
    get_optional_json_or_form_body,
    require_student,
    verify_csrf_token,
)
from app.core.templates import templates
from app.core.timezone import now_utc
from app.models.billing import Invoice, InvoiceStatus, PaymentMethod, PaymentProvider, ZibalPaymentAttempt
from app.models.session import UserSession
from app.models.user import User
from app.services.auth_service import get_user_and_session_by_token
from app.services.billing_service import (
    OPEN_INVOICE_STATUSES,
    get_or_create_billing_settings,
    get_student_billing_overview,
    lock_invoice,
    notify_invoice_settled,
    resolve_invoice_rials,
    resolve_safe_public_origin,
    sync_overdue_invoices,
    transition_open_invoice,
)
from app.services.zibal_service import (
    ZIBAL_MAX_AMOUNT_RIALS,
    ZIBAL_MIN_AMOUNT_RIALS,
    ZibalGatewayError,
    describe_zibal_result,
    describe_zibal_status,
    request_zibal_payment,
    run_async_zibal,
    verify_zibal_payment,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/student/billing",
    tags=["student_billing"],
    dependencies=[Depends(require_student), Depends(verify_csrf_token)],
)

# Zibal may redirect/deliver payment result via GET query or POST without a browser CSRF token.
callback_router = APIRouter(
    prefix="/student/billing",
    tags=["student_billing"],
)


def _billing_redirect(*, msg: Optional[str] = None, err: Optional[str] = None) -> RedirectResponse:
    params = []
    if msg:
        params.append(f"msg={quote(msg)}")
    if err:
        params.append(f"err={quote(err)}")
    qs = f"?{'&'.join(params)}" if params else ""
    return RedirectResponse(
        url=f"/student/billing{qs}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


def _resolve_zibal_callback_url(request: Request) -> str:
    """Build canonical callback URL without Host / X-Forwarded-Host header poisoning."""
    origin = resolve_safe_public_origin(request)
    if origin:
        return f"{origin}/student/billing/zibal/callback"
    raise ZibalGatewayError("آدرس دامنه معتبر برای بازگشت درگاه پرداخت قابل تشخیص نیست.")


@router.get("", response_class=HTMLResponse, include_in_schema=False)
@router.get("/", response_class=HTMLResponse)
def get_student_billing_page(
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    overview = get_student_billing_overview(db, current_user.id)
    return templates.TemplateResponse(
        request=request,
        name="student/billing.html",
        context={
            **overview,
            "student": current_user,
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/invoices/{invoice_id}/pay/zibal")
def post_pay_invoice_zibal(
    invoice_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        inv_uuid = uuid.UUID(invoice_id)
    except ValueError:
        return _billing_redirect(err="شناسه صورتحساب نامعتبر است.")

    sync_overdue_invoices(db)
    invoice = db.get(Invoice, inv_uuid)
    if invoice is None or invoice.student_id != current_user.id:
        return _billing_redirect(err="صورتحساب مورد نظر یافت نشد.")

    if invoice.status == InvoiceStatus.PAID.value:
        return _billing_redirect(msg="این صورتحساب قبلاً پرداخت شده است.")
    if invoice.status not in OPEN_INVOICE_STATUSES:
        return _billing_redirect(err="این صورتحساب در وضعیت قابل پرداخت قرار ندارد.")

    settings = get_or_create_billing_settings(db)
    provider = (getattr(settings, "payment_provider", None) or PaymentProvider.FORAPP.value).lower()
    merchant = (getattr(settings, "zibal_merchant", None) or "").strip()
    if provider != PaymentProvider.ZIBAL.value:
        return _billing_redirect(err="پرداخت آنلاین از طریق درگاه زیبال در حال حاضر فعال نیست.")
    if not merchant:
        return _billing_redirect(err="کد مرچنت زیبال هنوز در تنظیمات مدرس ثبت نشده است.")

    amount_rials = resolve_invoice_rials(invoice)
    if amount_rials < ZIBAL_MIN_AMOUNT_RIALS:
        return _billing_redirect(err="مبلغ صورتحساب برای پرداخت آنلاین باید حداقل ۱٬۰۰۰ ریال باشد.")
    if amount_rials > ZIBAL_MAX_AMOUNT_RIALS:
        return _billing_redirect(err="مبلغ صورتحساب از سقف مجاز درگاه زیبال بیشتر است.")

    try:
        callback_url = _resolve_zibal_callback_url(request)
    except ZibalGatewayError as exc:
        return _billing_redirect(err=str(exc))

    description = f"{invoice.title} - {current_user.full_name}"
    student_mobile = getattr(current_user, "mobile", None) or getattr(current_user, "phone", None)
    order_id_str = str(invoice.id)
    student_id = current_user.id

    release_db_connection(db)
    try:
        track_id, start_url = run_async_zibal(
            request_zibal_payment(
                merchant=merchant,
                amount_rials=amount_rials,
                callback_url=callback_url,
                order_id=order_id_str,
                description=description,
                mobile=student_mobile,
            )
        )
    except ZibalGatewayError as exc:
        return _billing_redirect(err=str(exc))
    except Exception:
        logger.exception("Unexpected error initiating Zibal payment for invoice %s", order_id_str)
        return _billing_redirect(err="خطای غیرمنتظره در برقراری ارتباط با درگاه زیبال رخ داد.")

    invoice = lock_invoice(db, inv_uuid)
    if invoice is None or invoice.student_id != student_id:
        return _billing_redirect(err="صورتحساب مورد نظر یافت نشد.")
    if invoice.status == InvoiceStatus.PAID.value:
        return _billing_redirect(msg="این صورتحساب قبلاً پرداخت شده است.")
    if invoice.status not in OPEN_INVOICE_STATUSES:
        return _billing_redirect(err="این صورتحساب در وضعیت قابل پرداخت قرار ندارد.")

    attempt = db.get(ZibalPaymentAttempt, track_id)
    if attempt is not None and attempt.invoice_id != invoice.id:
        return _billing_redirect(err="شناسه پیگیری درگاه تکراری است و ثبت نشد.")
    if attempt is None:
        db.add(ZibalPaymentAttempt(track_id=track_id, invoice_id=invoice.id))

    invoice.zibal_track_id = track_id
    invoice.updated_at = now_utc()
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return _billing_redirect(err="شناسه پیگیری درگاه تکراری است و ثبت نشد.")

    return RedirectResponse(url=start_url, status_code=status.HTTP_303_SEE_OTHER)


@callback_router.api_route("/zibal/callback", methods=["GET", "POST"], name="zibal_payment_callback")
def zibal_payment_callback(
    request: Request,
    body_data: Tuple[Optional[dict[str, Any]], Optional[FormData]] = Depends(get_optional_json_or_form_body),
):
    """
    Handle Zibal IPG return callback (GET query or POST JSON/form),
    relying strictly on server-to-server verification with Zibal `/v1/verify`.
    """
    json_body, form_data = body_data

    def _param(key: str) -> Optional[str]:
        val = request.query_params.get(key)
        if val is not None and val != "":
            return str(val)
        if form_data is not None:
            fval = form_data.get(key)
            if fval is not None and str(fval) != "":
                return str(fval)
        if json_body is not None and key in json_body and json_body[key] is not None:
            return str(json_body[key])
        return None

    raw_track = _param("trackId")
    raw_success = _param("success")
    raw_status = _param("status")
    raw_order_id = _param("orderId")

    if not raw_track:
        return _billing_redirect(err="شناسه پیگیری درگاه پرداخت دریافت نشد.")
    try:
        track_id = int(str(raw_track).strip())
    except ValueError:
        return _billing_redirect(err="شناسه پیگیری درگاه پرداخت نامعتبر است.")
    if not 0 < track_id <= (2**63 - 1):
        return _billing_redirect(err="شناسه پیگیری درگاه پرداخت نامعتبر است.")

    show_feedback = False

    def _callback_feedback(*, msg: Optional[str] = None, err: Optional[str] = None) -> RedirectResponse:
        # Settlement does not require a browser session. Only the invoice owner receives details.
        return _billing_redirect(msg=msg, err=err) if show_feedback else _billing_redirect()

    def _processed_feedback(outcome: str, ref: Optional[str]) -> RedirectResponse:
        if outcome == "conflict":
            return _callback_feedback(err="پرداخت در زیبال تایید شد و برای بررسی به مدرس ارجاع داده شد.")
        ref_note = f" (شماره پیگیری: {ref})" if ref else ""
        return _callback_feedback(msg=f"پرداخت این صورتحساب پیش‌تر تایید شده است{ref_note}.")

    with session_scope(request.app) as db:
        attempt = db.get(ZibalPaymentAttempt, track_id)
        if attempt is not None:
            invoice = db.get(Invoice, attempt.invoice_id)
        else:
            # Supports invoices written by older app versions during rollout.
            invoices = db.scalars(select(Invoice).where(Invoice.zibal_track_id == track_id).limit(2)).all()
            invoice = invoices[0] if len(invoices) == 1 else None
        if invoice is None:
            return _callback_feedback(err="صورتحساب مرتبط با این تراکنش یافت نشد.")

        token = request.cookies.get(SESSION_COOKIE_NAME)
        if token:
            viewer, _ = get_user_and_session_by_token(db, token)
            show_feedback = viewer is not None and viewer.id == invoice.student_id
        if raw_order_id and raw_order_id.strip() != str(invoice.id):
            return _callback_feedback(err="شناسه سفارش بازگشتی با صورتحساب مطابقت ندارد.")
        if attempt is not None and attempt.outcome:
            return _processed_feedback(attempt.outcome, attempt.ref_number)
        if (invoice.status == InvoiceStatus.PAID.value and invoice.payment_method == PaymentMethod.ZIBAL.value
                and invoice.zibal_track_id == track_id):
            return _processed_feedback("settled", invoice.zibal_ref_number)
        if str(raw_success or "").strip() != "1":
            try:
                status_int = int(raw_status) if raw_status is not None else None
            except ValueError:
                status_int = None
            return _callback_feedback(err=describe_zibal_status(status_int))

        billing_cfg = get_or_create_billing_settings(db)
        merchant = (billing_cfg.zibal_merchant or "").strip()
        if not merchant:
            return _callback_feedback(err="تنظیمات مرچنت زیبال برای تایید تراکنش ناقص است.")
        invoice_id_val = invoice.id
        expected_rials = resolve_invoice_rials(invoice)

    try:
        verify_data = run_async_zibal(
            verify_zibal_payment(merchant=merchant, track_id=track_id)
        )
    except ZibalGatewayError as exc:
        return _callback_feedback(err=str(exc))
    except Exception:
        logger.exception("Unexpected error verifying Zibal trackId %s", track_id)
        return _callback_feedback(err="خطای غیرمنتظره هنگام تایید تراکنش با سرور زیبال.")

    result_raw = verify_data.get("result")
    try:
        result_code = int(result_raw) if result_raw is not None else None
    except (TypeError, ValueError):
        result_code = None

    if result_code not in (100, 201):
        return _callback_feedback(err=describe_zibal_result(result_code, verify_data.get("message")))

    if "status" in verify_data and verify_data.get("status") is not None:
        try:
            verified_status = int(verify_data.get("status"))
        except (TypeError, ValueError):
            verified_status = None
        if verified_status != 1:
            return _callback_feedback(err=describe_zibal_status(verified_status))

    verified_order_id = verify_data.get("orderId")
    if verified_order_id is not None and str(verified_order_id).strip() and str(verified_order_id).strip() != str(invoice_id_val):
        return _callback_feedback(err="شناسه سفارش تاییدشده با صورتحساب مطابقت ندارد.")

    verified_amount_raw = verify_data.get("amount")
    try:
        verified_amount = int(verified_amount_raw) if verified_amount_raw is not None else None
    except (TypeError, ValueError):
        verified_amount = None

    if verified_amount is None or not 0 < verified_amount <= (2**63 - 1):
        return _callback_feedback(err="مبلغ تاییدشده در درگاه زیبال نامعتبر است.")

    ref_number = verify_data.get("refNumber")
    settled_ref = str(ref_number)[:64] if ref_number is not None else None
    card_number = verify_data.get("cardNumber")
    masked_card = str(card_number).strip()[:32] if card_number else None

    with session_scope(request.app) as db:
        invoice = lock_invoice(db, invoice_id_val)
        if invoice is None:
            return _callback_feedback(err="صورتحساب مرتبط با این تراکنش یافت نشد.")
        attempt = db.get(ZibalPaymentAttempt, track_id, populate_existing=True)
        if attempt is not None and attempt.invoice_id != invoice.id:
            return _callback_feedback(err="شناسه پیگیری با این صورتحساب همخوانی ندارد.")
        if attempt is not None and attempt.outcome:
            return _processed_feedback(attempt.outcome, attempt.ref_number)
        if (invoice.status == InvoiceStatus.PAID.value and invoice.payment_method == PaymentMethod.ZIBAL.value
                and invoice.zibal_track_id == track_id):
            return _processed_feedback("settled", invoice.zibal_ref_number)
        if attempt is None and invoice.zibal_track_id == track_id:
            attempt = ZibalPaymentAttempt(track_id=track_id, invoice_id=invoice.id)
            db.add(attempt)
        if attempt is None:
            return _callback_feedback(err="شناسه پیگیری با این صورتحساب همخوانی ندارد.")

        settled_ts = now_utc()
        amount_matches = (
            ZIBAL_MIN_AMOUNT_RIALS <= verified_amount <= ZIBAL_MAX_AMOUNT_RIALS
            and verified_amount == expected_rials == resolve_invoice_rials(invoice)
        )
        settled = amount_matches and transition_open_invoice(
            db, invoice.id, InvoiceStatus.PAID, paid_at=settled_ts,
            payment_method=PaymentMethod.ZIBAL.value, zibal_track_id=track_id,
            zibal_ref_number=settled_ref, zibal_card_number=masked_card,
        )
        attempt.outcome = "settled" if settled else "conflict"
        attempt.verified_at = settled_ts
        attempt.amount_rials = verified_amount
        attempt.ref_number = settled_ref
        db.commit()

        if not settled:
            logger.warning("Verified Zibal payment requires reconciliation (invoice=%s, track=%s)", invoice_id_val, track_id)
            return _processed_feedback("conflict", settled_ref)

        db.refresh(invoice)
        notify_invoice_settled(db, invoice)

    ref_note = f" | شماره پیگیری: {settled_ref}" if settled_ref else ""
    return _callback_feedback(
        msg=f"پرداخت شما از طریق درگاه زیبال با موفقیت تایید شد{ref_note}"
    )

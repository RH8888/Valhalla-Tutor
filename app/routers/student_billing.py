import logging
import uuid
from typing import Any, Optional, Tuple
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select, update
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
from app.models.billing import Invoice, InvoiceStatus, PaymentMethod, PaymentProvider
from app.models.session import UserSession
from app.models.user import User
from app.services.auth_service import get_user_and_session_by_token
from app.services.billing_service import (
    OPEN_INVOICE_STATUSES,
    emit_tuition_paid_ws_event,
    get_or_create_billing_settings,
    get_student_billing_overview,
    resolve_invoice_rials,
    resolve_safe_public_origin,
    sync_overdue_invoices,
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

    inv_stmt = select(Invoice).where(Invoice.id == inv_uuid)
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        inv_stmt = inv_stmt.with_for_update()
    invoice = db.execute(inv_stmt).scalar_one_or_none()
    if invoice is None or invoice.student_id != current_user.id:
        return _billing_redirect(err="صورتحساب مورد نظر یافت نشد.")
    if invoice.status == InvoiceStatus.PAID.value:
        return _billing_redirect(msg="این صورتحساب قبلاً پرداخت شده است.")
    if invoice.status not in OPEN_INVOICE_STATUSES:
        return _billing_redirect(err="این صورتحساب در وضعیت قابل پرداخت قرار ندارد.")

    duplicate_holder = db.execute(
        select(Invoice.id).where(Invoice.zibal_track_id == track_id, Invoice.id != invoice.id).limit(1)
    ).first()
    if duplicate_holder is not None:
        return _billing_redirect(err="شناسه پیگیری درگاه تکراری است و ثبت نشد.")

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
    if track_id <= 0:
        return _billing_redirect(err="شناسه پیگیری درگاه پرداخت نامعتبر است.")

    invoice_id_val: Optional[uuid.UUID] = None
    expected_rials = 0
    merchant = ""
    already_paid_ref: Optional[str] = None
    precheck_error: Optional[str] = None
    is_already_paid = False
    show_feedback = False

    def _callback_feedback(*, msg: Optional[str] = None, err: Optional[str] = None) -> RedirectResponse:
        # Settlement does not require a browser session. Only the invoice owner receives details.
        return _billing_redirect(msg=msg, err=err) if show_feedback else _billing_redirect()

    with session_scope(request.app) as db:
        matched_rows = list(
            db.execute(
                select(Invoice).where(Invoice.zibal_track_id == track_id).limit(2)
            ).scalars().all()
        )
        if not matched_rows:
            precheck_error = "صورتحساب مرتبط با این تراکنش یافت نشد."
        elif len(matched_rows) > 1:
            precheck_error = "تعارض در شناسه پیگیری تراکنش شناسایی شد."
        else:
            invoice = matched_rows[0]
            token = request.cookies.get(SESSION_COOKIE_NAME)
            if token:
                viewer, _ = get_user_and_session_by_token(db, token)
                show_feedback = viewer is not None and viewer.id == invoice.student_id
            if raw_order_id and raw_order_id.strip() != str(invoice.id):
                precheck_error = "شناسه سفارش بازگشتی با صورتحساب مطابقت ندارد."
            elif invoice.status == InvoiceStatus.PAID.value:
                is_already_paid = True
                already_paid_ref = invoice.zibal_ref_number
            elif invoice.status not in OPEN_INVOICE_STATUSES:
                precheck_error = "وضعیت این صورتحساب برای تسویه معتبر نیست."
            elif str(raw_success or "").strip() != "1":
                status_int: Optional[int] = None
                if raw_status is not None:
                    try:
                        status_int = int(str(raw_status).strip())
                    except ValueError:
                        status_int = None
                precheck_error = describe_zibal_status(status_int)
            else:
                billing_cfg = get_or_create_billing_settings(db)
                merchant = (getattr(billing_cfg, "zibal_merchant", None) or "").strip()
                if not merchant:
                    precheck_error = "تنظیمات مرچنت زیبال برای تایید تراکنش ناقص است."
                else:
                    invoice_id_val = invoice.id
                    expected_rials = resolve_invoice_rials(invoice)

    if precheck_error is not None:
        return _callback_feedback(err=precheck_error)

    # Idempotency: already settled invoices succeed without re-verifying or duplicating WS notifications
    if is_already_paid:
        ref_note = f" (شماره پیگیری: {already_paid_ref})" if already_paid_ref else ""
        return _callback_feedback(msg=f"پرداخت این صورتحساب پیش‌تر تایید شده است{ref_note}.")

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

    if (
        verified_amount is None
        or verified_amount < ZIBAL_MIN_AMOUNT_RIALS
        or verified_amount > ZIBAL_MAX_AMOUNT_RIALS
        or verified_amount != expected_rials
    ):
        return _callback_feedback(
            err="مبلغ تاییدشده در درگاه زیبال با مبلغ صورتحساب مطابقت ندارد و تراکنش ثبت نشد."
        )

    ref_number = verify_data.get("refNumber")
    card_number = verify_data.get("cardNumber")
    settled_ref: Optional[str] = None
    with session_scope(request.app) as db:
        inv_stmt = select(Invoice).where(Invoice.id == invoice_id_val)
        if db.bind is not None and db.bind.dialect.name == "postgresql":
            inv_stmt = inv_stmt.with_for_update()
        invoice = db.execute(inv_stmt).scalar_one_or_none()
        if invoice is None:
            return _callback_feedback(err="صورتحساب مرتبط با این تراکنش یافت نشد.")
        if invoice.zibal_track_id != track_id:
            return _callback_feedback(err="شناسه پیگیری با این صورتحساب همخوانی ندارد.")
        if invoice.status == InvoiceStatus.PAID.value:
            ref_note = f" (شماره پیگیری: {invoice.zibal_ref_number})" if invoice.zibal_ref_number else ""
            return _callback_feedback(msg=f"پرداخت این صورتحساب پیش‌تر تایید شده است{ref_note}.")
        if invoice.status not in OPEN_INVOICE_STATUSES:
            return _callback_feedback(err="وضعیت این صورتحساب برای تسویه معتبر نیست.")

        settled_ts = now_utc()
        settled_ref_val = str(ref_number) if ref_number is not None else None
        settled_card_val = str(card_number).strip()[:32] if card_number else None
        upd_res = db.execute(
            update(Invoice)
            .where(
                Invoice.id == invoice_id_val,
                Invoice.zibal_track_id == track_id,
                Invoice.status.in_(OPEN_INVOICE_STATUSES),
            )
            .values(
                status=InvoiceStatus.PAID.value,
                paid_at=settled_ts,
                payment_method=PaymentMethod.ZIBAL.value,
                zibal_ref_number=settled_ref_val,
                zibal_card_number=settled_card_val,
                updated_at=settled_ts,
            )
        )
        if upd_res.rowcount != 1:
            db.rollback()
            fresh_inv = db.get(Invoice, invoice_id_val)
            if fresh_inv is not None and fresh_inv.status == InvoiceStatus.PAID.value:
                ref_note = f" (شماره پیگیری: {fresh_inv.zibal_ref_number})" if fresh_inv.zibal_ref_number else ""
                return _callback_feedback(msg=f"پرداخت این صورتحساب پیش‌تر تایید شده است{ref_note}.")
            return _callback_feedback(err="وضعیت این صورتحساب برای تسویه معتبر نیست.")

        db.commit()
        db.expire_all()
        invoice = db.get(Invoice, invoice_id_val)
        settled_ref = invoice.zibal_ref_number if invoice is not None else settled_ref_val

        if invoice is not None:
            emit_tuition_paid_ws_event(invoice)
            try:
                from app.services.telegram_service import notify_invoice_paid

                notify_invoice_paid(db, invoice)
            except Exception:
                pass

    ref_note = f" | شماره پیگیری: {settled_ref}" if settled_ref else ""
    return _callback_feedback(
        msg=f"پرداخت شما از طریق درگاه زیبال با موفقیت تایید شد{ref_note}"
    )

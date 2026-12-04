"""Zibal IPG (Internet Payment Gateway) client built directly against api-1.json."""

import asyncio
import concurrent.futures
import logging
from typing import Any, Coroutine, Dict, Optional, Tuple, TypeVar

import httpx

logger = logging.getLogger(__name__)

ZIBAL_BASE_URL = "https://gateway.zibal.ir"
ZIBAL_REQUEST_URL = f"{ZIBAL_BASE_URL}/v1/request"
ZIBAL_VERIFY_URL = f"{ZIBAL_BASE_URL}/v1/verify"
ZIBAL_START_URL_TEMPLATE = f"{ZIBAL_BASE_URL}/start/{{track_id}}"
ZIBAL_SANDBOX_MERCHANT = "zibal"
ZIBAL_TIMEOUT_SECONDS = 15.0
ZIBAL_MIN_AMOUNT_RIALS = 1_000
ZIBAL_MAX_AMOUNT_RIALS = 4_000_000_000

ZIBAL_RESULT_MESSAGES: Dict[int, str] = {
    -1: "درخواست دیگری برای این تراکنش در حال پردازش است.",
    100: "درخواست با موفقیت انجام شد.",
    102: "کد مرچنت زیبال یافت نشد.",
    103: "درگاه زیبال غیرفعال است یا قرارداد تکمیل نشده است.",
    104: "کد مرچنت زیبال نامعتبر است.",
    105: "مبلغ پرداختی باید حداقل ۱٬۰۰۰ ریال باشد.",
    106: "آدرس بازگشت (Callback URL) نامعتبر است یا با دامنه درگاه همخوانی ندارد.",
    113: "مبلغ تراکنش از سقف مجاز درگاه بیشتر است.",
    115: "آی‌پی سرور در پنل زیبال ثبت نشده است.",
    140: "آدرس بازگشت (Callback URL) ارسال نشده است.",
    201: "تراکنش قبلاً تایید شده است.",
    202: "سفارش پرداخت نشده یا ناموفق بوده است.",
    203: "شناسه پیگیری تراکنش (trackId) نامعتبر است.",
}

ZIBAL_STATUS_MESSAGES: Dict[int, str] = {
    -1: "تراکنش در انتظار پرداخت است.",
    -2: "خطای داخلی درگاه پرداخت رخ داده است.",
    1: "پرداخت شده و تاییدشده است.",
    2: "پرداخت شده (در انتظار تایید نهایی).",
    3: "پرداخت توسط کاربر لغو شد.",
    4: "شماره کارت بانکی نامعتبر است.",
    5: "موجودی حساب کافی نمی‌باشد.",
    6: "رمز واردشده اشتباه است.",
    7: "تعداد درخواست‌ها بیش از حد مجاز است.",
    8: "تعداد پرداخت اینترنتی روزانه بیش از حد مجاز است.",
    9: "مبلغ پرداخت اینترنتی روزانه بیش از حد مجاز است.",
    10: "صادرکننده‌ی کارت نامعتبر است.",
    11: "خطای سوییچ بانکی رخ داده است.",
    12: "کارت قابل دسترسی نمی‌باشد.",
    15: "تراکنش استرداد شده است.",
    16: "تراکنش در حال استرداد است.",
    18: "تراکنش برگشت خورده (Reverse) است.",
    21: "پذیرنده نامعتبر است.",
}

_T = TypeVar("_T")


class ZibalGatewayError(Exception):
    """Raised when Zibal IPG rejects a request, returns an error, or cannot be reached."""

    def __init__(self, message: str, *, result_code: Optional[int] = None):
        super().__init__(message)
        self.result_code = result_code


def build_zibal_start_url(track_id: int) -> str:
    """Build Zibal's payment page redirect URL (`/start/{trackId}`)."""
    return ZIBAL_START_URL_TEMPLATE.format(track_id=int(track_id))


def describe_zibal_result(code: Optional[int], fallback: Optional[str] = None) -> str:
    """Return user-friendly Persian message for a Zibal API result code."""
    if code is not None and int(code) in ZIBAL_RESULT_MESSAGES:
        return ZIBAL_RESULT_MESSAGES[int(code)]
    if fallback:
        return f"خطا در ارتباط با درگاه زیبال ({fallback})."
    return "خطا در ارتباط با درگاه پرداخت زیبال."


def describe_zibal_status(status_code: Optional[int]) -> str:
    """Return user-friendly Persian message for a Zibal callback status code."""
    if status_code is not None and int(status_code) in ZIBAL_STATUS_MESSAGES:
        return ZIBAL_STATUS_MESSAGES[int(status_code)]
    return "پرداخت ناموفق یا توسط کاربر لغو شد."


def run_async_zibal(coro: Coroutine[Any, Any, _T]) -> _T:
    """Run an async Zibal gateway coroutine cleanly from a sync FastAPI route worker thread."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


async def request_zibal_payment(
    *,
    merchant: str,
    amount_rials: int,
    callback_url: str,
    order_id: str,
    description: str,
    mobile: Optional[str] = None,
) -> Tuple[int, str]:
    """
    Call `POST https://gateway.zibal.ir/v1/request` and return `(track_id, start_url)`.
    Raises `ZibalGatewayError` on timeout, network error, invalid bounds, or non-100 result codes.
    """
    amount_int = int(amount_rials)
    if amount_int < ZIBAL_MIN_AMOUNT_RIALS:
        raise ZibalGatewayError(ZIBAL_RESULT_MESSAGES[105], result_code=105)
    if amount_int > ZIBAL_MAX_AMOUNT_RIALS:
        raise ZibalGatewayError(ZIBAL_RESULT_MESSAGES[113], result_code=113)

    clean_cb = (callback_url or "").strip()
    if not clean_cb.startswith(("http://", "https://")) or len(clean_cb) > 5000:
        raise ZibalGatewayError(ZIBAL_RESULT_MESSAGES[106], result_code=106)

    payload: Dict[str, Any] = {
        "merchant": merchant.strip(),
        "amount": amount_int,
        "callbackUrl": clean_cb,
        "orderId": order_id,
        "description": description[:255],
    }
    if mobile and mobile.strip():
        payload["mobile"] = mobile.strip()

    try:
        async with httpx.AsyncClient(timeout=ZIBAL_TIMEOUT_SECONDS) as client:
            resp = await client.post(
                ZIBAL_REQUEST_URL,
                json=payload,
                headers={"Accept": "application/json"},
            )
            resp.raise_for_status()
            data = resp.json()
    except httpx.TimeoutException as exc:
        logger.warning("Zibal request timeout for order %s: %s", order_id, exc)
        raise ZibalGatewayError("زمان پاسخگویی درگاه زیبال به پایان رسید. لطفاً دوباره تلاش کنید.") from exc
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Zibal request failed for order %s: %s", order_id, exc)
        raise ZibalGatewayError("امکان اتصال به درگاه پرداخت زیبال وجود ندارد. لطفاً چند لحظه بعد تلاش کنید.") from exc

    if not isinstance(data, dict):
        raise ZibalGatewayError("پاسخ نامعتبر از درگاه پرداخت زیبال دریافت شد.")

    result_raw = data.get("result")
    try:
        result_code = int(result_raw) if result_raw is not None else None
    except (TypeError, ValueError):
        result_code = None

    track_raw = data.get("trackId")
    if result_code != 100 or track_raw is None:
        raise ZibalGatewayError(
            describe_zibal_result(result_code, data.get("message")),
            result_code=result_code,
        )

    try:
        track_id = int(track_raw)
    except (TypeError, ValueError) as exc:
        raise ZibalGatewayError("شناسه پیگیری دریافتی از زیبال نامعتبر است.") from exc
    if track_id <= 0:
        raise ZibalGatewayError("شناسه پیگیری دریافتی از زیبال نامعتبر است.")

    return track_id, build_zibal_start_url(track_id)


async def verify_zibal_payment(*, merchant: str, track_id: int) -> Dict[str, Any]:
    """
    Call `POST https://gateway.zibal.ir/v1/verify` and return the parsed JSON response.
    Raises `ZibalGatewayError` on timeout, network error, or malformed response.
    """
    track_int = int(track_id)
    if track_int <= 0:
        raise ZibalGatewayError(ZIBAL_RESULT_MESSAGES[203], result_code=203)
    payload = {
        "merchant": merchant.strip(),
        "trackId": track_int,
    }
    try:
        async with httpx.AsyncClient(timeout=ZIBAL_TIMEOUT_SECONDS) as client:
            resp = await client.post(
                ZIBAL_VERIFY_URL,
                json=payload,
                headers={"Accept": "application/json"},
            )
            resp.raise_for_status()
            data = resp.json()
    except httpx.TimeoutException as exc:
        logger.warning("Zibal verify timeout for trackId %s: %s", track_id, exc)
        raise ZibalGatewayError("زمان تایید تراکنش با زیبال به پایان رسید. در صورت کسر وجه، تا دقایقی دیگر بررسی کنید.") from exc
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Zibal verify HTTP error for trackId %s: %s", track_id, exc)
        raise ZibalGatewayError("خطا در تایید پرداخت با سرور زیبال.") from exc

    if not isinstance(data, dict):
        raise ZibalGatewayError("پاسخ تایید پرداخت زیبال نامعتبر است.")
    return data

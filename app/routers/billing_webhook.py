import hmac
import json
import logging
import math
from typing import Any, Dict, Optional
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.i18n import to_ascii_digits
from app.services.billing_service import (
    get_or_create_billing_settings,
    process_forapp_webhook,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["billing_webhook"])

_MAX_WEBHOOK_BODY_BYTES = 32 * 1024
_INT64_MIN = -(2**63)
_INT64_MAX = (2**63) - 1


def _extract_provided_secret(request: Request) -> Optional[str]:
    """Read ForApp webhook secret from `X-API-Key`, `X-Webhook-Secret`, or `Authorization: Bearer ...`."""
    api_key = request.headers.get("X-API-Key")
    if api_key and api_key.strip():
        return api_key.strip()

    alt_secret = request.headers.get("X-Webhook-Secret")
    if alt_secret and alt_secret.strip():
        return alt_secret.strip()

    auth_header = (request.headers.get("Authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if token:
            return token

    return None


def _coerce_bool(val: Any, default: Optional[bool] = None) -> Optional[bool]:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    s = str(val).strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off"):
        return False
    return default


def _coerce_int(val: Any) -> Optional[int]:
    if val is None or val == "" or isinstance(val, bool):
        return None
    if isinstance(val, int):
        parsed = val
    elif isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError("Non-finite numeric value")
        parsed = int(val)
    else:
        cleaned = to_ascii_digits(str(val)).replace(",", "").replace("٬", "").strip()
        if not cleaned:
            return None
        parsed = int(cleaned)
    if parsed < _INT64_MIN or parsed > _INT64_MAX:
        raise OverflowError("Integer value exceeds 64-bit bounds")
    return parsed


@router.post("/api/webhooks/forapp-sms")
async def receive_forapp_sms_webhook(
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Receive bank SMS webhook deliveries from `forapp-master`.
    Exempt from browser CSRF; authenticated strictly via constant-time comparison of `webhook_secret`.
    """
    settings = get_or_create_billing_settings(db)
    expected_secret = (settings.webhook_secret or "").strip()
    provided_secret = _extract_provided_secret(request)

    if not provided_secret:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing webhook API key",
        )
    if not expected_secret or not hmac.compare_digest(
        provided_secret.encode("utf-8"),
        expected_secret.encode("utf-8"),
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid webhook API key",
        )

    raw_bytes = await request.body()
    if len(raw_bytes) > _MAX_WEBHOOK_BODY_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="Webhook payload too large",
        )

    content_type = (request.headers.get("content-type") or "").lower()
    payload: Dict[str, Any] = {}
    raw_text_body = raw_bytes.decode("utf-8", errors="replace").strip()

    if "application/x-www-form-urlencoded" in content_type:
        parsed_form = parse_qs(raw_text_body, keep_blank_values=True)
        payload = {k: (v[0] if len(v) == 1 else v) for k, v in parsed_form.items()}
    elif "text/plain" in content_type:
        payload = {"body": raw_text_body}
    else:
        if not raw_text_body:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Empty webhook payload",
            )
        try:
            decoded = json.loads(raw_text_body)
        except json.JSONDecodeError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Malformed JSON webhook payload",
            )
        if not isinstance(decoded, dict):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Webhook JSON payload must be an object",
            )
        payload = decoded

    sms_body = str(
        payload.get("body")
        or payload.get("raw_text")
        or payload.get("text")
        or payload.get("message")
        or ""
    ).strip()
    raw_amount_val = payload.get("amount")
    try:
        reported_amount = _coerce_int(raw_amount_val)
    except OverflowError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Webhook amount is out of valid 64-bit integer range",
        )
    except ValueError:
        reported_amount = None
    if not sms_body and reported_amount is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="SMS body or amount is required",
        )

    raw_ext_candidates = (
        payload.get("id"),
        request.headers.get("Idempotency-Key"),
        request.headers.get("X-Idempotency-Key"),
    )
    external_id: Optional[str] = None
    for candidate in raw_ext_candidates:
        if candidate is not None and str(candidate).strip():
            external_id = str(candidate).strip()
            break
    is_test = bool(_coerce_bool(payload.get("test"), default=False))
    is_deposit_hint = _coerce_bool(payload.get("is_deposit"), default=None)

    result = process_forapp_webhook(
        db,
        external_id=external_id,
        sender=str(payload.get("sender")) if payload.get("sender") is not None else None,
        bank_name=str(payload.get("bank")) if payload.get("bank") is not None else None,
        raw_text=sms_body,
        reported_amount=reported_amount,
        is_deposit_hint=is_deposit_hint,
        received_at_raw=str(payload.get("received_at"))
        if payload.get("received_at") is not None
        else None,
        received_at_ms=payload.get("received_at_ms"),
        is_test=is_test,
        raw_payload=payload,
    )
    return JSONResponse(status_code=status.HTTP_200_OK, content=result)

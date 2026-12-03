import hmac
from typing import Any, Dict, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from app.core.database import get_db
from app.core.dependencies import get_optional_json_or_form_body
from app.services.telegram_service import (
    compute_webhook_header_secret,
    compute_webhook_path_secret,
    handle_telegram_webhook_update,
    resolve_telegram_bot_token,
)

router = APIRouter(tags=["telegram_webhook"])


@router.post("/api/webhooks/telegram/{webhook_secret_path}")
def receive_telegram_webhook(
    webhook_secret_path: str,
    request: Request,
    db: Session = Depends(get_db),
    body_data: Tuple[Optional[Dict[str, Any]], Optional[FormData]] = Depends(get_optional_json_or_form_body),
):
    """
    Blue/Green-safe webhook endpoint for Telegram Bot updates.
    Exempt from browser CSRF; verified via deterministic URL secret path and optional
    X-Telegram-Bot-Api-Secret-Token derived from the configured bot token.
    """
    token = resolve_telegram_bot_token(db)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Telegram bot token is not configured",
        )

    expected_path_secret = compute_webhook_path_secret(token)
    if not hmac.compare_digest(
        (webhook_secret_path or "").encode("utf-8"),
        expected_path_secret.encode("utf-8"),
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid Telegram webhook path secret",
        )

    provided_header_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token")
    if provided_header_secret is not None and provided_header_secret.strip() != "":
        expected_header = compute_webhook_header_secret(token)
        if not hmac.compare_digest(
            provided_header_secret.strip().encode("utf-8"),
            expected_header.encode("utf-8"),
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid Telegram webhook secret token header",
            )

    json_body, _ = body_data
    payload = json_body if isinstance(json_body, dict) else {}
    res = handle_telegram_webhook_update(db, bot_token=token, update_payload=payload)
    return JSONResponse(status_code=status.HTTP_200_OK, content=res)

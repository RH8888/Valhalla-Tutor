from contextlib import contextmanager
import secrets
from typing import Any, Generator, List

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.core.database import SessionLocal, ensure_current_engine, get_db
from app.core.dependencies import SESSION_COOKIE_NAME, get_json_or_form
from app.core.i18n import get_locale_from_request, translate
from app.core.rate_limit import (
    get_client_ip,
    support_chat_daily_limiter,
    support_chat_minute_limiter,
)
from app.services.ai_support_service import (
    AiSupportDisabledError,
    AiSupportProviderError,
    AiSupportValidationError,
    generate_support_reply,
    load_runtime_ai_support_config,
    normalize_support_user_role,
)
from app.services.auth_service import get_user_and_session_by_token

router = APIRouter(
    prefix="/api/support-chat",
    tags=["ai-support-chat"],
)


@contextmanager
def _short_db_session(request: Request) -> Generator[Session, None, None]:
    """
    Open a strictly scoped DB session (honoring test get_db overrides) and close it
    completely before any external httpx API calls run.
    """
    override_fn = request.app.dependency_overrides.get(get_db)
    if override_fn is not None:
        gen = override_fn()
        db = next(gen)
        try:
            yield db
        finally:
            try:
                next(gen)
            except StopIteration:
                pass
            except Exception:
                pass
        return

    ensure_current_engine()
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _check_rate_limit(limiter, keys: List[str], locale: str) -> None:
    for key in keys:
        allowed, retry_after = limiter.check_allowed(key)
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=translate("ai_support_rate_limited", locale=locale),
                headers={"Retry-After": str(retry_after)},
            )


@router.post("")
def post_support_chat(
    request: Request,
    payload=Depends(get_json_or_form),
):
    locale = get_locale_from_request(request)
    body, form_data, json_err = payload
    if json_err:
        return JSONResponse(
            status_code=400,
            content={"detail": translate("Please check your input and try again.", locale=locale)},
        )

    data: dict[str, Any]
    if isinstance(body, dict):
        data = body
    elif form_data is not None:
        data = dict(form_data)
    else:
        return JSONResponse(
            status_code=400,
            content={"detail": translate("Please check your input and try again.", locale=locale)},
        )

    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=translate("Not authenticated", locale=locale),
        )

    csrf_token = request.headers.get("X-CSRF-Token")
    if not csrf_token and form_data is not None:
        csrf_token = str(form_data.get("csrf_token") or "")

    # Read auth, CSRF expectation, and AI settings in a short-lived DB session, then close BEFORE HTTP I/O
    with _short_db_session(request) as db:
        user, session_obj = get_user_and_session_by_token(db, token)
        if not user or not session_obj:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=translate("Inactive or invalid session", locale=locale),
            )
        if not csrf_token or not secrets.compare_digest(csrf_token, session_obj.csrf_token):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=translate("Invalid or missing CSRF token", locale=locale),
            )

        user_key = f"user:{user.id}"
        verified_role = normalize_support_user_role(getattr(user, "role", None))
        runtime_config = load_runtime_ai_support_config(db)

    if runtime_config.mode == "disabled":
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"detail": translate("ai_support_disabled_err", locale=locale)},
        )

    client_ip = get_client_ip(request)
    limit_keys = [user_key, f"ip:{client_ip}"]
    _check_rate_limit(support_chat_minute_limiter, limit_keys, locale=locale)
    _check_rate_limit(support_chat_daily_limiter, limit_keys, locale=locale)

    try:
        # Call generate_support_reply AFTER checking disabled status; check keys before recording quota if unconfigured
        raw_message = str(data.get("message") or "")
        raw_history = data.get("history") if isinstance(data.get("history"), list) else []

        # Validate credentials presence before charging rate limit
        if runtime_config.mode == "gemini_only" and not runtime_config.gemini_api_key:
            raise AiSupportDisabledError("Gemini API Key is missing.")
        if runtime_config.mode == "groq_only" and not runtime_config.groq_api_key:
            raise AiSupportDisabledError("Groq API Key is missing.")
        if runtime_config.mode in ("gemini_with_groq_fallback", "groq_with_gemini_fallback") and not (
            runtime_config.gemini_api_key or runtime_config.groq_api_key
        ):
            raise AiSupportDisabledError("No AI provider API key is configured.")

        for k in limit_keys:
            support_chat_minute_limiter.record_attempt(k)
            support_chat_daily_limiter.record_attempt(k)

        result = generate_support_reply(
            config=runtime_config,
            message=raw_message,
            history=raw_history,
            user_role=verified_role,
        )
        return JSONResponse(status_code=200, content={"status": "ok", **result})
    except AiSupportDisabledError:
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"detail": translate("ai_support_disabled_err", locale=locale)},
        )
    except AiSupportValidationError as exc:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": translate(str(exc), locale=locale)},
        )
    except AiSupportProviderError:
        return JSONResponse(
            status_code=status.HTTP_502_BAD_GATEWAY,
            content={"detail": translate("ai_support_provider_err", locale=locale)},
        )

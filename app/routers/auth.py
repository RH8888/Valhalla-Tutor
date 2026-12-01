from typing import Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import (
    SESSION_COOKIE_NAME,
    get_current_user_and_session,
    verify_csrf_token,
)
from app.core.rate_limit import enforce_login_rate_limit, get_client_ip, login_limiter
from app.core.security import MAX_LOGIN_LIFETIME
from app.core.templates import templates
from app.models.user import UserRole
from app.services.auth_service import (
    authenticate_user,
    create_session,
    get_user_and_session_by_token,
    revoke_session,
)
from app.services.captcha_service import get_active_login_captcha_config, verify_login_captcha

router = APIRouter(prefix="/auth", tags=["auth"])


def _parse_remember_me(raw: Optional[str]) -> bool:
    """Interpret HTML checkbox / boolean string flags for 'Remember me'."""
    return (raw or "").strip().lower() in ("1", "true", "on", "yes")


def _login_template_response(
    request: Request,
    *,
    error: str | None,
    captcha_provider: str,
    captcha_site_key: str | None,
    captcha_variant: str | None = None,
    identifier: str | None = None,
    remember_me: bool = True,
    status_code: int = status.HTTP_200_OK,
):
    request.state.captcha_provider = captcha_provider
    return templates.TemplateResponse(
        request=request,
        name="auth/login.html",
        context={
            "error": error,
            "identifier": identifier,
            "remember_me": remember_me,
            "captcha_provider": captcha_provider,
            "captcha_site_key": captcha_site_key,
            "captcha_variant": captcha_variant,
        },
        status_code=status_code,
    )


@router.get("/login", response_class=HTMLResponse)
def get_login_page(request: Request, db: Session = Depends(get_db)):
    """Render login page. Redirect if already authenticated."""
    token = request.cookies.get(SESSION_COOKIE_NAME)
    had_invalid_cookie = False
    if token:
        user, session_rec = get_user_and_session_by_token(db, token)
        if user and session_rec:
            if user.role == UserRole.TUTOR:
                return RedirectResponse(url="/tutor/students", status_code=status.HTTP_303_SEE_OTHER)
            return RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
        had_invalid_cookie = True

    cfg = get_active_login_captcha_config(db)
    resp = _login_template_response(
        request,
        error=None,
        captcha_provider=cfg.provider,
        captcha_site_key=cfg.site_key,
        captcha_variant=cfg.recaptcha_version if cfg.provider == "recaptcha" else None,
        remember_me=True,
    )
    if had_invalid_cookie:
        resp.delete_cookie(
            key=SESSION_COOKIE_NAME,
            path="/",
            httponly=True,
            samesite="lax",
            secure=True,
        )
    return resp


@router.post("/login")
async def post_login(
    request: Request,
    response: Response,
    identifier: str = Form(...),
    password: str = Form(...),
    remember: Optional[str] = Form(None),
    db: Session = Depends(get_db),
):
    """Verify captcha, rate-limit, authenticate, and issue persistent (14d) or session (12h) cookie."""
    client_ip = get_client_ip(request)
    cfg = get_active_login_captcha_config(db)
    captcha_variant = cfg.recaptcha_version if cfg.provider == "recaptcha" else None
    remember_me = _parse_remember_me(remember)

    allowed, retry_after = login_limiter.check_allowed(client_ip)
    if not allowed:
        return _login_template_response(
            request,
            error=f"Too many failed login attempts. Please try again in {retry_after} seconds.",
            identifier=identifier,
            remember_me=remember_me,
            captcha_provider=cfg.provider,
            captcha_site_key=cfg.site_key,
            captcha_variant=captcha_variant,
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    form_data = await request.form()
    captcha_ok, captcha_reason = verify_login_captcha(db, form_data, remote_ip=client_ip)
    if not captcha_ok:
        err_msg = (
            "Please complete the captcha challenge."
            if captcha_reason == "missing"
            else "Captcha verification failed. Please try again."
        )
        return _login_template_response(
            request,
            error=err_msg,
            identifier=identifier,
            remember_me=remember_me,
            captcha_provider=cfg.provider,
            captcha_site_key=cfg.site_key,
            captcha_variant=captcha_variant,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    user = authenticate_user(db, identifier=identifier, password=password)
    if not user:
        login_limiter.record_attempt(client_ip)
        return _login_template_response(
            request,
            error="Invalid username/email or password.",
            identifier=identifier,
            remember_me=remember_me,
            captcha_provider=cfg.provider,
            captcha_site_key=cfg.site_key,
            captcha_variant=captcha_variant,
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    # Prevent session fixation: generate fresh session bounded by remember_me & MAX_LOGIN_LIFETIME
    raw_token, _ = create_session(
        db,
        user,
        remember_me=remember_me,
        ip_address=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )

    redirect_url = "/tutor/students" if user.role == UserRole.TUTOR else "/student/dashboard"
    resp = RedirectResponse(url=redirect_url, status_code=status.HTTP_303_SEE_OTHER)

    cookie_max_age = (
        int(MAX_LOGIN_LIFETIME.total_seconds()) if remember_me else None
    )
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_token,
        max_age=cookie_max_age,
        httponly=True,
        samesite="lax",
        secure=True,
        path="/",
    )
    return resp


@router.post("/logout", dependencies=[Depends(verify_csrf_token)])
def post_logout(
    request: Request,
    db: Session = Depends(get_db),
):
    """Revoke active session and delete cookie."""
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if token:
        revoke_session(db, token)

    resp = RedirectResponse(url="/auth/login", status_code=status.HTTP_303_SEE_OTHER)
    if request.headers.get("HX-Request"):
        resp.headers["HX-Redirect"] = "/auth/login"
    resp.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=True,
    )
    return resp

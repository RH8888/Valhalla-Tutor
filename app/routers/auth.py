from typing import Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import (
    SESSION_COOKIE_NAME,
    get_current_user_and_session,
    verify_csrf_token,
)
from app.core.i18n import get_locale_from_request, translate
from app.core.rate_limit import (
    enforce_login_rate_limit,
    get_client_ip,
    login_limiter,
    two_factor_account_limiter,
    two_factor_challenge_limiter,
)
from app.core.security import MAX_LOGIN_LIFETIME
from app.core.templates import templates
from app.models.user import User, UserRole
from app.services.auth_service import (
    authenticate_user_with_status,
    create_session,
    get_user_and_session_by_token,
    revoke_session,
)
from app.services.captcha_service import get_active_login_captcha_config, verify_login_captcha
from app.services.two_factor_service import (
    PENDING_2FA_COOKIE_NAME,
    PENDING_2FA_TTL_SECONDS,
    create_pending_2fa_token,
    verify_pending_2fa_challenge,
    verify_pending_2fa_token,
    verify_user_two_factor_code,
)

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
                from app.services.rbac_service import resolve_staff_landing_url

                return RedirectResponse(
                    url=resolve_staff_landing_url(db, user),
                    status_code=status.HTTP_303_SEE_OTHER,
                )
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


def _issue_login_session_response(
    request: Request,
    db: Session,
    user: User,
    remember_me: bool,
) -> RedirectResponse:
    """Create a server-side session, set valhalla_session cookie, and redirect to dashboard."""
    raw_token, _ = create_session(
        db,
        user,
        remember_me=remember_me,
        ip_address=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )

    from app.services.rbac_service import resolve_staff_landing_url

    redirect_url = resolve_staff_landing_url(db, user) if user.role == UserRole.TUTOR else "/student/dashboard"
    resp = RedirectResponse(url=redirect_url, status_code=status.HTTP_303_SEE_OTHER)

    cookie_max_age = int(MAX_LOGIN_LIFETIME.total_seconds()) if remember_me else None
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

    user, auth_reason = authenticate_user_with_status(db, identifier=identifier, password=password)
    if not user:
        login_limiter.record_attempt(client_ip)
        if auth_reason == "disabled":
            return _login_template_response(
                request,
                error="Your account has been disabled. Please contact your tutor.",
                identifier=identifier,
                remember_me=remember_me,
                captcha_provider=cfg.provider,
                captcha_site_key=cfg.site_key,
                captcha_variant=captcha_variant,
                status_code=status.HTTP_403_FORBIDDEN,
            )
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

    if user.totp_enabled:
        pending_token = create_pending_2fa_token(user.id, remember_me=remember_me)
        resp = RedirectResponse(url="/auth/2fa", status_code=status.HTTP_303_SEE_OTHER)
        resp.set_cookie(
            key=PENDING_2FA_COOKIE_NAME,
            value=pending_token,
            max_age=PENDING_2FA_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            secure=True,
            path="/",
        )
        return resp

    # Prevent session fixation: generate fresh session bounded by remember_me & MAX_LOGIN_LIFETIME
    return _issue_login_session_response(request, db, user, remember_me)


@router.get("/2fa", response_class=HTMLResponse)
def get_two_factor_page(request: Request, db: Session = Depends(get_db)):
    """Render the second-factor verification page for a pending login."""
    pending = verify_pending_2fa_token(request.cookies.get(PENDING_2FA_COOKIE_NAME))
    if not pending:
        resp = RedirectResponse(url="/auth/login", status_code=status.HTTP_303_SEE_OTHER)
        resp.delete_cookie(key=PENDING_2FA_COOKIE_NAME, path="/", httponly=True, samesite="lax", secure=True)
        return resp

    user_id, _ = pending
    user = db.query(User).filter(User.id == user_id, User.is_active.is_(True), User.totp_enabled.is_(True)).first()
    if not user:
        resp = RedirectResponse(url="/auth/login", status_code=status.HTTP_303_SEE_OTHER)
        resp.delete_cookie(key=PENDING_2FA_COOKIE_NAME, path="/", httponly=True, samesite="lax", secure=True)
        return resp

    return templates.TemplateResponse(
        request=request,
        name="auth/two_factor.html",
        context={"error": None, "username": user.username},
    )


@router.post("/2fa")
def post_two_factor_challenge(
    request: Request,
    code: str = Form(...),
    db: Session = Depends(get_db),
):
    """Verify TOTP or recovery code for a pending 2FA login and issue the session."""
    wants_json = "application/json" in (request.headers.get("accept") or "").lower()
    locale = get_locale_from_request(request)
    client_ip = get_client_ip(request)
    pending = verify_pending_2fa_challenge(request.cookies.get(PENDING_2FA_COOKIE_NAME))
    if not pending:
        if wants_json:
            resp: Response = JSONResponse(
                {
                    "ok": False,
                    "redirect_url": "/auth/login",
                    "error": translate("Session expired. Please sign in again.", locale=locale),
                },
                status_code=status.HTTP_401_UNAUTHORIZED,
            )
        else:
            resp = RedirectResponse(url="/auth/login", status_code=status.HTTP_303_SEE_OTHER)
        resp.delete_cookie(key=PENDING_2FA_COOKIE_NAME, path="/", httponly=True, samesite="lax", secure=True)
        return resp

    user_id, remember_me, challenge_nonce = pending
    user = db.query(User).filter(User.id == user_id, User.is_active.is_(True), User.totp_enabled.is_(True)).first()
    if not user:
        if wants_json:
            resp = JSONResponse(
                {
                    "ok": False,
                    "redirect_url": "/auth/login",
                    "error": translate("Session expired. Please sign in again.", locale=locale),
                },
                status_code=status.HTTP_401_UNAUTHORIZED,
            )
        else:
            resp = RedirectResponse(url="/auth/login", status_code=status.HTTP_303_SEE_OTHER)
        resp.delete_cookie(key=PENDING_2FA_COOKIE_NAME, path="/", httponly=True, samesite="lax", secure=True)
        return resp

    account_key = f"user:{user.id}"
    challenge_key = f"challenge:{user.id}:{challenge_nonce}"
    ip_allowed, ip_retry = login_limiter.check_allowed(client_ip)
    acct_allowed, acct_retry = two_factor_account_limiter.check_allowed(account_key)
    chal_allowed, chal_retry = two_factor_challenge_limiter.check_allowed(challenge_key)
    if not (ip_allowed and acct_allowed and chal_allowed):
        retry_after = max(
            ip_retry if not ip_allowed else 0,
            acct_retry if not acct_allowed else 0,
            chal_retry if not chal_allowed else 0,
        )
        msg = f"Too many failed login attempts. Please try again in {retry_after} seconds."
        headers = {"Retry-After": str(retry_after)}
        if wants_json:
            resp = JSONResponse(
                {"ok": False, "error": translate(msg, locale=locale)},
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                headers=headers,
            )
        else:
            resp = templates.TemplateResponse(
                request=request,
                name="auth/two_factor.html",
                context={
                    "error": msg,
                    "username": user.username,
                },
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                headers=headers,
            )
        if not chal_allowed:
            resp.delete_cookie(key=PENDING_2FA_COOKIE_NAME, path="/", httponly=True, samesite="lax", secure=True)
        return resp

    if not verify_user_two_factor_code(db, user, code):
        login_limiter.record_attempt(client_ip)
        two_factor_account_limiter.record_attempt(account_key)
        two_factor_challenge_limiter.record_attempt(challenge_key)
        err_msg = "Invalid verification code. Please try again."
        if wants_json:
            return JSONResponse(
                {"ok": False, "error": translate(err_msg, locale=locale)},
                status_code=status.HTTP_401_UNAUTHORIZED,
            )
        return templates.TemplateResponse(
            request=request,
            name="auth/two_factor.html",
            context={
                "error": err_msg,
                "username": user.username,
            },
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    two_factor_challenge_limiter.clear_key(challenge_key)
    two_factor_account_limiter.clear_key(account_key)
    redirect_resp = _issue_login_session_response(request, db, user, remember_me)
    redirect_resp.delete_cookie(key=PENDING_2FA_COOKIE_NAME, path="/", httponly=True, samesite="lax", secure=True)
    if wants_json:
        json_resp = JSONResponse(
            {"ok": True, "redirect_url": redirect_resp.headers["location"]},
            status_code=status.HTTP_200_OK,
        )
        for k, v in redirect_resp.raw_headers:
            if k.lower() == b"set-cookie":
                json_resp.raw_headers.append((k, v))
        return json_resp
    return redirect_resp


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

import asyncio
from contextlib import asynccontextmanager
import json
import logging
import os
from typing import Optional
from urllib.parse import quote, urlparse

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette import status as http_status
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware

from app.core.config import settings
from app.core.rate_limit import is_trusted_proxy
from app.core.db_runtime import is_migration_in_progress
from app.routers import (
    analytics,
    appearance,
    auth,
    billing_webhook,
    branding,
    health,
    student,
    student_billing,
    student_exam_analysis,
    student_exams,
    student_historical_exams,
    student_practice_exams,
    support_chat,
    telegram_webhook,
    tutor,
    tutor_admin_ui,
    tutor_billing,
    tutor_calendar,
    tutor_scheduler,
    tutor_books,
    tutor_exams,
    tutor_historical_exams,
    tutor_messages,
    tutor_plans,
    tutor_practice_exams,
    tutor_rbac,
    tutor_settings,
    tutor_subjects,
    tutor_tracks,
    tutor_teachers,
    tutor_qa_admin,
    tutor_radar,
    teacher_qa,
    student_qa,
    notifications,
    student_chat,
    bug_reports,
    developer_bugs,
    tutor_comparison,
    tutor_org_chart,
    workspace_ux,
    ws,
)

_logger = logging.getLogger(__name__)


def _run_scheduled_backup_once() -> None:
    from app.core.database import SessionLocal, ensure_current_engine
    from app.services.telegram_backup_service import run_scheduled_backup_tick

    ensure_current_engine()
    with SessionLocal() as db:
        run_scheduled_backup_tick(db)


async def _telegram_backup_scheduler_loop() -> None:
    while True:
        try:
            await asyncio.sleep(60)
            await asyncio.to_thread(_run_scheduled_backup_once)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _logger.error("Scheduled Telegram backup tick failed (%s).", type(exc).__name__)


def _run_scheduled_calendar_sync_once() -> None:
    from app.core.database import SessionLocal, ensure_current_engine
    from app.services.calendar_integration_service import run_scheduled_calendar_sync_tick

    ensure_current_engine()
    with SessionLocal() as db:
        run_scheduled_calendar_sync_tick(db)


async def _calendar_sync_scheduler_loop() -> None:
    while True:
        try:
            await asyncio.sleep(60)
            await asyncio.to_thread(_run_scheduled_calendar_sync_once)
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.exception("Scheduled calendar sync tick failed")


def _run_billing_reminders_once() -> None:
    from app.core.database import SessionLocal, ensure_current_engine
    from app.services.telegram_service import run_billing_due_reminders_tick

    ensure_current_engine()
    with SessionLocal() as db:
        run_billing_due_reminders_tick(db)


async def _billing_due_reminder_loop() -> None:
    while True:
        try:
            await asyncio.sleep(3600)
            await asyncio.to_thread(_run_billing_reminders_once)
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.exception("Scheduled Telegram billing reminder tick failed")


def _run_qa_overdue_check_once() -> None:
    from app.core.database import SessionLocal, ensure_current_engine
    from app.services.qa_service import run_qa_overdue_check_tick

    ensure_current_engine()
    with SessionLocal() as db:
        run_qa_overdue_check_tick(db)


async def _qa_overdue_scheduler_loop() -> None:
    while True:
        try:
            await asyncio.sleep(900)
            await asyncio.to_thread(_run_qa_overdue_check_once)
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.exception("Scheduled QA overdue check tick failed")


def _run_radar_tick_once() -> None:
    from app.core.database import SessionLocal, ensure_current_engine
    from app.services.radar_service import run_radar_scheduler_tick

    ensure_current_engine()
    with SessionLocal() as db:
        run_radar_scheduler_tick(db)


async def _radar_scheduler_loop() -> None:
    while True:
        try:
            await asyncio.sleep(300)
            await asyncio.to_thread(_run_radar_tick_once)
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.exception("Scheduled Smart Student Radar tick failed")


async def _startup_register_telegram_webhook() -> None:
    if os.getenv("PYTEST_CURRENT_TEST") or (settings.ENVIRONMENT or "").strip().lower() == "test":
        return
    base_url = (
        os.getenv("PUBLIC_BASE_URL") or settings.PUBLIC_BASE_URL or os.getenv("APP_BASE_URL") or ""
    ).strip().rstrip("/")
    if not base_url.startswith(("http://", "https://")):
        return
    try:
        from app.core.database import SessionLocal, ensure_current_engine
        from app.services.telegram_service import (
            compute_webhook_header_secret,
            compute_webhook_path_secret,
            resolve_telegram_bot_token,
            set_telegram_webhook_async,
        )

        ensure_current_engine()
        with SessionLocal() as db:
            token = resolve_telegram_bot_token(db)
        if not token:
            return
        path_secret = compute_webhook_path_secret(token)
        header_secret = compute_webhook_header_secret(token)
        webhook_url = f"{base_url}/api/webhooks/telegram/{path_secret}"
        await set_telegram_webhook_async(
            bot_token=token,
            webhook_url=webhook_url,
            secret_token=header_secret,
        )
    except Exception:
        _logger.debug("Non-fatal startup Telegram setWebhook skipped or failed")


def _run_bug_cleanup_once() -> None:
    from app.core.database import SessionLocal, ensure_current_engine
    from app.services.bug_reporting_service import run_bug_retention_cleanup

    ensure_current_engine()
    with SessionLocal() as db:
        run_bug_retention_cleanup(db)


async def _bug_cleanup_scheduler_loop() -> None:
    while True:
        try:
            await asyncio.sleep(21600)
            await asyncio.to_thread(_run_bug_cleanup_once)
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.exception("Scheduled bug retention cleanup tick failed")


def _capture_worker_error_safe(worker_name: str, exc: Exception) -> None:
    """Safely record supervised background worker failures without ever recursing."""
    try:
        from app.core.database import SessionLocal, ensure_current_engine
        from app.models.bug_report import ErrorSource
        from app.services.bug_reporting_service import record_automatic_error

        ensure_current_engine()
        with SessionLocal() as db:
            record_automatic_error(
                db,
                source=ErrorSource.BACKGROUND_TASK.value,
                exception_type=type(exc).__name__,
                route_template=f"/workers/{worker_name}",
                exc=exc,
                context={"worker_name": worker_name},
                skip_sampling=True,
            )
    except Exception:
        pass


def _capture_backend_error_safe(
    request: Request,
    *,
    source: str,
    exc: Optional[BaseException] = None,
    status_code: int = 500,
) -> tuple[Optional[str], str]:
    """Capture sanitized backend exception or HTTP 5xx without interrupting response flow."""
    from app.services.bug_sanitizer import sanitize_route_path

    raw_route = request.url.path
    matched_route = request.scope.get("route")
    if matched_route is not None and getattr(matched_route, "path", None):
        raw_route = matched_route.path
    safe_route = sanitize_route_path(raw_route)

    if safe_route.startswith("/api/bugs") or safe_route == "/bugs" or safe_route.startswith("/bugs/"):
        return None, safe_route

    try:
        from app.core.database import SessionLocal, ensure_current_engine, get_db
        from app.services.bug_reporting_service import record_automatic_error

        user = getattr(request.state, "user", None)
        exc_type = type(exc).__name__ if exc is not None else f"HTTP{status_code}"
        override_get_db = app.dependency_overrides.get(get_db)
        if override_get_db is not None:
            gen = override_get_db()
            cap_db = next(gen)
            try:
                ref_id = record_automatic_error(
                    cap_db,
                    source=source,
                    exception_type=exc_type,
                    route_template=safe_route,
                    http_method=request.method,
                    http_status=status_code,
                    exc=exc,
                    user=user,
                    user_agent=request.headers.get("user-agent"),
                    skip_sampling=True,
                )
            finally:
                try:
                    next(gen)
                except StopIteration:
                    pass
        else:
            ensure_current_engine()
            with SessionLocal() as cap_db:
                ref_id = record_automatic_error(
                    cap_db,
                    source=source,
                    exception_type=exc_type,
                    route_template=safe_route,
                    http_method=request.method,
                    http_status=status_code,
                    exc=exc,
                    user=user,
                    user_agent=request.headers.get("user-agent"),
                    skip_sampling=True,
                )
        return ref_id, safe_route
    except Exception:
        return None, safe_route


async def _run_supervised_worker(name: str, worker_fn, stop_event: asyncio.Event) -> None:
    """Supervise a background worker coroutine so unexpected exits log and auto-restart."""
    while not stop_event.is_set():
        try:
            await worker_fn()
            if stop_event.is_set():
                break
            _logger.error("Background worker '%s' exited unexpectedly; restarting in 5s", name)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            _logger.exception("Background worker '%s' crashed; restarting in 5s", name)
            if isinstance(exc, Exception):
                await asyncio.to_thread(_capture_worker_error_safe, name, exc)
        if stop_event.is_set():
            break
        await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    settings.validate_production_settings()
    try:
        from app.core.database import SessionLocal, ensure_current_engine
        from app.services.rbac_service import ensure_rbac_initialized

        ensure_current_engine()
        with SessionLocal() as init_db:
            ensure_rbac_initialized(init_db)
    except Exception as exc:
        _logger.debug("Non-fatal RBAC startup sync skipped (%s).", type(exc).__name__)
    stop_event = asyncio.Event()
    scheduler_task = asyncio.create_task(
        _run_supervised_worker("telegram_backup_scheduler", _telegram_backup_scheduler_loop, stop_event)
    )
    calendar_sync_task = asyncio.create_task(
        _run_supervised_worker("calendar_sync_scheduler", _calendar_sync_scheduler_loop, stop_event)
    )
    billing_reminder_task = asyncio.create_task(
        _run_supervised_worker("billing_due_reminders", _billing_due_reminder_loop, stop_event)
    )
    qa_overdue_task = asyncio.create_task(
        _run_supervised_worker("qa_overdue_checker", _qa_overdue_scheduler_loop, stop_event)
    )
    radar_task = asyncio.create_task(
        _run_supervised_worker("smart_student_radar", _radar_scheduler_loop, stop_event)
    )
    bug_cleanup_task = asyncio.create_task(
        _run_supervised_worker("bug_retention_cleanup", _bug_cleanup_scheduler_loop, stop_event)
    )
    tg_webhook_task = asyncio.create_task(_startup_register_telegram_webhook())
    try:
        yield
    finally:
        stop_event.set()
        for task in (scheduler_task, calendar_sync_task, billing_reminder_task, qa_overdue_task, radar_task, bug_cleanup_task, tg_webhook_task):
            task.cancel()
        for task in (scheduler_task, calendar_sync_task, billing_reminder_task, qa_overdue_task, radar_task, bug_cleanup_task, tg_webhook_task):
            try:
                await task
            except asyncio.CancelledError:
                pass


_is_production = settings.ENVIRONMENT.lower() == "production"
app = FastAPI(
    title=settings.APP_NAME,
    description="Academic Planner and Tracking System for Tutor and Students",
    version="0.1.0",
    debug=False if _is_production else settings.DEBUG,
    lifespan=lifespan,
    docs_url=None if _is_production else "/docs",
    redoc_url=None if _is_production else "/redoc",
    openapi_url=None if _is_production else "/openapi.json",
)
app.add_middleware(GZipMiddleware, minimum_size=500)


_ERROR_POPUP_COOKIE_NAME = "vt_error_popup"
_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _wants_html_error_response(request: Request) -> bool:
    """Return True for direct browser navigations/form posts expecting HTML rather than API/HTMX JSON."""
    if request.headers.get("hx-request"):
        return False
    accept = (request.headers.get("accept") or "").lower()
    if not accept or "text/html" not in accept:
        return False
    if "application/json" in accept and accept.find("application/json") < accept.find("text/html"):
        return False
    return True


def _get_safe_same_origin_referer(request: Request) -> Optional[str]:
    """Return a validated local path+query from Referer if same-origin, else None."""
    referer = (request.headers.get("referer") or "").strip()
    if not referer:
        return None
    parsed_ref = urlparse(referer)
    parsed_req = urlparse(str(request.url))
    if parsed_ref.scheme not in ("http", "https") or not parsed_ref.netloc:
        return None
    if parsed_ref.netloc != parsed_req.netloc:
        return None
    path = parsed_ref.path or "/"
    if not path.startswith("/") or path.startswith("//"):
        return None
    return f"{path}?{parsed_ref.query}" if parsed_ref.query else path


def _localize_error_message(message: object, status_code: int, locale: str) -> str:
    from app.core.i18n import translate

    if isinstance(message, str) and message.strip():
        text = message.strip()
    elif status_code == 404:
        text = "Not Found"
    elif status_code == 405:
        text = "Method Not Allowed"
    elif status_code >= 500:
        text = "An unexpected internal error occurred."
    else:
        text = "Please check your input and try again."

    if locale == "fa":
        text = translate(text, locale="fa")
    return text


def _get_error_title(status_code: int, locale: str) -> str:
    from app.core.i18n import translate

    title_map = {
        401: "Session Expired",
        403: "Access Denied",
        404: "Not Found",
        400: "Validation Error",
        422: "Validation Error",
        429: "Too Many Requests",
    }
    raw_title = title_map.get(status_code, "Server Error" if status_code >= 500 else "Error")
    return translate(raw_title, locale=locale) if locale == "fa" else raw_title


def _is_https_request(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    fwd_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if fwd_proto != "https":
        return False
    raw_peer = (request.client.host if request.client else "").strip()
    if raw_peer == "testclient" and os.getenv("PYTEST_CURRENT_TEST"):
        return True
    try:
        import ipaddress
        peer_ip = ipaddress.ip_address(raw_peer.split("%")[0].strip("[]"))
        return is_trusted_proxy(peer_ip)
    except ValueError:
        return False


def _build_html_error_response(
    request: Request,
    *,
    status_code: int,
    message: str,
    locale: str,
    headers: Optional[dict] = None,
    error_ref: Optional[str] = None,
    safe_route_template: Optional[str] = None,
):
    from app.core.dependencies import SESSION_COOKIE_NAME
    from app.core.templates import templates

    title = _get_error_title(status_code, locale)
    clean_title = title.replace("\r", " ").replace("\n", " ").strip()[:100]
    clean_msg = message.replace("\r", " ").replace("\n", " ").strip()[:280]

    safe_headers = None
    if headers:
        safe_headers = {
            k: v
            for k, v in headers.items()
            if k.lower() not in ("content-type", "content-length", "location")
        }
    if error_ref:
        safe_headers = dict(safe_headers or {})
        safe_headers["X-Error-Ref"] = error_ref

    if request.method in _UNSAFE_METHODS and status_code != 401:
        referer = _get_safe_same_origin_referer(request)
        if referer:
            payload = quote(
                json.dumps(
                    {
                        "title": clean_title,
                        "message": clean_msg,
                        "status": status_code,
                        "error_ref": error_ref,
                    },
                    ensure_ascii=False,
                ),
                safe="",
            )
            redirect_resp = RedirectResponse(
                url=referer,
                status_code=http_status.HTTP_303_SEE_OTHER,
                headers=safe_headers,
            )
            redirect_resp.set_cookie(
                key=_ERROR_POPUP_COOKIE_NAME,
                value=payload,
                max_age=30,
                httponly=False,
                samesite="lax",
                secure=_is_https_request(request),
                path="/",
            )
            return redirect_resp

    resp = templates.TemplateResponse(
        request=request,
        name="errors/popup.html",
        context={
            "status_code": status_code,
            "error_title": clean_title,
            "error_message": clean_msg,
            "error_ref": error_ref,
            "safe_route_template": safe_route_template or "",
        },
        status_code=status_code,
        headers=safe_headers,
    )
    if status_code == 401 and SESSION_COOKIE_NAME in request.cookies:
        resp.delete_cookie(
            key=SESSION_COOKIE_NAME,
            path="/",
            httponly=True,
            samesite="lax",
            secure=True,
        )
    return resp


@app.exception_handler(StarletteHTTPException)
async def localized_http_exception_handler(request: Request, exc: StarletteHTTPException):
    from app.core.i18n import get_locale_from_request

    locale = get_locale_from_request(request)
    headers = dict(getattr(exc, "headers", None) or {})
    error_ref = None
    safe_route = ""
    if exc.status_code >= 500:
        error_ref, safe_route = _capture_backend_error_safe(
            request, source="http_5xx", exc=exc, status_code=exc.status_code
        )
        if error_ref:
            headers["X-Error-Ref"] = error_ref

    if _wants_html_error_response(request):
        message = _localize_error_message(exc.detail, exc.status_code, locale)
        return _build_html_error_response(
            request,
            status_code=exc.status_code,
            message=message,
            locale=locale,
            headers=headers or None,
            error_ref=error_ref,
            safe_route_template=safe_route,
        )

    detail = exc.detail
    if locale == "fa" and isinstance(detail, str):
        detail = _localize_error_message(detail, exc.status_code, locale)
    body = {"detail": detail}
    if error_ref:
        body["error_ref"] = error_ref
    return JSONResponse(
        status_code=exc.status_code,
        content=body,
        headers=headers or None,
    )


@app.exception_handler(RequestValidationError)
async def localized_validation_exception_handler(request: Request, exc: RequestValidationError):
    from app.core.i18n import get_locale_from_request, translate

    locale = get_locale_from_request(request)
    if _wants_html_error_response(request):
        message = translate("Please check your input and try again.", locale=locale) if locale == "fa" else "Please check your input and try again."
        errors = exc.errors()
        if errors:
            first = errors[0]
            msg = first.get("msg")
            loc = [str(part) for part in first.get("loc", ()) if part not in ("body", "form", "query", "path")]
            if isinstance(msg, str) and msg.strip():
                translated_msg = translate(msg.strip(), locale=locale) if locale == "fa" else msg.strip()
                message = f"{' / '.join(loc)}: {translated_msg}" if loc else translated_msg
        return _build_html_error_response(
            request,
            status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY,
            message=message,
            locale=locale,
        )

    return JSONResponse(
        status_code=http_status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={"detail": jsonable_encoder(exc.errors())},
    )


@app.exception_handler(Exception)
async def localized_unhandled_exception_handler(request: Request, exc: Exception):
    from starlette.requests import ClientDisconnect
    from app.core.i18n import get_locale_from_request

    if isinstance(exc, ClientDisconnect):
        _logger.debug("Client disconnected early on %s %s", request.method, request.url.path)
        return Response(status_code=499)

    _logger.exception("Unhandled application error on %s %s", request.method, request.url.path, exc_info=exc)
    error_ref, safe_route = _capture_backend_error_safe(
        request, source="backend_exception", exc=exc, status_code=500
    )
    locale = get_locale_from_request(request)
    message = _localize_error_message(None, 500, locale)
    headers = {"X-Error-Ref": error_ref} if error_ref else None
    if _wants_html_error_response(request):
        return _build_html_error_response(
            request,
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            message=message,
            locale=locale,
            headers=headers,
            error_ref=error_ref,
            safe_route_template=safe_route,
        )
    body = {"detail": message}
    if error_ref:
        body["error_ref"] = error_ref
    return JSONResponse(
        status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
        content=body,
        headers=headers,
    )


def build_csp_header(
    captcha_provider: Optional[str] = None,
    *,
    is_login_route: bool = False,
) -> str:
    """Build Content-Security-Policy header, extending directives only on /auth/login when captcha is active."""
    if is_login_route:
        script_src = "'self' 'unsafe-inline'"
        style_src = "'self' 'unsafe-inline'"
        img_src = "'self' data: https:"
        connect_src = "'self'"
        frame_src = None

        if captcha_provider == "hcaptcha":
            script_src += " https://hcaptcha.com https://*.hcaptcha.com"
            style_src += " https://hcaptcha.com https://*.hcaptcha.com"
            connect_src += " https://hcaptcha.com https://*.hcaptcha.com"
            frame_src = "'self' https://hcaptcha.com https://*.hcaptcha.com"
        elif captcha_provider == "recaptcha":
            script_src += " https://www.google.com https://www.gstatic.com https://www.recaptcha.net"
            img_src += " https://www.gstatic.com"
            connect_src += " https://www.google.com https://www.recaptcha.net"
            frame_src = "'self' https://www.google.com https://www.recaptcha.net"

        directives = [
            "default-src 'self'",
            f"script-src {script_src}",
            f"style-src {style_src}",
            f"img-src {img_src}",
            "font-src 'self' data:",
            f"connect-src {connect_src}",
        ]
        if frame_src:
            directives.append(f"frame-src {frame_src}")
        directives.extend(
            [
                "media-src 'self' blob:",
                "object-src 'none'",
                "frame-ancestors 'self'",
                "base-uri 'self'",
                "form-action 'self' https://gateway.zibal.ir https://t.me https://telegram.me tg:",
            ]
        )
        return "; ".join(directives) + ";"

    return (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob: https:; "
        "font-src 'self' data:; "
        "connect-src 'self'; "
        "media-src 'self' blob:; "
        "object-src 'none'; "
        "frame-ancestors 'self'; "
        "base-uri 'self'; "
        "form-action 'self' https://gateway.zibal.ir https://t.me https://telegram.me tg:;"
    )


@app.middleware("http")
async def database_migration_maintenance_middleware(request: Request, call_next):
    path = request.url.path
    if not (
        path == "/health"
        or path.startswith("/health/")
        or path == "/favicon.ico"
        or path == "/sw.js"
        or path.startswith("/static/")
        or path.startswith("/icons/")
    ):
        if is_migration_in_progress():
            from app.core.i18n import get_locale_from_request, translate
            from app.core.templates import templates

            locale = get_locale_from_request(request)
            raw_msg = "Database migration in progress, retry in a moment."
            msg = translate(raw_msg, locale=locale) if locale == "fa" else raw_msg
            headers = {"Retry-After": "5"}
            if _wants_html_error_response(request):
                title = translate("Maintenance", locale=locale) if locale == "fa" else "Maintenance"
                return templates.TemplateResponse(
                    request=request,
                    name="errors/popup.html",
                    context={
                        "status_code": http_status.HTTP_503_SERVICE_UNAVAILABLE,
                        "error_title": title,
                        "error_message": msg,
                    },
                    status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
                    headers=headers,
                )
            return JSONResponse(
                status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
                content={"detail": msg},
                headers=headers,
            )

        from app.core.database import SessionLocal, ensure_current_engine, get_db
        from app.core.dependencies import SESSION_COOKIE_NAME
        from app.models.user import UserRole
        from app.services.auth_service import get_user_and_session_by_token
        from app.services.ai_support_service import is_ai_support_active
        from app.services.system_service import get_maintenance_state

        ensure_current_engine()

        is_maintenance_bypass = (
            path == "/auth/login"
            or path == "/auth/2fa"
            or path == "/auth/logout"
            or path == "/set-language"
            or path == "/api/webhooks/forapp-sms"
            or path.startswith("/api/webhooks/telegram/")
            or path == "/student/billing/zibal/callback"
        )
        maintenance_enabled = False
        maintenance_msg = None
        override_get_db = app.dependency_overrides.get(get_db)
        if override_get_db is not None:
            gen = override_get_db()
            mw_db = next(gen)
            try:
                request.state.ai_support_enabled = is_ai_support_active(mw_db)
                maintenance_enabled, maintenance_msg = get_maintenance_state(mw_db)
                if maintenance_enabled:
                    request.state.maintenance_active = True
                    if not is_maintenance_bypass:
                        from app.services.rbac_service import user_has_permission

                        token = request.cookies.get(SESSION_COOKIE_NAME)
                        user_obj, _ = get_user_and_session_by_token(mw_db, token) if token else (None, None)
                        is_tutor = bool(
                            user_obj
                            and user_obj.role == UserRole.TUTOR
                            and (user_obj.is_owner or user_has_permission(mw_db, user_obj, "system.maintenance"))
                        )
                    else:
                        is_tutor = True
                else:
                    is_tutor = True
            finally:
                try:
                    next(gen)
                except StopIteration:
                    pass
        else:
            with SessionLocal() as mw_db:
                request.state.ai_support_enabled = is_ai_support_active(mw_db)
                maintenance_enabled, maintenance_msg = get_maintenance_state(mw_db)
                if maintenance_enabled:
                    request.state.maintenance_active = True
                    if not is_maintenance_bypass:
                        from app.services.rbac_service import user_has_permission

                        token = request.cookies.get(SESSION_COOKIE_NAME)
                        user_obj, _ = get_user_and_session_by_token(mw_db, token) if token else (None, None)
                        is_tutor = bool(
                            user_obj
                            and user_obj.role == UserRole.TUTOR
                            and (user_obj.is_owner or user_has_permission(mw_db, user_obj, "system.maintenance"))
                        )
                    else:
                        is_tutor = True
                else:
                    is_tutor = True

        if maintenance_enabled and not is_maintenance_bypass and not is_tutor:
            from app.core.i18n import get_locale_from_request, translate
            from app.core.templates import templates

            locale = get_locale_from_request(request)
            default_msg = "Valhalla Tutor is temporarily unavailable while we perform system maintenance. Please check back in a few minutes."
            display_msg = maintenance_msg or (translate(default_msg, locale=locale) if locale == "fa" else default_msg)
            headers = {"Retry-After": "300"}
            if _wants_html_error_response(request):
                return templates.TemplateResponse(
                    request=request,
                    name="maintenance.html",
                    context={"maintenance_message": display_msg},
                    status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
                    headers=headers,
                )
            return JSONResponse(
                status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
                content={"detail": display_msg},
                headers=headers,
            )

    return await call_next(request)


def _apply_cache_control_headers(request: Request, response: Response) -> None:
    """Enforce safe CDN/browser caching headers for static assets vs dynamic/authenticated routes."""
    path = request.url.path
    if "cache-control" not in response.headers:
        is_safe_get = request.method in ("GET", "HEAD") and response.status_code < 400
        if path.startswith("/static/") and is_safe_get:
            if (request.query_params.get("v") or "").strip():
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                response.headers["Cache-Control"] = "public, max-age=3600, stale-while-revalidate=86400"
        elif (path.startswith("/icons/") or path == "/favicon.ico") and is_safe_get:
            response.headers["Cache-Control"] = "public, max-age=86400, stale-while-revalidate=604800"
        elif path == "/sw.js" and is_safe_get:
            response.headers["Cache-Control"] = "no-cache"
        else:
            response.headers["Cache-Control"] = "private, no-store"

    content_type = (response.headers.get("content-type") or "").lower()
    if "text/html" in content_type or path == "/set-language":
        existing_vary = response.headers.get("Vary", "")
        vary_tokens = [tok.strip() for tok in existing_vary.split(",") if tok.strip()]
        if not any(tok.lower() == "cookie" for tok in vary_tokens):
            vary_tokens.append("Cookie")
            response.headers["Vary"] = ", ".join(vary_tokens)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    _apply_cache_control_headers(request, response)

    is_login_route = request.url.path == "/auth/login"
    captcha_provider = getattr(request.state, "captcha_provider", None) if is_login_route else None

    security_headers = {
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "SAMEORIGIN",
        "Referrer-Policy": "strict-origin-when-cross-origin",
        "Content-Security-Policy": build_csp_header(
            captcha_provider=captcha_provider,
            is_login_route=is_login_route,
        ),
    }

    for header_name, header_value in security_headers.items():
        if header_name not in response.headers:
            response.headers[header_name] = header_value

    # HSTS: Only when HTTPS is guaranteed in production deployment
    is_production = settings.ENVIRONMENT.lower() == "production"
    is_https = _is_https_request(request)
    if is_production and is_https and "Strict-Transport-Security" not in response.headers:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

    return response

# Include core routers (branding.router MUST precede /icons mount for dynamic site.webmanifest)
app.include_router(health.router)
app.include_router(branding.router)
app.include_router(appearance.router)
app.include_router(analytics.router)
app.include_router(auth.router)
app.include_router(tutor.router)
app.include_router(tutor_calendar.router)
app.include_router(tutor_scheduler.router)
app.include_router(tutor_exams.router)
app.include_router(tutor_practice_exams.router)
app.include_router(tutor_historical_exams.router)
app.include_router(tutor_plans.router)
app.include_router(tutor_subjects.router)
app.include_router(tutor_tracks.router)
app.include_router(tutor_books.router)
app.include_router(tutor_messages.router)
app.include_router(tutor_billing.router)
app.include_router(tutor_settings.router)
app.include_router(tutor_rbac.router)
app.include_router(tutor_admin_ui.router)
app.include_router(tutor_teachers.router)
app.include_router(tutor_qa_admin.router)
app.include_router(tutor_radar.router)
app.include_router(teacher_qa.router)
app.include_router(student_qa.router)
app.include_router(notifications.router)
app.include_router(bug_reports.router)
app.include_router(developer_bugs.router)
app.include_router(tutor_comparison.router)
app.include_router(tutor_org_chart.router)
app.include_router(workspace_ux.router)
app.include_router(student.router)
app.include_router(student_billing.router)
app.include_router(student_billing.callback_router)
app.include_router(student_chat.router)
app.include_router(ws.router)
app.include_router(billing_webhook.router)
app.include_router(telegram_webhook.router)
app.include_router(student_exams.router)
app.include_router(student_practice_exams.router)
app.include_router(student_historical_exams.router)
app.include_router(student_exam_analysis.router)
app.include_router(support_chat.router)

# Mount static assets if the directory exists
static_dir = os.path.join(os.path.dirname(__file__), "static")
if os.path.exists(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

# Serve root-scoped PWA Service Worker cleanly at /sw.js
@app.get("/sw.js", include_in_schema=False)
def pwa_service_worker():
    sw_path = os.path.join(static_dir, "sw.js")
    if os.path.exists(sw_path):
        return FileResponse(
            sw_path,
            media_type="application/javascript",
            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
        )
    return JSONResponse({"detail": "Not Found"}, status_code=404)


@app.get("/robots.txt", include_in_schema=False)
def robots_txt(request: Request):
    base = str(request.base_url).rstrip("/")
    body = (
        "User-agent: *\n"
        "Allow: /auth/login\n"
        "Disallow: /student/\n"
        "Disallow: /tutor/\n"
        "Disallow: /api/\n"
        "Disallow: /auth/2fa\n"
        "Disallow: /auth/logout\n"
        "Disallow: /health\n"
        f"Sitemap: {base}/sitemap.xml\n"
    )
    return Response(
        content=body,
        media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/sitemap.xml", include_in_schema=False)
def sitemap_xml(request: Request):
    base = str(request.base_url).rstrip("/")
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        "  <url>\n"
        f"    <loc>{base}/auth/login</loc>\n"
        "    <changefreq>weekly</changefreq>\n"
        "    <priority>1.0</priority>\n"
        "  </url>\n"
        "</urlset>\n"
    )
    return Response(
        content=xml,
        media_type="application/xml; charset=utf-8",
        headers={"Cache-Control": "public, max-age=86400"},
    )


# Mount project-root icons/ directory and expose /favicon.ico
icons_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "icons"))
if os.path.exists(icons_dir):
    app.mount("/icons", StaticFiles(directory=icons_dir), name="icons")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        from app.services.branding_service import load_branding_config, resolve_public_asset_file

        cfg = load_branding_config()
        if cfg.favicon_ico:
            custom_ico = resolve_public_asset_file(cfg.favicon_ico)
            if custom_ico is not None:
                return FileResponse(
                    custom_ico,
                    media_type="image/x-icon",
                    headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
                )
        ico_path = os.path.join(icons_dir, "favicon.ico")
        if os.path.exists(ico_path):
            return FileResponse(ico_path, media_type="image/x-icon")
        return JSONResponse({"detail": "Not Found"}, status_code=404)


@app.get("/robots.txt", include_in_schema=False)
def robots_txt(request: Request):
    base = str(request.base_url).rstrip("/")
    body = (
        "User-agent: *\n"
        "Allow: /auth/login\n"
        "Disallow: /student/\n"
        "Disallow: /tutor/\n"
        "Disallow: /api/\n"
        "Disallow: /auth/2fa\n"
        "Disallow: /auth/logout\n"
        "Disallow: /health\n"
        f"Sitemap: {base}/sitemap.xml\n"
    )
    return Response(
        content=body,
        media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/sitemap.xml", include_in_schema=False)
def sitemap_xml(request: Request):
    base = str(request.base_url).rstrip("/")
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        "  <url>\n"
        f"    <loc>{base}/auth/login</loc>\n"
        "    <changefreq>weekly</changefreq>\n"
        "    <priority>1.0</priority>\n"
        "  </url>\n"
        "</urlset>\n"
    )
    return Response(
        content=xml,
        media_type="application/xml; charset=utf-8",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/set-language", summary="Switch interface language")
def set_language(
    request: Request,
    lang: str = "en",
    redirect_url: str = "/",
    format: str = "html",
):
    from fastapi.responses import JSONResponse
    from app.core.i18n import DEFAULT_LOCALE, LOCALE_COOKIE_NAME, SUPPORTED_LOCALES
    from app.core.security import is_safe_redirect_url

    if lang not in SUPPORTED_LOCALES:
        lang = DEFAULT_LOCALE

    if format == "json" or "application/json" in request.headers.get("accept", ""):
        response: Response = JSONResponse({"locale": lang, "dir": "rtl" if lang == "fa" else "ltr"})
    else:
        target_url = redirect_url if (redirect_url and is_safe_redirect_url(redirect_url)) else "/"
        response = RedirectResponse(url=target_url, status_code=303)

    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    response.set_cookie(
        key=LOCALE_COOKIE_NAME,
        value=lang,
        max_age=31536000,
        httponly=False,
        samesite="lax",
        secure=_is_https_request(request),
        path="/",
    )
    return response


@app.get("/", summary="Root index")
def root_index(request: Request, format: Optional[str] = None):
    from app.core.dependencies import SESSION_COOKIE_NAME
    from app.core.templates import templates

    token = request.cookies.get(SESSION_COOKIE_NAME)
    if token:
        from app.core.database import SessionLocal
        from app.models.user import UserRole
        from app.services.auth_service import get_user_and_session_by_token
        with SessionLocal() as db:
            user, session_obj = get_user_and_session_by_token(db, token)
            if user and session_obj:
                if user.role == UserRole.TUTOR:
                    from app.services.rbac_service import resolve_staff_landing_url

                    return RedirectResponse(url=resolve_staff_landing_url(db, user), status_code=303)
                else:
                    return RedirectResponse(url="/student/dashboard", status_code=303)

    accept = request.headers.get("accept", "").lower()
    if format != "json" and "text/html" in accept:
        return templates.TemplateResponse(
            request=request,
            name="landing.html",
            context={},
        )

    from app.services.branding_service import get_brand_app_name

    payload = {
        "app": get_brand_app_name("en"),
        "environment": settings.ENVIRONMENT,
        "version": "0.1.0",
        "health": "/health",
        "health_db": "/health/db",
    }
    if not _is_production:
        payload["docs"] = "/docs"
    return payload


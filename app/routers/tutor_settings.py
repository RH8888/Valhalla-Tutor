import asyncio
import logging
import uuid
from pathlib import Path
from typing import Optional
from urllib.parse import quote
from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.background import BackgroundTask
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.db_runtime import VALID_SSL_MODES
from app.core.dependencies import (
    get_current_session,
    get_current_user,
    require_permission,
    require_tutor,
    verify_csrf_token,
)
from app.services.rbac_service import resolve_settings_landing_url
from app.core.security import resolve_safe_prefixed_redirect
from app.core.storage import build_safe_attachment_response
from app.core.templates import templates
from app.models.session import UserSession
from app.models.user import User
from app.services.db_migration_service import (
    DbMigrationError,
    DbMigrationValidationError,
    create_active_db_snapshot,
    get_active_database_status,
    get_local_rollback_status,
    migrate_to_target_database,
    rollback_to_local_database,
    sanitize_db_error,
    test_target_database,
    validate_target_db_config,
)
from app.services.auth_service import (
    list_active_sessions_for_user,
    revoke_other_user_sessions,
    revoke_session_by_id,
)
from app.services.system_service import (
    collect_db_and_app_stats,
    collect_disk_and_uploads_stats,
    set_maintenance_state,
)
from app.services.analytics_service import (
    get_analytics_thresholds,
    update_analytics_thresholds,
)
from app.services.two_factor_service import (
    clear_flash_recovery_codes,
    get_two_factor_context,
    handle_2fa_cancel_redirect,
    handle_2fa_disable_redirect,
    handle_2fa_enable_redirect,
    handle_2fa_regenerate_redirect,
    handle_2fa_setup_redirect,
    pop_flash_recovery_codes,
)
from app.services.captcha_service import (
    CaptchaValidationError,
    get_captcha_settings,
    update_captcha_settings,
)
from app.services.ai_support_service import (
    AI_SUPPORT_MODES,
    AiSupportValidationError,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_GROQ_MODEL,
    DEFAULT_SYSTEM_PROMPT,
    get_ai_support_settings,
    update_ai_support_settings,
)
from app.services.calendar_integration_service import (
    OAUTH_STATE_COOKIE_NAME,
    CalendarIntegrationValidationError,
    build_google_connect_redirect,
    complete_google_oauth_callback,
    disconnect_google_calendar,
    get_or_create_calendar_settings,
    is_google_configured,
    is_google_connected,
    is_notion_connected,
    list_google_calendars_for_tutor,
    list_notion_databases_for_tutor,
    resolve_oauth_redirect_uri,
    sanitize_integration_error,
    setup_notion_database_columns,
    sync_all_for_tutor,
    sync_google_for_tutor,
    sync_notion_for_tutor,
    test_google_connection,
    test_notion_connection,
    update_calendar_settings,
    verify_google_oauth_state,
)
from app.services.telegram_backup_service import (
    TelegramBackupValidationError,
    create_and_deliver_manual_backup,
    get_or_create_telegram_settings,
    test_saved_telegram_connection,
    update_telegram_settings,
)
from app.services.appearance_service import get_appearance_customizer_context

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/tutor/settings",
    tags=["tutor_settings"],
    dependencies=[Depends(require_tutor), Depends(verify_csrf_token)],
)


@router.get("", include_in_schema=False)
@router.get("/")
def get_tutor_settings_index(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_tutor),
):
    return RedirectResponse(
        url=resolve_settings_landing_url(db, current_user),
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/backup", response_class=HTMLResponse)
def get_telegram_backup_settings(
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("system.backups")),
    current_session: UserSession = Depends(get_current_session),
):
    tg_settings = get_or_create_telegram_settings(db)
    return templates.TemplateResponse(
        request=request,
        name="tutor/settings/backup.html",
        context={
            "tg_settings": tg_settings,
            "has_token": bool(tg_settings.encrypted_bot_token),
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/backup")
def post_save_telegram_backup_settings(
    request: Request,
    enabled: Optional[str] = Form(None),
    chat_id: Optional[str] = Form(None),
    bot_token: Optional[str] = Form(None),
    clear_bot_token: Optional[str] = Form(None),
    schedule_enabled: Optional[str] = Form(None),
    schedule_mode: str = Form("daily"),
    interval_value: Optional[str] = Form(None),
    interval_unit: str = Form("hours"),
    daily_time: Optional[str] = Form("00:00"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("system.backups")),
):
    is_enabled = enabled in ("1", "true", "on", "yes")
    should_clear = clear_bot_token in ("1", "true", "on", "yes")
    is_schedule_enabled = schedule_enabled in ("1", "true", "on", "yes")

    try:
        parsed_interval = (
            int(interval_value)
            if interval_value is not None and interval_value.strip() != ""
            else 24
        )
    except ValueError:
        return RedirectResponse(
            url=f"/tutor/settings/backup?err={quote('Backup interval must be a whole number of at least 1.')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    try:
        update_telegram_settings(
            db,
            enabled=is_enabled,
            chat_id=chat_id,
            new_bot_token=bot_token,
            clear_bot_token=should_clear,
            schedule_enabled=is_schedule_enabled,
            schedule_mode=schedule_mode,
            interval_value=parsed_interval,
            interval_unit=interval_unit,
            daily_time=daily_time,
        )
    except TelegramBackupValidationError as exc:
        return RedirectResponse(
            url=f"/tutor/settings/backup?err={quote(str(exc))}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    try:
        from app.services.telegram_service import (
            ensure_telegram_webhook_for_request,
            resolve_telegram_bot_username,
        )

        if not should_clear:
            resolve_telegram_bot_username(db)
            ensure_telegram_webhook_for_request(db, request, force=True)
    except Exception:
        pass

    return RedirectResponse(
        url=f"/tutor/settings/backup?msg={quote('Telegram backup settings saved.')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/backup/test")
def post_test_telegram_connection(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("system.backups")),
):
    ok, message = test_saved_telegram_connection(db)
    if ok:
        try:
            from app.services.telegram_service import (
                ensure_telegram_webhook_for_request,
                resolve_telegram_bot_username,
            )

            resolve_telegram_bot_username(db)
            ensure_telegram_webhook_for_request(db, request, force=True)
        except Exception:
            pass
    param = "msg" if ok else "err"
    return RedirectResponse(
        url=f"/tutor/settings/backup?{param}={quote(message)}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/backup/run-now")
def post_run_telegram_backup_now(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("system.backups")),
):
    try:
        res = create_and_deliver_manual_backup(db)
    except Exception as exc:
        err_msg = "Telegram backup failed. Check the server logs."
        logger.warning("Manual Telegram backup failed (%s).", type(exc).__name__)
        return RedirectResponse(
            url=f"/tutor/settings/backup?err={quote(err_msg)}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    param = "msg" if res.delivered else "err"
    return RedirectResponse(
        url=f"/tutor/settings/backup?{param}={quote(res.message)}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/captcha", response_class=HTMLResponse)
def get_captcha_settings_page(
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("integrations.view")),
    current_session: UserSession = Depends(get_current_session),
):
    captcha_settings = get_captcha_settings(db)
    return templates.TemplateResponse(
        request=request,
        name="tutor/settings/captcha.html",
        context={
            "captcha_settings": captcha_settings,
            "has_hcaptcha_secret": bool(captcha_settings.hcaptcha_secret_key_encrypted),
            "has_recaptcha_secret": bool(captcha_settings.recaptcha_secret_key_encrypted),
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/captcha")
def post_save_captcha_settings(
    provider: str = Form("off"),
    hcaptcha_site_key: Optional[str] = Form(None),
    hcaptcha_secret_key: Optional[str] = Form(None),
    clear_hcaptcha_secret: Optional[str] = Form(None),
    recaptcha_version: str = Form("v2"),
    recaptcha_v3_min_score: Optional[str] = Form("0.5"),
    recaptcha_site_key: Optional[str] = Form(None),
    recaptcha_secret_key: Optional[str] = Form(None),
    clear_recaptcha_secret: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("integrations.configure")),
):
    should_clear_hcaptcha = clear_hcaptcha_secret in ("1", "true", "on", "yes")
    should_clear_recaptcha = clear_recaptcha_secret in ("1", "true", "on", "yes")

    try:
        parsed_min_score = (
            float(recaptcha_v3_min_score)
            if recaptcha_v3_min_score is not None and recaptcha_v3_min_score.strip() != ""
            else 0.5
        )
    except ValueError:
        return RedirectResponse(
            url=f"/tutor/settings/captcha?err={quote('Minimum score must be a number between 0.0 and 1.0.')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    try:
        update_captcha_settings(
            db,
            provider=provider,
            hcaptcha_site_key=hcaptcha_site_key,
            hcaptcha_secret_key=hcaptcha_secret_key,
            clear_hcaptcha_secret=should_clear_hcaptcha,
            recaptcha_version=recaptcha_version,
            recaptcha_v3_min_score=parsed_min_score,
            recaptcha_site_key=recaptcha_site_key,
            recaptcha_secret_key=recaptcha_secret_key,
            clear_recaptcha_secret=should_clear_recaptcha,
        )
    except CaptchaValidationError as exc:
        return RedirectResponse(
            url=f"/tutor/settings/captcha?err={quote(str(exc))}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    return RedirectResponse(
        url=f"/tutor/settings/captcha?msg={quote('Captcha settings saved.')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


def _is_truthy_flag(raw: Optional[str]) -> bool:
    return (raw or "").strip().lower() in ("1", "true", "on", "yes")


@router.get("/calendar", response_class=HTMLResponse)
def get_calendar_integration_settings_page(
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("meetings.calendar_sync")),
    current_session: UserSession = Depends(get_current_session),
):
    cal_settings = get_or_create_calendar_settings(db, current_user.id)
    redirect_uri = resolve_oauth_redirect_uri(request, cal_settings)
    return templates.TemplateResponse(
        request=request,
        name="tutor/settings/calendar.html",
        context={
            "cal_settings": cal_settings,
            "google_configured": is_google_configured(cal_settings),
            "google_connected": is_google_connected(cal_settings),
            "has_google_client_secret": bool(cal_settings.google_client_secret_encrypted),
            "has_google_refresh_token": bool(cal_settings.google_refresh_token_encrypted),
            "has_notion_token": bool(cal_settings.notion_token_encrypted),
            "notion_connected": is_notion_connected(cal_settings),
            "oauth_redirect_uri": redirect_uri,
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/calendar")
def post_save_calendar_integration_settings(
    auto_sync_enabled: Optional[str] = Form(None),
    background_sync_enabled: Optional[str] = Form(None),
    sync_interval_minutes: Optional[str] = Form("15"),
    respect_external_busy: Optional[str] = Form(None),
    include_private_notes: Optional[str] = Form(None),
    public_base_url: Optional[str] = Form(None),
    google_enabled: Optional[str] = Form(None),
    google_sync_direction: str = Form("two_way"),
    google_client_id: Optional[str] = Form(None),
    google_client_secret: Optional[str] = Form(None),
    clear_google_client_secret: Optional[str] = Form(None),
    google_refresh_token: Optional[str] = Form(None),
    clear_google_refresh_token: Optional[str] = Form(None),
    google_calendar_id: Optional[str] = Form("primary"),
    google_invite_students: Optional[str] = Form(None),
    google_delete_on_cancel: Optional[str] = Form(None),
    notion_enabled: Optional[str] = Form(None),
    notion_sync_direction: str = Form("two_way"),
    notion_token: Optional[str] = Form(None),
    clear_notion_token: Optional[str] = Form(None),
    notion_database_id: Optional[str] = Form(None),
    notion_title_prop: Optional[str] = Form("Name"),
    notion_date_prop: Optional[str] = Form("Date"),
    notion_status_prop: Optional[str] = Form("Status"),
    notion_type_prop: Optional[str] = Form("Type"),
    notion_student_prop: Optional[str] = Form("Student"),
    notion_url_prop: Optional[str] = Form("Meeting Link"),
    notion_location_prop: Optional[str] = Form("Location"),
    notion_archive_on_cancel: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("meetings.calendar_sync")),
):
    try:
        parsed_interval = (
            int(sync_interval_minutes)
            if sync_interval_minutes is not None and sync_interval_minutes.strip() != ""
            else 15
        )
    except ValueError:
        return RedirectResponse(
            url=f"/tutor/settings/calendar?err={quote('Sync interval must be between 5 and 1440 minutes.')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    try:
        update_calendar_settings(
            db,
            current_user.id,
            auto_sync_enabled=_is_truthy_flag(auto_sync_enabled),
            background_sync_enabled=_is_truthy_flag(background_sync_enabled),
            sync_interval_minutes=parsed_interval,
            respect_external_busy=_is_truthy_flag(respect_external_busy),
            include_private_notes=_is_truthy_flag(include_private_notes),
            public_base_url=public_base_url,
            google_enabled=_is_truthy_flag(google_enabled),
            google_sync_direction=google_sync_direction,
            google_client_id=google_client_id,
            google_client_secret=google_client_secret,
            clear_google_client_secret=_is_truthy_flag(clear_google_client_secret),
            google_refresh_token=google_refresh_token,
            clear_google_refresh_token=_is_truthy_flag(clear_google_refresh_token),
            google_calendar_id=google_calendar_id,
            google_invite_students=_is_truthy_flag(google_invite_students),
            google_delete_on_cancel=_is_truthy_flag(google_delete_on_cancel),
            notion_enabled=_is_truthy_flag(notion_enabled),
            notion_sync_direction=notion_sync_direction,
            notion_token=notion_token,
            clear_notion_token=_is_truthy_flag(clear_notion_token),
            notion_database_id=notion_database_id,
            notion_title_prop=notion_title_prop,
            notion_date_prop=notion_date_prop,
            notion_status_prop=notion_status_prop,
            notion_type_prop=notion_type_prop,
            notion_student_prop=notion_student_prop,
            notion_url_prop=notion_url_prop,
            notion_location_prop=notion_location_prop,
            notion_archive_on_cancel=_is_truthy_flag(notion_archive_on_cancel),
        )
    except CalendarIntegrationValidationError as exc:
        return RedirectResponse(
            url=f"/tutor/settings/calendar?err={quote(str(exc))}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    return RedirectResponse(
        url=f"/tutor/settings/calendar?msg={quote('Calendar integration settings saved.')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/calendar/google/connect")
def get_google_calendar_connect(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("meetings.calendar_sync")),
    current_session: UserSession = Depends(get_current_session),
):
    try:
        auth_url, state = build_google_connect_redirect(
            request,
            db,
            tutor_id=current_user.id,
            session_id=current_session.id,
        )
    except CalendarIntegrationValidationError as exc:
        return RedirectResponse(
            url=f"/tutor/settings/calendar?err={quote(str(exc))}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    resp = RedirectResponse(url=auth_url, status_code=status.HTTP_302_FOUND)
    is_https = (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "").lower() == "https"
    )
    resp.set_cookie(
        key=OAUTH_STATE_COOKIE_NAME,
        value=state,
        max_age=900,
        httponly=True,
        samesite="lax",
        secure=is_https,
        path="/tutor/settings/calendar",
    )
    return resp


@router.get("/calendar/google/callback")
def get_google_calendar_callback(
    request: Request,
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("meetings.calendar_sync")),
    current_session: UserSession = Depends(get_current_session),
):
    cookie_state = request.cookies.get(OAUTH_STATE_COOKIE_NAME)

    def _redirect_with_cleanup(url: str) -> RedirectResponse:
        resp = RedirectResponse(url=url, status_code=status.HTTP_303_SEE_OTHER)
        resp.delete_cookie(key=OAUTH_STATE_COOKIE_NAME, path="/tutor/settings/calendar")
        return resp

    if error:
        return _redirect_with_cleanup(
            f"/tutor/settings/calendar?err={quote(f'Google authorization cancelled or failed: {error}')}"
        )

    if not verify_google_oauth_state(
        state,
        cookie_state,
        tutor_id=current_user.id,
        session_id=current_session.id,
    ):
        return _redirect_with_cleanup(
            f"/tutor/settings/calendar?err={quote('Invalid or expired Google OAuth state. Please try connecting again.')}"
        )

    if not code or not code.strip():
        return _redirect_with_cleanup(
            f"/tutor/settings/calendar?err={quote('Google OAuth callback did not include an authorization code.')}"
        )

    try:
        rec = complete_google_oauth_callback(
            request, db, tutor_id=current_user.id, code=code.strip()
        )
    except Exception as exc:
        err_msg = sanitize_integration_error(str(exc))
        return _redirect_with_cleanup(
            f"/tutor/settings/calendar?err={quote(err_msg)}"
        )

    acct = rec.google_account_email or "Google Calendar"
    return _redirect_with_cleanup(
        f"/tutor/settings/calendar?msg={quote(f'Connected Google Calendar ({acct}).')}"
    )


@router.post("/calendar/google/disconnect")
def post_disconnect_google_calendar(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("meetings.calendar_sync")),
):
    disconnect_google_calendar(db, current_user.id)
    return RedirectResponse(
        url=f"/tutor/settings/calendar?msg={quote('Google Calendar disconnected.')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/calendar/google/test")
def post_test_google_calendar(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("meetings.calendar_sync")),
):
    ok, message, _ = test_google_connection(db, current_user.id)
    param = "msg" if ok else "err"
    return RedirectResponse(
        url=f"/tutor/settings/calendar?{param}={quote(message)}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/calendar/google/sync")
def post_sync_google_calendar(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("meetings.calendar_sync")),
):
    ok, message = sync_google_for_tutor(db, current_user)
    param = "msg" if ok else "err"
    return RedirectResponse(
        url=f"/tutor/settings/calendar?{param}={quote(message)}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/calendar/google/calendars", response_class=HTMLResponse)
def get_google_calendars_picker(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("meetings.calendar_sync")),
):
    cal_settings = get_or_create_calendar_settings(db, current_user.id)
    try:
        calendars = list_google_calendars_for_tutor(db, current_user.id)
        err = None
    except Exception as exc:
        calendars = []
        err = sanitize_integration_error(str(exc))

    return templates.TemplateResponse(
        request=request,
        name="tutor/settings/partials/google_calendars_picker.html",
        context={
            "calendars": calendars,
            "selected_calendar_id": cal_settings.google_calendar_id,
            "error": err,
        },
    )


@router.post("/calendar/notion/test")
def post_test_notion_calendar(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("meetings.calendar_sync")),
):
    ok, message, _ = test_notion_connection(db, current_user.id)
    param = "msg" if ok else "err"
    return RedirectResponse(
        url=f"/tutor/settings/calendar?{param}={quote(message)}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/calendar/notion/setup-database")
def post_setup_notion_database(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("meetings.calendar_sync")),
):
    ok, message = setup_notion_database_columns(db, current_user.id)
    param = "msg" if ok else "err"
    return RedirectResponse(
        url=f"/tutor/settings/calendar?{param}={quote(message)}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/calendar/notion/sync")
def post_sync_notion_calendar(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("meetings.calendar_sync")),
):
    ok, message = sync_notion_for_tutor(db, current_user)
    param = "msg" if ok else "err"
    return RedirectResponse(
        url=f"/tutor/settings/calendar?{param}={quote(message)}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/calendar/notion/databases", response_class=HTMLResponse)
def get_notion_databases_picker(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("meetings.calendar_sync")),
):
    cal_settings = get_or_create_calendar_settings(db, current_user.id)
    try:
        databases = list_notion_databases_for_tutor(db, current_user.id)
        err = None
    except Exception as exc:
        databases = []
        err = sanitize_integration_error(str(exc))

    return templates.TemplateResponse(
        request=request,
        name="tutor/settings/partials/notion_databases_picker.html",
        context={
            "databases": databases,
            "selected_database_id": cal_settings.notion_database_id,
            "error": err,
        },
    )


@router.post("/calendar/sync-all")
def post_sync_all_calendar_settings(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("meetings.calendar_sync")),
):
    ok, message = sync_all_for_tutor(db, current_user)
    param = "msg" if ok else "err"
    return RedirectResponse(
        url=f"/tutor/settings/calendar?{param}={quote(message)}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


def _safe_unlink_file(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        logger.warning("Failed to clean up temporary snapshot file: %s", path)


def _render_database_settings_page(
    request: Request,
    *,
    current_user: User,
    current_session: UserSession,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    preflight=None,
    form_host: str = "",
    form_port: str = "5432",
    form_dbname: str = "",
    form_user: str = "",
    form_sslmode: str = "require",
    status_code: int = status.HTTP_200_OK,
):
    db_status = get_active_database_status()
    local_rollback = get_local_rollback_status()
    return templates.TemplateResponse(
        request=request,
        name="tutor/settings/database.html",
        context={
            "db_status": db_status,
            "local_rollback": local_rollback,
            "ssl_modes": VALID_SSL_MODES,
            "preflight": preflight,
            "form_host": form_host,
            "form_port": form_port,
            "form_dbname": form_dbname,
            "form_user": form_user,
            "form_sslmode": form_sslmode,
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
        status_code=status_code,
    )


@router.get("/database", response_class=HTMLResponse)
def get_database_settings_page(
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    current_user: User = Depends(require_permission("system.database")),
    current_session: UserSession = Depends(get_current_session),
):
    return _render_database_settings_page(
        request,
        current_user=current_user,
        current_session=current_session,
        msg=msg,
        err=err,
    )


@router.post("/database/test", response_class=HTMLResponse)
def post_test_target_database(
    request: Request,
    host: str = Form(""),
    port: str = Form("5432"),
    dbname: str = Form(""),
    user: str = Form(""),
    password: str = Form(""),
    sslmode: str = Form("require"),
    current_user: User = Depends(require_permission("system.database")),
    current_session: UserSession = Depends(get_current_session),
):
    clean_ssl = (sslmode or "require").strip().lower()
    if clean_ssl not in VALID_SSL_MODES:
        clean_ssl = "require"

    try:
        target = validate_target_db_config(
            host=host,
            port=port,
            dbname=dbname,
            user=user,
            password=password,
            sslmode=sslmode,
        )
    except DbMigrationValidationError as exc:
        return _render_database_settings_page(
            request,
            current_user=current_user,
            current_session=current_session,
            err=str(exc),
            form_host=(host or "").strip(),
            form_port=(port or "5432").strip(),
            form_dbname=(dbname or "").strip(),
            form_user=(user or "").strip(),
            form_sslmode=clean_ssl,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    preflight = test_target_database(target)
    return _render_database_settings_page(
        request,
        current_user=current_user,
        current_session=current_session,
        preflight=preflight,
        msg="Target database pre-flight checks passed. Ready to migrate." if preflight.ok else None,
        err=preflight.error if not preflight.ok else None,
        form_host=target.host,
        form_port=str(target.port),
        form_dbname=target.dbname,
        form_user=target.user,
        form_sslmode=target.sslmode,
        status_code=status.HTTP_200_OK if preflight.ok else status.HTTP_400_BAD_REQUEST,
    )


@router.post("/database/migrate")
async def post_migrate_database(
    request: Request,
    host: str = Form(""),
    port: str = Form("5432"),
    dbname: str = Form(""),
    user: str = Form(""),
    password: str = Form(""),
    sslmode: str = Form("require"),
    confirm_maintenance: Optional[str] = Form(None),
    confirm_phrase: str = Form(""),
    current_user: User = Depends(require_permission("system.database")),
    current_session: UserSession = Depends(get_current_session),
):
    clean_ssl = (sslmode or "require").strip().lower()
    if clean_ssl not in VALID_SSL_MODES:
        clean_ssl = "require"

    if not _is_truthy_flag(confirm_maintenance) or (confirm_phrase or "").strip().upper() != "MIGRATE":
        return _render_database_settings_page(
            request,
            current_user=current_user,
            current_session=current_session,
            err="Please confirm temporary maintenance pause and type MIGRATE to proceed.",
            form_host=(host or "").strip(),
            form_port=(port or "5432").strip(),
            form_dbname=(dbname or "").strip(),
            form_user=(user or "").strip(),
            form_sslmode=clean_ssl,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    try:
        target = validate_target_db_config(
            host=host,
            port=port,
            dbname=dbname,
            user=user,
            password=password,
            sslmode=sslmode,
        )
        result = await asyncio.to_thread(migrate_to_target_database, target)
    except (DbMigrationValidationError, DbMigrationError) as exc:
        return _render_database_settings_page(
            request,
            current_user=current_user,
            current_session=current_session,
            err=sanitize_db_error(str(exc), password),
            form_host=(host or "").strip(),
            form_port=(port or "5432").strip(),
            form_dbname=(dbname or "").strip(),
            form_user=(user or "").strip(),
            form_sslmode=clean_ssl,
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    except Exception as exc:
        logger.exception("Unexpected error during live database migration")
        return _render_database_settings_page(
            request,
            current_user=current_user,
            current_session=current_session,
            err=sanitize_db_error(f"Database migration failed: {exc}", password),
            form_host=(host or "").strip(),
            form_port=(port or "5432").strip(),
            form_dbname=(dbname or "").strip(),
            form_user=(user or "").strip(),
            form_sslmode=clean_ssl,
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    return RedirectResponse(
        url=f"/tutor/settings/database?msg={quote(result.message)}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/database/snapshot")
async def post_download_database_snapshot(
    current_user: User = Depends(require_permission("system.backups")),
    current_session: UserSession = Depends(get_current_session),
):
    try:
        dump_path, filename = await asyncio.to_thread(create_active_db_snapshot)
    except DbMigrationError as exc:
        return RedirectResponse(
            url=f"/tutor/settings/database?err={quote(sanitize_db_error(str(exc)))}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    except Exception as exc:
        logger.exception("Unexpected error exporting active database snapshot")
        return RedirectResponse(
            url=f"/tutor/settings/database?err={quote(sanitize_db_error(f'Snapshot export failed: {exc}'))}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    return build_safe_attachment_response(
        dump_path,
        filename,
        media_type="application/octet-stream",
        force_download=True,
        background=BackgroundTask(_safe_unlink_file, dump_path),
    )


@router.post("/database/rollback-local")
async def post_rollback_to_local_database(
    request: Request,
    confirm_rollback_maintenance: Optional[str] = Form(None),
    confirm_rollback_phrase: str = Form(""),
    local_host: str = Form(""),
    local_port: str = Form("5432"),
    local_dbname: str = Form(""),
    local_user: str = Form(""),
    local_password: str = Form(""),
    local_sslmode: str = Form("disable"),
    current_user: User = Depends(require_permission("system.database")),
    current_session: UserSession = Depends(get_current_session),
):
    if not _is_truthy_flag(confirm_rollback_maintenance) or (
        (confirm_rollback_phrase or "").strip().upper() != "ROLLBACK"
    ):
        return _render_database_settings_page(
            request,
            current_user=current_user,
            current_session=current_session,
            err="Please confirm temporary maintenance pause and type ROLLBACK to proceed.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    override_target = None
    try:
        local_info = get_local_rollback_status()
        if not local_info["can_use_env_credentials"] or (local_password or "").strip():
            override_target = validate_target_db_config(
                host=local_host or local_info["host"],
                port=local_port or str(local_info["port"]),
                dbname=local_dbname or local_info["dbname"],
                user=local_user or local_info["user"],
                password=local_password,
                sslmode=local_sslmode or "disable",
            )
        result = await asyncio.to_thread(rollback_to_local_database, override_target)
    except (DbMigrationValidationError, DbMigrationError) as exc:
        return _render_database_settings_page(
            request,
            current_user=current_user,
            current_session=current_session,
            err=sanitize_db_error(str(exc), local_password),
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    except Exception as exc:
        logger.exception("Unexpected error during rollback to local PostgreSQL")
        return _render_database_settings_page(
            request,
            current_user=current_user,
            current_session=current_session,
            err=sanitize_db_error(f"Local database rollback failed: {exc}", local_password),
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    return RedirectResponse(
        url=f"/tutor/settings/database?msg={quote(result.message)}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/system", response_class=HTMLResponse)
async def get_system_settings_page(
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("system.view")),
    current_session: UserSession = Depends(get_current_session),
):
    disk_stats = await asyncio.to_thread(collect_disk_and_uploads_stats)
    app_stats = collect_db_and_app_stats(db)
    analytics_thresholds = get_analytics_thresholds(db)
    from app.services.student_preview_service import (
        get_command_palette_max_results,
        get_preview_ttl_minutes,
    )

    workspace_ux_cfg = {
        "student_preview_ttl_minutes": get_preview_ttl_minutes(db),
        "command_palette_max_results": get_command_palette_max_results(db),
    }
    sessions = list_active_sessions_for_user(
        db,
        current_user.id,
        current_session_id=current_session.id,
    )
    new_recovery_codes, clear_codes_cookie = pop_flash_recovery_codes(request)
    resp = templates.TemplateResponse(
        request=request,
        name="tutor/settings/system.html",
        context={
            "disk_stats": disk_stats,
            "app_stats": app_stats,
            "analytics_thresholds": analytics_thresholds,
            "workspace_ux_cfg": workspace_ux_cfg,
            "sessions": sessions,
            "two_factor": get_two_factor_context(current_user, new_recovery_codes=new_recovery_codes),
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )
    if clear_codes_cookie:
        clear_flash_recovery_codes(resp)
    return resp


@router.post("/system/maintenance")
def post_toggle_maintenance_mode(
    enabled: Optional[str] = Form(None),
    message: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("system.maintenance")),
):
    is_enabled = _is_truthy_flag(enabled)
    set_maintenance_state(db, enabled=is_enabled, message=message)
    status_msg = "Maintenance Mode enabled." if is_enabled else "Maintenance Mode disabled."
    return RedirectResponse(
        url=f"/tutor/settings/system?msg={quote(status_msg)}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/system/analytics")
def post_save_analytics_thresholds(
    weak_threshold: float = Form(60.0),
    mastered_threshold: float = Form(80.0),
    drop_threshold: float = Form(10.0),
    cache_ttl_seconds: int = Form(120),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("analytics.configure")),
):
    try:
        update_analytics_thresholds(
            db,
            weak_threshold=weak_threshold,
            mastered_threshold=mastered_threshold,
            drop_threshold=drop_threshold,
            cache_ttl_seconds=cache_ttl_seconds,
        )
    except ValueError as exc:
        return RedirectResponse(
            url=f"/tutor/settings/system?err={quote(str(exc), safe='')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    return RedirectResponse(
        url=f"/tutor/settings/system?msg={quote('Analytics thresholds updated.', safe='')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/system/workspace-ux")
def post_save_workspace_ux_settings(
    student_preview_ttl_minutes: int = Form(30),
    command_palette_max_results: int = Form(6),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("system.maintenance")),
):
    from app.services.student_preview_service import update_workspace_ux_settings

    update_workspace_ux_settings(
        db,
        preview_ttl_minutes=student_preview_ttl_minutes,
        palette_max_results=command_palette_max_results,
    )
    return RedirectResponse(
        url=f"/tutor/settings/system?msg={quote('Preview and Command Palette settings saved.', safe='')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/system/sessions/revoke-others")
def post_tutor_revoke_other_sessions(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    revoked_count = revoke_other_user_sessions(
        db,
        user_id=current_user.id,
        keep_session_id=current_session.id,
    )
    return RedirectResponse(
        url=f"/tutor/settings/system?msg={quote(f'Signed out {revoked_count} other device(s).')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/system/sessions/{session_id}/revoke")
def post_tutor_revoke_session(
    session_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    if session_id == current_session.id:
        return RedirectResponse(
            url=f"/tutor/settings/system?err={quote('Use Sign Out to end your current session.')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    ok = revoke_session_by_id(db, session_id=session_id, user_id=current_user.id)
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    return RedirectResponse(
        url=f"/tutor/settings/system?msg={quote('Session revoked.')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/system/2fa/setup")
def post_tutor_2fa_setup(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return handle_2fa_setup_redirect(db, current_user, "/tutor/settings/system")


@router.post("/system/2fa/cancel")
def post_tutor_2fa_cancel(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return handle_2fa_cancel_redirect(db, current_user, "/tutor/settings/system")


@router.post("/system/2fa/enable")
def post_tutor_2fa_enable(
    code: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return handle_2fa_enable_redirect(db, current_user, code, "/tutor/settings/system")


@router.post("/system/2fa/recovery-codes")
def post_tutor_2fa_regenerate_codes(
    code: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return handle_2fa_regenerate_redirect(db, current_user, code, "/tutor/settings/system")


@router.post("/system/2fa/disable")
def post_tutor_2fa_disable(
    code: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return handle_2fa_disable_redirect(db, current_user, code, "/tutor/settings/system")


@router.get("/appearance", response_class=HTMLResponse)
def get_tutor_appearance_settings(
    request: Request,
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    return templates.TemplateResponse(
        request=request,
        name="tutor/settings/appearance.html",
        context={
            "current_user": current_user,
            "current_session": current_session,
            **get_appearance_customizer_context(current_user),
        },
    )


@router.get("/telegram", response_class=HTMLResponse)
def get_tutor_telegram_settings(
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    from app.services.telegram_service import (
        get_pending_telegram_deep_link,
        resolve_telegram_bot_token,
    )

    return templates.TemplateResponse(
        request=request,
        name="tutor/settings/telegram.html",
        context={
            "tg_bot_configured": bool(resolve_telegram_bot_token(db)),
            "pending_tg_link": get_pending_telegram_deep_link(db, current_user),
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/telegram/connect")
def post_tutor_telegram_connect(
    request: Request,
    next_url: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from app.services.telegram_service import (
        TelegramBotConfigError,
        ensure_telegram_webhook_for_request,
        generate_student_telegram_link,
    )

    fallback = resolve_safe_prefixed_redirect(next_url, "/tutor/", "/tutor/settings/telegram")
    try:
        ensure_telegram_webhook_for_request(db, request)
        deep_link = generate_student_telegram_link(db, current_user)
    except TelegramBotConfigError as exc:
        return RedirectResponse(
            url=f"{fallback}?err={quote(str(exc), safe='')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    return RedirectResponse(url=deep_link, status_code=status.HTTP_303_SEE_OTHER)


@router.post("/telegram/preferences")
def post_tutor_telegram_preferences(
    tg_notify_billing: Optional[str] = Form(None),
    tg_notify_academic: Optional[str] = Form(None),
    tg_notify_messages: Optional[str] = Form(None),
    next_url: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from app.services.telegram_service import update_student_telegram_preferences

    update_student_telegram_preferences(
        db,
        current_user,
        notify_billing=tg_notify_billing in ("1", "true", "on", "yes"),
        notify_academic=(
            bool(current_user.tg_notify_academic)
            if tg_notify_academic is None
            else (tg_notify_academic in ("1", "true", "on", "yes"))
        ),
        notify_messages=tg_notify_messages in ("1", "true", "on", "yes"),
    )
    fallback = resolve_safe_prefixed_redirect(next_url, "/tutor/", "/tutor/settings/telegram")
    return RedirectResponse(
        url=f"{fallback}?msg={quote('Telegram notification preferences saved.', safe='')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/telegram/test")
def post_tutor_telegram_test(
    next_url: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from app.services.telegram_service import send_test_student_telegram

    ok, feedback = send_test_student_telegram(db, current_user)
    fallback = resolve_safe_prefixed_redirect(next_url, "/tutor/", "/tutor/settings/telegram")
    param = "msg" if ok else "err"
    return RedirectResponse(
        url=f"{fallback}?{param}={quote(feedback, safe='')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/telegram/disconnect")
def post_tutor_telegram_disconnect(
    next_url: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from app.services.telegram_service import disconnect_student_telegram

    disconnect_student_telegram(db, current_user)
    fallback = resolve_safe_prefixed_redirect(next_url, "/tutor/", "/tutor/settings/telegram")
    return RedirectResponse(
        url=f"{fallback}?msg={quote('Telegram bot disconnected.', safe='')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/telegram/sync-webhook")
def post_tutor_telegram_sync_webhook(
    request: Request,
    next_url: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("integrations.configure")),
):
    from app.services.telegram_service import ensure_telegram_webhook_for_request

    fallback = resolve_safe_prefixed_redirect(next_url, "/tutor/", "/tutor/settings/telegram")
    ok = ensure_telegram_webhook_for_request(db, request, force=True)
    if ok:
        return RedirectResponse(
            url=f"{fallback}?msg={quote('Telegram webhook registered successfully.', safe='')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    return RedirectResponse(
        url=f"{fallback}?err={quote('Could not register Telegram webhook. Ensure your site uses HTTPS and a valid bot token.', safe='')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/ai-support", response_class=HTMLResponse)
def get_ai_support_settings_page(
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("ai_support.view")),
    current_session: UserSession = Depends(get_current_session),
):
    ai_settings = get_ai_support_settings(db)
    return templates.TemplateResponse(
        request=request,
        name="tutor/settings/ai_support.html",
        context={
            "ai_settings": ai_settings,
            "ai_modes": AI_SUPPORT_MODES,
            "default_gemini_model": DEFAULT_GEMINI_MODEL,
            "default_groq_model": DEFAULT_GROQ_MODEL,
            "default_system_prompt": DEFAULT_SYSTEM_PROMPT,
            "has_gemini_key": bool(ai_settings.gemini_api_key_encrypted),
            "has_groq_key": bool(ai_settings.groq_api_key_encrypted),
            "msg": msg,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/ai-support")
def post_save_ai_support_settings(
    mode: str = Form("disabled"),
    gemini_api_key: Optional[str] = Form(None),
    clear_gemini_key: Optional[str] = Form(None),
    gemini_model: Optional[str] = Form(DEFAULT_GEMINI_MODEL),
    groq_api_key: Optional[str] = Form(None),
    clear_groq_key: Optional[str] = Form(None),
    groq_model: Optional[str] = Form(DEFAULT_GROQ_MODEL),
    system_prompt: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("ai_support.configure")),
):
    try:
        update_ai_support_settings(
            db,
            mode=mode,
            gemini_api_key=gemini_api_key,
            clear_gemini_key=_is_truthy_flag(clear_gemini_key),
            gemini_model=gemini_model,
            groq_api_key=groq_api_key,
            clear_groq_key=_is_truthy_flag(clear_groq_key),
            groq_model=groq_model,
            system_prompt=system_prompt,
        )
    except AiSupportValidationError as exc:
        return RedirectResponse(
            url=f"/tutor/settings/ai-support?err={quote(str(exc), safe='')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    return RedirectResponse(
        url=f"/tutor/settings/ai-support?msg={quote('AI Support Assistant settings saved.', safe='')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )

import logging
from typing import Optional
from urllib.parse import quote
from fastapi import APIRouter, Depends, Form, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import (
    get_current_session,
    get_current_user,
    require_tutor,
    verify_csrf_token,
)
from app.core.templates import templates
from app.models.session import UserSession
from app.models.user import User
from app.services.captcha_service import (
    CaptchaValidationError,
    get_captcha_settings,
    update_captcha_settings,
)
from app.services.telegram_backup_service import (
    TelegramBackupValidationError,
    create_and_deliver_manual_backup,
    get_or_create_telegram_settings,
    sanitize_telegram_error,
    test_saved_telegram_connection,
    update_telegram_settings,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/tutor/settings",
    tags=["tutor_settings"],
    dependencies=[Depends(require_tutor), Depends(verify_csrf_token)],
)


@router.get("", include_in_schema=False)
@router.get("/")
def get_tutor_settings_index():
    return RedirectResponse(
        url="/tutor/settings/backup",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/backup", response_class=HTMLResponse)
def get_telegram_backup_settings(
    request: Request,
    msg: Optional[str] = None,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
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

    return RedirectResponse(
        url=f"/tutor/settings/backup?msg={quote('Telegram backup settings saved.')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/backup/test")
def post_test_telegram_connection(db: Session = Depends(get_db)):
    ok, message = test_saved_telegram_connection(db)
    param = "msg" if ok else "err"
    return RedirectResponse(
        url=f"/tutor/settings/backup?{param}={quote(message)}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/backup/run-now")
def post_run_telegram_backup_now(db: Session = Depends(get_db)):
    try:
        res = create_and_deliver_manual_backup(db)
    except Exception as exc:
        err_msg = sanitize_telegram_error(f"Backup failed: {exc}", None)
        logger.warning("Manual Telegram backup failed: %s", err_msg)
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
    current_user: User = Depends(get_current_user),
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

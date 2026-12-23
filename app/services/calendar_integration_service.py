import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time as pytime
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx
from fastapi import Request
from sqlalchemy import and_, delete, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.core.config import settings
from app.core.timezone import now_utc, to_local, to_utc
from app.models.calendar_integration import (
    CalendarIntegrationSettings,
    CalendarMeetingSyncLink,
    CalendarProvider,
    CalendarSyncDirection,
    ExternalCalendarEvent,
)
from app.models.meeting import MeetingStatus, TutorMeeting
from app.models.user import User, UserRole
from app.services.google_calendar_client import (
    GoogleCalendarError,
    build_google_oauth_authorize_url,
    exchange_google_auth_code,
    fetch_google_events,
    get_primary_calendar_info,
    list_google_calendars,
    parse_google_event_times,
    refresh_google_access_token,
    upsert_google_event,
)
from app.services.notion_calendar_client import (
    NotionCalendarError,
    NotionCalendarValidationError,
    ensure_notion_database_columns,
    extract_notion_page_fields,
    get_notion_database,
    list_notion_databases,
    normalize_notion_database_id,
    query_notion_events,
    resolve_database_property_map,
    test_notion_token,
    upsert_notion_page,
)
from app.services.telegram_backup_service import (
    decrypt_secret,
    encrypt_secret,
    mask_bot_token as mask_secret,
)

logger = logging.getLogger(__name__)

_CALENDAR_SYNC_ADVISORY_LOCK_ID = 88421002
_VALID_DIRECTIONS = {d.value for d in CalendarSyncDirection}
_SYNC_WINDOW_PAST_DAYS = 30
_SYNC_WINDOW_FUTURE_DAYS = 90
_OAUTH_STATE_MAX_AGE_SECONDS = 900  # 15 minutes
OAUTH_STATE_COOKIE_NAME = "vt_gcal_oauth_state"

_SECRET_PATTERN_RE = re.compile(
    r"(ya29\.[0-9A-Za-z\-_.]+|1//[0-9A-Za-z\-_.]+|secret_[0-9A-Za-z]+|ntn_[0-9A-Za-z]+|GOCSPX-[0-9A-Za-z\-_]+)"
)


class CalendarIntegrationError(Exception):
    """Base error for calendar integration operations."""


class CalendarIntegrationValidationError(ValueError):
    """Raised when calendar integration settings are invalid."""


def sanitize_integration_error(message: object, *known_secrets: Optional[str]) -> str:
    """Redact OAuth secrets, refresh/access tokens, and Notion keys from strings."""
    cleaned = _SECRET_PATTERN_RE.sub("[REDACTED]", str(message or ""))
    for sec in known_secrets:
        if sec and sec.strip():
            cleaned = cleaned.replace(sec.strip(), "[REDACTED]")
    return cleaned[:480]


def _parse_iso_utc(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return to_utc(dt)
    except Exception:
        return None


def _validate_public_base_url(raw: Optional[str]) -> Optional[str]:
    clean = (raw or "").strip().rstrip("/")
    if not clean:
        return None
    parsed = urlparse(clean)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise CalendarIntegrationValidationError(
            "Public Base URL must start with http:// or https://."
        )
    return clean


def get_calendar_settings(
    db: Session,
    tutor_id: uuid.UUID,
) -> Optional[CalendarIntegrationSettings]:
    return db.execute(
        select(CalendarIntegrationSettings).where(
            CalendarIntegrationSettings.tutor_id == tutor_id
        )
    ).scalar_one_or_none()


def get_or_create_calendar_settings(
    db: Session,
    tutor_id: uuid.UUID,
) -> CalendarIntegrationSettings:
    rec = get_calendar_settings(db, tutor_id)
    if rec is not None:
        return rec

    rec = CalendarIntegrationSettings(tutor_id=tutor_id)
    db.add(rec)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = get_calendar_settings(db, tutor_id)
        if existing is not None:
            return existing
        raise
    db.refresh(rec)
    return rec


def is_google_configured(rec: Optional[CalendarIntegrationSettings]) -> bool:
    return bool(
        rec
        and rec.google_client_id
        and rec.google_client_secret_encrypted
    )


def is_google_connected(rec: Optional[CalendarIntegrationSettings]) -> bool:
    return bool(
        is_google_configured(rec)
        and (rec.google_refresh_token_encrypted or rec.google_access_token_encrypted)  # type: ignore[union-attr]
    )


def is_notion_connected(rec: Optional[CalendarIntegrationSettings]) -> bool:
    return bool(
        rec
        and rec.notion_token_encrypted
        and rec.notion_database_id
    )


def update_calendar_settings(
    db: Session,
    tutor_id: uuid.UUID,
    *,
    auto_sync_enabled: bool,
    background_sync_enabled: bool,
    sync_interval_minutes: int,
    respect_external_busy: bool,
    include_private_notes: bool,
    public_base_url: Optional[str],
    google_enabled: bool,
    google_sync_direction: str,
    google_client_id: Optional[str],
    google_client_secret: Optional[str],
    clear_google_client_secret: bool = False,
    google_refresh_token: Optional[str] = None,
    clear_google_refresh_token: bool = False,
    google_calendar_id: Optional[str] = None,
    google_invite_students: bool = False,
    google_delete_on_cancel: bool = True,
    notion_enabled: bool = False,
    notion_sync_direction: str = "two_way",
    notion_token: Optional[str] = None,
    clear_notion_token: bool = False,
    notion_database_id: Optional[str] = None,
    notion_title_prop: Optional[str] = "Name",
    notion_date_prop: Optional[str] = "Date",
    notion_status_prop: Optional[str] = "Status",
    notion_type_prop: Optional[str] = "Type",
    notion_student_prop: Optional[str] = "Student",
    notion_url_prop: Optional[str] = "Meeting Link",
    notion_location_prop: Optional[str] = "Location",
    notion_archive_on_cancel: bool = False,
) -> CalendarIntegrationSettings:
    """Validate and save Google Calendar and Notion integration settings for a tutor."""
    clean_g_dir = (google_sync_direction or "two_way").strip().lower()
    if clean_g_dir not in _VALID_DIRECTIONS:
        raise CalendarIntegrationValidationError(
            "Google Calendar sync direction must be 'push', 'pull', or 'two_way'."
        )

    clean_n_dir = (notion_sync_direction or "two_way").strip().lower()
    if clean_n_dir not in _VALID_DIRECTIONS:
        raise CalendarIntegrationValidationError(
            "Notion sync direction must be 'push', 'pull', or 'two_way'."
        )

    try:
        interval = int(sync_interval_minutes)
    except (TypeError, ValueError):
        raise CalendarIntegrationValidationError(
            "Sync interval must be between 5 and 1440 minutes."
        )
    if not (5 <= interval <= 1440):
        raise CalendarIntegrationValidationError(
            "Sync interval must be between 5 and 1440 minutes."
        )

    clean_base_url = _validate_public_base_url(public_base_url)

    try:
        normalized_db_id = normalize_notion_database_id(notion_database_id)
    except NotionCalendarValidationError as exc:
        raise CalendarIntegrationValidationError(str(exc)) from exc

    clean_title_prop = (notion_title_prop or "").strip() or "Name"
    clean_date_prop = (notion_date_prop or "").strip() or "Date"

    rec = get_or_create_calendar_settings(db, tutor_id)

    rec.auto_sync_enabled = bool(auto_sync_enabled)
    rec.background_sync_enabled = bool(background_sync_enabled)
    rec.sync_interval_minutes = interval
    rec.respect_external_busy = bool(respect_external_busy)
    rec.include_private_notes = bool(include_private_notes)
    rec.public_base_url = clean_base_url

    if rec.background_sync_enabled:
        rec.next_sync_at = now_utc() + timedelta(minutes=interval)
    else:
        rec.next_sync_at = None

    # Google settings
    rec.google_enabled = bool(google_enabled)
    rec.google_sync_direction = clean_g_dir
    rec.google_client_id = (google_client_id or "").strip() or None

    if clear_google_client_secret:
        rec.google_client_secret_encrypted = None
        rec.google_client_secret_mask = None
    elif google_client_secret is not None and google_client_secret.strip():
        clean_sec = google_client_secret.strip()
        rec.google_client_secret_encrypted = encrypt_secret(clean_sec)
        rec.google_client_secret_mask = mask_secret(clean_sec)

    if clear_google_refresh_token:
        rec.google_refresh_token_encrypted = None
        rec.google_refresh_token_mask = None
        rec.google_access_token_encrypted = None
        rec.google_token_expires_at = None
        rec.google_account_email = None
    elif google_refresh_token is not None and google_refresh_token.strip():
        clean_rt = google_refresh_token.strip()
        rec.google_refresh_token_encrypted = encrypt_secret(clean_rt)
        rec.google_refresh_token_mask = mask_secret(clean_rt)
        rec.google_access_token_encrypted = None
        rec.google_token_expires_at = None

    clean_cal_id = (google_calendar_id or "").strip() or "primary"
    if clean_cal_id != rec.google_calendar_id:
        rec.google_calendar_name = None
    rec.google_calendar_id = clean_cal_id
    rec.google_invite_students = bool(google_invite_students)
    rec.google_delete_on_cancel = bool(google_delete_on_cancel)

    # Notion settings
    rec.notion_enabled = bool(notion_enabled)
    rec.notion_sync_direction = clean_n_dir

    if clear_notion_token:
        rec.notion_token_encrypted = None
        rec.notion_token_mask = None
        rec.notion_workspace_name = None
    elif notion_token is not None and notion_token.strip():
        clean_nt = notion_token.strip()
        rec.notion_token_encrypted = encrypt_secret(clean_nt)
        rec.notion_token_mask = mask_secret(clean_nt)

    if normalized_db_id != rec.notion_database_id:
        rec.notion_database_name = None
    rec.notion_database_id = normalized_db_id
    rec.notion_title_prop = clean_title_prop
    rec.notion_date_prop = clean_date_prop
    rec.notion_status_prop = (notion_status_prop or "").strip() or None
    rec.notion_type_prop = (notion_type_prop or "").strip() or None
    rec.notion_student_prop = (notion_student_prop or "").strip() or None
    rec.notion_url_prop = (notion_url_prop or "").strip() or None
    rec.notion_location_prop = (notion_location_prop or "").strip() or None
    rec.notion_archive_on_cancel = bool(notion_archive_on_cancel)

    rec.updated_at = now_utc()
    db.commit()
    db.refresh(rec)
    return rec


def create_google_oauth_state(tutor_id: uuid.UUID, session_id: uuid.UUID) -> str:
    """Create a short-lived HMAC-signed OAuth state token bound to tutor & session."""
    payload = {
        "tid": str(tutor_id),
        "sid": str(session_id),
        "nonce": secrets.token_urlsafe(16),
        "exp": int(pytime.time()) + _OAUTH_STATE_MAX_AGE_SECONDS,
    }
    raw_b64 = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    sig = hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        f"valhalla-gcal-oauth:{raw_b64}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{raw_b64}.{sig}"


def verify_google_oauth_state(
    state: Optional[str],
    cookie_state: Optional[str],
    *,
    tutor_id: uuid.UUID,
    session_id: uuid.UUID,
) -> bool:
    """Verify OAuth callback state against signed payload and HttpOnly cookie."""
    if not state or not cookie_state or not hmac.compare_digest(state, cookie_state):
        return False
    parts = state.split(".", 1)
    if len(parts) != 2:
        return False
    raw_b64, sig = parts
    expected_sig = hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        f"valhalla-gcal-oauth:{raw_b64}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        return False
    try:
        payload = json.loads(base64.urlsafe_b64decode(raw_b64.encode("ascii")).decode("utf-8"))
    except Exception:
        return False
    if not isinstance(payload, dict):
        return False
    if payload.get("tid") != str(tutor_id) or payload.get("sid") != str(session_id):
        return False
    try:
        exp = int(payload.get("exp", 0))
    except (TypeError, ValueError):
        return False
    return exp >= int(pytime.time())


def resolve_oauth_redirect_uri(
    request: Request,
    rec: Optional[CalendarIntegrationSettings] = None,
) -> str:
    """Compute the Google OAuth callback URL for display and authorization requests."""
    callback_path = "/tutor/settings/calendar/google/callback"
    if rec and rec.public_base_url:
        return f"{rec.public_base_url.rstrip('/')}{callback_path}"

    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "http").split(",")[0].strip().lower()
    if proto not in ("http", "https"):
        proto = request.url.scheme or "http"
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc or "").split(",")[0].strip()
    if host:
        return f"{proto}://{host}{callback_path}"
    return str(request.base_url).rstrip("/") + callback_path


def build_google_connect_redirect(
    request: Request,
    db: Session,
    *,
    tutor_id: uuid.UUID,
    session_id: uuid.UUID,
) -> Tuple[str, str]:
    """Validate saved Google OAuth app credentials and return (authorize_url, signed_state)."""
    rec = get_or_create_calendar_settings(db, tutor_id)
    if not rec.google_client_id or not rec.google_client_secret_encrypted:
        raise CalendarIntegrationValidationError(
            "Save your Google OAuth Client ID and Client Secret before connecting."
        )
    redirect_uri = resolve_oauth_redirect_uri(request, rec)
    state = create_google_oauth_state(tutor_id, session_id)
    auth_url = build_google_oauth_authorize_url(
        client_id=rec.google_client_id,
        redirect_uri=redirect_uri,
        state=state,
    )
    return auth_url, state


def complete_google_oauth_callback(
    request: Request,
    db: Session,
    *,
    tutor_id: uuid.UUID,
    code: str,
    client: Optional[httpx.Client] = None,
) -> CalendarIntegrationSettings:
    """Exchange OAuth callback code for tokens and persist encrypted Google credentials."""
    rec = get_or_create_calendar_settings(db, tutor_id)
    if not rec.google_client_id or not rec.google_client_secret_encrypted:
        raise CalendarIntegrationError("Google OAuth Client ID and Secret are not configured.")

    client_secret = decrypt_secret(rec.google_client_secret_encrypted)
    redirect_uri = resolve_oauth_redirect_uri(request, rec)

    token_data = exchange_google_auth_code(
        client_id=rec.google_client_id,
        client_secret=client_secret,
        code=code,
        redirect_uri=redirect_uri,
        client=client,
    )

    access_token = str(token_data["access_token"])
    rec.google_access_token_encrypted = encrypt_secret(access_token)
    refresh_token = token_data.get("refresh_token")
    if refresh_token:
        clean_rt = str(refresh_token).strip()
        rec.google_refresh_token_encrypted = encrypt_secret(clean_rt)
        rec.google_refresh_token_mask = mask_secret(clean_rt)

    expires_in = int(token_data.get("expires_in") or 3600)
    rec.google_token_expires_at = now_utc() + timedelta(seconds=max(60, expires_in - 60))

    try:
        primary_info = get_primary_calendar_info(access_token=access_token, client=client)
        if primary_info.get("id"):
            rec.google_account_email = str(primary_info["id"])[:320]
        if rec.google_calendar_id == "primary" and primary_info.get("summary"):
            rec.google_calendar_name = str(primary_info["summary"])[:255]
    except Exception:
        pass

    rec.google_enabled = True
    rec.google_last_sync_at = now_utc()
    rec.google_last_sync_success = True
    rec.google_last_sync_message = "Connected Google Calendar account."
    rec.updated_at = now_utc()
    db.commit()
    db.refresh(rec)
    return rec


def disconnect_google_calendar(db: Session, tutor_id: uuid.UUID) -> CalendarIntegrationSettings:
    """Revoke/clear stored Google OAuth tokens and remove cached Google external events."""
    rec = get_or_create_calendar_settings(db, tutor_id)
    rec.google_enabled = False
    rec.google_access_token_encrypted = None
    rec.google_refresh_token_encrypted = None
    rec.google_refresh_token_mask = None
    rec.google_token_expires_at = None
    rec.google_account_email = None
    rec.google_calendar_name = None
    rec.google_last_sync_message = "Disconnected Google Calendar account."
    rec.updated_at = now_utc()

    db.execute(
        delete(ExternalCalendarEvent).where(
            ExternalCalendarEvent.tutor_id == tutor_id,
            ExternalCalendarEvent.provider == CalendarProvider.GOOGLE.value,
        )
    )
    db.commit()
    db.refresh(rec)
    return rec


def _get_valid_google_access_token(
    db: Session,
    rec: CalendarIntegrationSettings,
    *,
    force_refresh: bool = False,
    client: Optional[httpx.Client] = None,
) -> str:
    if not rec.google_client_id or not rec.google_client_secret_encrypted:
        raise CalendarIntegrationError("Google OAuth Client ID and Client Secret are required.")

    client_secret = decrypt_secret(rec.google_client_secret_encrypted)
    refresh_tok = (
        decrypt_secret(rec.google_refresh_token_encrypted)
        if rec.google_refresh_token_encrypted
        else None
    )

    now = now_utc()
    if (
        not force_refresh
        and rec.google_access_token_encrypted
        and rec.google_token_expires_at is not None
        and to_utc(rec.google_token_expires_at) > now + timedelta(seconds=60)
    ):
        return decrypt_secret(rec.google_access_token_encrypted)

    if not refresh_tok:
        if not force_refresh and rec.google_access_token_encrypted:
            return decrypt_secret(rec.google_access_token_encrypted)
        raise CalendarIntegrationError(
            "Google Calendar is not connected. Click 'Connect Google Account' first."
        )

    refreshed = refresh_google_access_token(
        client_id=rec.google_client_id,
        client_secret=client_secret,
        refresh_token=refresh_tok,
        client=client,
    )
    access_token = str(refreshed["access_token"])
    rec.google_access_token_encrypted = encrypt_secret(access_token)
    expires_in = int(refreshed.get("expires_in") or 3600)
    rec.google_token_expires_at = now_utc() + timedelta(seconds=max(60, expires_in - 60))
    rec.updated_at = now_utc()
    db.commit()
    return access_token


def list_google_calendars_for_tutor(
    db: Session,
    tutor_id: uuid.UUID,
    *,
    client: Optional[httpx.Client] = None,
) -> List[Dict[str, Any]]:
    rec = get_calendar_settings(db, tutor_id)
    if not is_google_connected(rec):
        return []
    assert rec is not None
    access_token = _get_valid_google_access_token(db, rec, client=client)
    try:
        return list_google_calendars(access_token=access_token, client=client)
    except GoogleCalendarError as exc:
        if "401" in str(exc) and rec.google_refresh_token_encrypted:
            access_token = _get_valid_google_access_token(
                db, rec, force_refresh=True, client=client
            )
            return list_google_calendars(access_token=access_token, client=client)
        raise


def test_google_connection(
    db: Session,
    tutor_id: uuid.UUID,
    *,
    client: Optional[httpx.Client] = None,
) -> Tuple[bool, str, List[Dict[str, Any]]]:
    rec = get_or_create_calendar_settings(db, tutor_id)
    secrets_to_redact: List[Optional[str]] = []
    try:
        if rec.google_client_secret_encrypted:
            secrets_to_redact.append(decrypt_secret(rec.google_client_secret_encrypted))
        if rec.google_refresh_token_encrypted:
            secrets_to_redact.append(decrypt_secret(rec.google_refresh_token_encrypted))
        if rec.google_access_token_encrypted:
            secrets_to_redact.append(decrypt_secret(rec.google_access_token_encrypted))

        access_token = _get_valid_google_access_token(db, rec, client=client)
        secrets_to_redact.append(access_token)
        primary = get_primary_calendar_info(access_token=access_token, client=client)
        calendars = list_google_calendars(access_token=access_token, client=client)

        if primary.get("id"):
            rec.google_account_email = str(primary["id"])[:320]
        selected_match = next(
            (c for c in calendars if c["id"] == rec.google_calendar_id),
            None,
        )
        if selected_match:
            rec.google_calendar_name = selected_match["summary"][:255]
        elif rec.google_calendar_id == "primary" and primary.get("summary"):
            rec.google_calendar_name = str(primary["summary"])[:255]

        msg = (
            f"Connected to Google Calendar ({rec.google_account_email or 'primary'}). "
            f"Found {len(calendars)} calendar(s)."
        )
        rec.google_last_sync_at = now_utc()
        rec.google_last_sync_success = True
        rec.google_last_sync_message = msg[:500]
        rec.updated_at = now_utc()
        db.commit()
        return True, msg, calendars
    except Exception as exc:
        err = sanitize_integration_error(str(exc), *secrets_to_redact)
        rec.google_last_sync_at = now_utc()
        rec.google_last_sync_success = False
        rec.google_last_sync_message = err[:500]
        rec.updated_at = now_utc()
        db.commit()
        return False, err, []


def list_notion_databases_for_tutor(
    db: Session,
    tutor_id: uuid.UUID,
    *,
    client: Optional[httpx.Client] = None,
) -> List[Dict[str, Any]]:
    rec = get_calendar_settings(db, tutor_id)
    if not rec or not rec.notion_token_encrypted:
        return []
    token = decrypt_secret(rec.notion_token_encrypted)
    return list_notion_databases(token=token, client=client)


def test_notion_connection(
    db: Session,
    tutor_id: uuid.UUID,
    *,
    client: Optional[httpx.Client] = None,
) -> Tuple[bool, str, List[Dict[str, Any]]]:
    rec = get_or_create_calendar_settings(db, tutor_id)
    token: Optional[str] = None
    try:
        if not rec.notion_token_encrypted:
            raise CalendarIntegrationError("Notion integration token is required.")
        token = decrypt_secret(rec.notion_token_encrypted)
        info = test_notion_token(token=token, client=client)
        rec.notion_workspace_name = str(info.get("workspace_name") or "Notion Workspace")[:255]
        databases = list_notion_databases(token=token, client=client)

        if rec.notion_database_id:
            db_obj = get_notion_database(
                token=token, database_id=rec.notion_database_id, client=client
            )
            title_items = db_obj.get("title") if isinstance(db_obj.get("title"), list) else []
            db_title = "".join(
                str(t.get("plain_text") or "")
                for t in title_items
                if isinstance(t, dict)
            ).strip()
            if db_title:
                rec.notion_database_name = db_title[:255]

            resolve_database_property_map(
                db_obj,
                title_prop=rec.notion_title_prop,
                date_prop=rec.notion_date_prop,
                status_prop=rec.notion_status_prop,
                type_prop=rec.notion_type_prop,
                student_prop=rec.notion_student_prop,
                url_prop=rec.notion_url_prop,
                location_prop=rec.notion_location_prop,
            )
            msg = (
                f"Connected to Notion ({rec.notion_workspace_name}). "
                f"Database '{rec.notion_database_name or rec.notion_database_id}' verified."
            )
        else:
            msg = (
                f"Connected to Notion ({rec.notion_workspace_name}). "
                f"Found {len(databases)} shared database(s) — select one to finish setup."
            )

        rec.notion_last_sync_at = now_utc()
        rec.notion_last_sync_success = True
        rec.notion_last_sync_message = msg[:500]
        rec.updated_at = now_utc()
        db.commit()
        return True, msg, databases
    except Exception as exc:
        err = sanitize_integration_error(str(exc), token)
        rec.notion_last_sync_at = now_utc()
        rec.notion_last_sync_success = False
        rec.notion_last_sync_message = err[:500]
        rec.updated_at = now_utc()
        db.commit()
        return False, err, []


def setup_notion_database_columns(
    db: Session,
    tutor_id: uuid.UUID,
    *,
    client: Optional[httpx.Client] = None,
) -> Tuple[bool, str]:
    rec = get_or_create_calendar_settings(db, tutor_id)
    token: Optional[str] = None
    try:
        if not rec.notion_token_encrypted:
            raise CalendarIntegrationError("Save your Notion integration token first.")
        if not rec.notion_database_id:
            raise CalendarIntegrationError("Save your Notion database ID before setting up columns.")
        token = decrypt_secret(rec.notion_token_encrypted)
        updated_db, added = ensure_notion_database_columns(
            token=token,
            database_id=rec.notion_database_id,
            date_prop=rec.notion_date_prop,
            status_prop=rec.notion_status_prop,
            type_prop=rec.notion_type_prop,
            student_prop=rec.notion_student_prop,
            url_prop=rec.notion_url_prop,
            location_prop=rec.notion_location_prop,
            client=client,
        )
        props = updated_db.get("properties") if isinstance(updated_db.get("properties"), dict) else {}
        for col_name, meta in props.items():
            if isinstance(meta, dict) and meta.get("type") == "title":
                if rec.notion_title_prop not in props:
                    rec.notion_title_prop = col_name
                break

        if added:
            msg = f"Added Notion database columns: {', '.join(added)}."
        else:
            msg = "All configured Notion database columns already exist."
        rec.notion_last_sync_at = now_utc()
        rec.notion_last_sync_success = True
        rec.notion_last_sync_message = msg[:500]
        rec.updated_at = now_utc()
        db.commit()
        return True, msg
    except Exception as exc:
        err = sanitize_integration_error(str(exc), token)
        rec.notion_last_sync_at = now_utc()
        rec.notion_last_sync_success = False
        rec.notion_last_sync_message = err[:500]
        rec.updated_at = now_utc()
        db.commit()
        return False, err


def _upsert_sync_link(
    db: Session,
    *,
    meeting: TutorMeeting,
    provider: str,
    external_id: str,
    container_id: Optional[str],
    external_url: Optional[str],
    remote_updated: Optional[str],
    sync_status: str = "SYNCED",
    last_error: Optional[str] = None,
) -> CalendarMeetingSyncLink:
    link = db.execute(
        select(CalendarMeetingSyncLink).where(
            CalendarMeetingSyncLink.meeting_id == meeting.id,
            CalendarMeetingSyncLink.provider == provider,
        )
    ).scalar_one_or_none()
    now = now_utc()
    if link is None:
        link = CalendarMeetingSyncLink(
            meeting_id=meeting.id,
            tutor_id=meeting.tutor_id,
            provider=provider,
            external_id=external_id,
            external_container_id=container_id,
            external_url=external_url,
            external_etag_or_updated=remote_updated,
            sync_status=sync_status,
            last_error=last_error,
            last_synced_at=now,
        )
        db.add(link)
    else:
        link.external_id = external_id
        link.external_container_id = container_id
        link.external_url = external_url
        link.external_etag_or_updated = remote_updated
        link.sync_status = sync_status
        link.last_error = last_error
        link.last_synced_at = now
        link.updated_at = now
    return link


def _record_link_error(
    db: Session,
    *,
    meeting: TutorMeeting,
    provider: str,
    err_msg: str,
) -> None:
    link = db.execute(
        select(CalendarMeetingSyncLink).where(
            CalendarMeetingSyncLink.meeting_id == meeting.id,
            CalendarMeetingSyncLink.provider == provider,
        )
    ).scalar_one_or_none()
    if link is not None:
        link.sync_status = "ERROR"
        link.last_error = err_msg[:500]
        link.updated_at = now_utc()


def _push_single_meeting_to_google(
    db: Session,
    *,
    rec: CalendarIntegrationSettings,
    tutor: User,
    meeting: TutorMeeting,
    client: Optional[httpx.Client] = None,
) -> Optional[str]:
    access_token = _get_valid_google_access_token(db, rec, client=client)
    existing_link = db.execute(
        select(CalendarMeetingSyncLink).where(
            CalendarMeetingSyncLink.meeting_id == meeting.id,
            CalendarMeetingSyncLink.provider == CalendarProvider.GOOGLE.value,
        )
    ).scalar_one_or_none()
    existing_event_id = (
        existing_link.external_id
        if existing_link and existing_link.external_container_id == rec.google_calendar_id
        else None
    )

    try:
        res = upsert_google_event(
            access_token=access_token,
            calendar_id=rec.google_calendar_id,
            meeting=meeting,
            existing_event_id=existing_event_id,
            tz_name=tutor.timezone,
            invite_students=rec.google_invite_students,
            include_private_notes=rec.include_private_notes,
            delete_on_cancel=rec.google_delete_on_cancel,
            client=client,
        )
    except GoogleCalendarError as exc:
        if "401" in str(exc) and rec.google_refresh_token_encrypted:
            access_token = _get_valid_google_access_token(
                db, rec, force_refresh=True, client=client
            )
            res = upsert_google_event(
                access_token=access_token,
                calendar_id=rec.google_calendar_id,
                meeting=meeting,
                existing_event_id=existing_event_id,
                tz_name=tutor.timezone,
                invite_students=rec.google_invite_students,
                include_private_notes=rec.include_private_notes,
                delete_on_cancel=rec.google_delete_on_cancel,
                client=client,
            )
        else:
            raise

    if res.get("deleted"):
        if existing_link is not None:
            db.delete(existing_link)
        return None

    ev_id = str(res.get("id") or existing_event_id or "")
    if ev_id:
        _upsert_sync_link(
            db,
            meeting=meeting,
            provider=CalendarProvider.GOOGLE.value,
            external_id=ev_id,
            container_id=rec.google_calendar_id,
            external_url=res.get("htmlLink"),
            remote_updated=res.get("updated") or res.get("etag"),
        )
        return ev_id
    return None


def _push_single_meeting_to_notion(
    db: Session,
    *,
    rec: CalendarIntegrationSettings,
    tutor: User,
    meeting: TutorMeeting,
    prop_map: Dict[str, Optional[Tuple[str, Dict[str, Any]]]],
    notion_token: str,
    client: Optional[httpx.Client] = None,
) -> Optional[str]:
    assert rec.notion_database_id is not None
    existing_link = db.execute(
        select(CalendarMeetingSyncLink).where(
            CalendarMeetingSyncLink.meeting_id == meeting.id,
            CalendarMeetingSyncLink.provider == CalendarProvider.NOTION.value,
        )
    ).scalar_one_or_none()
    existing_page_id = (
        existing_link.external_id
        if existing_link and existing_link.external_container_id == rec.notion_database_id
        else None
    )

    res = upsert_notion_page(
        token=notion_token,
        database_id=rec.notion_database_id,
        prop_map=prop_map,
        meeting=meeting,
        existing_page_id=existing_page_id,
        tz_name=tutor.timezone,
        include_private_notes=rec.include_private_notes,
        archive_on_cancel=rec.notion_archive_on_cancel,
        client=client,
    )

    if res.get("archived") and not res.get("id"):
        if existing_link is not None:
            db.delete(existing_link)
        return None

    page_id = str(res.get("id") or existing_page_id or "")
    if page_id:
        _upsert_sync_link(
            db,
            meeting=meeting,
            provider=CalendarProvider.NOTION.value,
            external_id=page_id,
            container_id=rec.notion_database_id,
            external_url=res.get("url"),
            remote_updated=res.get("last_edited_time"),
        )
        return page_id
    return None


def sync_meetings_batch_outbound(
    db: Session,
    *,
    tutor: User,
    meetings: List[TutorMeeting],
    force: bool = False,
    client: Optional[httpx.Client] = None,
) -> None:
    """Best-effort outbound sync for one or more meetings. Never raises external API errors."""
    if not meetings:
        return
    rec = get_calendar_settings(db, tutor.id)
    if not rec or (not force and not rec.auto_sync_enabled):
        return

    push_google = (
        rec.google_enabled
        and rec.google_sync_direction in (CalendarSyncDirection.PUSH.value, CalendarSyncDirection.TWO_WAY.value)
        and is_google_connected(rec)
    )
    push_notion = (
        rec.notion_enabled
        and rec.notion_sync_direction in (CalendarSyncDirection.PUSH.value, CalendarSyncDirection.TWO_WAY.value)
        and is_notion_connected(rec)
    )
    if not push_google and not push_notion:
        return

    own_client = client is None
    http_client = client or httpx.Client(timeout=12.0)

    try:
        # Ensure student relationship is loaded on all meetings
        for m in meetings:
            if m.student is None:
                db.refresh(m, attribute_names=["student"])

        if push_google:
            g_secrets: List[Optional[str]] = []
            try:
                if rec.google_client_secret_encrypted:
                    g_secrets.append(decrypt_secret(rec.google_client_secret_encrypted))
                if rec.google_refresh_token_encrypted:
                    g_secrets.append(decrypt_secret(rec.google_refresh_token_encrypted))
                for m in meetings:
                    try:
                        _push_single_meeting_to_google(
                            db, rec=rec, tutor=tutor, meeting=m, client=http_client
                        )
                        db.commit()
                    except Exception as exc:
                        db.rollback()
                        err = sanitize_integration_error(str(exc), *g_secrets)
                        logger.warning("Google Calendar outbound sync failed for meeting %s: %s", m.id, err)
                        _record_link_error(
                            db, meeting=m, provider=CalendarProvider.GOOGLE.value, err_msg=err
                        )
                        rec = get_or_create_calendar_settings(db, tutor.id)
                        rec.google_last_sync_at = now_utc()
                        rec.google_last_sync_success = False
                        rec.google_last_sync_message = err[:500]
                        db.commit()
            except Exception as exc:
                db.rollback()
                logger.warning("Google Calendar batch sync preparation failed: %s", sanitize_integration_error(str(exc)))

        if push_notion:
            n_token: Optional[str] = None
            try:
                assert rec.notion_token_encrypted and rec.notion_database_id
                n_token = decrypt_secret(rec.notion_token_encrypted)
                db_schema = get_notion_database(
                    token=n_token,
                    database_id=rec.notion_database_id,
                    client=http_client,
                )
                prop_map = resolve_database_property_map(
                    db_schema,
                    title_prop=rec.notion_title_prop,
                    date_prop=rec.notion_date_prop,
                    status_prop=rec.notion_status_prop,
                    type_prop=rec.notion_type_prop,
                    student_prop=rec.notion_student_prop,
                    url_prop=rec.notion_url_prop,
                    location_prop=rec.notion_location_prop,
                )
                for m in meetings:
                    try:
                        _push_single_meeting_to_notion(
                            db,
                            rec=rec,
                            tutor=tutor,
                            meeting=m,
                            prop_map=prop_map,
                            notion_token=n_token,
                            client=http_client,
                        )
                        db.commit()
                    except Exception as exc:
                        db.rollback()
                        err = sanitize_integration_error(str(exc), n_token)
                        logger.warning("Notion outbound sync failed for meeting %s: %s", m.id, err)
                        _record_link_error(
                            db, meeting=m, provider=CalendarProvider.NOTION.value, err_msg=err
                        )
                        rec = get_or_create_calendar_settings(db, tutor.id)
                        rec.notion_last_sync_at = now_utc()
                        rec.notion_last_sync_success = False
                        rec.notion_last_sync_message = err[:500]
                        db.commit()
            except Exception as exc:
                db.rollback()
                err = sanitize_integration_error(str(exc), n_token)
                logger.warning("Notion batch sync failed: %s", err)
                for m in meetings:
                    _record_link_error(
                        db, meeting=m, provider=CalendarProvider.NOTION.value, err_msg=err
                    )
                rec = get_or_create_calendar_settings(db, tutor.id)
                rec.notion_last_sync_at = now_utc()
                rec.notion_last_sync_success = False
                rec.notion_last_sync_message = err[:500]
                db.commit()
    finally:
        if own_client:
            http_client.close()


def sync_meeting_outbound(
    db: Session,
    *,
    tutor: User,
    meeting: TutorMeeting,
    force: bool = False,
    client: Optional[httpx.Client] = None,
) -> None:
    """Convenience wrapper for syncing a single meeting outbound."""
    sync_meetings_batch_outbound(
        db,
        tutor=tutor,
        meetings=[meeting],
        force=force,
        client=client,
    )


def _apply_two_way_remote_reschedule(
    db: Session,
    *,
    tutor: User,
    meeting: TutorMeeting,
    link: CalendarMeetingSyncLink,
    remote_start_utc: datetime,
    remote_end_utc: datetime,
    remote_updated_str: Optional[str],
    provider_label: str,
) -> bool:
    """Apply remote time change to a scheduled Valhalla meeting if remote edit is newer."""
    from app.services.meeting_service import (
        MeetingOverlapError,
        MeetingValidationError,
        reschedule_meeting,
    )

    remote_dt = _parse_iso_utc(remote_updated_str)
    if link.external_etag_or_updated and remote_updated_str == link.external_etag_or_updated:
        return False
    if remote_dt is not None and meeting.updated_at is not None:
        if remote_dt <= to_utc(meeting.updated_at):
            return False

    local_m_start = to_utc(meeting.start_time)
    local_m_end = to_utc(meeting.end_time)
    if abs((remote_start_utc - local_m_start).total_seconds()) < 60 and abs(
        (remote_end_utc - local_m_end).total_seconds()
    ) < 60:
        link.external_etag_or_updated = remote_updated_str
        link.last_synced_at = now_utc()
        return False

    if meeting.status != MeetingStatus.SCHEDULED:
        return False

    new_local_start = to_local(remote_start_utc, tutor.timezone)
    dur_mins = max(5, min(360, int(round((remote_end_utc - remote_start_utc).total_seconds() / 60.0))))

    try:
        link_id = link.id
        updated_m = reschedule_meeting(
            db=db,
            meeting_id=meeting.id,
            tutor=tutor,
            new_date=new_local_start.date(),
            new_time_obj=new_local_start.time().replace(second=0, microsecond=0),
            new_duration_minutes=dur_mins,
            reason=f"Synced from {provider_label}",
        )
        fresh_link = db.get(CalendarMeetingSyncLink, link_id)
        if fresh_link:
            fresh_link.external_etag_or_updated = remote_updated_str
            fresh_link.last_synced_at = updated_m.updated_at or now_utc()
            fresh_link.sync_status = "SYNCED"
            fresh_link.last_error = None
            db.commit()
        return True
    except (MeetingOverlapError, MeetingValidationError) as exc:
        db.rollback()
        link = db.get(CalendarMeetingSyncLink, link.id)
        if link:
            link.sync_status = "CONFLICT"
            link.last_error = str(exc)[:500]
            link.updated_at = now_utc()
            db.commit()
        return False


def _upsert_external_event(
    db: Session,
    *,
    tutor_id: uuid.UUID,
    provider: str,
    external_id: str,
    container_id: Optional[str],
    title: str,
    description: Optional[str],
    start_time: datetime,
    end_time: datetime,
    is_all_day: bool,
    status: Optional[str],
    location: Optional[str],
    external_url: Optional[str],
    remote_updated_at: Optional[str],
) -> ExternalCalendarEvent:
    existing = db.execute(
        select(ExternalCalendarEvent).where(
            ExternalCalendarEvent.tutor_id == tutor_id,
            ExternalCalendarEvent.provider == provider,
            ExternalCalendarEvent.external_id == external_id,
        )
    ).scalar_one_or_none()
    now = now_utc()
    if existing is None:
        ev = ExternalCalendarEvent(
            tutor_id=tutor_id,
            provider=provider,
            external_id=external_id,
            external_container_id=container_id,
            title=title[:500],
            description=description,
            start_time=to_utc(start_time),
            end_time=to_utc(end_time),
            is_all_day=is_all_day,
            status=status[:64] if status else None,
            location=location[:500] if location else None,
            external_url=external_url[:1024] if external_url else None,
            remote_updated_at=remote_updated_at[:128] if remote_updated_at else None,
            last_synced_at=now,
        )
        db.add(ev)
        return ev

    existing.external_container_id = container_id
    existing.title = title[:500]
    existing.description = description
    existing.start_time = to_utc(start_time)
    existing.end_time = to_utc(end_time)
    existing.is_all_day = is_all_day
    existing.status = status[:64] if status else None
    existing.location = location[:500] if location else None
    existing.external_url = external_url[:1024] if external_url else None
    existing.remote_updated_at = remote_updated_at[:128] if remote_updated_at else None
    existing.last_synced_at = now
    existing.updated_at = now
    return existing


def sync_google_for_tutor(
    db: Session,
    tutor: User,
    *,
    client: Optional[httpx.Client] = None,
) -> Tuple[bool, str]:
    """Run full Google Calendar sync (push dirty local meetings + pull external/two-way events)."""
    rec = get_or_create_calendar_settings(db, tutor.id)
    if not rec.google_enabled:
        return False, "Google Calendar integration is disabled."
    if not is_google_connected(rec):
        return False, "Google Calendar is not connected."

    own_client = client is None
    http_client = client or httpx.Client(timeout=12.0)
    secrets_to_redact: List[Optional[str]] = []
    if rec.google_client_secret_encrypted:
        secrets_to_redact.append(decrypt_secret(rec.google_client_secret_encrypted))
    if rec.google_refresh_token_encrypted:
        secrets_to_redact.append(decrypt_secret(rec.google_refresh_token_encrypted))

    try:
        access_token = _get_valid_google_access_token(db, rec, client=http_client)
        secrets_to_redact.append(access_token)

        now = now_utc()
        window_start = now - timedelta(days=_SYNC_WINDOW_PAST_DAYS)
        window_end = now + timedelta(days=_SYNC_WINDOW_FUTURE_DAYS)

        pushed_count = 0
        pulled_count = 0
        updated_local_count = 0

        # 1. Push dirty or unsynced Valhalla meetings first
        if rec.google_sync_direction in (
            CalendarSyncDirection.PUSH.value,
            CalendarSyncDirection.TWO_WAY.value,
        ):
            links = db.execute(
                select(CalendarMeetingSyncLink).where(
                    CalendarMeetingSyncLink.tutor_id == tutor.id,
                    CalendarMeetingSyncLink.provider == CalendarProvider.GOOGLE.value,
                )
            ).scalars().all()
            links_by_mid = {lnk.meeting_id: lnk for lnk in links}

            meetings = db.execute(
                select(TutorMeeting)
                .options(joinedload(TutorMeeting.student))
                .where(
                    TutorMeeting.tutor_id == tutor.id,
                    TutorMeeting.start_time >= window_start,
                )
                .order_by(TutorMeeting.start_time.asc())
            ).scalars().all()
            seen_mids = {m.id for m in meetings}
            # Also include older linked meetings that may have been updated/cancelled
            for mid in list(links_by_mid.keys()):
                if mid not in seen_mids:
                    older = db.execute(
                        select(TutorMeeting)
                        .options(joinedload(TutorMeeting.student))
                        .where(TutorMeeting.id == mid)
                    ).scalar_one_or_none()
                    if older:
                        meetings.append(older)

            for m in meetings:
                lnk = links_by_mid.get(m.id)
                needs_push = False
                if lnk is None:
                    if m.status != MeetingStatus.CANCELLED:
                        needs_push = True
                else:
                    if (
                        lnk.sync_status != "SYNCED"
                        or lnk.external_container_id != rec.google_calendar_id
                        or (m.updated_at and lnk.last_synced_at and to_utc(m.updated_at) > to_utc(lnk.last_synced_at))
                    ):
                        needs_push = True
                if needs_push:
                    _push_single_meeting_to_google(
                        db, rec=rec, tutor=tutor, meeting=m, client=http_client
                    )
                    db.commit()
                    pushed_count += 1

        # 2. Pull Google events into ExternalCalendarEvent & handle two-way updates
        if rec.google_sync_direction in (
            CalendarSyncDirection.PULL.value,
            CalendarSyncDirection.TWO_WAY.value,
        ):
            try:
                remote_events = fetch_google_events(
                    access_token=access_token,
                    calendar_id=rec.google_calendar_id,
                    time_min=window_start,
                    time_max=window_end,
                    client=http_client,
                )
            except GoogleCalendarError as exc:
                if "401" in str(exc) and rec.google_refresh_token_encrypted:
                    access_token = _get_valid_google_access_token(
                        db, rec, force_refresh=True, client=http_client
                    )
                    secrets_to_redact.append(access_token)
                    remote_events = fetch_google_events(
                        access_token=access_token,
                        calendar_id=rec.google_calendar_id,
                        time_min=window_start,
                        time_max=window_end,
                        client=http_client,
                    )
                else:
                    raise

            links = db.execute(
                select(CalendarMeetingSyncLink).where(
                    CalendarMeetingSyncLink.tutor_id == tutor.id,
                    CalendarMeetingSyncLink.provider == CalendarProvider.GOOGLE.value,
                )
            ).scalars().all()
            links_by_ext = {lnk.external_id: lnk for lnk in links}

            seen_ext_ids = set()
            for ev in remote_events:
                if ev.get("status") == "cancelled":
                    continue
                ext_id = str(ev.get("id") or "").strip()
                if not ext_id:
                    continue

                priv_props = (
                    ((ev.get("extendedProperties") or {}).get("private"))
                    if isinstance(ev.get("extendedProperties"), dict)
                    else {}
                ) or {}
                valhalla_mid = priv_props.get("valhallaMeetingId")
                linked = links_by_ext.get(ext_id)
                parsed_times = parse_google_event_times(ev, tz_name=tutor.timezone)
                if not parsed_times:
                    continue
                start_utc, end_utc, is_all_day = parsed_times

                if linked or valhalla_mid:
                    if (
                        linked
                        and not is_all_day
                        and rec.google_sync_direction == CalendarSyncDirection.TWO_WAY.value
                    ):
                        meeting = db.execute(
                            select(TutorMeeting)
                            .options(joinedload(TutorMeeting.student))
                            .where(TutorMeeting.id == linked.meeting_id)
                        ).scalar_one_or_none()
                        if meeting:
                            changed = _apply_two_way_remote_reschedule(
                                db,
                                tutor=tutor,
                                meeting=meeting,
                                link=linked,
                                remote_start_utc=start_utc,
                                remote_end_utc=end_utc,
                                remote_updated_str=ev.get("updated") or ev.get("etag"),
                                provider_label="Google Calendar",
                            )
                            if changed:
                                updated_local_count += 1
                    continue

                seen_ext_ids.add(ext_id)
                _upsert_external_event(
                    db,
                    tutor_id=tutor.id,
                    provider=CalendarProvider.GOOGLE.value,
                    external_id=ext_id,
                    container_id=rec.google_calendar_id,
                    title=str(ev.get("summary") or "(No title)"),
                    description=ev.get("description"),
                    start_time=start_utc,
                    end_time=end_utc,
                    is_all_day=is_all_day,
                    status=ev.get("status"),
                    location=ev.get("location"),
                    external_url=ev.get("htmlLink"),
                    remote_updated_at=ev.get("updated"),
                )
                pulled_count += 1

            # Prune cached Google events in range that no longer exist remotely
            cached_in_range = db.execute(
                select(ExternalCalendarEvent).where(
                    ExternalCalendarEvent.tutor_id == tutor.id,
                    ExternalCalendarEvent.provider == CalendarProvider.GOOGLE.value,
                    ExternalCalendarEvent.end_time >= window_start,
                    ExternalCalendarEvent.start_time <= window_end,
                )
            ).scalars().all()
            for cached in cached_in_range:
                if cached.external_id not in seen_ext_ids:
                    db.delete(cached)
            db.commit()

        rec = get_or_create_calendar_settings(db, tutor.id)
        summary_msg = (
            f"Google Calendar synced ({pushed_count} pushed, {pulled_count} external, {updated_local_count} updated)."
        )
        rec.google_last_sync_at = now_utc()
        rec.google_last_sync_success = True
        rec.google_last_sync_message = summary_msg[:500]
        rec.updated_at = now_utc()
        db.commit()
        return True, summary_msg
    except Exception as exc:
        db.rollback()
        err = sanitize_integration_error(str(exc), *secrets_to_redact)
        rec = get_or_create_calendar_settings(db, tutor.id)
        rec.google_last_sync_at = now_utc()
        rec.google_last_sync_success = False
        rec.google_last_sync_message = err[:500]
        rec.updated_at = now_utc()
        db.commit()
        return False, err
    finally:
        if own_client:
            http_client.close()


def sync_notion_for_tutor(
    db: Session,
    tutor: User,
    *,
    client: Optional[httpx.Client] = None,
) -> Tuple[bool, str]:
    """Run full Notion calendar database sync (push dirty local meetings + pull Notion items)."""
    rec = get_or_create_calendar_settings(db, tutor.id)
    if not rec.notion_enabled:
        return False, "Notion integration is disabled."
    if not is_notion_connected(rec):
        return False, "Notion integration token and database ID are required."

    own_client = client is None
    http_client = client or httpx.Client(timeout=12.0)
    assert rec.notion_token_encrypted and rec.notion_database_id
    notion_token = decrypt_secret(rec.notion_token_encrypted)

    try:
        db_schema = get_notion_database(
            token=notion_token,
            database_id=rec.notion_database_id,
            client=http_client,
        )
        prop_map = resolve_database_property_map(
            db_schema,
            title_prop=rec.notion_title_prop,
            date_prop=rec.notion_date_prop,
            status_prop=rec.notion_status_prop,
            type_prop=rec.notion_type_prop,
            student_prop=rec.notion_student_prop,
            url_prop=rec.notion_url_prop,
            location_prop=rec.notion_location_prop,
        )
        date_col_name, _ = prop_map["date"]  # type: ignore[misc]

        now = now_utc()
        window_start = now - timedelta(days=_SYNC_WINDOW_PAST_DAYS)
        window_end = now + timedelta(days=_SYNC_WINDOW_FUTURE_DAYS)

        pushed_count = 0
        pulled_count = 0
        updated_local_count = 0

        # 1. Push dirty/unsynced meetings
        if rec.notion_sync_direction in (
            CalendarSyncDirection.PUSH.value,
            CalendarSyncDirection.TWO_WAY.value,
        ):
            links = db.execute(
                select(CalendarMeetingSyncLink).where(
                    CalendarMeetingSyncLink.tutor_id == tutor.id,
                    CalendarMeetingSyncLink.provider == CalendarProvider.NOTION.value,
                )
            ).scalars().all()
            links_by_mid = {lnk.meeting_id: lnk for lnk in links}

            meetings = db.execute(
                select(TutorMeeting)
                .options(joinedload(TutorMeeting.student))
                .where(
                    TutorMeeting.tutor_id == tutor.id,
                    TutorMeeting.start_time >= window_start,
                )
                .order_by(TutorMeeting.start_time.asc())
            ).scalars().all()
            seen_mids = {m.id for m in meetings}
            for mid in list(links_by_mid.keys()):
                if mid not in seen_mids:
                    older = db.execute(
                        select(TutorMeeting)
                        .options(joinedload(TutorMeeting.student))
                        .where(TutorMeeting.id == mid)
                    ).scalar_one_or_none()
                    if older:
                        meetings.append(older)

            for m in meetings:
                lnk = links_by_mid.get(m.id)
                needs_push = False
                if lnk is None:
                    if m.status != MeetingStatus.CANCELLED or not rec.notion_archive_on_cancel:
                        needs_push = True
                else:
                    if (
                        lnk.sync_status != "SYNCED"
                        or lnk.external_container_id != rec.notion_database_id
                        or (m.updated_at and lnk.last_synced_at and to_utc(m.updated_at) > to_utc(lnk.last_synced_at))
                    ):
                        needs_push = True
                if needs_push:
                    _push_single_meeting_to_notion(
                        db,
                        rec=rec,
                        tutor=tutor,
                        meeting=m,
                        prop_map=prop_map,
                        notion_token=notion_token,
                        client=http_client,
                    )
                    db.commit()
                    pushed_count += 1

        # 2. Pull Notion pages
        if rec.notion_sync_direction in (
            CalendarSyncDirection.PULL.value,
            CalendarSyncDirection.TWO_WAY.value,
        ):
            pages = query_notion_events(
                token=notion_token,
                database_id=rec.notion_database_id,
                date_prop_name=date_col_name,
                time_min=window_start,
                time_max=window_end,
                client=http_client,
            )

            links = db.execute(
                select(CalendarMeetingSyncLink).where(
                    CalendarMeetingSyncLink.tutor_id == tutor.id,
                    CalendarMeetingSyncLink.provider == CalendarProvider.NOTION.value,
                )
            ).scalars().all()
            links_by_ext = {lnk.external_id: lnk for lnk in links}

            seen_ext_ids = set()
            for page in pages:
                fields = extract_notion_page_fields(
                    page, prop_map, tz_name=tutor.timezone
                )
                if not fields:
                    continue
                ext_id = fields["external_id"]
                linked = links_by_ext.get(ext_id)
                if linked:
                    if (
                        not fields["is_all_day"]
                        and rec.notion_sync_direction == CalendarSyncDirection.TWO_WAY.value
                    ):
                        meeting = db.execute(
                            select(TutorMeeting)
                            .options(joinedload(TutorMeeting.student))
                            .where(TutorMeeting.id == linked.meeting_id)
                        ).scalar_one_or_none()
                        if meeting:
                            changed = _apply_two_way_remote_reschedule(
                                db,
                                tutor=tutor,
                                meeting=meeting,
                                link=linked,
                                remote_start_utc=fields["start_time"],
                                remote_end_utc=fields["end_time"],
                                remote_updated_str=fields.get("remote_updated_at"),
                                provider_label="Notion",
                            )
                            if changed:
                                updated_local_count += 1
                    continue

                seen_ext_ids.add(ext_id)
                _upsert_external_event(
                    db,
                    tutor_id=tutor.id,
                    provider=CalendarProvider.NOTION.value,
                    external_id=ext_id,
                    container_id=rec.notion_database_id,
                    title=fields["title"],
                    description=None,
                    start_time=fields["start_time"],
                    end_time=fields["end_time"],
                    is_all_day=fields["is_all_day"],
                    status=fields.get("status"),
                    location=fields.get("location"),
                    external_url=fields.get("external_url"),
                    remote_updated_at=fields.get("remote_updated_at"),
                )
                pulled_count += 1

            cached_in_range = db.execute(
                select(ExternalCalendarEvent).where(
                    ExternalCalendarEvent.tutor_id == tutor.id,
                    ExternalCalendarEvent.provider == CalendarProvider.NOTION.value,
                    ExternalCalendarEvent.end_time >= window_start,
                    ExternalCalendarEvent.start_time <= window_end,
                )
            ).scalars().all()
            for cached in cached_in_range:
                if cached.external_id not in seen_ext_ids:
                    db.delete(cached)
            db.commit()

        rec = get_or_create_calendar_settings(db, tutor.id)
        summary_msg = (
            f"Notion synced ({pushed_count} pushed, {pulled_count} external, {updated_local_count} updated)."
        )
        rec.notion_last_sync_at = now_utc()
        rec.notion_last_sync_success = True
        rec.notion_last_sync_message = summary_msg[:500]
        rec.updated_at = now_utc()
        db.commit()
        return True, summary_msg
    except Exception as exc:
        db.rollback()
        err = sanitize_integration_error(str(exc), notion_token)
        rec = get_or_create_calendar_settings(db, tutor.id)
        rec.notion_last_sync_at = now_utc()
        rec.notion_last_sync_success = False
        rec.notion_last_sync_message = err[:500]
        rec.updated_at = now_utc()
        db.commit()
        return False, err
    finally:
        if own_client:
            http_client.close()


def sync_all_for_tutor(
    db: Session,
    tutor: User,
    *,
    client: Optional[httpx.Client] = None,
) -> Tuple[bool, str]:
    """Run sync for all enabled providers (Google Calendar and/or Notion)."""
    rec = get_or_create_calendar_settings(db, tutor.id)
    messages: List[str] = []
    all_ok = True
    ran_any = False

    if rec.google_enabled:
        ran_any = True
        ok_g, msg_g = sync_google_for_tutor(db, tutor, client=client)
        all_ok = all_ok and ok_g
        messages.append(msg_g)

    if rec.notion_enabled:
        ran_any = True
        ok_n, msg_n = sync_notion_for_tutor(db, tutor, client=client)
        all_ok = all_ok and ok_n
        messages.append(msg_n)

    if not ran_any:
        return False, "No calendar integrations are enabled in Settings."

    return all_ok, " ".join(messages)


def get_active_pull_providers(db: Session, tutor_id: uuid.UUID) -> List[str]:
    """Return enabled providers configured for pull or two_way sync."""
    rec = get_calendar_settings(db, tutor_id)
    if not rec:
        return []
    providers: List[str] = []
    if rec.google_enabled and rec.google_sync_direction in (
        CalendarSyncDirection.PULL.value,
        CalendarSyncDirection.TWO_WAY.value,
    ):
        providers.append(CalendarProvider.GOOGLE.value)
    if rec.notion_enabled and rec.notion_sync_direction in (
        CalendarSyncDirection.PULL.value,
        CalendarSyncDirection.TWO_WAY.value,
    ):
        providers.append(CalendarProvider.NOTION.value)
    return providers


def list_external_events(
    db: Session,
    tutor_id: uuid.UUID,
    *,
    start_range: datetime,
    end_range: datetime,
) -> List[ExternalCalendarEvent]:
    """Fetch cached external events for active pull/two-way providers in [start_range, end_range]."""
    providers = get_active_pull_providers(db, tutor_id)
    if not providers:
        return []
    return (
        db.execute(
            select(ExternalCalendarEvent)
            .where(
                ExternalCalendarEvent.tutor_id == tutor_id,
                ExternalCalendarEvent.provider.in_(providers),
                ExternalCalendarEvent.end_time >= start_range,
                ExternalCalendarEvent.start_time <= end_range,
            )
            .order_by(ExternalCalendarEvent.start_time.asc())
        )
        .scalars()
        .all()
    )


def get_external_event_by_id(
    db: Session,
    event_id: uuid.UUID,
    tutor_id: uuid.UUID,
) -> Optional[ExternalCalendarEvent]:
    return db.execute(
        select(ExternalCalendarEvent).where(
            ExternalCalendarEvent.id == event_id,
            ExternalCalendarEvent.tutor_id == tutor_id,
        )
    ).scalar_one_or_none()


def find_overlapping_external_event(
    db: Session,
    tutor_id: uuid.UUID,
    start_time: datetime,
    end_time: datetime,
) -> Optional[ExternalCalendarEvent]:
    """Return overlapping timed external event if respect_external_busy is enabled."""
    rec = get_calendar_settings(db, tutor_id)
    if not rec or not rec.respect_external_busy:
        return None
    providers = get_active_pull_providers(db, tutor_id)
    if not providers:
        return None
    candidates = (
        db.execute(
            select(ExternalCalendarEvent).where(
                ExternalCalendarEvent.tutor_id == tutor_id,
                ExternalCalendarEvent.provider.in_(providers),
                ExternalCalendarEvent.is_all_day.is_(False),
                and_(
                    ExternalCalendarEvent.start_time < end_time,
                    ExternalCalendarEvent.end_time > start_time,
                ),
            )
        )
        .scalars()
        .all()
    )
    for ev in candidates:
        st = (ev.status or "").strip().lower()
        if st in ("cancelled", "canceled"):
            continue
        return ev
    return None


def run_scheduled_calendar_sync_tick(
    db: Session,
    *,
    client: Optional[httpx.Client] = None,
) -> int:
    """Execute background calendar sync for tutors whose next_sync_at is due."""
    bind = db.get_bind() if hasattr(db, "get_bind") else getattr(db, "bind", None)
    is_postgres = bind is not None and getattr(getattr(bind, "dialect", None), "name", "") == "postgresql"
    lock_conn = None
    lock_acquired = False
    if is_postgres:
        lock_conn = bind.connect()
        try:
            lock_acquired = bool(
                lock_conn.execute(
                    text("SELECT pg_try_advisory_lock(:lock_id)"),
                    {"lock_id": _CALENDAR_SYNC_ADVISORY_LOCK_ID},
                ).scalar()
            )
            lock_conn.commit()
        except Exception:
            lock_conn.close()
            raise
        if not lock_acquired:
            lock_conn.close()
            return 0
        db.info["_advisory_lock_held"] = True

    synced_tutors = 0
    try:
        now = now_utc()
        configs = (
            db.execute(
                select(CalendarIntegrationSettings).where(
                    CalendarIntegrationSettings.background_sync_enabled.is_(True)
                )
            )
            .scalars()
            .all()
        )
        for cfg in configs:
            if not (cfg.google_enabled or cfg.notion_enabled):
                continue
            if cfg.next_sync_at is None:
                cfg.next_sync_at = now + timedelta(minutes=cfg.sync_interval_minutes)
                cfg.updated_at = now
                db.commit()
                continue
            if now < to_utc(cfg.next_sync_at):
                continue

            tutor = db.get(User, cfg.tutor_id)
            if tutor and tutor.role == UserRole.TUTOR and tutor.is_active:
                try:
                    sync_all_for_tutor(db, tutor, client=client)
                    synced_tutors += 1
                except Exception:
                    db.rollback()
                    logger.exception("Scheduled calendar sync failed for tutor %s", tutor.id)

            fresh_cfg = get_calendar_settings(db, cfg.tutor_id)
            if fresh_cfg and fresh_cfg.background_sync_enabled:
                fresh_cfg.next_sync_at = now_utc() + timedelta(
                    minutes=fresh_cfg.sync_interval_minutes
                )
                fresh_cfg.updated_at = now_utc()
                db.commit()

        return synced_tutors
    finally:
        if is_postgres and lock_acquired and lock_conn is not None:
            db.info.pop("_advisory_lock_held", None)
            try:
                lock_conn.execute(
                    text("SELECT pg_advisory_unlock(:lock_id)"),
                    {"lock_id": _CALENDAR_SYNC_ADVISORY_LOCK_ID},
                )
                lock_conn.commit()
            except Exception:
                try:
                    lock_conn.invalidate()
                except Exception:
                    pass
            finally:
                lock_conn.close()

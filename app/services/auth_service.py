import ipaddress
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core.security import (
    MAX_LOGIN_LIFETIME,
    calculate_session_expiry,
    generate_csrf_token,
    generate_session_token,
    hash_password,
    hash_session_token,
    verify_password,
)
from app.core.timezone import now_utc, to_utc
from app.models.session import UserSession
from app.models.user import User
from app.services.geoip_service import (
    country_code_to_flag,
    get_cached_country_code,
    is_public_routable_ip,
    lookup_country_code,
    schedule_geoip_enrichment,
)


def authenticate_user_with_status(
    db: Session,
    identifier: str,
    password: str,
) -> Tuple[Optional[User], Optional[str]]:
    """
    Authenticate user by username or email (case-insensitive).
    Returns `(user, None)` on success, `(None, 'disabled')` when credentials match an inactive user,
    or `(None, 'invalid_credentials')` otherwise.
    """
    cleaned = identifier.strip().lower()
    if not cleaned:
        return None, "invalid_credentials"
    user = (
        db.query(User)
        .filter(
            or_(
                func.lower(User.username) == cleaned,
                func.lower(User.email) == cleaned,
            )
        )
        .first()
    )
    if not user or not verify_password(password, user.hashed_password):
        return None, "invalid_credentials"
    if not user.is_active:
        return None, "disabled"
    return user, None


def authenticate_user(db: Session, identifier: str, password: str) -> Optional[User]:
    """Authenticate user by username or email (case-insensitive). Returns User if valid & active."""
    user, _ = authenticate_user_with_status(db, identifier, password)
    return user


SESSION_LAST_SEEN_THROTTLE = timedelta(seconds=60)
ONLINE_ACTIVITY_WINDOW = timedelta(seconds=60)


def is_session_online(
    last_seen_at: Optional[datetime],
    *,
    now: Optional[datetime] = None,
) -> bool:
    """Return True when a session had activity within ONLINE_ACTIVITY_WINDOW (60 seconds)."""
    if last_seen_at is None:
        return False
    current_time = to_utc(now) if now is not None else now_utc()
    return (current_time - to_utc(last_seen_at)) <= ONLINE_ACTIVITY_WINDOW


def _truncate_field(value: Optional[str], max_len: int) -> Optional[str]:
    if not value:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    return cleaned[:max_len]


def parse_user_agent_summary(user_agent: Optional[str]) -> str:
    """Return a concise, human-readable browser/OS label from a User-Agent header."""
    if not user_agent or not user_agent.strip():
        return "Unknown device"
    ua = user_agent.lower()

    browser = "Browser"
    if "edg/" in ua or "edge/" in ua:
        browser = "Edge"
    elif "opr/" in ua or "opera" in ua:
        browser = "Opera"
    elif "chrome/" in ua or "crios/" in ua:
        browser = "Chrome"
    elif "firefox/" in ua or "fxios/" in ua:
        browser = "Firefox"
    elif "safari/" in ua:
        browser = "Safari"
    elif "curl/" in ua:
        browser = "curl"
    elif "python" in ua or "httpx" in ua:
        browser = "API Client"

    os_name = ""
    if "iphone" in ua:
        os_name = "iPhone"
    elif "ipad" in ua:
        os_name = "iPad"
    elif "android" in ua:
        os_name = "Android"
    elif "windows" in ua:
        os_name = "Windows"
    elif "mac os x" in ua or "macintosh" in ua:
        os_name = "macOS"
    elif "linux" in ua:
        os_name = "Linux"

    if os_name:
        return f"{browser} on {os_name}"
    return browser


def create_session(
    db: Session,
    user: User,
    *,
    remember_me: bool = True,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
    country_code: Optional[str] = None,
    geoip_client: Optional[Any] = None,
) -> Tuple[str, UserSession]:
    """Create a fixed server-side session (14d with remember_me, 12h without). Returns (raw_token, session_record)."""
    raw_token = generate_session_token()
    token_hash = hash_session_token(raw_token)
    csrf_token = generate_csrf_token()
    created_at = now_utc()
    expires_at = calculate_session_expiry(created_at, remember_me=remember_me)
    cleaned_ip = _truncate_field(ip_address, 64)
    needs_bg_geoip = False
    if country_code:
        resolved_country = _truncate_field(country_code.upper(), 8)
    elif geoip_client is not None:
        resolved_country = lookup_country_code(cleaned_ip, client=geoip_client)
    else:
        hit, cached_code = get_cached_country_code(cleaned_ip)
        resolved_country = cached_code if hit else None
        needs_bg_geoip = (not hit) and (is_public_routable_ip(cleaned_ip) is not None)

    session_record = UserSession(
        user_id=user.id,
        token_hash=token_hash,
        csrf_token=csrf_token,
        created_at=created_at,
        expires_at=expires_at,
        is_revoked=False,
        ip_address=cleaned_ip,
        country_code=resolved_country,
        user_agent=_truncate_field(user_agent, 255),
        last_seen_at=created_at,
    )
    db.add(session_record)
    db.commit()
    db.refresh(session_record)
    if needs_bg_geoip and cleaned_ip:
        schedule_geoip_enrichment(session_record.id, cleaned_ip)
    return raw_token, session_record


def touch_session_last_seen_if_stale(
    db: Session,
    session_record: UserSession,
    *,
    now: Optional[datetime] = None,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
    geoip_client: Optional[Any] = None,
) -> bool:
    """Refresh session last_seen_at (60s throttle), IP/UA immediately on change, and non-blocking GeoIP."""
    current_time = to_utc(now) if now is not None else now_utc()
    cleaned_ip = _truncate_field(ip_address, 64)
    if cleaned_ip:
        try:
            ipaddress.ip_address(cleaned_ip)
        except ValueError:
            cleaned_ip = None
    cleaned_ua = _truncate_field(user_agent, 255)
    ip_changed = bool(cleaned_ip and cleaned_ip != session_record.ip_address)

    last_seen = session_record.last_seen_at
    is_stale = last_seen is None or (current_time - to_utc(last_seen)) >= SESSION_LAST_SEEN_THROTTLE

    if not ip_changed and not is_stale:
        # 0ms cache-only country backfill if background worker resolved it recently
        if session_record.ip_address and session_record.country_code is None:
            hit, cached_code = get_cached_country_code(session_record.ip_address)
            if hit and cached_code is not None:
                session_record.country_code = cached_code
                try:
                    db.commit()
                    return True
                except Exception:
                    db.rollback()
                    return False
        return False

    needs_bg_geoip = False
    target_ip: Optional[str] = None

    session_record.last_seen_at = current_time
    if ip_changed:
        session_record.ip_address = cleaned_ip
        if cleaned_ua:
            session_record.user_agent = cleaned_ua
        session_record.country_code = None
        target_ip = cleaned_ip
    else:
        if cleaned_ua and cleaned_ua != session_record.user_agent:
            session_record.user_agent = cleaned_ua
        if session_record.ip_address and session_record.country_code is None:
            target_ip = session_record.ip_address

    if target_ip:
        if geoip_client is not None:
            session_record.country_code = lookup_country_code(target_ip, client=geoip_client)
        else:
            hit, cached_code = get_cached_country_code(target_ip)
            if hit:
                session_record.country_code = cached_code
            elif is_public_routable_ip(target_ip) is not None:
                needs_bg_geoip = True

    try:
        db.commit()
    except Exception:
        db.rollback()
        return False

    if needs_bg_geoip and target_ip:
        schedule_geoip_enrichment(session_record.id, target_ip)
    return True


def get_user_and_session_by_token(
    db: Session, raw_token: str
) -> Tuple[Optional[User], Optional[UserSession]]:
    """Validate raw session token. Returns (User, UserSession) or (None, None)."""
    if not raw_token:
        return None, None

    token_hash = hash_session_token(raw_token)
    session_record = (
        db.query(UserSession)
        .filter(UserSession.token_hash == token_hash)
        .first()
    )
    if not session_record:
        return None, None

    if session_record.is_revoked:
        return None, None

    # Strict fixed expiration & absolute maximum login time since login (non-rolling)
    current_time = now_utc()
    if current_time >= to_utc(session_record.expires_at):
        return None, None
    if session_record.created_at is not None:
        max_login_expiry = to_utc(session_record.created_at) + MAX_LOGIN_LIFETIME
        if current_time >= max_login_expiry:
            return None, None

    user = db.query(User).filter(User.id == session_record.user_id).first()
    if not user or not user.is_active:
        return None, None

    return user, session_record


def revoke_session(db: Session, raw_token: str) -> bool:
    """Revoke a single session by its raw token."""
    if not raw_token:
        return False
    token_hash = hash_session_token(raw_token)
    session_record = (
        db.query(UserSession)
        .filter(UserSession.token_hash == token_hash)
        .first()
    )
    if not session_record:
        return False
    session_record.is_revoked = True
    db.commit()
    return True


def revoke_all_user_sessions(db: Session, user_id: uuid.UUID) -> int:
    """Revoke all active sessions for a specific user (e.g. on deactivation)."""
    rows = (
        db.query(UserSession)
        .filter(UserSession.user_id == user_id, UserSession.is_revoked.is_(False))
        .all()
    )
    for s in rows:
        s.is_revoked = True
    db.commit()
    return len(rows)


def list_active_sessions_for_user(
    db: Session,
    user_id: uuid.UUID,
    *,
    current_session_id: Optional[uuid.UUID] = None,
) -> List[Dict[str, Any]]:
    """Return all active (non-revoked, non-expired) sessions for `user_id`."""
    current_time = now_utc()
    max_login_cutoff = current_time - MAX_LOGIN_LIFETIME
    rows = (
        db.query(UserSession)
        .filter(
            UserSession.user_id == user_id,
            UserSession.is_revoked.is_(False),
            UserSession.expires_at > current_time,
            UserSession.created_at > max_login_cutoff,
        )
        .order_by(UserSession.last_seen_at.desc().nullslast(), UserSession.created_at.desc())
        .all()
    )
    return [
        {
            "id": s.id,
            "ip_address": s.ip_address or "—",
            "country_code": s.country_code,
            "country_flag": country_code_to_flag(s.country_code),
            "user_agent": s.user_agent or "",
            "device_label": parse_user_agent_summary(s.user_agent),
            "created_at": s.created_at,
            "last_seen_at": s.last_seen_at or s.created_at,
            "expires_at": s.expires_at,
            "is_current": bool(current_session_id is not None and s.id == current_session_id),
            "is_online": is_session_online(s.last_seen_at, now=current_time),
        }
        for s in rows
    ]


def get_online_user_ids(
    db: Session,
    user_ids: Optional[List[uuid.UUID]] = None,
    *,
    now: Optional[datetime] = None,
) -> set[uuid.UUID]:
    """Return set of user IDs with an active session seen within the last 60 seconds."""
    if user_ids is not None and len(user_ids) == 0:
        return set()
    current_time = to_utc(now) if now is not None else now_utc()
    online_cutoff = current_time - ONLINE_ACTIVITY_WINDOW
    max_login_cutoff = current_time - MAX_LOGIN_LIFETIME
    query = db.query(UserSession.user_id).filter(
        UserSession.is_revoked.is_(False),
        UserSession.expires_at > current_time,
        UserSession.created_at > max_login_cutoff,
        UserSession.last_seen_at.isnot(None),
        UserSession.last_seen_at >= online_cutoff,
    )
    if user_ids is not None:
        query = query.filter(UserSession.user_id.in_(user_ids))
    return {row[0] for row in query.distinct().all()}


def revoke_session_by_id(
    db: Session,
    *,
    session_id: uuid.UUID,
    user_id: uuid.UUID,
) -> bool:
    """Revoke a single active session strictly owned by `user_id`."""
    row = (
        db.query(UserSession)
        .filter(
            UserSession.id == session_id,
            UserSession.user_id == user_id,
            UserSession.is_revoked.is_(False),
        )
        .first()
    )
    if not row:
        return False
    row.is_revoked = True
    db.commit()
    return True


def revoke_other_user_sessions(
    db: Session,
    *,
    user_id: uuid.UUID,
    keep_session_id: uuid.UUID,
) -> int:
    """Revoke all active sessions for `user_id` except `keep_session_id`."""
    rows = (
        db.query(UserSession)
        .filter(
            UserSession.user_id == user_id,
            UserSession.id != keep_session_id,
            UserSession.is_revoked.is_(False),
        )
        .all()
    )
    for s in rows:
        s.is_revoked = True
    db.commit()
    return len(rows)

import os
import platform
import shutil
from typing import Any, Dict, Optional, Tuple

import fastapi
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import MAX_LOGIN_LIFETIME
from app.core.storage import get_upload_base_path
from app.core.timezone import now_utc
from app.models.session import UserSession
from app.models.settings import SystemSettings
from app.models.user import User, UserRole
from app.services.telegram_backup_service import get_or_create_telegram_settings


def format_bytes_human(num_bytes: Optional[int]) -> str:
    """Format byte count as a clean human-readable string (B, KB, MB, GB, TB)."""
    if num_bytes is None:
        return "—"
    val = float(max(0, int(num_bytes)))
    units = ("B", "KB", "MB", "GB", "TB")
    idx = 0
    while val >= 1024.0 and idx < len(units) - 1:
        val /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(val)} B"
    return f"{val:.1f} {units[idx]}"


def get_or_create_system_settings(db: Session) -> SystemSettings:
    """Return the singleton SystemSettings row (id=1), creating it if absent."""
    rec = db.query(SystemSettings).filter(SystemSettings.id == 1).first()
    if not rec:
        rec = SystemSettings(
            id=1,
            maintenance_enabled=False,
            maintenance_message=None,
            updated_at=now_utc(),
        )
        db.add(rec)
        db.commit()
        db.refresh(rec)
    return rec


def get_maintenance_state(db: Session) -> Tuple[bool, Optional[str]]:
    """Return (maintenance_enabled, maintenance_message) safely."""
    try:
        row = (
            db.query(SystemSettings.maintenance_enabled, SystemSettings.maintenance_message)
            .filter(SystemSettings.id == 1)
            .first()
        )
        if not row:
            return False, None
        return bool(row[0]), (row[1] or None)
    except Exception:
        return False, None


def set_maintenance_state(
    db: Session,
    *,
    enabled: bool,
    message: Optional[str] = None,
) -> SystemSettings:
    """Enable or disable Maintenance Mode persistently across workers."""
    rec = get_or_create_system_settings(db)
    cleaned_msg = (message or "").strip()
    if len(cleaned_msg) > 500:
        cleaned_msg = cleaned_msg[:500]
    rec.maintenance_enabled = bool(enabled)
    rec.maintenance_message = cleaned_msg or None
    rec.updated_at = now_utc()
    db.commit()
    db.refresh(rec)
    return rec


def disable_maintenance_mode(db: Session) -> SystemSettings:
    """Emergency helper to disable Maintenance Mode while preserving any saved message."""
    rec = get_or_create_system_settings(db)
    rec.maintenance_enabled = False
    rec.updated_at = now_utc()
    db.commit()
    db.refresh(rec)
    return rec


def collect_disk_and_uploads_stats() -> Dict[str, Any]:
    """
    Inspect filesystem disk usage and uploads/ folder size.
    Intended to be offloaded via asyncio.to_thread() from async routes.
    """
    uploads_path = get_upload_base_path()
    uploads_path.mkdir(parents=True, exist_ok=True)

    usage = shutil.disk_usage(str(uploads_path))
    disk_percent = round((usage.used / usage.total) * 100.0, 1) if usage.total > 0 else 0.0

    uploads_bytes = 0
    uploads_files = 0
    for root, _, files in os.walk(str(uploads_path)):
        for fname in files:
            fpath = os.path.join(root, fname)
            try:
                uploads_bytes += os.path.getsize(fpath)
                uploads_files += 1
            except OSError:
                continue

    return {
        "disk_total_bytes": usage.total,
        "disk_used_bytes": usage.used,
        "disk_free_bytes": usage.free,
        "disk_total_pretty": format_bytes_human(usage.total),
        "disk_used_pretty": format_bytes_human(usage.used),
        "disk_free_pretty": format_bytes_human(usage.free),
        "disk_percent": disk_percent,
        "disk_warning": disk_percent > 80.0,
        "uploads_bytes": uploads_bytes,
        "uploads_pretty": format_bytes_human(uploads_bytes),
        "uploads_files": uploads_files,
    }


def collect_db_and_app_stats(db: Session) -> Dict[str, Any]:
    """Collect lightweight PostgreSQL size, session/student counts, backup summary, and runtime info."""
    current_time = now_utc()
    max_login_cutoff = current_time - MAX_LOGIN_LIFETIME

    active_sessions_count = (
        db.query(UserSession)
        .filter(
            UserSession.is_revoked.is_(False),
            UserSession.expires_at > current_time,
            UserSession.created_at > max_login_cutoff,
        )
        .count()
    )
    total_students = db.query(User).filter(User.role == UserRole.STUDENT).count()
    active_students = (
        db.query(User)
        .filter(User.role == UserRole.STUDENT, User.is_active.is_(True))
        .count()
    )

    db_size_bytes: Optional[int] = None
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        try:
            raw_size = db.execute(text("SELECT pg_database_size(current_database())")).scalar()
            if raw_size is not None:
                db_size_bytes = int(raw_size)
        except Exception:
            db_size_bytes = None

    tg_settings = get_or_create_telegram_settings(db)
    sys_settings = get_or_create_system_settings(db)

    return {
        "active_sessions_count": active_sessions_count,
        "total_students": total_students,
        "active_students": active_students,
        "db_size_bytes": db_size_bytes,
        "db_size_pretty": format_bytes_human(db_size_bytes),
        "last_backup_at": tg_settings.last_backup_at,
        "last_backup_success": tg_settings.last_backup_success,
        "last_backup_message": tg_settings.last_backup_message,
        "maintenance_enabled": bool(sys_settings.maintenance_enabled),
        "maintenance_message": sys_settings.maintenance_message or "",
        "maintenance_updated_at": sys_settings.updated_at,
        "environment": settings.ENVIRONMENT,
        "default_timezone": settings.DEFAULT_TIMEZONE,
        "python_version": platform.python_version(),
        "fastapi_version": fastapi.__version__,
    }

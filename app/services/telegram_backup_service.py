import argparse
import base64
import gzip
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import List, Optional, Tuple

import httpx
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine.url import make_url
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.crypto import decrypt_secret, encrypt_secret, mask_bot_token
from app.core.database import SessionLocal, release_db_connection
from app.core.db_runtime import get_effective_database_url, select_pg_tool_for_server
from app.core.storage import get_upload_base_path
from app.core.timezone import get_timezone, now_utc, to_utc
from app.models.base import Base
from app.models.settings import TelegramBackupSettings

logger = logging.getLogger(__name__)

# Leave 5 MB headroom below Telegram Bot API's 50 MB (52,428,800 B) limit for multipart framing.
TELEGRAM_MAX_PART_BYTES = 45 * 1024 * 1024
TELEGRAM_API_BASE = "https://api.telegram.org"
_SCHEDULER_ADVISORY_LOCK_ID = 88421001
_DAILY_TIME_RE = re.compile(r"^(\d{2}):(\d{2})$")


def _omit_bot_url(record: logging.LogRecord) -> bool:
    # HTTPX request logs contain the complete URL, including the bot token.
    message = record.getMessage()
    return "/bot" not in message or "api.telegram.org" not in message


logging.getLogger("httpx").addFilter(_omit_bot_url)


class TelegramBackupValidationError(ValueError):
    """Raised when Telegram backup schedule settings are invalid."""


def parse_daily_time(time_str: Optional[str]) -> Tuple[int, int]:
    """Validate and parse a 24-hour HH:MM string."""
    raw = (time_str or "").strip()
    m = _DAILY_TIME_RE.match(raw)
    if not m:
        raise TelegramBackupValidationError("Daily backup time must be in HH:MM (24-hour) format.")
    hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise TelegramBackupValidationError("Daily backup time must be between 00:00 and 23:59.")
    return hour, minute


def compute_next_run_at(
    rec: TelegramBackupSettings,
    reference_utc: Optional[datetime] = None,
) -> Optional[datetime]:
    """Compute the next scheduled UTC run time in Asia/Tehran or interval mode."""
    if not rec.schedule_enabled:
        return None

    now = to_utc(reference_utc) if reference_utc is not None else now_utc()
    mode = (rec.schedule_mode or "daily").strip().lower()

    if mode == "interval":
        try:
            val = int(rec.interval_value)
        except (TypeError, ValueError):
            raise TelegramBackupValidationError("Backup interval must be a whole number of at least 1.")
        if val < 1:
            raise TelegramBackupValidationError("Backup interval must be at least 1.")
        unit = (rec.interval_unit or "hours").strip().lower()
        if unit == "hours":
            return now + timedelta(hours=val)
        if unit == "days":
            return now + timedelta(days=val)
        raise TelegramBackupValidationError("Backup interval unit must be 'hours' or 'days'.")

    if mode == "daily":
        hour, minute = parse_daily_time(rec.daily_time)
        tz = get_timezone()
        local_now = now.astimezone(tz)
        candidate_local = datetime.combine(local_now.date(), dt_time(hour, minute), tzinfo=tz)
        if candidate_local <= local_now:
            candidate_local = datetime.combine(
                local_now.date() + timedelta(days=1),
                dt_time(hour, minute),
                tzinfo=tz,
            )
        return candidate_local.astimezone(timezone.utc)

    raise TelegramBackupValidationError("Schedule mode must be 'interval' or 'daily'.")


@dataclass
class TelegramDeliveryResult:
    delivered: bool
    skipped: bool
    message: str
    parts_sent: int = 0


_DB_CRED_URL_RE = re.compile(
    r"(postgres(?:ql)?(?:\+[A-Za-z0-9_]+)?://[^:\s@/]+:)[^\s/]+(@)"
)


def _extract_db_password() -> Optional[str]:
    try:
        url_pwd = make_url(get_effective_database_url()).password
    except Exception:
        url_pwd = None
    return url_pwd or settings.POSTGRES_PASSWORD or None


def sanitize_telegram_error(message: str, bot_token: Optional[str] = None) -> str:
    """Redact bot tokens, Telegram bot URLs, and DB credentials from error strings."""
    cleaned = re.sub(r"bot[0-9A-Za-z:_-]+", "bot[REDACTED]", str(message))
    cleaned = _DB_CRED_URL_RE.sub(r"\1[REDACTED]\2", cleaned)
    if bot_token and bot_token.strip():
        cleaned = cleaned.replace(bot_token.strip(), "[REDACTED]")
    db_pwd = _extract_db_password()
    if db_pwd and len(db_pwd) >= 6 and db_pwd.lower() not in ("postgres", "postgresql"):
        cleaned = cleaned.replace(db_pwd, "[REDACTED]")
    return cleaned[:480]


def get_or_create_telegram_settings(db: Session) -> TelegramBackupSettings:
    rec = db.execute(
        select(TelegramBackupSettings).where(TelegramBackupSettings.singleton_key == "default")
    ).scalar_one_or_none()
    if rec is None:
        rec = TelegramBackupSettings(singleton_key="default", enabled=False)
        db.add(rec)
        db.commit()
        db.refresh(rec)
    return rec


def update_telegram_settings(
    db: Session,
    *,
    enabled: bool,
    chat_id: Optional[str],
    new_bot_token: Optional[str] = None,
    clear_bot_token: bool = False,
    schedule_enabled: Optional[bool] = None,
    schedule_mode: Optional[str] = None,
    interval_value: Optional[int] = None,
    interval_unit: Optional[str] = None,
    daily_time: Optional[str] = None,
) -> TelegramBackupSettings:
    rec = get_or_create_telegram_settings(db)
    rec.enabled = bool(enabled)
    clean_chat = (chat_id or "").strip()
    rec.chat_id = clean_chat or None

    if clear_bot_token:
        rec.encrypted_bot_token = None
        rec.bot_token_mask = None
    elif new_bot_token is not None and new_bot_token.strip():
        clean_tok = new_bot_token.strip()
        rec.encrypted_bot_token = encrypt_secret(clean_tok)
        rec.bot_token_mask = mask_bot_token(clean_tok)

    schedule_touched = any(
        arg is not None
        for arg in (schedule_enabled, schedule_mode, interval_value, interval_unit, daily_time)
    )
    if schedule_touched:
        if schedule_enabled is not None:
            rec.schedule_enabled = bool(schedule_enabled)
        if schedule_mode is not None:
            mode_clean = schedule_mode.strip().lower()
            if mode_clean not in ("interval", "daily"):
                raise TelegramBackupValidationError("Schedule mode must be 'interval' or 'daily'.")
            rec.schedule_mode = mode_clean
        if interval_value is not None:
            if int(interval_value) < 1:
                raise TelegramBackupValidationError("Backup interval must be at least 1.")
            rec.interval_value = int(interval_value)
        if interval_unit is not None:
            unit_clean = interval_unit.strip().lower()
            if unit_clean not in ("hours", "days"):
                raise TelegramBackupValidationError("Backup interval unit must be 'hours' or 'days'.")
            rec.interval_unit = unit_clean
        if daily_time is not None:
            hour, minute = parse_daily_time(daily_time)
            rec.daily_time = f"{hour:02d}:{minute:02d}"

        rec.next_run_at = compute_next_run_at(rec)

    rec.updated_at = now_utc()
    db.commit()
    db.refresh(rec)
    return rec


def _get_decrypted_token(rec: TelegramBackupSettings) -> Optional[str]:
    if not rec.encrypted_bot_token:
        return None
    return decrypt_secret(rec.encrypted_bot_token)


def _record_status(
    db: Session,
    rec: TelegramBackupSettings,
    *,
    success: bool,
    message: str,
) -> None:
    rec.last_backup_at = now_utc()
    rec.last_backup_success = success
    rec.last_backup_message = sanitize_telegram_error(message)[:500]
    rec.updated_at = now_utc()
    db.commit()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def split_file_for_telegram(
    file_path: Path,
    output_dir: Path,
    max_part_bytes: int = TELEGRAM_MAX_PART_BYTES,
) -> List[Path]:
    """
    Split file_path into <= max_part_bytes parts if it exceeds max_part_bytes.
    Returns [file_path] if no split is needed, or [part001, part002, ...].
    """
    if max_part_bytes <= 0:
        raise ValueError("max_part_bytes must be positive")
    total_size = file_path.stat().st_size
    if total_size <= max_part_bytes:
        return [file_path]

    output_dir.mkdir(parents=True, exist_ok=True)
    parts: List[Path] = []
    part_idx = 1
    chunk_size = min(1024 * 1024, max_part_bytes)

    with open(file_path, "rb") as src:
        while True:
            part_path = output_dir / f"{file_path.name}.part{part_idx:03d}"
            written = 0
            with open(part_path, "wb") as dst:
                while written < max_part_bytes:
                    to_read = min(chunk_size, max_part_bytes - written)
                    data = src.read(to_read)
                    if not data:
                        break
                    dst.write(data)
                    written += len(data)
            if written == 0:
                if part_path.exists():
                    part_path.unlink()
                break
            parts.append(part_path)
            part_idx += 1

    return parts


def send_test_message(
    bot_token: str,
    chat_id: str,
    client: Optional[httpx.Client] = None,
) -> Tuple[bool, str]:
    """Send a test message via Telegram Bot API."""
    url = f"{TELEGRAM_API_BASE}/bot{bot_token}/sendMessage"
    from app.services.branding_service import get_brand_app_name
    payload = {
        "chat_id": chat_id,
        "text": f"✅ {get_brand_app_name('en')}: Telegram backup connection test succeeded.",
    }
    own_client = client is None
    http_client = client or httpx.Client(timeout=15.0)
    try:
        resp = http_client.post(url, json=payload)
        data = {}
        try:
            data = resp.json()
        except Exception:
            pass
        if resp.status_code == 200 and data.get("ok") is True:
            return True, "Test message delivered to Telegram."
        desc = data.get("description") or f"HTTP {resp.status_code}"
        return False, sanitize_telegram_error(f"Telegram API error: {desc}", bot_token)
    except Exception as exc:
        return False, sanitize_telegram_error(f"Connection failed: {exc}", bot_token)
    finally:
        if own_client:
            http_client.close()


def test_saved_telegram_connection(
    db: Session,
    client: Optional[httpx.Client] = None,
) -> Tuple[bool, str]:
    rec = get_or_create_telegram_settings(db)
    if not rec.chat_id:
        return False, "Target Chat ID is not configured."
    try:
        bot_token = _get_decrypted_token(rec)
    except Exception:
        return False, "Saved Bot Token could not be decrypted. Please re-enter it."
    if not bot_token:
        return False, "Telegram Bot Token is not configured."
    chat_id = rec.chat_id
    release_db_connection(db)
    return send_test_message(bot_token, chat_id, client=client)


def _send_document_part(
    http_client: httpx.Client,
    bot_token: str,
    chat_id: str,
    part_path: Path,
    caption: str,
    *,
    max_rate_limit_retries: int = 3,
    sleep_fn=time.sleep,
) -> None:
    url = f"{TELEGRAM_API_BASE}/bot{bot_token}/sendDocument"
    for attempt in range(max_rate_limit_retries + 1):
        with open(part_path, "rb") as f:
            resp = http_client.post(
                url,
                data={"chat_id": chat_id, "caption": caption[:1024]},
                files={"document": (part_path.name, f, "application/octet-stream")},
            )
        data = {}
        try:
            data = resp.json()
        except Exception:
            pass
        if resp.status_code == 200 and data.get("ok") is True:
            return
        if resp.status_code == 429 and attempt < max_rate_limit_retries:
            retry_after = 2
            params = data.get("parameters")
            if isinstance(params, dict) and params.get("retry_after") is not None:
                try:
                    retry_after = max(1, min(30, int(params["retry_after"])))
                except (TypeError, ValueError):
                    retry_after = 2
            sleep_fn(retry_after)
            continue
        raise RuntimeError("Telegram document upload failed.")


def _encrypt_archive(source: Path, directory: Path) -> Path:
    recipient = (settings.BACKUP_AGE_RECIPIENT or "").strip().strip('"').strip("'")
    if not re.fullmatch(r"age(?:1|1pq1)[023456789acdefghjklmnpqrstuvwxyz]{58,4096}", recipient):
        raise TelegramBackupValidationError("Configure a valid BACKUP_AGE_RECIPIENT before Telegram delivery.")

    encrypted = directory / (source.name + ".age")
    try:
        # Encrypt the bytes even if the caller supplied an encrypted-looking filename.
        with source.open("rb") as plaintext, encrypted.open("xb") as ciphertext:
            subprocess.run(
                ["age", "--encrypt", "--recipient", recipient],
                stdin=plaintext,
                stdout=ciphertext,
                stderr=subprocess.PIPE,
                check=True,
                timeout=900,
            )
        if encrypted.stat().st_size <= source.stat().st_size:
            raise OSError("Incomplete age output")
    except subprocess.CalledProcessError as exc:
        encrypted.unlink(missing_ok=True)
        err_text = (exc.stderr or b"").decode("utf-8", errors="ignore").lower()
        if recipient.startswith("age1pq1") and any(
            marker in err_text
            for marker in ("unknown recipient", "malformed recipient", "invalid recipient")
        ):
            raise TelegramBackupValidationError(
                "Installed age binary does not support post-quantum age1pq1 recipients. Rebuild image or upgrade age to v1.3.0+."
            ) from None
        raise TelegramBackupValidationError("Backup encryption failed. Check age and the public recipient.") from None
    except (OSError, subprocess.SubprocessError):
        encrypted.unlink(missing_ok=True)
        raise TelegramBackupValidationError("Backup encryption failed. Check age and the public recipient.") from None
    return encrypted


def deliver_backup_to_telegram(
    db: Session,
    backup_path: Path,
    *,
    max_part_bytes: int = TELEGRAM_MAX_PART_BYTES,
    client: Optional[httpx.Client] = None,
    inter_part_delay: Optional[float] = None,
    sleep_fn=time.sleep,
) -> TelegramDeliveryResult:
    """
    Encrypt the complete backup archive before splitting or sending it.
    Never raises on disabled, misconfigured, or network/API failures.
    """
    rec = get_or_create_telegram_settings(db)
    if not rec.enabled:
        return TelegramDeliveryResult(
            delivered=False,
            skipped=True,
            message="Telegram backup delivery is disabled.",
        )

    if not backup_path.exists() or not backup_path.is_file():
        msg = "Backup file not found."
        _record_status(db, rec, success=False, message=msg)
        return TelegramDeliveryResult(delivered=False, skipped=False, message=msg)

    if not rec.chat_id:
        msg = "Telegram Chat ID is missing."
        _record_status(db, rec, success=False, message=msg)
        return TelegramDeliveryResult(delivered=False, skipped=False, message=msg)

    bot_token: Optional[str] = None
    try:
        bot_token = _get_decrypted_token(rec)
    except Exception:
        msg = "Saved Bot Token could not be decrypted."
        _record_status(db, rec, success=False, message=msg)
        return TelegramDeliveryResult(delivered=False, skipped=False, message=msg)

    if not bot_token:
        msg = "Telegram Bot Token is missing."
        _record_status(db, rec, success=False, message=msg)
        return TelegramDeliveryResult(delivered=False, skipped=False, message=msg)

    chat_id = rec.chat_id
    release_db_connection(db)
    http_client = client
    try:
        with tempfile.TemporaryDirectory() as tmp_dir:
            backup_path = _encrypt_archive(backup_path, Path(tmp_dir))
            total_size = backup_path.stat().st_size
            full_sha = _sha256_file(backup_path)
            parts = split_file_for_telegram(
                backup_path,
                Path(tmp_dir),
                max_part_bytes=max_part_bytes,
            )
            total_parts = len(parts)
            if http_client is None:
                http_client = httpx.Client(timeout=120.0)
            from app.services.branding_service import get_brand_app_name
            _bk_brand = get_brand_app_name("en")
            for idx, part_path in enumerate(parts, start=1):
                if total_parts == 1:
                    caption = (
                        f"{_bk_brand} Backup\n"
                        f"File: {backup_path.name}\n"
                        f"Size: {total_size} bytes\n"
                        f"SHA256: {full_sha}"
                    )
                else:
                    caption = (
                        f"{_bk_brand} Backup [Part {idx}/{total_parts}]\n"
                        f"Archive: {backup_path.name} ({total_size} bytes)\n"
                        f"Full SHA256: {full_sha}\n"
                        "Restore with scripts/restore.sh and the first part."
                    )
                _send_document_part(
                    http_client,
                    bot_token,
                    chat_id,
                    part_path,
                    caption,
                    sleep_fn=sleep_fn,
                )
                delay_secs = (1.0 if client is None else 0.0) if inter_part_delay is None else inter_part_delay
                if idx < total_parts and delay_secs > 0:
                    sleep_fn(delay_secs)

        ok_msg = f"Delivered {backup_path.name} in {total_parts} part(s) ({total_size} bytes)."
        _record_status(db, rec, success=True, message=ok_msg)
        return TelegramDeliveryResult(
            delivered=True,
            skipped=False,
            message=ok_msg,
            parts_sent=total_parts,
        )
    except Exception as exc:
        err_msg = str(exc) if isinstance(exc, TelegramBackupValidationError) else "Telegram backup delivery failed."
        logger.warning("Telegram backup delivery failed: %s", err_msg)
        _record_status(db, rec, success=False, message=err_msg)
        return TelegramDeliveryResult(
            delivered=False,
            skipped=False,
            message=err_msg,
        )
    finally:
        if client is None and http_client is not None:
            http_client.close()


def _export_db_fallback_json_gz(db: Session, dest_path: Path) -> None:
    """Consistent ORM-level table export when pg_dump is not installed in the web container."""
    payload = {}
    for table in Base.metadata.sorted_tables:
        rows = db.execute(table.select()).mappings().all()
        payload[table.name] = [
            {k: (v.isoformat() if hasattr(v, "isoformat") else str(v) if v is not None else None) for k, v in dict(r).items()}
            for r in rows
        ]
    with gzip.open(dest_path, "wt", encoding="utf-8") as gz:
        json.dump(payload, gz, ensure_ascii=False)


def create_and_deliver_manual_backup(
    db: Session,
    *,
    max_part_bytes: int = TELEGRAM_MAX_PART_BYTES,
    client: Optional[httpx.Client] = None,
) -> TelegramDeliveryResult:
    """Create a snapshot bundle from the running app and deliver it to Telegram."""
    rec = get_or_create_telegram_settings(db)
    if not rec.enabled:
        return TelegramDeliveryResult(
            delivered=False,
            skipped=True,
            message="Enable Telegram backup delivery first.",
        )

    ts = now_utc().strftime("%Y%m%dT%H%M%SZ")
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp_dir = Path(tmp_str)
        staging = tmp_dir / "staging"
        staging.mkdir(parents=True, exist_ok=True)

        db_url = get_effective_database_url()
        is_postgres = db_url.startswith("postgresql") and (
            db.bind is None or db.bind.dialect.name == "postgresql"
        )
        if is_postgres:
            server_major: Optional[int] = None
            if db.bind is not None and db.bind.dialect.name == "postgresql":
                try:
                    ver_num = db.execute(text("SELECT current_setting('server_version_num')::int")).scalar()
                    if ver_num is not None:
                        server_major = int(ver_num) // 10000
                except Exception:
                    server_major = None

            pg_dump_bin, _, tool_err = select_pg_tool_for_server(
                "pg_dump",
                server_major,
                which_fn=shutil.which,
            )
            if not pg_dump_bin:
                msg = (
                    tool_err
                    if tool_err and "older than" in tool_err
                    else "pg_dump is unavailable in the web container; cannot create a restorable PostgreSQL backup (db.dump)."
                )
                rec.last_backup_at = now_utc()
                rec.last_backup_success = False
                rec.last_backup_message = msg
                db.commit()
                return TelegramDeliveryResult(
                    delivered=False,
                    skipped=False,
                    message=msg,
                )
            parsed_url = make_url(db_url)
            db_file = staging / "db.dump"
            pg_dump_cmd = [pg_dump_bin]
            if parsed_url.host:
                pg_dump_cmd.extend(["-h", parsed_url.host])
            if parsed_url.port:
                pg_dump_cmd.extend(["-p", str(parsed_url.port)])
            if parsed_url.username:
                pg_dump_cmd.extend(["-U", parsed_url.username])
            if parsed_url.database:
                pg_dump_cmd.extend(["-d", parsed_url.database])
            pg_dump_cmd.extend(["-F", "c", "-b", "--no-owner", "--no-privileges", "-f", str(db_file)])

            pg_dump_env = os.environ.copy()
            if parsed_url.password:
                pg_dump_env["PGPASSWORD"] = parsed_url.password
            sslmode_val = parsed_url.query.get("sslmode")
            if sslmode_val:
                pg_dump_env["PGSSLMODE"] = str(sslmode_val)

            try:
                subprocess.run(
                    pg_dump_cmd,
                    check=True,
                    capture_output=True,
                    env=pg_dump_env,
                )
            except (OSError, subprocess.SubprocessError):
                err_msg = "PostgreSQL backup failed."
                logger.warning("Telegram backup pg_dump failed: %s", err_msg)
                _record_status(db, rec, success=False, message=err_msg)
                return TelegramDeliveryResult(
                    delivered=False,
                    skipped=False,
                    message=err_msg,
                )
            db_artifact_name = "db.dump"
        else:
            db_file = staging / "db_export.json.gz"
            _export_db_fallback_json_gz(db, db_file)
            db_artifact_name = "db_export.json.gz"

        uploads_tar = staging / "uploads.tar.gz"
        uploads_base = get_upload_base_path()
        with tarfile.open(uploads_tar, "w:gz") as tf:
            tf.add(uploads_base, arcname="uploads")

        meta_file = staging / "metadata.txt"
        meta_file.write_text(
            f"timestamp_utc={ts}\nsource=manual_web_trigger\ndb_artifact={db_artifact_name}\n",
            encoding="utf-8",
        )

        sums_lines = []
        for fname in (db_artifact_name, "uploads.tar.gz", "metadata.txt"):
            sums_lines.append(f"{_sha256_file(staging / fname)}  {fname}")
        (staging / "SHA256SUMS").write_text("\n".join(sums_lines) + "\n", encoding="utf-8")

        bundle_path = tmp_dir / f"valhalla_backup_{ts}.tar.gz"
        with tarfile.open(bundle_path, "w:gz") as tf:
            for item in staging.iterdir():
                tf.add(item, arcname=item.name)

        return deliver_backup_to_telegram(
            db,
            bundle_path,
            max_part_bytes=max_part_bytes,
            client=client,
        )


def run_scheduled_backup_tick(
    db: Session,
    *,
    client: Optional[httpx.Client] = None,
) -> bool:
    """Serialize due checks and delivery independently of ORM transactions."""
    bind = db.get_bind()
    if bind.dialect.name != "postgresql":
        return _run_due_backup(db, client)

    # A separate, non-pooled connection works even with a one-connection ORM pool.
    # The transaction ends and the physical connection closes on every exit path.
    lock_engine = create_engine(bind.url, poolclass=NullPool)
    with lock_engine.begin() as connection:
        if not connection.scalar(
            text("SELECT pg_try_advisory_xact_lock(:lock_id)"),
            {"lock_id": _SCHEDULER_ADVISORY_LOCK_ID},
        ):
            return False
        return _run_due_backup(db, client)


def _run_due_backup(db: Session, client: Optional[httpx.Client]) -> bool:
    rec = get_or_create_telegram_settings(db)
    if not rec.schedule_enabled or not rec.enabled or not rec.chat_id or not rec.encrypted_bot_token:
        return False

    now = now_utc()
    if rec.next_run_at is None:
        rec.next_run_at = compute_next_run_at(rec, now)
        rec.updated_at = now
        db.commit()
        return False

    if now < to_utc(rec.next_run_at):
        return False

    try:
        create_and_deliver_manual_backup(db, client=client)
    except Exception:
        err_msg = "Scheduled Telegram backup failed."
        logger.warning("%s", err_msg)
        try:
            db.rollback()
            rec = get_or_create_telegram_settings(db)
            _record_status(db, rec, success=False, message=err_msg)
        except Exception:
            db.rollback()
            logger.error("Failed to record scheduled Telegram backup status")
    finally:
        # Always advance next_run_at even on failure to prevent 60-second retry loops
        try:
            rec = get_or_create_telegram_settings(db)
            rec.next_run_at = compute_next_run_at(rec, now_utc())
            rec.updated_at = now_utc()
            db.commit()
        except Exception:
            db.rollback()
            raise

    return True


def _cli_main() -> int:
    parser = argparse.ArgumentParser(description="Deliver a backup file to Telegram using DB settings.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--file", type=Path, help="Path to backup file")
    group.add_argument("--age-stdin", "--stdin", dest="stdin", action="store_true",
                       help="Read and encrypt backup bytes from stdin")
    parser.add_argument("--filename", default="valhalla_backup.tar.gz", help="Filename when using --stdin")
    args = parser.parse_args()

    with SessionLocal() as db:
        if args.stdin:
            safe_name = Path(args.filename).name
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,180}", safe_name):
                parser.error("Invalid backup filename.")
            with tempfile.TemporaryDirectory() as tmp_dir:
                target = Path(tmp_dir) / safe_name
                with open(target, "wb") as f:
                    shutil.copyfileobj(sys.stdin.buffer, f)
                res = deliver_backup_to_telegram(db, target)
        else:
            res = deliver_backup_to_telegram(db, args.file)

    print(res.message)
    return 0 if res.delivered or res.skipped else 1


if __name__ == "__main__":
    raise SystemExit(_cli_main())

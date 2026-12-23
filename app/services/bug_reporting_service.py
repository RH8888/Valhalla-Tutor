"""Core domain service for unified manual and automatic bug reporting & Developer Center."""
from __future__ import annotations

import logging
import random
import threading
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from fastapi import UploadFile
from sqlalchemy import desc, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.core.config import settings
from app.core.i18n import format_jalali
from app.core.rate_limit import bug_auto_limiter, bug_manual_limiter
from app.core.storage import delete_stored_file, save_bug_screenshot
from app.core.timezone import now_utc
from app.models.bug_report import (
    BugAuditLog,
    BugReport,
    BugReportAttachment,
    BugReportComment,
    BugReportingSettings,
    BugReportStatus,
    BugSeverity,
    ErrorGroup,
    ErrorGroupStatus,
    ErrorOccurrence,
    ErrorSource,
    default_bug_categories,
)
from app.models.user import User, UserRole
from app.services.bug_sanitizer import (
    build_ai_debug_report,
    compute_error_fingerprint,
    extract_browser_os_family,
    generate_reference_id,
    pseudonymize_user_id,
    sanitize_context,
    sanitize_exception_type,
    sanitize_js_stack,
    sanitize_python_traceback,
    sanitize_route_path,
)
from app.services.notification_service import create_in_app_notification
from app.services.rbac_service import get_user_roles, user_has_permission

_logger = logging.getLogger(__name__)
_CAPTURE_GUARD = threading.local()

_SEVERITY_RANK = {"critical": 4, "high": 3, "medium": 2, "low": 1}
_VALID_SEVERITIES = tuple(_SEVERITY_RANK.keys())
_VALID_ERROR_STATUSES = tuple(s.value for s in ErrorGroupStatus)
_VALID_REPORT_STATUSES = tuple(s.value for s in BugReportStatus)
_MAX_AFFECTED_HASHES = 500
_CORRELATION_WINDOW_MINUTES = 10


class BugReportingError(Exception):
    """Base error for bug reporting operations."""


class BugValidationError(BugReportingError):
    pass


class BugNotFoundError(BugReportingError):
    pass


class BugPermissionError(BugReportingError):
    pass


class BugRateLimitError(BugReportingError):
    pass


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _source_enabled(cfg: BugReportingSettings, source: str) -> bool:
    if not cfg.enabled:
        return False
    if source in (ErrorSource.BACKEND_EXCEPTION.value, ErrorSource.HTTP_5XX.value):
        return bool(cfg.auto_backend_enabled)
    if source in (ErrorSource.FRONTEND_JS.value, ErrorSource.FRONTEND_PROMISE.value):
        return bool(cfg.auto_frontend_enabled)
    if source == ErrorSource.HTMX_API.value:
        return bool(cfg.auto_htmx_api_enabled)
    if source == ErrorSource.WEBSOCKET.value:
        return bool(cfg.auto_websocket_enabled)
    if source == ErrorSource.BACKGROUND_TASK.value:
        return bool(cfg.auto_background_enabled)
    return False


def _default_severity_for_source(source: str, http_status: Optional[int]) -> str:
    if source in (ErrorSource.BACKEND_EXCEPTION.value, ErrorSource.BACKGROUND_TASK.value):
        return BugSeverity.CRITICAL.value
    if source == ErrorSource.HTTP_5XX.value:
        return BugSeverity.HIGH.value if (http_status or 500) >= 500 else BugSeverity.MEDIUM.value
    if source == ErrorSource.WEBSOCKET.value:
        return BugSeverity.HIGH.value
    if source == ErrorSource.HTMX_API.value:
        return BugSeverity.HIGH.value
    return BugSeverity.MEDIUM.value


def _log_bug_audit(
    db: Session,
    *,
    actor_id: Optional[uuid.UUID],
    action: str,
    target_type: str,
    target_id: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
    ip_address: Optional[str] = None,
) -> None:
    db.add(
        BugAuditLog(
            actor_id=actor_id,
            action=action[:64],
            target_type=target_type[:32],
            target_id=target_id[:80] if target_id else None,
            details_json=details or {},
            ip_address=ip_address[:64] if ip_address else None,
        )
    )


def get_or_create_bug_settings(db: Session, *, commit: bool = False) -> BugReportingSettings:
    cfg = db.get(BugReportingSettings, 1)
    if cfg is not None:
        return cfg
    cfg = BugReportingSettings(
        id=1,
        enabled=True,
        manual_reporting_enabled=True,
        auto_backend_enabled=True,
        auto_frontend_enabled=True,
        auto_htmx_api_enabled=True,
        auto_websocket_enabled=True,
        auto_background_enabled=True,
        categories=default_bug_categories(),
        retention_days=60,
        max_occurrences_per_group=50,
        max_total_occurrences=5000,
        sampling_rate=1.0,
        notify_in_app_enabled=True,
        notify_telegram_enabled=False,
        notify_min_severity="high",
        notify_occurrence_threshold=1,
        notify_cooldown_minutes=30,
        manual_rate_limit_per_hour=6,
        auto_rate_limit_per_minute=30,
        max_attachment_size_mb=5,
        max_attachments_per_report=3,
    )
    db.add(cfg)
    try:
        if commit:
            db.commit()
            db.refresh(cfg)
        else:
            db.flush()
    except IntegrityError:
        db.rollback()
        cfg = db.get(BugReportingSettings, 1)
        if cfg is None:
            raise
    return cfg


def update_bug_settings(
    db: Session,
    actor: User,
    *,
    enabled: bool,
    manual_reporting_enabled: bool,
    auto_backend_enabled: bool,
    auto_frontend_enabled: bool,
    auto_htmx_api_enabled: bool,
    auto_websocket_enabled: bool,
    auto_background_enabled: bool,
    retention_days: int,
    max_occurrences_per_group: int,
    max_total_occurrences: int,
    sampling_rate: float,
    notify_in_app_enabled: bool,
    notify_telegram_enabled: bool,
    notify_min_severity: str,
    notify_occurrence_threshold: int,
    notify_cooldown_minutes: int,
    manual_rate_limit_per_hour: int,
    auto_rate_limit_per_minute: int,
    max_attachment_size_mb: int,
    max_attachments_per_report: int,
    categories: Optional[List[Dict[str, str]]] = None,
    ip_address: Optional[str] = None,
) -> BugReportingSettings:
    if not actor.is_owner and not user_has_permission(db, actor, "bugs.configure"):
        raise BugPermissionError("Only the Owner can configure bug reporting settings.")

    cfg = get_or_create_bug_settings(db)
    min_sev = (notify_min_severity or "high").strip().lower()
    if min_sev not in _VALID_SEVERITIES:
        raise BugValidationError("Invalid notification minimum severity.")

    cfg.enabled = bool(enabled)
    cfg.manual_reporting_enabled = bool(manual_reporting_enabled)
    cfg.auto_backend_enabled = bool(auto_backend_enabled)
    cfg.auto_frontend_enabled = bool(auto_frontend_enabled)
    cfg.auto_htmx_api_enabled = bool(auto_htmx_api_enabled)
    cfg.auto_websocket_enabled = bool(auto_websocket_enabled)
    cfg.auto_background_enabled = bool(auto_background_enabled)
    cfg.retention_days = max(7, min(365, int(retention_days)))
    cfg.max_occurrences_per_group = max(5, min(500, int(max_occurrences_per_group)))
    cfg.max_total_occurrences = max(100, min(50000, int(max_total_occurrences)))
    cfg.sampling_rate = round(max(0.05, min(1.0, float(sampling_rate))), 2)
    cfg.notify_in_app_enabled = bool(notify_in_app_enabled)
    cfg.notify_telegram_enabled = bool(notify_telegram_enabled)
    cfg.notify_min_severity = min_sev
    cfg.notify_occurrence_threshold = max(1, min(100, int(notify_occurrence_threshold)))
    cfg.notify_cooldown_minutes = max(1, min(1440, int(notify_cooldown_minutes)))
    cfg.manual_rate_limit_per_hour = max(1, min(60, int(manual_rate_limit_per_hour)))
    cfg.auto_rate_limit_per_minute = max(5, min(300, int(auto_rate_limit_per_minute)))
    cfg.max_attachment_size_mb = max(1, min(15, int(max_attachment_size_mb)))
    cfg.max_attachments_per_report = max(1, min(5, int(max_attachments_per_report)))

    if categories is not None:
        cleaned_cats: List[Dict[str, str]] = []
        seen_keys = set()
        for item in categories:
            key = "".join(ch for ch in str(item.get("key") or "").lower().strip() if ch.isalnum() or ch == "_")[:32]
            l_fa = str(item.get("label_fa") or "").strip()[:60]
            l_en = str(item.get("label_en") or "").strip()[:60]
            if not key or key in seen_keys or (not l_fa and not l_en):
                continue
            seen_keys.add(key)
            cleaned_cats.append({"key": key, "label_fa": l_fa or l_en, "label_en": l_en or l_fa})
        if cleaned_cats:
            cfg.categories = cleaned_cats

    _log_bug_audit(
        db,
        actor_id=actor.id,
        action="BUG_SETTINGS_UPDATED",
        target_type="settings",
        target_id="1",
        details={
            "enabled": cfg.enabled,
            "retention_days": cfg.retention_days,
            "sampling_rate": cfg.sampling_rate,
            "notify_telegram_enabled": cfg.notify_telegram_enabled,
        },
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(cfg)
    return cfg


def get_developer_recipients(db: Session) -> List[User]:
    staff = (
        db.query(User)
        .filter(User.role == UserRole.TUTOR, User.is_active.is_(True))
        .all()
    )
    return [u for u in staff if u.is_owner or user_has_permission(db, u, "bugs.view")]


def get_assignable_developers(db: Session) -> List[User]:
    return get_developer_recipients(db)


def _notify_developers_for_error(
    db: Session,
    cfg: BugReportingSettings,
    group: ErrorGroup,
    *,
    is_regression: bool,
) -> None:
    if not cfg.notify_in_app_enabled and not cfg.notify_telegram_enabled:
        return
    if _SEVERITY_RANK.get(group.severity, 1) < _SEVERITY_RANK.get(cfg.notify_min_severity, 3):
        return
    if not is_regression and group.occurrence_count < int(cfg.notify_occurrence_threshold or 1):
        return

    cur_now = now_utc()
    last_notif = _as_utc(group.last_notified_at)
    if not is_regression and last_notif is not None:
        if (cur_now - last_notif) < timedelta(minutes=int(cfg.notify_cooldown_minutes or 30)):
            return

    title_fa = (
        f"بازگشت خطای {group.latest_reference_id}" if is_regression else f"خطای جدید: {group.latest_reference_id}"
    )
    summary_fa = f"{group.exception_type} در {group.route_template} (تکرار: {group.occurrence_count})"
    link = f"/developer/errors/{group.id}"
    recipients = get_developer_recipients(db)
    for dev in recipients:
        if cfg.notify_in_app_enabled:
            create_in_app_notification(
                db,
                user_id=dev.id,
                category="bugs",
                event_type="bug_regression" if is_regression else "bug_error",
                title=title_fa,
                body=summary_fa,
                link_url=link,
                commit=False,
            )
        if cfg.notify_telegram_enabled and dev.telegram_chat_id:
            try:
                from app.services.telegram_service import send_bug_telegram_notification

                send_bug_telegram_notification(
                    db,
                    user=dev,
                    event_type="bug_regression" if is_regression else "bug_error",
                    idempotency_key=f"bug_err:{group.id}:{group.occurrence_count}:{dev.id}:{'reg' if is_regression else 'std'}",
                    title_fa=title_fa,
                    summary_fa=summary_fa,
                    target_path=link,
                )
            except Exception:
                pass

    group.last_notified_at = cur_now
    group.last_notified_count = group.occurrence_count


def _resolve_user_role_label(db: Session, user: User) -> str:
    """Resolve a concise role label (OWNER, RBAC role slug, or STUDENT) for bug records."""
    if getattr(user, "is_owner", False):
        return "OWNER"
    if user.role == UserRole.TUTOR:
        roles = get_user_roles(db, user.id)
        if roles:
            return roles[0].slug.upper()[:20]
        return "TUTOR"
    return user.role.value if hasattr(user.role, "value") else str(user.role)


def _notify_developers_for_report(
    db: Session,
    cfg: BugReportingSettings,
    report: BugReport,
    *,
    reporter: Optional[User] = None,
) -> None:
    if not cfg.notify_in_app_enabled and not cfg.notify_telegram_enabled:
        return
    uname = reporter.username if reporter else (report.reporter.username if report.reporter else None)
    who = f"@{uname} ({report.reporter_role_label})" if uname else report.reporter_role_label
    title_fa = f"گزارش مشکل جدید: {report.reference_id}"
    summary_fa = f"گزارش‌دهنده: {who} | دسته: {report.category} — {report.title[:90]}"
    link = f"/developer/reports/{report.id}"
    for dev in get_developer_recipients(db):
        if cfg.notify_in_app_enabled:
            create_in_app_notification(
                db,
                user_id=dev.id,
                category="bugs",
                event_type="bug_report_new",
                title=title_fa,
                body=summary_fa,
                link_url=link,
                commit=False,
            )
        if cfg.notify_telegram_enabled and dev.telegram_chat_id:
            try:
                from app.services.telegram_service import send_bug_telegram_notification

                send_bug_telegram_notification(
                    db,
                    user=dev,
                    event_type="bug_report_new",
                    idempotency_key=f"bug_rep:{report.id}:{dev.id}",
                    title_fa=title_fa,
                    summary_fa=summary_fa,
                    target_path=link,
                )
            except Exception:
                pass


def _resolve_target_group(db: Session, group: ErrorGroup) -> ErrorGroup:
    """Follow merged_into_id chain safely (max 5 hops) to avoid creating dead child groups."""
    cur = group
    for _ in range(5):
        if cur.merged_into_id is None:
            return cur
        nxt = db.get(ErrorGroup, cur.merged_into_id)
        if nxt is None or nxt.id == cur.id:
            return cur
        cur = nxt
    return cur


def _enforce_auto_rate_limit(key: str, max_per_minute: int) -> bool:
    bug_auto_limiter.max_requests = max(5, min(300, int(max_per_minute or 30)))
    allowed, _ = bug_auto_limiter.check_allowed(key)
    if not allowed:
        return False
    bug_auto_limiter.record_attempt(key)
    return True


def record_automatic_error(
    db: Session,
    *,
    source: str,
    exception_type: str,
    route_template: str,
    http_method: Optional[str] = None,
    http_status: Optional[int] = None,
    exc: Optional[BaseException] = None,
    raw_js_stack: Optional[str] = None,
    context: Optional[Dict[str, Any]] = None,
    user: Optional[User] = None,
    user_agent: Optional[str] = None,
    severity: Optional[str] = None,
    skip_sampling: bool = False,
) -> Optional[str]:
    """Capture a sanitized automatic error occurrence safely (never raises or recurses)."""
    if getattr(_CAPTURE_GUARD, "active", False):
        return None
    _CAPTURE_GUARD.active = True
    try:
        cfg = get_or_create_bug_settings(db, commit=False)
        if not _source_enabled(cfg, source):
            return None

        safe_route = sanitize_route_path(route_template)
        if safe_route.startswith("/api/bugs") or safe_route == "/bugs" or safe_route.startswith("/bugs/"):
            return None

        rl_key = f"{source}:{user.id if user else 'anon'}"
        if not _enforce_auto_rate_limit(rl_key, cfg.auto_rate_limit_per_minute):
            return None

        eff_severity = (
            severity
            if severity in _VALID_SEVERITIES
            else _default_severity_for_source(source, http_status)
        )
        if (
            not skip_sampling
            and eff_severity in ("low", "medium")
            and float(cfg.sampling_rate) < 1.0
            and random.random() > float(cfg.sampling_rate)
        ):
            return None

        safe_exc_type = sanitize_exception_type(exception_type)
        frames = (
            sanitize_js_stack(raw_js_stack)
            if source in (ErrorSource.FRONTEND_JS.value, ErrorSource.FRONTEND_PROMISE.value, ErrorSource.HTMX_API.value)
            else sanitize_python_traceback(exc)
        )
        fp = compute_error_fingerprint(
            source=source,
            exception_type=safe_exc_type,
            route_template=safe_route,
            frames=frames,
        )

        browser_fam, os_fam = extract_browser_os_family(user_agent)
        merged_ctx = dict(context or {})
        merged_ctx.setdefault("route_template", safe_route)
        merged_ctx.setdefault("release_version", settings.APP_RELEASE)
        if http_method:
            merged_ctx.setdefault("method", http_method)
        if http_status is not None:
            merged_ctx.setdefault("status_code", http_status)
        if user_agent:
            merged_ctx.setdefault("browser_family", browser_fam)
            merged_ctx.setdefault("os_family", os_fam)
        safe_ctx = sanitize_context(merged_ctx)

        pseudo_hash = pseudonymize_user_id(user.id) if user else None
        role_label = _resolve_user_role_label(db, user) if user else None
        cur_now = now_utc()
        ref_id = generate_reference_id("ERR")

        existing = db.query(ErrorGroup).filter(ErrorGroup.fingerprint == fp).first()
        is_regression = False
        if existing is None:
            title = f"{safe_exc_type} on {safe_route}"[:240]
            group = ErrorGroup(
                fingerprint=fp,
                source=source,
                exception_type=safe_exc_type,
                title=title,
                route_template=safe_route,
                severity=eff_severity,
                status=ErrorGroupStatus.OPEN.value,
                first_seen_at=cur_now,
                last_seen_at=cur_now,
                occurrence_count=1,
                affected_user_hashes=[pseudo_hash] if pseudo_hash else [],
                affected_users_count=1 if pseudo_hash else 0,
                latest_release=settings.APP_RELEASE,
                latest_reference_id=ref_id,
            )
            db.add(group)
            db.flush()
        else:
            group = _resolve_target_group(db, existing)
            group.occurrence_count = int(group.occurrence_count or 0) + 1
            group.last_seen_at = cur_now
            group.latest_release = settings.APP_RELEASE
            group.latest_reference_id = ref_id
            if _SEVERITY_RANK.get(eff_severity, 1) > _SEVERITY_RANK.get(group.severity, 1):
                group.severity = eff_severity
            if pseudo_hash:
                hashes = list(group.affected_user_hashes or [])
                if pseudo_hash not in hashes:
                    if len(hashes) < _MAX_AFFECTED_HASHES:
                        hashes.append(pseudo_hash)
                    group.affected_user_hashes = hashes
                    group.affected_users_count = max(int(group.affected_users_count or 0) + 1, len(hashes))
            if group.status == ErrorGroupStatus.RESOLVED.value:
                group.status = ErrorGroupStatus.REGRESSED.value
                group.regression_count = int(group.regression_count or 0) + 1
                is_regression = True
                _log_bug_audit(
                    db,
                    actor_id=None,
                    action="AUTO_REGRESSION_DETECTED",
                    target_type="error_group",
                    target_id=str(group.id),
                    details={"reference_id": ref_id, "release": settings.APP_RELEASE},
                )

        occ = ErrorOccurrence(
            reference_id=ref_id,
            group_id=group.id,
            source=source,
            exception_type=safe_exc_type,
            route_template=safe_route,
            http_method=safe_ctx.get("method"),
            http_status=safe_ctx.get("status_code"),
            release_version=settings.APP_RELEASE,
            user_pseudo_hash=pseudo_hash,
            user_role_label=role_label,
            stack_frames_json=frames,
            context_json=safe_ctx,
            occurred_at=cur_now,
        )
        db.add(occ)
        db.flush()

        # Bound per-group occurrences
        max_per_group = int(cfg.max_occurrences_per_group or 50)
        keep_ids = [
            row[0]
            for row in db.query(ErrorOccurrence.id)
            .filter(ErrorOccurrence.group_id == group.id)
            .order_by(ErrorOccurrence.occurred_at.desc())
            .limit(max_per_group)
            .all()
        ]
        if keep_ids:
            db.query(ErrorOccurrence).filter(
                ErrorOccurrence.group_id == group.id,
                ErrorOccurrence.id.notin_(keep_ids),
            ).delete(synchronize_session=False)

        _notify_developers_for_error(db, cfg, group, is_regression=is_regression)
        db.commit()
        return ref_id
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        _logger.debug("Bug auto-capture skipped safely.", exc_info=True)
        return None
    finally:
        _CAPTURE_GUARD.active = False


def create_manual_bug_report(
    db: Session,
    reporter: User,
    *,
    category: str,
    title: str,
    description: str,
    reproduction_steps: Optional[str] = None,
    context: Optional[Dict[str, Any]] = None,
    error_reference_id: Optional[str] = None,
    attachments: Optional[Sequence[UploadFile]] = None,
    user_agent: Optional[str] = None,
) -> BugReport:
    """Create a user-submitted bug report with rate limit, screenshot validation & auto-correlation."""
    cfg = get_or_create_bug_settings(db)
    if not cfg.enabled or not cfg.manual_reporting_enabled:
        raise BugValidationError("Manual bug reporting is currently disabled.")

    bug_manual_limiter.max_requests = max(1, min(60, int(cfg.manual_rate_limit_per_hour or 6)))
    rl_key = f"user:{reporter.id}"
    allowed, retry_after = bug_manual_limiter.check_allowed(rl_key)
    if not allowed:
        raise BugRateLimitError(f"Too many reports submitted. Please retry in {retry_after} seconds.")

    clean_title = (title or "").strip()[:160]
    clean_desc = (description or "").strip()[:4000]
    if len(clean_title) < 3:
        raise BugValidationError("Title must be at least 3 characters.")
    if len(clean_desc) < 5:
        raise BugValidationError("Description must be at least 5 characters.")

    valid_cats = {c.get("key") for c in (cfg.categories or default_bug_categories())}
    clean_cat = (category or "other").strip().lower()
    if clean_cat not in valid_cats:
        clean_cat = "other"

    clean_steps = (reproduction_steps or "").strip()[:3000] or None

    # Sanitize untrusted browser context
    browser_fam, os_fam = extract_browser_os_family(user_agent)
    raw_ctx = dict(context or {})
    raw_ctx.setdefault("release_version", settings.APP_RELEASE)
    if user_agent:
        raw_ctx.setdefault("browser_family", browser_fam)
        raw_ctx.setdefault("os_family", os_fam)
    safe_ctx = sanitize_context(raw_ctx)

    # Correlate to ErrorGroup reliably (explicit ref -> recent same-user same-route occurrence)
    linked_group_id: Optional[uuid.UUID] = None
    linked_ref: Optional[str] = None
    clean_err_ref = (error_reference_id or "").strip().upper()[:24]
    if clean_err_ref:
        occ = db.query(ErrorOccurrence).filter(ErrorOccurrence.reference_id == clean_err_ref).first()
        if occ is not None:
            linked_group_id = occ.group_id
            linked_ref = occ.reference_id
        else:
            grp = db.query(ErrorGroup).filter(ErrorGroup.latest_reference_id == clean_err_ref).first()
            if grp is not None:
                linked_group_id = grp.id
                linked_ref = clean_err_ref

    if linked_group_id is None and safe_ctx.get("route_template"):
        pseudo_hash = pseudonymize_user_id(reporter.id)
        cutoff = now_utc() - timedelta(minutes=_CORRELATION_WINDOW_MINUTES)
        occ = (
            db.query(ErrorOccurrence)
            .filter(
                ErrorOccurrence.user_pseudo_hash == pseudo_hash,
                ErrorOccurrence.route_template == safe_ctx["route_template"],
                ErrorOccurrence.occurred_at >= cutoff,
            )
            .order_by(ErrorOccurrence.occurred_at.desc())
            .first()
        )
        if occ is not None:
            linked_group_id = occ.group_id
            linked_ref = occ.reference_id

    # Validate & store screenshots
    valid_uploads = [u for u in (attachments or []) if u and getattr(u, "filename", None)]
    max_att = int(cfg.max_attachments_per_report or 3)
    if len(valid_uploads) > max_att:
        raise BugValidationError(f"You can attach at most {max_att} screenshot(s).")

    stored_files: List[Tuple[str, str, str, int]] = []
    try:
        for upload in valid_uploads:
            stored_files.append(save_bug_screenshot(upload, max_size_mb=cfg.max_attachment_size_mb))

        role_label = _resolve_user_role_label(db, reporter)
        report = BugReport(
            reference_id=generate_reference_id("BUG"),
            reporter_id=reporter.id,
            reporter_role_label=role_label,
            category=clean_cat,
            title=clean_title,
            description=clean_desc,
            reproduction_steps=clean_steps,
            severity=BugSeverity.MEDIUM.value if linked_group_id is None else BugSeverity.HIGH.value,
            status=BugReportStatus.OPEN.value,
            linked_error_group_id=linked_group_id,
            linked_error_reference_id=linked_ref,
            context_json=safe_ctx,
        )
        db.add(report)
        db.flush()

        for sp, orig_name, mime, size_b in stored_files:
            db.add(
                BugReportAttachment(
                    report_id=report.id,
                    storage_path=sp,
                    original_name=orig_name,
                    mime_type=mime,
                    size_bytes=size_b,
                )
            )

        _notify_developers_for_report(db, cfg, report, reporter=reporter)
        bug_manual_limiter.record_attempt(rl_key)
        db.commit()
        db.refresh(report)
        return report
    except Exception:
        db.rollback()
        for sp, *_ in stored_files:
            delete_stored_file(sp)
        raise


# ---------------------------------------------------------------------------
# Reporter Queries & Actions
# ---------------------------------------------------------------------------

def list_user_bug_reports(db: Session, user_id: uuid.UUID) -> List[BugReport]:
    return (
        db.query(BugReport)
        .filter(BugReport.reporter_id == user_id)
        .order_by(BugReport.created_at.desc())
        .limit(100)
        .all()
    )


def get_user_bug_report_for_reporter(
    db: Session, user_id: uuid.UUID, report_id: uuid.UUID
) -> Tuple[BugReport, List[BugReportComment]]:
    report = (
        db.query(BugReport)
        .options(joinedload(BugReport.attachments))
        .filter(BugReport.id == report_id, BugReport.reporter_id == user_id)
        .first()
    )
    if report is None:
        raise BugNotFoundError("Bug report not found.")
    public_comments = (
        db.query(BugReportComment)
        .options(joinedload(BugReportComment.author))
        .filter(
            BugReportComment.report_id == report.id,
            BugReportComment.is_internal.is_(False),
        )
        .order_by(BugReportComment.created_at.asc())
        .all()
    )
    return report, public_comments


def add_reporter_comment(
    db: Session, user: User, report_id: uuid.UUID, body: str
) -> BugReportComment:
    report = db.query(BugReport).filter(BugReport.id == report_id, BugReport.reporter_id == user.id).first()
    if report is None:
        raise BugNotFoundError("Bug report not found.")
    clean_body = (body or "").strip()[:2000]
    if not clean_body:
        raise BugValidationError("Comment cannot be empty.")
    role_label = _resolve_user_role_label(db, user)
    comment = BugReportComment(
        report_id=report.id,
        author_id=user.id,
        author_role_label=role_label,
        is_internal=False,
        body=clean_body,
    )
    db.add(comment)
    if report.status == BugReportStatus.NEEDS_INFO.value:
        report.status = BugReportStatus.OPEN.value
    report.updated_at = now_utc()
    db.commit()
    db.refresh(comment)
    return comment


def confirm_bug_report_resolution(
    db: Session, user: User, report_id: uuid.UUID, *, confirmed: bool
) -> BugReport:
    report = db.query(BugReport).filter(BugReport.id == report_id, BugReport.reporter_id == user.id).first()
    if report is None:
        raise BugNotFoundError("Bug report not found.")
    if report.status not in (BugReportStatus.RESOLVED.value, BugReportStatus.CLOSED.value):
        raise BugValidationError("This report is not awaiting confirmation.")
    if confirmed:
        report.status = BugReportStatus.CONFIRMED.value
        report.reporter_confirmed_at = now_utc()
    else:
        report.status = BugReportStatus.OPEN.value
        report.reporter_confirmed_at = None
        if report.linked_error_group_id:
            grp = db.get(ErrorGroup, report.linked_error_group_id)
            if grp and grp.status == ErrorGroupStatus.RESOLVED.value:
                grp.status = ErrorGroupStatus.REGRESSED.value
                grp.regression_count = int(grp.regression_count or 0) + 1
    _log_bug_audit(
        db,
        actor_id=user.id,
        action="REPORT_CONFIRMED" if confirmed else "REPORT_REOPENED_BY_REPORTER",
        target_type="bug_report",
        target_id=str(report.id),
    )
    db.commit()
    db.refresh(report)
    return report


# ---------------------------------------------------------------------------
# Developer Center Queries & Triage
# ---------------------------------------------------------------------------

def _build_14day_frequency_series(
    db: Session,
    *,
    group_id: Optional[uuid.UUID] = None,
    locale: str = "fa",
) -> List[Dict[str, Any]]:
    today = now_utc().date()
    start_day = today - timedelta(days=13)
    start_dt = datetime(start_day.year, start_day.month, start_day.day, tzinfo=timezone.utc)
    q = db.query(ErrorOccurrence.occurred_at).filter(ErrorOccurrence.occurred_at >= start_dt)
    if group_id is not None:
        q = q.filter(ErrorOccurrence.group_id == group_id)
    counts: Dict[date, int] = {}
    for (ts,) in q.all():
        utc_ts = _as_utc(ts)
        if utc_ts:
            d = utc_ts.date()
            counts[d] = counts.get(d, 0) + 1
    series: List[Dict[str, Any]] = []
    for i in range(14):
        d = start_day + timedelta(days=i)
        label = format_jalali(d)[5:] if locale == "fa" else d.strftime("%b %d")
        series.append({"date": d.isoformat(), "label": label, "count": counts.get(d, 0)})
    return series


def get_developer_dashboard(
    db: Session,
    *,
    tab: str = "errors",
    status_filter: str = "active",
    severity: str = "",
    source: str = "",
    search: str = "",
    assigned_to: Optional[uuid.UUID] = None,
    page: int = 1,
    per_page: int = 20,
    locale: str = "fa",
) -> Dict[str, Any]:
    safe_tab = "reports" if tab == "reports" else "errors"
    safe_page = max(1, int(page or 1))
    safe_per = max(5, min(100, int(per_page or 20)))

    open_errors = int(
        db.query(func.count(ErrorGroup.id))
        .filter(
            ErrorGroup.merged_into_id.is_(None),
            ErrorGroup.status.in_(("open", "investigating", "regressed")),
        )
        .scalar()
        or 0
    )
    regressed_errors = int(
        db.query(func.count(ErrorGroup.id))
        .filter(ErrorGroup.merged_into_id.is_(None), ErrorGroup.status == "regressed")
        .scalar()
        or 0
    )
    open_reports = int(
        db.query(func.count(BugReport.id))
        .filter(BugReport.status.in_(("open", "in_progress", "needs_info")))
        .scalar()
        or 0
    )
    last_24h = int(
        db.query(func.count(ErrorOccurrence.id))
        .filter(ErrorOccurrence.occurred_at >= now_utc() - timedelta(hours=24))
        .scalar()
        or 0
    )

    chart_series = _build_14day_frequency_series(db, locale=locale)

    items: List[Any] = []
    total = 0
    if safe_tab == "errors":
        q = db.query(ErrorGroup).options(joinedload(ErrorGroup.assigned_to)).filter(ErrorGroup.merged_into_id.is_(None))
        if status_filter == "active":
            q = q.filter(ErrorGroup.status.in_(("open", "investigating", "regressed")))
        elif status_filter in _VALID_ERROR_STATUSES:
            q = q.filter(ErrorGroup.status == status_filter)
        if severity in _VALID_SEVERITIES:
            q = q.filter(ErrorGroup.severity == severity)
        if source:
            q = q.filter(ErrorGroup.source == source)
        if assigned_to:
            q = q.filter(ErrorGroup.assigned_to_id == assigned_to)
        if search.strip():
            pat = f"%{search.strip()}%"
            q = q.filter(
                or_(
                    ErrorGroup.title.ilike(pat),
                    ErrorGroup.exception_type.ilike(pat),
                    ErrorGroup.route_template.ilike(pat),
                    ErrorGroup.latest_reference_id.ilike(pat),
                )
            )
        total = int(q.count() or 0)
        items = q.order_by(desc(ErrorGroup.last_seen_at)).offset((safe_page - 1) * safe_per).limit(safe_per).all()
    else:
        q = db.query(BugReport).options(
            joinedload(BugReport.reporter),
            joinedload(BugReport.assigned_to),
            joinedload(BugReport.linked_error_group),
        )
        if status_filter == "active":
            q = q.filter(BugReport.status.in_(("open", "in_progress", "needs_info")))
        elif status_filter in _VALID_REPORT_STATUSES:
            q = q.filter(BugReport.status == status_filter)
        if severity in _VALID_SEVERITIES:
            q = q.filter(BugReport.severity == severity)
        if assigned_to:
            q = q.filter(BugReport.assigned_to_id == assigned_to)
        if search.strip():
            pat = f"%{search.strip()}%"
            q = q.filter(
                or_(
                    BugReport.title.ilike(pat),
                    BugReport.reference_id.ilike(pat),
                    BugReport.linked_error_reference_id.ilike(pat),
                )
            )
        total = int(q.count() or 0)
        items = q.order_by(desc(BugReport.created_at)).offset((safe_page - 1) * safe_per).limit(safe_per).all()

    total_pages = max(1, (total + safe_per - 1) // safe_per)
    return {
        "tab": safe_tab,
        "kpis": {
            "open_errors": open_errors,
            "regressed_errors": regressed_errors,
            "open_reports": open_reports,
            "occurrences_24h": last_24h,
        },
        "chart_series": chart_series,
        "items": items,
        "total": total,
        "page": safe_page,
        "per_page": safe_per,
        "total_pages": total_pages,
        "developers": get_assignable_developers(db),
        "cfg": get_or_create_bug_settings(db),
    }


def get_error_group_detail(
    db: Session, group_id: uuid.UUID, *, locale: str = "fa"
) -> Dict[str, Any]:
    group = (
        db.query(ErrorGroup)
        .options(joinedload(ErrorGroup.assigned_to), joinedload(ErrorGroup.resolved_by))
        .filter(ErrorGroup.id == group_id)
        .first()
    )
    if group is None:
        raise BugNotFoundError("Error group not found.")
    occurrences = (
        db.query(ErrorOccurrence)
        .filter(ErrorOccurrence.group_id == group.id)
        .order_by(ErrorOccurrence.occurred_at.desc())
        .limit(25)
        .all()
    )
    linked_reports = (
        db.query(BugReport)
        .options(joinedload(BugReport.reporter))
        .filter(BugReport.linked_error_group_id == group.id)
        .order_by(BugReport.created_at.desc())
        .all()
    )
    notes = (
        db.query(BugReportComment)
        .options(joinedload(BugReportComment.author))
        .filter(BugReportComment.error_group_id == group.id)
        .order_by(BugReportComment.created_at.asc())
        .all()
    )
    merge_targets = (
        db.query(ErrorGroup)
        .filter(ErrorGroup.id != group.id, ErrorGroup.merged_into_id.is_(None))
        .order_by(ErrorGroup.last_seen_at.desc())
        .limit(30)
        .all()
    )
    return {
        "group": group,
        "occurrences": occurrences,
        "linked_reports": linked_reports,
        "notes": notes,
        "merge_targets": merge_targets,
        "chart_series": _build_14day_frequency_series(db, group_id=group.id, locale=locale),
        "developers": get_assignable_developers(db),
        "debug_report_md": build_ai_debug_report(
            group=group, occurrences=occurrences, linked_reports=linked_reports
        ),
    }


def get_bug_report_detail_for_dev(db: Session, report_id: uuid.UUID) -> Dict[str, Any]:
    report = (
        db.query(BugReport)
        .options(
            joinedload(BugReport.reporter),
            joinedload(BugReport.attachments),
            joinedload(BugReport.assigned_to),
            joinedload(BugReport.linked_error_group),
        )
        .filter(BugReport.id == report_id)
        .first()
    )
    if report is None:
        raise BugNotFoundError("Bug report not found.")
    comments = (
        db.query(BugReportComment)
        .options(joinedload(BugReportComment.author))
        .filter(BugReportComment.report_id == report.id)
        .order_by(BugReportComment.created_at.asc())
        .all()
    )
    linked_occs: List[ErrorOccurrence] = []
    if report.linked_error_group_id:
        linked_occs = (
            db.query(ErrorOccurrence)
            .filter(ErrorOccurrence.group_id == report.linked_error_group_id)
            .order_by(ErrorOccurrence.occurred_at.desc())
            .limit(3)
            .all()
        )
    recent_groups = (
        db.query(ErrorGroup)
        .filter(ErrorGroup.merged_into_id.is_(None))
        .order_by(ErrorGroup.last_seen_at.desc())
        .limit(30)
        .all()
    )
    return {
        "report": report,
        "comments": comments,
        "recent_groups": recent_groups,
        "developers": get_assignable_developers(db),
        "debug_report_md": build_ai_debug_report(
            group=report.linked_error_group,
            occurrences=linked_occs,
            report=report,
        ),
    }


def update_error_group(
    db: Session,
    actor: User,
    group_id: uuid.UUID,
    *,
    status_val: Optional[str] = None,
    severity: Optional[str] = None,
    assigned_to_id: Optional[uuid.UUID] = None,
    clear_assignee: bool = False,
    ip_address: Optional[str] = None,
) -> ErrorGroup:
    group = db.get(ErrorGroup, group_id)
    if group is None:
        raise BugNotFoundError("Error group not found.")
    changes: Dict[str, Any] = {}
    if status_val and status_val in _VALID_ERROR_STATUSES and status_val != group.status:
        changes["status"] = f"{group.status}->{status_val}"
        group.status = status_val
        if status_val == ErrorGroupStatus.RESOLVED.value:
            group.resolved_at = now_utc()
            group.resolved_by_id = actor.id
            group.resolved_release = settings.APP_RELEASE
        elif status_val == ErrorGroupStatus.REGRESSED.value:
            group.regression_count = int(group.regression_count or 0) + 1
    if severity and severity in _VALID_SEVERITIES and severity != group.severity:
        changes["severity"] = f"{group.severity}->{severity}"
        group.severity = severity
    if clear_assignee:
        group.assigned_to_id = None
        changes["assigned_to_id"] = None
    elif assigned_to_id is not None:
        group.assigned_to_id = assigned_to_id
        changes["assigned_to_id"] = str(assigned_to_id)
    if changes:
        _log_bug_audit(
            db,
            actor_id=actor.id,
            action="ERROR_GROUP_TRIAGED",
            target_type="error_group",
            target_id=str(group.id),
            details=changes,
            ip_address=ip_address,
        )
        db.commit()
        db.refresh(group)
    return group


def merge_error_groups(
    db: Session,
    actor: User,
    source_group_id: uuid.UUID,
    target_group_id: uuid.UUID,
    *,
    ip_address: Optional[str] = None,
) -> ErrorGroup:
    if source_group_id == target_group_id:
        raise BugValidationError("Cannot merge an error group into itself.")
    src = db.get(ErrorGroup, source_group_id)
    tgt = db.get(ErrorGroup, target_group_id)
    if src is None or tgt is None:
        raise BugNotFoundError("Error group not found.")
    tgt = _resolve_target_group(db, tgt)
    if src.id == tgt.id:
        raise BugValidationError("Cannot merge an error group into itself.")

    db.query(ErrorOccurrence).filter(ErrorOccurrence.group_id == src.id).update(
        {"group_id": tgt.id}, synchronize_session=False
    )
    db.query(BugReport).filter(BugReport.linked_error_group_id == src.id).update(
        {"linked_error_group_id": tgt.id}, synchronize_session=False
    )

    tgt.occurrence_count = int(tgt.occurrence_count or 0) + int(src.occurrence_count or 0)
    merged_hashes = list(tgt.affected_user_hashes or [])
    for h in src.affected_user_hashes or []:
        if h not in merged_hashes and len(merged_hashes) < _MAX_AFFECTED_HASHES:
            merged_hashes.append(h)
    tgt.affected_user_hashes = merged_hashes
    tgt.affected_users_count = max(int(tgt.affected_users_count or 0), len(merged_hashes))
    src_last = _as_utc(src.last_seen_at)
    tgt_last = _as_utc(tgt.last_seen_at)
    if src_last and (tgt_last is None or src_last > tgt_last):
        tgt.last_seen_at = src_last
        tgt.latest_reference_id = src.latest_reference_id
    src.merged_into_id = tgt.id
    src.status = ErrorGroupStatus.IGNORED.value

    _log_bug_audit(
        db,
        actor_id=actor.id,
        action="ERROR_GROUP_MERGED",
        target_type="error_group",
        target_id=str(tgt.id),
        details={"merged_from": str(src.id)},
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(tgt)
    return tgt


def add_error_group_note(
    db: Session, actor: User, group_id: uuid.UUID, body: str
) -> BugReportComment:
    group = db.get(ErrorGroup, group_id)
    if group is None:
        raise BugNotFoundError("Error group not found.")
    clean = (body or "").strip()[:3000]
    if not clean:
        raise BugValidationError("Note cannot be empty.")
    note = BugReportComment(
        error_group_id=group.id,
        author_id=actor.id,
        author_role_label="OWNER" if actor.is_owner else "DEVELOPER",
        is_internal=True,
        body=clean,
    )
    db.add(note)
    db.commit()
    db.refresh(note)
    return note


def update_bug_report_triage(
    db: Session,
    actor: User,
    report_id: uuid.UUID,
    *,
    status_val: Optional[str] = None,
    severity: Optional[str] = None,
    assigned_to_id: Optional[uuid.UUID] = None,
    clear_assignee: bool = False,
    linked_error_group_id: Optional[uuid.UUID] = None,
    ip_address: Optional[str] = None,
) -> BugReport:
    report = db.get(BugReport, report_id)
    if report is None:
        raise BugNotFoundError("Bug report not found.")
    old_status = report.status
    if status_val and status_val in _VALID_REPORT_STATUSES:
        report.status = status_val
        if status_val == BugReportStatus.RESOLVED.value:
            report.resolved_at = now_utc()
            report.resolved_by_id = actor.id
    if severity and severity in _VALID_SEVERITIES:
        report.severity = severity
    if clear_assignee:
        report.assigned_to_id = None
    elif assigned_to_id is not None:
        report.assigned_to_id = assigned_to_id
    if linked_error_group_id is not None:
        grp = db.get(ErrorGroup, linked_error_group_id)
        if grp:
            report.linked_error_group_id = grp.id
            report.linked_error_reference_id = grp.latest_reference_id

    if status_val == BugReportStatus.RESOLVED.value and old_status != BugReportStatus.RESOLVED.value:
        create_in_app_notification(
            db,
            user_id=report.reporter_id,
            category="bugs",
            event_type="bug_report_resolved",
            title=f"گزارش مشکل {report.reference_id} برطرف شد",
            body="لطفاً وضعیت را بررسی و رفع مشکل را تأیید کنید.",
            link_url=f"/bugs/my-reports/{report.id}",
            commit=False,
        )

    _log_bug_audit(
        db,
        actor_id=actor.id,
        action="BUG_REPORT_TRIAGED",
        target_type="bug_report",
        target_id=str(report.id),
        details={"status": report.status, "severity": report.severity},
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(report)
    return report


def add_developer_report_comment(
    db: Session,
    actor: User,
    report_id: uuid.UUID,
    *,
    body: str,
    is_internal: bool,
) -> BugReportComment:
    report = db.get(BugReport, report_id)
    if report is None:
        raise BugNotFoundError("Bug report not found.")
    clean = (body or "").strip()[:3000]
    if not clean:
        raise BugValidationError("Comment cannot be empty.")
    comment = BugReportComment(
        report_id=report.id,
        author_id=actor.id,
        author_role_label="OWNER" if actor.is_owner else "DEVELOPER",
        is_internal=bool(is_internal),
        body=clean,
    )
    db.add(comment)
    if not is_internal:
        create_in_app_notification(
            db,
            user_id=report.reporter_id,
            category="bugs",
            event_type="bug_report_reply",
            title=f"پاسخ جدید برای گزارش {report.reference_id}",
            body=clean[:120],
            link_url=f"/bugs/my-reports/{report.id}",
            commit=False,
        )
    report.updated_at = now_utc()
    db.commit()
    db.refresh(comment)
    return comment


def run_bug_retention_cleanup(
    db: Session, *, actor: Optional[User] = None
) -> Dict[str, int]:
    """Prune old occurrences, resolved/ignored groups, and cap global occurrences for bounded storage."""
    cfg = get_or_create_bug_settings(db)
    cutoff = now_utc() - timedelta(days=int(cfg.retention_days or 60))

    deleted_occ = (
        db.query(ErrorOccurrence)
        .filter(ErrorOccurrence.occurred_at < cutoff)
        .delete(synchronize_session=False)
    )
    # Global cap on ErrorOccurrence rows
    total_occ = int(db.query(func.count(ErrorOccurrence.id)).scalar() or 0)
    max_total = int(cfg.max_total_occurrences or 5000)
    capped_occ = 0
    if total_occ > max_total:
        excess = total_occ - max_total
        old_ids = [
            r[0]
            for r in db.query(ErrorOccurrence.id)
            .order_by(ErrorOccurrence.occurred_at.asc())
            .limit(excess)
            .all()
        ]
        if old_ids:
            capped_occ = (
                db.query(ErrorOccurrence)
                .filter(ErrorOccurrence.id.in_(old_ids))
                .delete(synchronize_session=False)
            )

    deleted_groups = (
        db.query(ErrorGroup)
        .filter(
            ErrorGroup.status.in_(("resolved", "ignored")),
            ErrorGroup.last_seen_at < cutoff,
        )
        .delete(synchronize_session=False)
    )

    cfg.last_cleanup_at = now_utc()
    _log_bug_audit(
        db,
        actor_id=actor.id if actor else None,
        action="BUG_RETENTION_CLEANUP",
        target_type="system",
        target_id="cleanup",
        details={
            "deleted_occurrences": int(deleted_occ or 0),
            "capped_occurrences": int(capped_occ or 0),
            "deleted_groups": int(deleted_groups or 0),
        },
    )
    db.commit()
    return {
        "deleted_occurrences": int(deleted_occ or 0),
        "capped_occurrences": int(capped_occ or 0),
        "deleted_groups": int(deleted_groups or 0),
    }

"""Read-only, per-tab View as Student preview service with strict RBAC & audit logging."""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, FrozenSet, List, Optional, Tuple
from urllib.parse import urlencode, urlsplit

from fastapi import HTTPException, Request, status
from sqlalchemy.orm import Session, joinedload

from app.core.security import generate_session_token, hash_session_token, is_safe_redirect_url
from app.core.timezone import now_utc
from app.models.session import UserSession
from app.models.settings import SystemSettings
from app.models.user import User, UserRole
from app.models.workspace_ux import StudentPreviewAuditLog, StudentPreviewSession
from app.services.rbac_service import (
    can_access_student,
    get_accessible_student_ids,
    get_effective_permissions,
    user_has_permission,
)

PREVIEW_QUERY_PARAM = "_pv"
PREVIEW_HEADER_NAME = "X-Student-Preview-Token"
PREVIEW_EMBED_PARAM = "_pv_embed"
DEFAULT_PREVIEW_TTL_MINUTES = 30
MIN_PREVIEW_TTL_MINUTES = 5
MAX_PREVIEW_TTL_MINUTES = 120
DEFAULT_PALETTE_MAX_RESULTS = 6
MIN_PALETTE_MAX_RESULTS = 3
MAX_PALETTE_MAX_RESULTS = 15

# Paths where preview switches current_user -> student
_STUDENT_SWAP_PREFIXES = ("/student/", "/api/analytics/my-progress")
_PREVIEW_ALLOWED_MUTATION_PATHS = frozenset({"/tutor/preview/exit", "/tutor/preview/switch"})

_ALWAYS_RESTRICTED_PATTERNS = (
    re.compile(r"^/student/sessions(?:/|$)"),
    re.compile(r"^/student/practice-exams/[^/]+/(?:start|take|booklet)(?:/|$)"),
    re.compile(r"^/student/billing/(?:pay|callback)(?:/|$)"),
    re.compile(r"^/bugs/report(?:/|$)"),
    re.compile(r"^/api/bugs(?:/|$)"),
)


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_preview_ttl_minutes(db: Session) -> int:
    try:
        row = db.query(SystemSettings.student_preview_ttl_minutes).filter(SystemSettings.id == 1).first()
        if row and row[0] is not None:
            return max(MIN_PREVIEW_TTL_MINUTES, min(MAX_PREVIEW_TTL_MINUTES, int(row[0])))
    except Exception:
        pass
    return DEFAULT_PREVIEW_TTL_MINUTES


def get_command_palette_max_results(db: Session) -> int:
    try:
        row = db.query(SystemSettings.command_palette_max_results).filter(SystemSettings.id == 1).first()
        if row and row[0] is not None:
            return max(MIN_PALETTE_MAX_RESULTS, min(MAX_PALETTE_MAX_RESULTS, int(row[0])))
    except Exception:
        pass
    return DEFAULT_PALETTE_MAX_RESULTS


def update_workspace_ux_settings(
    db: Session,
    *,
    preview_ttl_minutes: int,
    palette_max_results: int,
) -> Dict[str, int]:
    ttl = max(MIN_PREVIEW_TTL_MINUTES, min(MAX_PREVIEW_TTL_MINUTES, int(preview_ttl_minutes)))
    max_res = max(MIN_PALETTE_MAX_RESULTS, min(MAX_PALETTE_MAX_RESULTS, int(palette_max_results)))
    rec = db.query(SystemSettings).filter(SystemSettings.id == 1).first()
    if rec is None:
        rec = SystemSettings(
            id=1,
            maintenance_enabled=False,
            maintenance_message=None,
            updated_at=now_utc(),
        )
        db.add(rec)
    rec.student_preview_ttl_minutes = ttl
    rec.command_palette_max_results = max_res
    rec.updated_at = now_utc()
    db.commit()
    return {"student_preview_ttl_minutes": ttl, "command_palette_max_results": max_res}


def extract_preview_token(request: Request) -> Optional[str]:
    """Read preview token from query param or request header ONLY (never cookies -> per-tab isolation)."""
    tok = (request.query_params.get(PREVIEW_QUERY_PARAM) or "").strip()
    if not tok:
        tok = (request.headers.get(PREVIEW_HEADER_NAME) or "").strip()
    if not tok or len(tok) > 128:
        return None
    return tok


def is_student_preview_request(request: Optional[Request]) -> bool:
    if request is None or not hasattr(request, "state"):
        return False
    return bool(getattr(request.state, "is_student_preview", False))


def is_student_facing_path(path: str) -> bool:
    return any(path == p.rstrip("/") or path.startswith(p) for p in _STUDENT_SWAP_PREFIXES)


def sanitize_return_url(raw: Optional[str]) -> str:
    if not raw or not is_safe_redirect_url(raw):
        return "/tutor/students"
    cleaned = raw.strip()
    parsed = urlsplit(cleaned)
    if not (parsed.path.startswith("/tutor/") or parsed.path.startswith("/teacher/")):
        return "/tutor/students"
    # Never loop back into preview endpoints
    if parsed.path.startswith("/tutor/preview"):
        return "/tutor/students"
    return cleaned[:480]


def sanitize_student_preview_path(raw: Optional[str]) -> str:
    if not raw or not is_safe_redirect_url(raw):
        return "/student/dashboard"
    parsed = urlsplit(raw.strip())
    if not parsed.path.startswith("/student/"):
        return "/student/dashboard"
    return parsed.path[:300]


def log_preview_audit(
    db: Session,
    *,
    preview_session_id: Optional[uuid.UUID] = None,
    staff_user_id: Optional[uuid.UUID] = None,
    student_id: Optional[uuid.UUID] = None,
    action: str,
    path: Optional[str] = None,
    method: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
    ip_address: Optional[str] = None,
    commit: bool = True,
) -> None:
    try:
        db.add(
            StudentPreviewAuditLog(
                preview_session_id=preview_session_id,
                staff_user_id=staff_user_id,
                student_id=student_id,
                action=action[:40],
                path=path[:300] if path else None,
                method=method[:12] if method else None,
                details_json=details,
                ip_address=ip_address[:64] if ip_address else None,
            )
        )
        if commit:
            db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


def can_staff_preview_student(db: Session, staff_user: User, student: User) -> bool:
    if (
        staff_user is None
        or not staff_user.is_active
        or staff_user.role != UserRole.TUTOR
        or student is None
        or student.role != UserRole.STUDENT
    ):
        return False
    if not user_has_permission(db, staff_user, "students.view_as"):
        return False
    return bool(can_access_student(db, staff_user, student.id, permission_key="students.view_as"))


def list_switchable_students(db: Session, staff_user: User, limit: int = 60) -> List[User]:
    if not staff_user.is_active or staff_user.role != UserRole.TUTOR:
        return []
    if not user_has_permission(db, staff_user, "students.view_as"):
        return []
    acc = get_accessible_student_ids(db, staff_user, permission_key="students.view_as")
    q = db.query(User).options(joinedload(User.academic_track)).filter(User.role == UserRole.STUDENT)
    if acc is not None:
        if not acc:
            return []
        q = q.filter(User.id.in_(list(acc)))
    return q.order_by(User.is_active.desc(), User.full_name.asc()).limit(max(1, min(120, limit))).all()


def start_student_preview(
    db: Session,
    staff_user: User,
    staff_session: UserSession,
    student_id: uuid.UUID,
    *,
    return_url: Optional[str] = "/tutor/students",
    viewport: str = "desktop",
    ip_address: Optional[str] = None,
    audit_action: str = "STARTED",
) -> Tuple[str, StudentPreviewSession, User]:
    if not user_has_permission(db, staff_user, "students.view_as"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission denied: 'students.view_as' required.",
        )
    student = db.query(User).options(joinedload(User.academic_track)).filter(
        User.id == student_id, User.role == UserRole.STUDENT
    ).first()
    if student is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Student not found.")
    if not can_access_student(db, staff_user, student.id, permission_key="students.view_as"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: student is outside your assigned scope.",
        )

    vp = viewport if viewport in ("desktop", "tablet", "mobile") else "desktop"
    ttl = get_preview_ttl_minutes(db)
    raw_token = generate_session_token()
    cur_now = now_utc()
    rec = StudentPreviewSession(
        token_hash=hash_session_token(raw_token),
        staff_user_id=staff_user.id,
        staff_session_id=staff_session.id,
        student_id=student.id,
        return_url=sanitize_return_url(return_url),
        viewport=vp,
        created_at=cur_now,
        expires_at=cur_now + timedelta(minutes=ttl),
        is_revoked=False,
        ip_address=ip_address[:64] if ip_address else None,
    )
    db.add(rec)
    db.flush()
    log_preview_audit(
        db,
        preview_session_id=rec.id,
        staff_user_id=staff_user.id,
        student_id=student.id,
        action=audit_action,
        details={"viewport": vp, "ttl_minutes": ttl},
        ip_address=ip_address,
        commit=False,
    )
    db.commit()
    db.refresh(rec)
    return raw_token, rec, student


def switch_student_preview(
    db: Session,
    staff_user: User,
    staff_session: UserSession,
    current_token: Optional[str],
    new_student_id: uuid.UUID,
    *,
    viewport: Optional[str] = None,
    ip_address: Optional[str] = None,
) -> Tuple[str, StudentPreviewSession, User]:
    return_url = "/tutor/students"
    prev_vp = "desktop"
    if current_token:
        old = (
            db.query(StudentPreviewSession)
            .filter(
                StudentPreviewSession.token_hash == hash_session_token(current_token),
                StudentPreviewSession.staff_user_id == staff_user.id,
                StudentPreviewSession.staff_session_id == staff_session.id,
            )
            .first()
        )
        if old is not None:
            return_url = old.return_url
            prev_vp = old.viewport
            old.is_revoked = True
            old.ended_at = now_utc()
            db.flush()
    return start_student_preview(
        db,
        staff_user,
        staff_session,
        new_student_id,
        return_url=return_url,
        viewport=viewport or prev_vp,
        ip_address=ip_address,
        audit_action="SWITCHED",
    )


def exit_student_preview(
    db: Session,
    staff_user: User,
    staff_session: UserSession,
    raw_token: Optional[str],
    *,
    ip_address: Optional[str] = None,
) -> str:
    return_url = "/tutor/students"
    if raw_token:
        rec = (
            db.query(StudentPreviewSession)
            .filter(
                StudentPreviewSession.token_hash == hash_session_token(raw_token),
                StudentPreviewSession.staff_user_id == staff_user.id,
                StudentPreviewSession.staff_session_id == staff_session.id,
            )
            .first()
        )
        if rec is not None:
            return_url = sanitize_return_url(rec.return_url)
            if not rec.is_revoked:
                rec.is_revoked = True
                rec.ended_at = now_utc()
                log_preview_audit(
                    db,
                    preview_session_id=rec.id,
                    staff_user_id=staff_user.id,
                    student_id=rec.student_id,
                    action="EXITED",
                    ip_address=ip_address,
                    commit=False,
                )
            db.commit()
    return return_url


def validate_and_resolve_preview(
    db: Session,
    request: Request,
    staff_user: User,
    staff_session: UserSession,
    raw_token: str,
) -> Tuple[User, StudentPreviewSession, FrozenSet[str]]:
    """Validate preview token, live RBAC, read-only rules & restricted routes on every request."""
    path = request.url.path
    method = request.method.upper()
    ip_addr = request.client.host if request.client else None

    if staff_user.role != UserRole.TUTOR or not staff_user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Student preview is restricted to active staff sessions.",
        )

    rec = (
        db.query(StudentPreviewSession)
        .filter(
            StudentPreviewSession.token_hash == hash_session_token(raw_token),
            StudentPreviewSession.staff_user_id == staff_user.id,
            StudentPreviewSession.staff_session_id == staff_session.id,
        )
        .first()
    )
    if rec is None or rec.is_revoked:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Student preview session is invalid or has ended.",
        )

    exp_utc = _as_utc(rec.expires_at)
    if exp_utc is None or exp_utc <= now_utc():
        rec.is_revoked = True
        rec.ended_at = now_utc()
        log_preview_audit(
            db,
            preview_session_id=rec.id,
            staff_user_id=staff_user.id,
            student_id=rec.student_id,
            action="EXPIRED",
            path=path,
            method=method,
            ip_address=ip_addr,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Student preview session has expired.",
        )

    perms = get_effective_permissions(db, staff_user)
    if (not staff_user.is_owner and "students.view_as" not in perms) or not can_access_student(
        db, staff_user, rec.student_id
    ):
        rec.is_revoked = True
        rec.ended_at = now_utc()
        log_preview_audit(
            db,
            preview_session_id=rec.id,
            staff_user_id=staff_user.id,
            student_id=rec.student_id,
            action="PERMISSION_REVOKED",
            path=path,
            method=method,
            ip_address=ip_addr,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Preview permission or student access scope has been revoked.",
        )

    student = (
        db.query(User)
        .options(joinedload(User.academic_track))
        .filter(User.id == rec.student_id, User.role == UserRole.STUDENT)
        .first()
    )
    if student is None:
        rec.is_revoked = True
        rec.ended_at = now_utc()
        db.commit()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Previewed student no longer exists.")

    # Strict read-only guard on previewed pages (allow only exit/switch control POSTs)
    if method not in ("GET", "HEAD", "OPTIONS") and path not in _PREVIEW_ALLOWED_MUTATION_PATHS:
        log_preview_audit(
            db,
            preview_session_id=rec.id,
            staff_user_id=staff_user.id,
            student_id=student.id,
            action="BLOCKED_MUTATION",
            path=path,
            method=method,
            ip_address=ip_addr,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Read-only student preview mode: modifications are disabled.",
        )

    # Always-restricted sensitive student pages
    for pat in _ALWAYS_RESTRICTED_PATTERNS:
        if pat.search(path):
            log_preview_audit(
                db,
                preview_session_id=rec.id,
                staff_user_id=staff_user.id,
                student_id=student.id,
                action="BLOCKED_RESTRICTED",
                path=path,
                method=method,
                details={"reason": "always_restricted"},
                ip_address=ip_addr,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This section is restricted in read-only student preview mode.",
            )

    # Separately authorized private/financial sections
    if path.startswith("/student/chat") and not staff_user.is_owner and "chat.view" not in perms:
        log_preview_audit(
            db,
            preview_session_id=rec.id,
            staff_user_id=staff_user.id,
            student_id=student.id,
            action="BLOCKED_RESTRICTED",
            path=path,
            method=method,
            details={"reason": "missing_chat_view"},
            ip_address=ip_addr,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Private student messages require 'chat.view' permission.",
        )
    if path.startswith("/student/billing") and not staff_user.is_owner and "billing.view" not in perms:
        log_preview_audit(
            db,
            preview_session_id=rec.id,
            staff_user_id=staff_user.id,
            student_id=student.id,
            action="BLOCKED_RESTRICTED",
            path=path,
            method=method,
            details={"reason": "missing_billing_view"},
            ip_address=ip_addr,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Student financial records require 'billing.view' permission.",
        )
    if (
        path.startswith("/student/qa")
        and not staff_user.is_owner
        and "qa.view_all" not in perms
        and "qa.view_assigned" not in perms
    ):
        log_preview_audit(
            db,
            preview_session_id=rec.id,
            staff_user_id=staff_user.id,
            student_id=student.id,
            action="BLOCKED_RESTRICTED",
            path=path,
            method=method,
            details={"reason": "missing_qa_view"},
            ip_address=ip_addr,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Academic Q&A threads require Q&A view permission.",
        )

    return student, rec, perms


def append_preview_params(path: str, token: str, *, embed: bool = False) -> str:
    """Append _pv (and optional _pv_embed) to internal /student/ URLs."""
    if not path or not token:
        return path
    parsed = urlsplit(path)
    if not parsed.path.startswith("/student/"):
        return path
    from urllib.parse import parse_qsl

    params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k not in (PREVIEW_QUERY_PARAM, PREVIEW_EMBED_PARAM)]
    params.append((PREVIEW_QUERY_PARAM, token))
    if embed:
        params.append((PREVIEW_EMBED_PARAM, "1"))
    new_query = urlencode(params)
    return f"{parsed.path}?{new_query}" + (f"#{parsed.fragment}" if parsed.fragment else "")

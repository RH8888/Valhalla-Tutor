import secrets
import uuid
from typing import Any, FrozenSet, Optional, Tuple
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from app.core.database import get_db
from app.core.rate_limit import get_client_ip
from app.models.session import UserSession
from app.models.user import User, UserRole
from app.services.auth_service import (
    get_user_and_session_by_token,
    touch_session_last_seen_if_stale,
)

SESSION_COOKIE_NAME = "valhalla_session"


def get_current_user_and_session(
    request: Request, db: Session = Depends(get_db)
) -> Tuple[User, UserSession]:
    """Retrieve verified active User and UserSession from the session cookie."""
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
        )

    user, session_obj = get_user_and_session_by_token(db, token)
    if not user or not session_obj:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Inactive or invalid session",
        )

    from app.services.student_preview_service import (
        extract_preview_token,
        is_student_facing_path,
        validate_and_resolve_preview,
    )

    pv_token = extract_preview_token(request)
    if not pv_token:
        try:
            touch_session_last_seen_if_stale(
                db,
                session_obj,
                ip_address=get_client_ip(request),
                user_agent=request.headers.get("user-agent"),
            )
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
    else:
        request.state.preview_actor = user
        request.state.preview_actor_session = session_obj
        request.state.preview_token = pv_token
        preview_student, preview_rec, actor_perms = validate_and_resolve_preview(
            db, request, user, session_obj, pv_token
        )
        request.state.is_student_preview = True
        request.state.preview_session = preview_rec
        request.state.preview_student = preview_student
        request.state.preview_actor_permissions = actor_perms
        request.state.preview_embed = (request.query_params.get("_pv_embed") == "1")
        request.state.session = session_obj
        if is_student_facing_path(request.url.path):
            request.state.user = preview_student
            return preview_student, session_obj
        request.state.user = user
        if user.role == UserRole.TUTOR:
            get_request_permissions(request, db, user)
            if not hasattr(request.state, "rbac_role_names"):
                from app.services.rbac_service import get_user_roles

                roles = get_user_roles(db, user.id)
                request.state.rbac_role_names = [r.name for r in roles]
                request.state.rbac_role_slugs = [r.slug for r in roles]
        return user, session_obj

    request.state.user = user
    request.state.session = session_obj
    if user.role == UserRole.TUTOR:
        get_request_permissions(request, db, user)
        if not hasattr(request.state, "rbac_role_names"):
            from app.services.rbac_service import get_user_roles

            roles = get_user_roles(db, user.id)
            request.state.rbac_role_names = [r.name for r in roles]
            request.state.rbac_role_slugs = [r.slug for r in roles]
    return user, session_obj


def get_current_user(
    user_and_session: Tuple[User, UserSession] = Depends(get_current_user_and_session),
) -> User:
    """Dependency returning verified active User."""
    return user_and_session[0]


def get_current_session(
    user_and_session: Tuple[User, UserSession] = Depends(get_current_user_and_session),
) -> UserSession:
    """Dependency returning verified active UserSession."""
    return user_and_session[1]


def require_tutor(user: User = Depends(get_current_user)) -> User:
    """Dependency enforcing TUTOR role server-side."""
    if user.role != UserRole.TUTOR:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tutor privileges required",
        )
    return user


def require_student(user: User = Depends(get_current_user)) -> User:
    """Dependency enforcing STUDENT role server-side."""
    if user.role != UserRole.STUDENT:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Student privileges required",
        )
    return user


def get_request_permissions(
    request: Request,
    db: Session,
    user: User,
) -> FrozenSet[str]:
    """Resolve effective RBAC permissions fresh from DB once per request."""
    cached = getattr(request.state, "rbac_permissions", None)
    cached_uid = getattr(request.state, "rbac_permissions_user_id", None)
    cached_ver = getattr(request.state, "rbac_permissions_version", None)
    cur_ver = getattr(user, "rbac_version", 1)
    if cached is not None and cached_uid == user.id and cached_ver == cur_ver:
        return cached
    from app.services.rbac_service import get_effective_permissions

    perms = get_effective_permissions(db, user)
    request.state.rbac_permissions = perms
    request.state.rbac_permissions_user_id = user.id
    request.state.rbac_permissions_version = cur_ver
    return perms


def require_permission(permission_key: str, *, role_only: bool = False):
    """Dependency factory enforcing a single registered RBAC permission (default-deny)."""

    def _checker(
        request: Request,
        user: User = Depends(require_tutor),
        db: Session = Depends(get_db),
    ) -> User:
        if role_only:
            from app.services.rbac_service import get_base_role_permissions

            perms = get_base_role_permissions(db, user)
        else:
            perms = get_request_permissions(request, db, user)
        if not user.is_owner and permission_key not in perms:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permission denied: '{permission_key}' required.",
            )
        return user

    return _checker


def require_any_permission(*permission_keys: str):
    """Dependency factory enforcing at least one of the listed RBAC permissions."""

    def _checker(
        request: Request,
        user: User = Depends(require_tutor),
        db: Session = Depends(get_db),
    ) -> User:
        perms = get_request_permissions(request, db, user)
        if not user.is_owner and not any(key in perms for key in permission_keys):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Permission denied: insufficient privileges.",
            )
        return user

    return _checker


def require_owner(
    request: Request,
    user: User = Depends(require_tutor),
    db: Session = Depends(get_db),
) -> User:
    """Dependency enforcing protected Owner status server-side."""
    get_request_permissions(request, db, user)
    if not user.is_owner:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Owner privileges required.",
        )
    return user


def enforce_student_scope(
    db: Session,
    user: User,
    student_id: uuid.UUID,
    *,
    permission_key: Optional[str] = None,
) -> User:
    """Verify student exists (404) and is within `user`'s record-level access scope (403)."""
    from app.services.rbac_service import can_access_student
    from app.services.user_service import get_student_by_id

    student = get_student_by_id(db, student_id)
    if not student:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Student not found")
    if not can_access_student(db, user, student.id, permission_key=permission_key):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: student is outside your assigned scope.",
        )
    return student


async def verify_csrf_token(
    request: Request,
    user_and_session: Tuple[User, UserSession] = Depends(get_current_user_and_session),
) -> None:
    """Validate CSRF token on unsafe HTTP methods against the active session."""
    if request.method in ("GET", "HEAD", "OPTIONS", "TRACE"):
        return

    _, session_obj = user_and_session
    token = request.headers.get("X-CSRF-Token")
    if not token:
        # Check form data if submitted via traditional multipart/form
        content_type = request.headers.get("content-type", "")
        if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
            form = await request.form()
            token = form.get("csrf_token")

    if not token or not secrets.compare_digest(token, session_obj.csrf_token):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or missing CSRF token",
        )


async def get_form_data(request: Request) -> FormData:
    """Parse form data asynchronously so sync route handlers run safely in FastAPI's threadpool."""
    return await request.form()


async def get_json_or_form(
    request: Request,
) -> Tuple[Optional[Any], Optional[FormData], bool]:
    """Parse JSON or form data asynchronously; returns (json_body, form_data, json_error)."""
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            return await request.json(), None, False
        except Exception:
            return None, None, True
    return None, await request.form(), False


async def get_optional_json_or_form_body(
    request: Request,
) -> Tuple[Optional[dict[str, Any]], Optional[FormData]]:
    """Safely parse optional POST JSON or form body without failing on GET or malformed content."""
    if request.method != "POST":
        return None, None
    content_type = (request.headers.get("content-type") or "").lower()
    if "application/json" in content_type or not content_type:
        try:
            decoded = await request.json()
            if isinstance(decoded, dict):
                return decoded, None
        except Exception:
            return None, None
    if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
        try:
            return None, await request.form()
        except Exception:
            return None, None
    return None, None


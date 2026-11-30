import hashlib
import secrets
from datetime import datetime, timedelta
from typing import Tuple

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError

_ph = PasswordHasher()

MAX_LOGIN_DURATION_DAYS = 14
MAX_LOGIN_LIFETIME = timedelta(days=MAX_LOGIN_DURATION_DAYS)
SESSION_ONLY_LIFETIME_HOURS = 12
SESSION_ONLY_LIFETIME = timedelta(hours=SESSION_ONLY_LIFETIME_HOURS)


def hash_password(password: str) -> str:
    """Hash a plaintext password using Argon2id."""
    return _ph.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a password against an Argon2id hash."""
    try:
        return _ph.verify(hashed_password, plain_password)
    except VerificationError:
        return False
    except Exception:
        return False


def generate_session_token() -> str:
    """Generate a cryptographically secure random session token string."""
    return secrets.token_urlsafe(32)


def hash_session_token(token: str) -> str:
    """Hash a session token with SHA-256 for secure database storage."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_csrf_token() -> str:
    """Generate a cryptographically secure random anti-CSRF token."""
    return secrets.token_urlsafe(32)


def get_session_lifetime(*, remember_me: bool = True) -> timedelta:
    """Return session duration capped by the absolute maximum login lifetime."""
    lifetime = MAX_LOGIN_LIFETIME if remember_me else SESSION_ONLY_LIFETIME
    return min(lifetime, MAX_LOGIN_LIFETIME)


def calculate_session_expiry(created_at: datetime, *, remember_me: bool = True) -> datetime:
    """Calculate fixed (non-rolling) session expiration timestamp from login time."""
    return created_at + get_session_lifetime(remember_me=remember_me)


import re
import uuid
from typing import Collection, List, Optional
from sqlalchemy.orm import Session

from app.core.security import hash_password, verify_password
from app.models.user import User, UserRole
from app.services.auth_service import revoke_all_user_sessions, revoke_other_user_sessions


class UserAlreadyExistsError(Exception):
    """Raised when creating a user with duplicate username or email."""
    pass


class UserNotFoundError(Exception):
    """Raised when target user is not found."""
    pass


def list_students(
    db: Session,
    include_inactive: bool = True,
    student_ids: Optional[Collection[uuid.UUID]] = None,
) -> List[User]:
    """Retrieve students ordered by full name, optionally filtered to `student_ids`."""
    if student_ids is not None and len(student_ids) == 0:
        return []
    query = db.query(User).filter(User.role == UserRole.STUDENT)
    if not include_inactive:
        query = query.filter(User.is_active.is_(True))
    if student_ids is not None:
        query = query.filter(User.id.in_(list(student_ids)))
    return query.order_by(User.full_name.asc()).all()


def get_student_by_id(db: Session, student_id: uuid.UUID) -> Optional[User]:
    """Get a student by UUID."""
    return (
        db.query(User)
        .filter(User.id == student_id, User.role == UserRole.STUDENT)
        .first()
    )


def validate_password_strength(password: str) -> None:
    """Enforce minimum password security requirements across user creation and resets."""
    if not password or len(password) < 8:
        raise ValueError("Password must be at least 8 characters long.")
    if len(password) > 128:
        raise ValueError("Password must be at most 128 characters long.")
    if not re.search(r"[A-Z]", password):
        raise ValueError("Password must contain at least one uppercase letter.")
    if not re.search(r"[a-z]", password):
        raise ValueError("Password must contain at least one lowercase letter.")
    if not re.search(r"[^A-Za-z0-9]", password):
        raise ValueError("Password must contain at least one symbol.")


def create_student(
    db: Session,
    username: str,
    full_name: str,
    password: str,
    email: Optional[str] = None,
    timezone: str = "Asia/Tehran",
    grade: Optional[str] = None,
) -> User:
    """Create a new student account with Argon2id hashed password."""
    validate_password_strength(password)
    clean_username = username.strip().lower()
    clean_email = email.strip().lower() if email and email.strip() else None
    clean_grade = str(grade).strip() if grade else None

    # Check for duplicate username
    if db.query(User).filter(User.username == clean_username).first():
        raise UserAlreadyExistsError(f"Username '{clean_username}' is already taken.")

    # Check for duplicate email if provided
    if clean_email and db.query(User).filter(User.email == clean_email).first():
        raise UserAlreadyExistsError(f"Email '{clean_email}' is already in use.")

    student = User(
        username=clean_username,
        email=clean_email,
        hashed_password=hash_password(password),
        role=UserRole.STUDENT,
        full_name=full_name.strip(),
        timezone=timezone,
        is_active=True,
        grade=clean_grade,
    )
    db.add(student)
    db.commit()
    db.refresh(student)
    return student


def update_student_grade(db: Session, student_id: uuid.UUID, grade: str) -> User:
    student = get_student_by_id(db, student_id)
    if not student:
        raise UserNotFoundError("Student not found.")
    clean_grade = str(grade).strip()
    if clean_grade.lower() in ("konkur", "graduate") or clean_grade in ("فارغ‌التحصیل", "فارغ التحصیل", "پشت کنکور"):
        clean_grade = "Konkur"
    if clean_grade not in ["10", "11", "12", "Konkur"]:
        raise ValueError(f"Invalid grade '{clean_grade}'. Supported grades: 10, 11, 12, Konkur.")
    student.grade = clean_grade
    db.commit()
    db.refresh(student)
    return student


def reset_student_password(
    db: Session, student_id: uuid.UUID, new_password: str
) -> User:
    """Reset student password and revoke all existing sessions."""
    validate_password_strength(new_password)
    student = get_student_by_id(db, student_id)
    if not student:
        raise UserNotFoundError("Student not found.")

    student.hashed_password = hash_password(new_password)
    # Revoke sessions to force re-authentication
    revoke_all_user_sessions(db, student_id)
    db.commit()
    db.refresh(student)
    return student


def set_student_active_status(
    db: Session, student_id: uuid.UUID, is_active: bool
) -> User:
    """Activate or deactivate a student account. Revokes sessions on deactivation."""
    student = get_student_by_id(db, student_id)
    if not student:
        raise UserNotFoundError("Student not found.")

    student.is_active = is_active
    if not is_active:
        revoke_all_user_sessions(db, student_id)

    db.commit()
    db.refresh(student)
    return student


def change_user_password(
    db: Session,
    user: User,
    *,
    current_password: str,
    new_password: str,
    confirm_password: str,
    current_session_id: Optional[uuid.UUID] = None,
) -> int:
    """Verify current password, validate and update to new password, and revoke other sessions."""
    if not current_password or not verify_password(current_password, user.hashed_password):
        raise ValueError("Current password is incorrect.")
    validate_password_strength(new_password)
    if new_password != confirm_password:
        raise ValueError("New password and confirmation do not match.")

    user.hashed_password = hash_password(new_password)
    db.commit()
    db.refresh(user)

    if current_session_id is not None:
        return revoke_other_user_sessions(
            db,
            user_id=user.id,
            keep_session_id=current_session_id,
        )
    return revoke_all_user_sessions(db, user.id)

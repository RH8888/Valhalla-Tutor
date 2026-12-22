from typing import Optional
from sqlalchemy.orm import Session

from app.core.security import hash_password
from app.models.user import User, UserRole


def provision_tutor(
    db: Session,
    username: str,
    password: str,
    full_name: str = "Valhalla Tutor",
    email: Optional[str] = None,
    timezone: str = "Asia/Tehran",
) -> User:
    """Securely provision the primary tutor/owner account without hardcoding credentials."""
    from app.services.rbac_service import designate_owner, ensure_rbac_initialized, get_current_owner

    clean_username = username.strip().lower()
    clean_email = email.strip().lower() if email and email.strip() else None

    ensure_rbac_initialized(db)
    existing_tutors = db.query(User).filter(User.role == UserRole.TUTOR).all()
    existing_owner = get_current_owner(db)

    tutor = db.query(User).filter(User.username == clean_username).first()
    if not tutor and existing_owner is None and len(existing_tutors) == 1:
        tutor = existing_tutors[0]

    is_fresh_primary = existing_owner is None and (
        len(existing_tutors) == 0 or (tutor is not None and len(existing_tutors) == 1)
    )

    if tutor:
        tutor.username = clean_username
        if clean_email:
            tutor.email = clean_email
        tutor.hashed_password = hash_password(password)
        tutor.full_name = full_name
        tutor.role = UserRole.TUTOR
        tutor.timezone = timezone
        tutor.is_active = True
    else:
        tutor = User(
            username=clean_username,
            email=clean_email,
            hashed_password=hash_password(password),
            role=UserRole.TUTOR,
            full_name=full_name,
            timezone=timezone,
            is_active=True,
            is_owner=False,
        )
        db.add(tutor)

    db.commit()
    db.refresh(tutor)

    if is_fresh_primary:
        designate_owner(db, username=tutor.username, commit=True)
        db.refresh(tutor)

    return tutor

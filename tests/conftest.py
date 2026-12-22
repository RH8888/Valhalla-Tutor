import shutil
import subprocess

import pytest
from typing import Generator
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import get_db
from app.core.rate_limit import (
    login_limiter,
    two_factor_account_limiter,
    two_factor_challenge_limiter,
)
from app.core.vps_crypto import (
    build_approval_signing_message,
    generate_ed25519_keypair,
    sign_ed25519,
)
from app.main import app
from app.models.base import Base
from app.models.user import User, UserRole
from app.services.auth_service import create_session
from app.services.tutor_provision import provision_tutor
from app.services.user_service import create_student

# Shared in-memory SQLite engine for tests
TEST_SQLITE_URL = "sqlite:///:memory:"


@pytest.fixture
def backup_identity(tmp_path, monkeypatch):
    if not shutil.which("age") or not shutil.which("age-keygen"):
        pytest.skip("age and age-keygen are required for backup encryption tests")
    identity = tmp_path / "synthetic.agekey"
    subprocess.run(["age-keygen", "-o", identity], check=True, capture_output=True)
    recipient = subprocess.check_output(["age-keygen", "-y", identity], text=True).strip()
    monkeypatch.setattr("app.core.config.settings.BACKUP_AGE_RECIPIENT", recipient)
    return identity

engine_test = create_engine(
    TEST_SQLITE_URL,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine_test,
)


@pytest.fixture(autouse=True)
def setup_test_db() -> Generator[None, None, None]:
    """Create all tables before each test and drop them after."""
    Base.metadata.create_all(bind=engine_test)
    login_limiter.reset()
    two_factor_challenge_limiter.reset()
    two_factor_account_limiter.reset()
    yield
    Base.metadata.drop_all(bind=engine_test)
    login_limiter.reset()
    two_factor_challenge_limiter.reset()
    two_factor_account_limiter.reset()


@pytest.fixture
def db_session() -> Generator[Session, None, None]:
    """Provide a clean transactional database session."""
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def client(db_session: Session) -> Generator[TestClient, None, None]:
    """FastAPI TestClient with overridden get_db dependency."""
    def _override_get_db():
        try:
            yield db_session
        finally:
            pass

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def tutor_user(db_session: Session) -> User:
    """Create and return an active tutor."""
    return provision_tutor(
        db=db_session,
        username="headtutor",
        password="TutorSecretPassword123!",
        full_name="Head Tutor",
        email="tutor@valhalla.local",
    )


@pytest.fixture
def student_user(db_session: Session) -> User:
    """Create and return an active student."""
    return create_student(
        db=db_session,
        username="student1",
        full_name="Student One",
        password="StudentSecretPassword123!",
        email="student1@valhalla.local",
    )


@pytest.fixture
def tutor_session(db_session: Session, tutor_user: User):
    """Return raw session token and session record for tutor."""
    token, session_rec = create_session(db_session, tutor_user)
    return token, session_rec


@pytest.fixture(autouse=True)
def vps_approval_keypair(monkeypatch) -> str:
    """Configure an ephemeral Ed25519 public key on settings; return private key for VPS signing."""
    priv_key, pub_key = generate_ed25519_keypair()
    monkeypatch.setattr("app.core.config.settings.VPS_APPROVAL_PUBLIC_KEY", pub_key)
    monkeypatch.setattr("app.core.config.settings.VPS_APPROVAL_PUBLIC_KEY_FILE", None)
    return priv_key


@pytest.fixture
def vps_private_key(vps_approval_keypair: str) -> str:
    return vps_approval_keypair


def approve_request_via_vps(
    db: Session,
    code_or_id: str,
    private_key: str,
    *,
    decision: str = "approve",
    decided_by: str = "ssh:owner@test-vps",
    reason: str | None = None,
):
    """Sign and execute a pending VPS approval request using the host-only test private key."""
    from app.services.vps_approval_service import (
        execute_vps_approval_decision,
        inspect_approval_request_for_vps,
    )

    info = inspect_approval_request_for_vps(db, str(code_or_id))
    msg = build_approval_signing_message(
        request_id=info["id"],
        operation_type=info["operation_type"],
        payload_sha256=info["payload_sha256"],
        nonce=info["nonce"],
        expires_at_epoch=int(info["expires_at_epoch"]),
        decision=decision,
    )
    sig = sign_ed25519(private_key, msg)
    return execute_vps_approval_decision(
        db,
        code_or_id=info["request_code"],
        decision=decision,
        signature_hex=sig,
        decided_by=decided_by,
        reason=reason,
    )


@pytest.fixture
def student_session(db_session: Session, student_user: User):
    """Return raw session token and session record for student."""
    token, session_rec = create_session(db_session, student_user)
    return token, session_rec


from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.security import hash_session_token
from app.core.timezone import now_utc
from app.models.session import UserSession
from app.models.user import User


def test_get_login_page(client: TestClient):
    response = client.get("/auth/login")
    assert response.status_code == 200
    assert "Sign In" in response.text


def test_login_success_username(client: TestClient, tutor_user: User):
    response = client.post(
        "/auth/login",
        data={"identifier": "headtutor", "password": "TutorSecretPassword123!"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/tutor/students"
    assert SESSION_COOKIE_NAME in response.cookies
    # Verify cookie attributes
    cookie_header = response.headers.get("set-cookie", "")
    assert "httponly" in cookie_header.lower()
    assert "samesite=lax" in cookie_header.lower()


def test_login_success_email(client: TestClient, tutor_user: User):
    response = client.post(
        "/auth/login",
        data={"identifier": "tutor@valhalla.local", "password": "TutorSecretPassword123!"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/tutor/students"
    assert SESSION_COOKIE_NAME in response.cookies


def test_login_case_insensitive_username_and_email(client: TestClient, tutor_user: User):
    resp_user = client.post(
        "/auth/login",
        data={"identifier": "  HeAdTuToR  ", "password": "TutorSecretPassword123!"},
        follow_redirects=False,
    )
    assert resp_user.status_code == 303
    assert resp_user.headers["location"] == "/tutor/students"
    assert SESSION_COOKIE_NAME in resp_user.cookies

    resp_email = client.post(
        "/auth/login",
        data={"identifier": "TUTOR@Valhalla.LOCAL", "password": "TutorSecretPassword123!"},
        follow_redirects=False,
    )
    assert resp_email.status_code == 303
    assert resp_email.headers["location"] == "/tutor/students"
    assert SESSION_COOKIE_NAME in resp_email.cookies


def test_login_invalid_password(client: TestClient, tutor_user: User):
    client.cookies.set("valhalla_locale", "en")
    response = client.post(
        "/auth/login",
        data={"identifier": "headtutor", "password": "WrongPassword!"},
    )
    assert response.status_code == 401
    assert "Invalid username/email or password" in response.text
    assert SESSION_COOKIE_NAME not in response.cookies


def test_login_rate_limiting(client: TestClient, tutor_user: User):
    client.cookies.set("valhalla_locale", "en")
    # Perform 5 failed attempts
    for _ in range(5):
        resp = client.post(
            "/auth/login",
            data={"identifier": "headtutor", "password": "WrongPassword!"},
        )
        assert resp.status_code == 401

    # 6th attempt should be blocked by rate limiter with 429
    blocked_resp = client.post(
        "/auth/login",
        data={"identifier": "headtutor", "password": "WrongPassword!"},
    )
    assert blocked_resp.status_code == 429
    assert "Too many failed login attempts" in blocked_resp.text


def test_logout_requires_csrf(client: TestClient, db_session: Session, tutor_session):
    raw_token, session_rec = tutor_session
    client.cookies.set(SESSION_COOKIE_NAME, raw_token)

    response = client.post(
        "/auth/logout",
        follow_redirects=False,
    )
    assert response.status_code == 403
    db_session.refresh(session_rec)
    assert session_rec.is_revoked is False


def test_logout(client: TestClient, db_session: Session, tutor_session):
    raw_token, session_rec = tutor_session
    client.cookies.set(SESSION_COOKIE_NAME, raw_token)

    response = client.post(
        "/auth/logout",
        data={"csrf_token": session_rec.csrf_token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/auth/login"

    # Verify session is revoked in database
    db_session.refresh(session_rec)
    assert session_rec.is_revoked is True


def test_login_remember_me_checked_sets_14_day_persistent_cookie(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
):
    response = client.post(
        "/auth/login",
        data={
            "identifier": "headtutor",
            "password": "TutorSecretPassword123!",
            "remember": "on",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    cookie_header = response.headers.get("set-cookie", "").lower()
    assert f"max-age={14 * 24 * 3600}" in cookie_header

    raw_token = response.cookies.get(SESSION_COOKIE_NAME)
    assert raw_token
    sess = (
        db_session.query(UserSession)
        .filter(UserSession.token_hash == hash_session_token(raw_token))
        .first()
    )
    assert sess is not None
    assert round((sess.expires_at - sess.created_at).total_seconds()) == 14 * 24 * 3600


def test_login_remember_me_unchecked_sets_session_cookie_and_12h_server_expiry(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
):
    # Unchecked checkbox omits 'remember' from POST body -> session cookie + 12h cap
    response = client.post(
        "/auth/login",
        data={"identifier": "headtutor", "password": "TutorSecretPassword123!"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    cookie_header = response.headers.get("set-cookie", "").lower()
    assert "max-age=" not in cookie_header
    assert "expires=" not in cookie_header

    raw_token = response.cookies.get(SESSION_COOKIE_NAME)
    assert raw_token
    sess = (
        db_session.query(UserSession)
        .filter(UserSession.token_hash == hash_session_token(raw_token))
        .first()
    )
    assert sess is not None
    assert round((sess.expires_at - sess.created_at).total_seconds()) == 12 * 3600

    # Explicit false flag also stays unchecked and preserves unchecked state on failed login
    bad = client.post(
        "/auth/login",
        data={"identifier": "headtutor", "password": "WrongPassword!", "remember": "false"},
    )
    assert bad.status_code == 401
    assert 'id="rememberCheckbox" name="remember" value="on" class="check-input" >' in bad.text or (
        'id="rememberCheckbox"' in bad.text and "checked" not in bad.text.split('id="rememberCheckbox"')[1].split(">")[0]
    )


def test_maximum_login_time_logs_out_after_14_days(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
):
    resp = client.post(
        "/auth/login",
        data={
            "identifier": "headtutor",
            "password": "TutorSecretPassword123!",
            "remember": "on",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    raw_token = resp.cookies.get(SESSION_COOKIE_NAME)
    assert raw_token

    sess = (
        db_session.query(UserSession)
        .filter(UserSession.token_hash == hash_session_token(raw_token))
        .first()
    )
    assert sess is not None

    # Still logged in cleanly before 14 days
    ok_resp = client.get("/tutor/students", cookies={SESSION_COOKIE_NAME: raw_token})
    assert ok_resp.status_code == 200

    # Simulate 14 days passing since login
    sess.created_at = now_utc() - timedelta(days=14, seconds=5)
    db_session.commit()

    expired_resp = client.get(
        "/tutor/students",
        cookies={SESSION_COOKIE_NAME: raw_token, "valhalla_locale": "en"},
        follow_redirects=False,
    )
    assert expired_resp.status_code == 401
    assert "Inactive or invalid session" in expired_resp.json()["detail"]

    # Visiting /auth/login renders login page and clears the expired cookie
    login_again = client.get(
        "/auth/login",
        cookies={SESSION_COOKIE_NAME: raw_token, "valhalla_locale": "en"},
        follow_redirects=False,
    )
    assert login_again.status_code == 200
    assert "Sign In" in login_again.text
    assert "max-age=0" in login_again.headers.get("set-cookie", "").lower()


def test_login_disabled_student_shows_disabled_message(
    client: TestClient,
    db_session: Session,
    student_user: User,
):
    student_user.is_active = False
    db_session.commit()

    # Correct password on disabled account -> explicit disabled message (403), not wrong password
    resp = client.post(
        "/auth/login",
        data={"identifier": student_user.username, "password": "StudentSecretPassword123!"},
        cookies={"valhalla_locale": "en"},
    )
    assert resp.status_code == 403
    assert "Your account has been disabled. Please contact your tutor." in resp.text
    assert "Invalid username/email or password" not in resp.text
    assert SESSION_COOKIE_NAME not in resp.cookies

    # Persian locale displays translated disabled message
    resp_fa = client.post(
        "/auth/login",
        data={"identifier": student_user.email, "password": "StudentSecretPassword123!"},
        cookies={"valhalla_locale": "fa"},
    )
    assert resp_fa.status_code == 403
    assert "حساب کاربری شما غیرفعال شده است" in resp_fa.text

    # Wrong password on disabled account still reports invalid credentials (no account enumeration)
    resp_wrong = client.post(
        "/auth/login",
        data={"identifier": student_user.username, "password": "WrongPassword!"},
        cookies={"valhalla_locale": "en"},
    )
    assert resp_wrong.status_code == 401
    assert "Invalid username/email or password" in resp_wrong.text



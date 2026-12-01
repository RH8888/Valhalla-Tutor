from datetime import timedelta
import hashlib
from pathlib import Path
import sys
import tempfile

import httpx
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app import cli
from app.core.config import settings
from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.timezone import now_utc, to_utc
from app.models.session import UserSession
from app.services import auth_service
from app.services.system_service import (
    get_maintenance_state,
    set_maintenance_state,
)
from app.services.telegram_backup_service import (
    TELEGRAM_MAX_PART_BYTES,
    deliver_backup_to_telegram,
    update_telegram_settings,
)
from app.services.user_service import create_student


def test_session_metadata_and_throttled_last_seen(
    client: TestClient,
    db_session: Session,
    student_user,
):
    # Login through trusted proxy X-Forwarded-For with custom User-Agent
    resp = client.post(
        "/auth/login",
        data={"identifier": student_user.username, "password": "StudentSecretPassword123!"},
        headers={
            "X-Forwarded-For": "198.51.100.42",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0.0.0 Safari/537.36",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    raw_token = resp.cookies.get(SESSION_COOKIE_NAME)
    assert raw_token

    _, sess_obj = auth_service.get_user_and_session_by_token(db_session, raw_token)
    assert sess_obj is not None
    # TestClient peer 'testclient' is not a trusted proxy, so spoofed XFF is safely ignored
    assert sess_obj.ip_address == "testclient"
    assert "Chrome/126.0.0.0" in (sess_obj.user_agent or "")
    assert sess_obj.last_seen_at is not None
    assert auth_service.parse_user_agent_summary(sess_obj.user_agent) == "Chrome on Windows"

    # Within 5 minutes -> throttled (no DB write)
    first_seen = sess_obj.last_seen_at
    assert auth_service.touch_session_last_seen_if_stale(db_session, sess_obj, now=first_seen + timedelta(minutes=2)) is False
    assert sess_obj.last_seen_at == first_seen

    # Older than 5 minutes -> updated on next authenticated request
    stale_time = now_utc() - timedelta(minutes=10)
    sess_obj.last_seen_at = stale_time
    db_session.commit()

    dash = client.get("/student/dashboard", cookies={SESSION_COOKIE_NAME: raw_token})
    assert dash.status_code == 200
    db_session.refresh(sess_obj)
    assert to_utc(sess_obj.last_seen_at) > stale_time


def test_student_session_self_management_and_idor_rejection(
    client: TestClient,
    db_session: Session,
    student_user,
):
    tok1, sess1 = auth_service.create_session(
        db_session, student_user, ip_address="203.0.113.10", user_agent="Mozilla/5.0 (iPhone) Safari/605.1"
    )
    tok2, sess2 = auth_service.create_session(
        db_session, student_user, ip_address="203.0.113.20", user_agent="Mozilla/5.0 (Linux) Firefox/128.0"
    )
    tok3, sess3 = auth_service.create_session(
        db_session, student_user, ip_address="203.0.113.30", user_agent="Mozilla/5.0 (Windows) Edg/126.0"
    )

    other_student = create_student(
        db_session, username="student_b", password="OtherPass123!", full_name="Student B"
    )
    _, other_sess = auth_service.create_session(
        db_session, other_student, ip_address="203.0.113.99", user_agent="curl/8.0"
    )

    # View own sessions
    page = client.get("/student/sessions", cookies={SESSION_COOKIE_NAME: tok1})
    assert page.status_code == 200
    assert "Current device" in page.text
    assert "203.0.113.10" in page.text
    assert "203.0.113.20" in page.text
    assert "203.0.113.99" not in page.text

    # IDOR: Student A cannot revoke Student B's session
    idor = client.post(
        f"/student/sessions/{other_sess.id}/revoke",
        cookies={SESSION_COOKIE_NAME: tok1},
        data={"csrf_token": sess1.csrf_token},
    )
    assert idor.status_code == 404
    db_session.refresh(other_sess)
    assert other_sess.is_revoked is False

    # Revoke single own non-current session
    rev2 = client.post(
        f"/student/sessions/{sess2.id}/revoke",
        cookies={SESSION_COOKIE_NAME: tok1},
        data={"csrf_token": sess1.csrf_token},
        follow_redirects=False,
    )
    assert rev2.status_code == 303
    db_session.refresh(sess2)
    assert sess2.is_revoked is True

    # Log out all other devices keeps sess1 active and revokes sess3
    rev_others = client.post(
        "/student/sessions/revoke-others",
        cookies={SESSION_COOKIE_NAME: tok1},
        data={"csrf_token": sess1.csrf_token},
        follow_redirects=False,
    )
    assert rev_others.status_code == 303
    db_session.refresh(sess1)
    db_session.refresh(sess3)
    assert sess1.is_revoked is False
    assert sess3.is_revoked is True


def test_tutor_revokes_student_sessions(
    client: TestClient,
    db_session: Session,
    tutor_session,
    student_user,
):
    t_token, t_sess = tutor_session
    s_tok1, s_sess1 = auth_service.create_session(
        db_session, student_user, ip_address="198.51.100.11", user_agent="Mozilla/5.0 (Android) Chrome/125.0"
    )
    s_tok2, s_sess2 = auth_service.create_session(
        db_session, student_user, ip_address="198.51.100.12", user_agent="Mozilla/5.0 (Macintosh) Safari/605.1"
    )

    detail = client.get(f"/tutor/students/{student_user.id}", cookies={SESSION_COOKIE_NAME: t_token})
    assert detail.status_code == 200
    assert "198.51.100.11" in detail.text
    assert "Revoke all student sessions" in detail.text

    # Revoke one student session
    rev_one = client.post(
        f"/tutor/students/{student_user.id}/sessions/{s_sess1.id}/revoke",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={"csrf_token": t_sess.csrf_token},
        follow_redirects=False,
    )
    assert rev_one.status_code == 303
    assert client.get("/student/dashboard", cookies={SESSION_COOKIE_NAME: s_tok1}).status_code == 401
    assert client.get("/student/dashboard", cookies={SESSION_COOKIE_NAME: s_tok2}).status_code == 200

    # Revoke all remaining student sessions
    rev_all = client.post(
        f"/tutor/students/{student_user.id}/sessions/revoke-all",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={"csrf_token": t_sess.csrf_token},
        follow_redirects=False,
    )
    assert rev_all.status_code == 303
    assert client.get("/student/dashboard", cookies={SESSION_COOKIE_NAME: s_tok2}).status_code == 401


def test_system_status_and_maintenance_mode_bypasses(
    client: TestClient,
    db_session: Session,
    tutor_session,
    student_session,
    monkeypatch,
):
    t_token, t_sess = tutor_session
    s_token, _ = student_session

    # RBAC on /tutor/settings/system
    assert client.get("/tutor/settings/system").status_code == 401
    assert client.get("/tutor/settings/system", cookies={SESSION_COOKIE_NAME: s_token}).status_code == 403

    sys_page = client.get("/tutor/settings/system", cookies={SESSION_COOKIE_NAME: t_token})
    assert sys_page.status_code == 200
    assert "System Health Metrics" in sys_page.text
    assert "Disk Partition Usage" in sys_page.text
    assert settings.SECRET_KEY not in sys_page.text

    # Toggle Maintenance Mode ON
    enable_resp = client.post(
        "/tutor/settings/system/maintenance",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={
            "csrf_token": t_sess.csrf_token,
            "enabled": "1",
            "message": "Upgrading database hardware, back in 5 mins.",
        },
        follow_redirects=False,
    )
    assert enable_resp.status_code == 303

    # Anonymous & student receive 503 + Retry-After: 300
    anon_home = client.get("/", headers={"Accept": "text/html"})
    assert anon_home.status_code == 503
    assert anon_home.headers.get("retry-after") == "300"
    assert "Upgrading database hardware, back in 5 mins." in anon_home.text

    student_dash = client.get(
        "/student/dashboard",
        cookies={SESSION_COOKIE_NAME: s_token},
        headers={"Accept": "application/json"},
    )
    assert student_dash.status_code == 503
    assert student_dash.headers.get("retry-after") == "300"

    # Mandatory bypasses stay open
    monkeypatch.setattr("app.routers.health.check_db_connectivity", lambda: (True, None))
    assert client.get("/health").status_code == 200
    assert client.get("/health/db").status_code == 200
    assert client.get("/auth/login").status_code == 200
    static_resp = client.get("/static/css/persian-ui.css")
    assert static_resp.status_code != 503

    # Authenticated tutor keeps full access + sees maintenance banner
    tutor_page = client.get("/tutor/students", cookies={SESSION_COOKIE_NAME: t_token})
    assert tutor_page.status_code == 200
    assert "Maintenance Mode is currently active" in tutor_page.text

    # CLI disable-maintenance escape hatch turns it off
    monkeypatch.setattr("app.cli.SessionLocal", lambda: db_session)
    monkeypatch.setattr(db_session, "close", lambda: None)
    monkeypatch.setattr(sys, "argv", ["cli", "disable-maintenance"])
    cli.main()

    enabled, _ = get_maintenance_state(db_session)
    assert enabled is False
    assert client.get("/student/dashboard", cookies={SESSION_COOKIE_NAME: s_token}).status_code == 200


def test_telegram_multipart_backup_429_retry_and_temp_cleanup(
    db_session: Session,
    tmp_path: Path,
):
    assert TELEGRAM_MAX_PART_BYTES == 45 * 1024 * 1024

    update_telegram_settings(
        db_session,
        enabled=True,
        chat_id="-100999888",
        new_bot_token="123456:TEST_MULTIPART_TOKEN",
    )

    payload_bytes = b"VALHALLA_ENCRYPTED_ARCHIVE_" * 150  # ~4050 bytes
    archive_path = tmp_path / "valhalla_backup_20261201T120000Z.tar.gz.enc"
    archive_path.write_bytes(payload_bytes)
    expected_sha = hashlib.sha256(payload_bytes).hexdigest()

    uploaded_parts = []
    captions_seen = []
    call_count = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        body = request.read()
        # Simulate Telegram HTTP 429 rate-limit on the 2nd upload call
        if call_count == 2:
            return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 1}, "description": "Too Many Requests"})
        # Extract uploaded filename & caption cleanly from multipart body
        text_body = body.decode("latin-1")
        captions_seen.append(text_body)
        # Parse raw binary file chunk between header & boundary
        marker = b"application/octet-stream\r\n\r\n"
        start = body.index(marker) + len(marker)
        end = body.rindex(b"\r\n--")
        uploaded_parts.append(body[start:end])
        return httpx.Response(200, json={"ok": True, "result": {"message_id": call_count}})

    sleeps = []
    with httpx.Client(transport=httpx.MockTransport(_handler)) as http_client:
        res = deliver_backup_to_telegram(
            db_session,
            archive_path,
            max_part_bytes=1024,
            client=http_client,
            inter_part_delay=0.5,
            sleep_fn=lambda s: sleeps.append(s),
        )

    assert res.delivered is True
    assert res.parts_sent == 4
    assert len(uploaded_parts) == 4
    assert 1 in sleeps  # 429 retry_after sleep occurred
    assert 0.5 in sleeps  # inter-part pause occurred
    reassembled = b"".join(uploaded_parts)
    assert reassembled == payload_bytes
    assert hashlib.sha256(reassembled).hexdigest() == expected_sha
    assert any("Part 1/4" in c and expected_sha in c for c in captions_seen)

    # Failure mid-upload records failure without leaking token and leaves no leftover temp dirs
    before_tmp = set(Path(tempfile.gettempdir()).iterdir())

    def _fail_on_second(request: httpx.Request) -> httpx.Response:
        if b"part002" in request.read():
            return httpx.Response(500, json={"ok": False, "description": "Internal error"})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    with httpx.Client(transport=httpx.MockTransport(_fail_on_second)) as fail_client:
        fail_res = deliver_backup_to_telegram(
            db_session,
            archive_path,
            max_part_bytes=1024,
            client=fail_client,
            sleep_fn=lambda s: None,
        )

    assert fail_res.delivered is False
    assert "TEST_MULTIPART_TOKEN" not in fail_res.message
    after_tmp = set(Path(tempfile.gettempdir()).iterdir())
    assert before_tmp == after_tmp


def test_alembic_and_restore_multipart_support():
    restore_text = Path("scripts/restore.sh").read_text(encoding="utf-8")
    assert ".part[0-9]" in restore_text
    assert "Reassembling" in restore_text
    assert "REASSEMBLED_SHA" in restore_text

    docs_text = Path("docs/BACKUP_AND_RESTORE.md").read_text(encoding="utf-8")
    assert "part001" in docs_text


def test_localize_html_content_preserves_protected_code_next_to_persian_text():
    from app.core.i18n import localize_html_content

    html = '<div><span>نشانی IP: <code class="font-mono" dir="ltr">185.12.34.56</code></span><span>نسخه 2 فعال است</span></div>'
    localized = localize_html_content(html, locale="fa")
    assert "__VALHALLA_PROTECTED_" not in localized
    assert '<code class="font-mono" dir="ltr">185.12.34.56</code>' in localized
    assert "نسخه ۲ فعال است" in localized

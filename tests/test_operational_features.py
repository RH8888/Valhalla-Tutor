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

    # Within 60 seconds -> throttled (no DB write)
    first_seen = sess_obj.last_seen_at
    assert auth_service.touch_session_last_seen_if_stale(db_session, sess_obj, now=first_seen + timedelta(seconds=30)) is False
    assert sess_obj.last_seen_at == first_seen

    # Older than 60 seconds -> updated and committed on next authenticated GET request
    stale_time = now_utc() - timedelta(seconds=75)
    sess_obj.last_seen_at = stale_time
    db_session.commit()

    dash = client.get("/student/dashboard", cookies={SESSION_COOKIE_NAME: raw_token})
    assert dash.status_code == 200
    db_session.expire_all()
    fresh_sess = db_session.query(UserSession).filter(UserSession.id == sess_obj.id).first()
    assert fresh_sess is not None
    assert to_utc(fresh_sess.last_seen_at) > stale_time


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
    page = client.get(
        "/student/sessions",
        cookies={SESSION_COOKIE_NAME: tok1, "valhalla_locale": "en"},
    )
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

    detail = client.get(
        f"/tutor/students/{student_user.id}",
        cookies={SESSION_COOKIE_NAME: t_token, "valhalla_locale": "en"},
    )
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

    sys_page = client.get(
        "/tutor/settings/system",
        cookies={SESSION_COOKIE_NAME: t_token, "valhalla_locale": "en"},
    )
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
    tutor_page = client.get(
        "/tutor/students",
        cookies={SESSION_COOKIE_NAME: t_token, "valhalla_locale": "en"},
    )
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
    backup_identity,
):
    import subprocess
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
    assert res.parts_sent == len(uploaded_parts) > 1
    assert 1 in sleeps  # 429 retry_after sleep occurred
    assert 0.5 in sleeps  # inter-part pause occurred
    reassembled = b"".join(uploaded_parts)
    assert all(len(part) == 1024 for part in uploaded_parts[:-1])
    assert 0 < len(uploaded_parts[-1]) <= 1024
    assert reassembled.startswith(b"age-encryption.org/v1")
    recovered = subprocess.check_output(["age", "-d", "-i", backup_identity], input=reassembled)
    assert recovered == payload_bytes
    expected_sha = hashlib.sha256(reassembled).hexdigest()
    assert all(expected_sha in caption for caption in captions_seen)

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


def test_geoip_lookup_public_private_and_fail_open():
    from app.services.geoip_service import (
        GEOIP_FAILURE_TTL_SECONDS,
        GEOIP_SUCCESS_TTL_SECONDS,
        clear_geoip_cache,
        format_country_label,
        lookup_country_code,
    )

    clear_geoip_cache()
    called_urls = []

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        called_urls.append(str(request.url))
        if str(request.url).endswith("/5.160.1.1"):
            return httpx.Response(200, json={"ip": "5.160.1.1", "country": "ir"})
        if str(request.url).endswith("/116.202.1.1"):
            return httpx.Response(200, json={"ip": "116.202.1.1", "country": "DE"})
        return httpx.Response(500, json={"error": "upstream down"})

    with httpx.Client(transport=httpx.MockTransport(_ok_handler)) as mock_client:
        assert lookup_country_code("5.160.1.1", client=mock_client, now=100.0) == "IR"
        # Cached hit for 24h -> zero extra HTTP calls
        calls_after_ir = len(called_urls)
        assert lookup_country_code("5.160.1.1", client=mock_client, now=100.0 + GEOIP_SUCCESS_TTL_SECONDS - 10) == "IR"
        assert len(called_urls) == calls_after_ir

        assert lookup_country_code("116.202.1.1", client=mock_client, now=100.0) == "DE"
        # HTTP 500 is negative-cached for 15 minutes
        assert lookup_country_code("8.8.8.8", client=mock_client, now=100.0) is None
        calls_after_fail = len(called_urls)
        assert lookup_country_code("8.8.8.8", client=mock_client, now=100.0 + GEOIP_FAILURE_TTL_SECONDS - 10) is None
        assert len(called_urls) == calls_after_fail

        # Private, loopback, link-local, and invalid IPs must skip HTTP calls completely
        before_calls = len(called_urls)
        for non_public in ("127.0.0.1", "10.0.0.5", "192.168.1.10", "::1", "169.254.10.2", "not-an-ip", None):
            assert lookup_country_code(non_public, client=mock_client) is None
        assert len(called_urls) == before_calls

    clear_geoip_cache()
    timeout_calls = 0

    def _timeout_handler(request: httpx.Request) -> httpx.Response:
        nonlocal timeout_calls
        timeout_calls += 1
        raise httpx.ReadTimeout("timed out", request=request)

    with httpx.Client(transport=httpx.MockTransport(_timeout_handler)) as timeout_client:
        assert lookup_country_code("5.160.1.1", client=timeout_client, now=200.0) is None
        # Subsequent call within 15m uses negative cache without hitting upstream again
        assert lookup_country_code("5.160.1.1", client=timeout_client, now=250.0) is None
        assert timeout_calls == 1

    clear_geoip_cache()
    assert "Iran (IR)" in format_country_label("IR", locale="en")
    assert "ایران (IR)" in format_country_label("IR", locale="fa")


def test_session_updates_ip_ua_and_country_on_subsequent_activity(client, db_session, monkeypatch):
    from app.core.security import hash_password
    from app.core.timezone import now_utc
    from app.models.user import User, UserRole
    from app.services.auth_service import (
        create_session,
        list_active_sessions_for_user,
        touch_session_last_seen_if_stale,
    )
    from app.services.geoip_service import clear_geoip_cache, lookup_country_code

    clear_geoip_cache()
    user = User(
        username="geo_student",
        email="geo_student@example.com",
        hashed_password=hash_password("Pass123!"),
        full_name="Geo Student",
        role=UserRole.STUDENT,
        is_active=True,
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)

    def _geo_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/5.160.10.20"):
            return httpx.Response(200, json={"country": "IR"})
        if str(request.url).endswith("/116.202.10.20"):
            return httpx.Response(200, json={"country": "DE"})
        if str(request.url).endswith("/185.10.20.30"):
            return httpx.Response(200, json={"country": "NL"})
        return httpx.Response(500)

    with httpx.Client(transport=httpx.MockTransport(_geo_handler)) as mock_client:
        _, sess = create_session(
            db_session,
            user,
            ip_address="5.160.10.20",
            user_agent="Mozilla/5.0 Chrome/120.0 Windows",
            geoip_client=mock_client,
        )
        assert sess.ip_address == "5.160.10.20"
        assert sess.country_code == "IR"

        # Same IP within 60-second throttle window does not write
        t_within = now_utc() + timedelta(seconds=30)
        assert (
            touch_session_last_seen_if_stale(
                db_session,
                sess,
                now=t_within,
                ip_address="5.160.10.20",
                user_agent="Mozilla/5.0 Chrome/120.0 Windows",
                geoip_client=mock_client,
            )
            is False
        )

        # New IP updates ip_address, user_agent, country_code, and last_seen_at immediately (bypasses 60s throttle)
        t_new_ip = now_utc() + timedelta(seconds=35)
        assert (
            touch_session_last_seen_if_stale(
                db_session,
                sess,
                now=t_new_ip,
                ip_address="116.202.10.20",
                user_agent="Mozilla/5.0 Firefox/125.0 Linux",
                geoip_client=mock_client,
            )
            is True
        )
        db_session.expire_all()
        fresh_sess = db_session.query(UserSession).filter(UserSession.id == sess.id).first()
        assert fresh_sess is not None
        assert fresh_sess.ip_address == "116.202.10.20"
        assert fresh_sess.country_code == "DE"
        assert "Firefox/125.0" in (fresh_sess.user_agent or "")

        # Pre-warm cache for 185.10.20.30 and verify GET request commits new IP & cached country in 0ms
        assert lookup_country_code("185.10.20.30", client=mock_client) == "NL"

    clear_geoip_cache()
    # Re-populate only 185.10.20.30 in cache, and ensure background enrichment is mocked (no real network)
    monkeypatch.setattr("app.services.auth_service.schedule_geoip_enrichment", lambda *a, **kw: False)
    with httpx.Client(transport=httpx.MockTransport(_geo_handler)) as mock_client:
        assert lookup_country_code("185.10.20.30", client=mock_client) == "NL"

    raw_token, sess2 = create_session(
        db_session,
        user,
        ip_address="127.0.0.1",
        user_agent="Mozilla/5.0 Chrome/120.0",
    )
    assert sess2.country_code is None

    monkeypatch.setattr("app.core.dependencies.get_client_ip", lambda req: "185.10.20.30")
    res = client.get(
        "/student/sessions",
        cookies={SESSION_COOKIE_NAME: raw_token, "valhalla_locale": "en"},
        headers={"User-Agent": "Mozilla/5.0 Safari/17.0 Mac OS X"},
    )
    assert res.status_code == 200
    assert "185.10.20.30" in res.text
    assert "Netherlands (NL)" in res.text

    db_session.expire_all()
    persisted = db_session.query(UserSession).filter(UserSession.id == sess2.id).first()
    assert persisted is not None
    assert persisted.ip_address == "185.10.20.30"
    assert persisted.country_code == "NL"
    assert "Safari/17.0" in (persisted.user_agent or "")

    listed = list_active_sessions_for_user(db_session, user.id, current_session_id=sess2.id)
    assert any(item["ip_address"] == "185.10.20.30" and item["country_code"] == "NL" for item in listed)


def test_student_online_indicator_within_60_seconds(
    client: TestClient,
    db_session: Session,
    tutor_user,
    student_user,
):
    tutor_tok, _ = auth_service.create_session(db_session, tutor_user, ip_address="127.0.0.1")
    _, student_sess = auth_service.create_session(db_session, student_user, ip_address="127.0.0.1")

    # Fresh session (< 60s) -> online
    assert student_user.id in auth_service.get_online_user_ids(db_session, [student_user.id])

    list_resp = client.get(
        "/tutor/students",
        cookies={SESSION_COOKIE_NAME: tutor_tok, "valhalla_locale": "en"},
    )
    assert list_resp.status_code == 200
    assert "bg-emerald-500" in list_resp.text
    assert 'title="Online now"' in list_resp.text

    detail_resp = client.get(
        f"/tutor/students/{student_user.id}",
        cookies={SESSION_COOKIE_NAME: tutor_tok, "valhalla_locale": "en"},
    )
    assert detail_resp.status_code == 200
    assert "bg-emerald-500" in detail_resp.text
    assert "Online" in detail_resp.text

    # Older than 60s -> offline
    student_sess.last_seen_at = now_utc() - timedelta(seconds=90)
    db_session.commit()
    assert student_user.id not in auth_service.get_online_user_ids(db_session, [student_user.id])

    list_resp_off = client.get(
        "/tutor/students",
        cookies={SESSION_COOKIE_NAME: tutor_tok, "valhalla_locale": "en"},
    )
    assert list_resp_off.status_code == 200
    assert 'title="Online now"' not in list_resp_off.text


def test_two_factor_auth_login_and_tutor_reset(
    client: TestClient,
    db_session: Session,
    tutor_user,
    student_user,
):
    from app.services.two_factor_service import (
        PENDING_2FA_COOKIE_NAME,
        compute_totp_code,
        get_active_two_factor_secret,
        get_pending_two_factor_secret,
    )

    student_tok, student_sess = auth_service.create_session(db_session, student_user, ip_address="127.0.0.1")

    # 1. Student starts 2FA setup in /student/sessions
    setup_resp = client.post(
        "/student/sessions/2fa/setup",
        data={"csrf_token": student_sess.csrf_token},
        cookies={SESSION_COOKIE_NAME: student_tok},
        follow_redirects=False,
    )
    assert setup_resp.status_code == 303
    db_session.expire_all()
    db_session.refresh(student_user)
    pending_secret = get_pending_two_factor_secret(student_user)
    assert pending_secret is not None

    # Pending setup page renders inline SVG QR code
    pending_page = client.get("/student/sessions", cookies={SESSION_COOKIE_NAME: student_tok})
    assert pending_page.status_code == 200
    assert 'aria-label="2FA QR Code"' in pending_page.text
    assert "<svg " in pending_page.text

    # Wrong code cannot activate 2FA
    bad_enable = client.post(
        "/student/sessions/2fa/enable",
        data={"csrf_token": student_sess.csrf_token, "code": "000000"},
        cookies={SESSION_COOKIE_NAME: student_tok},
        follow_redirects=False,
    )
    assert bad_enable.status_code == 303
    assert "err=" in bad_enable.headers["location"]
    db_session.refresh(student_user)
    assert student_user.totp_enabled is False

    # Valid TOTP activates 2FA and returns recovery codes once
    good_code = compute_totp_code(pending_secret)
    good_enable = client.post(
        "/student/sessions/2fa/enable",
        data={"csrf_token": student_sess.csrf_token, "code": good_code},
        cookies={SESSION_COOKIE_NAME: student_tok},
        follow_redirects=False,
    )
    assert good_enable.status_code == 303
    db_session.refresh(student_user)
    assert student_user.totp_enabled is True
    active_secret = get_active_two_factor_secret(student_user)
    assert active_secret == pending_secret

    # 2. Student logs in -> redirected to /auth/2fa, no valhalla_session yet
    login_resp = client.post(
        "/auth/login",
        data={"identifier": student_user.username, "password": "StudentSecretPassword123!"},
        follow_redirects=False,
    )
    assert login_resp.status_code == 303
    assert login_resp.headers["location"] == "/auth/2fa"
    assert SESSION_COOKIE_NAME not in login_resp.cookies
    pending_cookie = login_resp.cookies.get(PENDING_2FA_COOKIE_NAME)
    assert pending_cookie

    # GET /auth/2fa renders split-screen Valhalla 2FA UI in EN and FA with real user badge and no demo URLs
    page_2fa_en = client.get("/auth/2fa", cookies={PENDING_2FA_COOKIE_NAME: pending_cookie})
    assert page_2fa_en.status_code == 200
    assert f"@{student_user.username}" in page_2fa_en.text
    assert 'action="/auth/2fa"' in page_2fa_en.text
    assert 'id="otp-0"' in page_2fa_en.text
    assert 'id="recoveryCodeInput"' in page_2fa_en.text
    assert "demo-tutor.valhalla-network.net" not in page_2fa_en.text
    assert "@demotutor" not in page_2fa_en.text
    assert "DEMO_MODE" not in page_2fa_en.text

    page_2fa_fa = client.get(
        "/auth/2fa",
        cookies={PENDING_2FA_COOKIE_NAME: pending_cookie, "valhalla_locale": "fa"},
    )
    assert page_2fa_fa.status_code == 200
    assert 'dir="rtl"' in page_2fa_fa.text
    assert "تایید هویت دو مرحله‌ای" in page_2fa_fa.text

    # Wrong 2FA code rejected with 401 and renders status banner error + has-error red state
    bad_2fa = client.post(
        "/auth/2fa",
        data={"code": "000000"},
        cookies={PENDING_2FA_COOKIE_NAME: pending_cookie},
        follow_redirects=False,
    )
    assert bad_2fa.status_code == 401
    assert "status-banner--error is-visible" in bad_2fa.text
    assert "has-error" in bad_2fa.text

    # JSON mode (used by two_factor.html fetch): wrong code returns ok=False (401) without login
    bad_2fa_json = client.post(
        "/auth/2fa",
        data={"code": "000000"},
        headers={"Accept": "application/json"},
        cookies={PENDING_2FA_COOKIE_NAME: pending_cookie},
    )
    assert bad_2fa_json.status_code == 401
    assert bad_2fa_json.json()["ok"] is False
    assert SESSION_COOKIE_NAME not in bad_2fa_json.cookies

    # Valid 2FA code (even if submitted with Persian digits) completes sign-in and sets valhalla_session
    persian_code = compute_totp_code(active_secret).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))
    valid_2fa_json = client.post(
        "/auth/2fa",
        data={"code": persian_code},
        headers={"Accept": "application/json"},
        cookies={PENDING_2FA_COOKIE_NAME: pending_cookie},
    )
    assert valid_2fa_json.status_code == 200
    assert valid_2fa_json.json() == {"ok": True, "redirect_url": "/student/dashboard"}
    assert valid_2fa_json.cookies.get(SESSION_COOKIE_NAME)

    valid_2fa = client.post(
        "/auth/2fa",
        data={"code": persian_code},
        cookies={PENDING_2FA_COOKIE_NAME: pending_cookie},
        follow_redirects=False,
    )
    assert valid_2fa.status_code == 303
    assert valid_2fa.headers["location"] == "/student/dashboard"
    assert valid_2fa.cookies.get(SESSION_COOKIE_NAME)

    # 3. Tutor enables and disables 2FA in /tutor/settings/system
    tutor_tok, tutor_sess = auth_service.create_session(db_session, tutor_user, ip_address="127.0.0.1")
    t_setup = client.post(
        "/tutor/settings/system/2fa/setup",
        data={"csrf_token": tutor_sess.csrf_token},
        cookies={SESSION_COOKIE_NAME: tutor_tok},
        follow_redirects=False,
    )
    assert t_setup.status_code == 303
    db_session.refresh(tutor_user)
    t_secret = get_pending_two_factor_secret(tutor_user)
    assert t_secret is not None

    t_enable = client.post(
        "/tutor/settings/system/2fa/enable",
        data={"csrf_token": tutor_sess.csrf_token, "code": compute_totp_code(t_secret)},
        cookies={SESSION_COOKIE_NAME: tutor_tok},
        follow_redirects=False,
    )
    assert t_enable.status_code == 303
    db_session.refresh(tutor_user)
    assert tutor_user.totp_enabled is True

    t_disable = client.post(
        "/tutor/settings/system/2fa/disable",
        data={"csrf_token": tutor_sess.csrf_token, "code": compute_totp_code(t_secret)},
        cookies={SESSION_COOKIE_NAME: tutor_tok},
        follow_redirects=False,
    )
    assert t_disable.status_code == 303
    db_session.refresh(tutor_user)
    assert tutor_user.totp_enabled is False

    # 4. RBAC: Student cannot reset another student's 2FA; Tutor can reset student's 2FA
    forbidden_reset = client.post(
        f"/tutor/students/{student_user.id}/2fa/reset",
        data={"csrf_token": student_sess.csrf_token},
        cookies={SESSION_COOKIE_NAME: student_tok},
        follow_redirects=False,
    )
    assert forbidden_reset.status_code == 403

    tutor_reset = client.post(
        f"/tutor/students/{student_user.id}/2fa/reset",
        data={"csrf_token": tutor_sess.csrf_token},
        cookies={SESSION_COOKIE_NAME: tutor_tok},
        follow_redirects=False,
    )
    assert tutor_reset.status_code == 303
    db_session.refresh(student_user)
    assert student_user.totp_enabled is False
    assert student_user.totp_secret_encrypted is None

    # After reset, student logs in directly without 2FA challenge
    direct_login = client.post(
        "/auth/login",
        data={"identifier": student_user.username, "password": "StudentSecretPassword123!"},
        follow_redirects=False,
    )
    assert direct_login.status_code == 303
    assert direct_login.headers["location"] == "/student/dashboard"


def test_qr_code_svg_decodes_cleanly_across_versions():
    from app.services.qr_svg import (
        _ALIGNMENT_POSITIONS,
        _GF_EXP,
        _VERSION_L_SPECS,
        _gf_mul,
        _mask_fn,
        generate_qr_matrix,
        render_qr_svg,
    )

    def _decode_and_assert(text: str) -> int:
        g = generate_qr_matrix(text)
        n = len(g)
        version = (n - 21) // 4 + 1
        assert 21 + 4 * (version - 1) == n

        # Both copies of BCH(15,5) format info must match and have syndrome 0
        c1_bits = [
            g[8][0], g[8][1], g[8][2], g[8][3], g[8][4], g[8][5],
            g[8][7], g[8][8], g[7][8],
            g[5][8], g[4][8], g[3][8], g[2][8], g[1][8], g[0][8],
        ]
        c2_bits = [g[n - 1 - i][8] for i in range(7)] + [g[8][n - 8 + i] for i in range(8)]
        assert c1_bits == c2_bits

        fmt_raw = 0
        for b in c1_bits:
            fmt_raw = (fmt_raw << 1) | int(b)
        fmt = fmt_raw ^ 0x5412
        rem = fmt
        for i in range(14, 9, -1):
            if (rem >> i) & 1:
                rem ^= 0x537 << (i - 10)
        assert rem == 0
        assert ((fmt >> 13) & 0x3) == 0b01
        mask_id = (fmt >> 10) & 0x7

        # Alignment patterns must all be intact (including timing-row intersections on V7+)
        centers = _ALIGNMENT_POSITIONS[version]
        for rc in centers:
            for cc in centers:
                if (rc, cc) in ((centers[0], centers[0]), (centers[0], centers[-1]), (centers[-1], centers[0])):
                    continue
                assert g[rc][cc] is True

        func = [[False] * n for _ in range(n)]
        for rr in range(8):
            for cc in range(8):
                func[rr][cc] = True
            for cc in range(n - 8, n):
                func[rr][cc] = True
        for rr in range(n - 8, n):
            for cc in range(8):
                func[rr][cc] = True
        for rc in centers:
            for cc in centers:
                if not func[rc][cc]:
                    for dr in range(-2, 3):
                        for dc in range(-2, 3):
                            func[rc + dr][cc + dc] = True
        for i in range(8, n - 8):
            func[6][i] = True
            func[i][6] = True
        func[4 * version + 9][8] = True
        for i in range(9):
            func[8][i] = True
            func[i][8] = True
        for i in range(8):
            func[8][n - 1 - i] = True
        for i in range(7):
            func[n - 1 - i][8] = True
        if version >= 7:
            for i in range(18):
                func[i // 3][n - 11 + (i % 3)] = True
                func[n - 11 + (i % 3)][i // 3] = True

        bits = []
        upward = True
        col = n - 1
        while col > 0:
            if col == 6:
                col -= 1
            for row in (range(n - 1, -1, -1) if upward else range(n)):
                for dc in (0, -1):
                    c = col + dc
                    if not func[row][c]:
                        val = g[row][c]
                        if _mask_fn(mask_id, row, c):
                            val = not val
                        bits.append(int(val))
            upward = not upward
            col -= 2

        _, total_data, ec_len, g1c, g1l, g2c, g2l = _VERSION_L_SPECS[version - 1]
        total_cw = total_data + ec_len * (g1c + g2c)
        cws = []
        for idx in range(total_cw):
            b = 0
            for k in range(8):
                b = (b << 1) | bits[idx * 8 + k]
            cws.append(b)

        blocks_d = [[] for _ in range(g1c + g2c)]
        lengths = [g1l] * g1c + [g2l] * g2c
        pos = 0
        for i in range(max(lengths)):
            for bi, blen in enumerate(lengths):
                if i < blen:
                    blocks_d[bi].append(cws[pos])
                    pos += 1
        blocks_e = [[] for _ in range(g1c + g2c)]
        for i in range(ec_len):
            for bi in range(g1c + g2c):
                blocks_e[bi].append(cws[pos])
                pos += 1

        for bi in range(g1c + g2c):
            poly = blocks_d[bi] + blocks_e[bi]
            for j in range(ec_len):
                root = _GF_EXP[j]
                s = 0
                for coeff in poly:
                    s = _gf_mul(s, root) ^ coeff
                assert s == 0

        all_data = [b for blk in blocks_d for b in blk]
        dbits = "".join(f"{b:08b}" for b in all_data)
        c_bits = 8 if version <= 9 else 16
        length = int(dbits[4 : 4 + c_bits], 2)
        out = bytes(int(dbits[4 + c_bits + i * 8 : 4 + c_bits + (i + 1) * 8], 2) for i in range(length))
        assert out.decode("utf-8") == text
        return version

    assert _decode_and_assert("HELLO WORLD") == 1
    assert _decode_and_assert("otpauth://totp/Valhalla%20Tutor:kian?secret=JBSWY3DPEHPK3PXP&issuer=Valhalla%20Tutor&algorithm=SHA1&digits=6&period=30") == 6
    assert _decode_and_assert("otpauth://totp/Valhalla%20Tutor:student_long_name_123?secret=ABCDEFGHIJKLMNOPQRSTUVWXYZ234567&issuer=Valhalla%20Tutor&algorithm=SHA1&digits=6&period=30") == 7
    assert _decode_and_assert("B" * 270) == 10

    svg = render_qr_svg("otpauth://totp/Valhalla%20Tutor:kian?secret=JBSWY3DPEHPK3PXP&issuer=Valhalla%20Tutor")
    assert 'fill="#ffffff"' in svg
    assert 'fill="#000000"' in svg
    assert "bg-white" not in svg


def test_student_change_password(
    client: TestClient,
    db_session: Session,
    student_user,
):
    tok1, sess1 = auth_service.create_session(db_session, student_user, ip_address="127.0.0.1")
    tok2, sess2 = auth_service.create_session(db_session, student_user, ip_address="127.0.0.1")

    page = client.get(
        "/student/sessions",
        cookies={SESSION_COOKIE_NAME: tok1, "valhalla_locale": "en"},
    )
    assert page.status_code == 200
    assert "Change Password" in page.text

    # Wrong current password
    bad_cur = client.post(
        "/student/sessions/password",
        data={
            "csrf_token": sess1.csrf_token,
            "current_password": "WrongPassword!",
            "new_password": "NewStrongPassword123!",
            "confirm_password": "NewStrongPassword123!",
        },
        cookies={SESSION_COOKIE_NAME: tok1},
        follow_redirects=False,
    )
    assert bad_cur.status_code == 303
    assert "Current%20password%20is%20incorrect" in bad_cur.headers["location"]

    # Too short password
    short_pw = client.post(
        "/student/sessions/password",
        data={
            "csrf_token": sess1.csrf_token,
            "current_password": "StudentSecretPassword123!",
            "new_password": "short",
            "confirm_password": "short",
        },
        cookies={SESSION_COOKIE_NAME: tok1},
        follow_redirects=False,
    )
    assert short_pw.status_code == 303
    assert "at%20least%208%20characters" in short_pw.headers["location"]

    # Mismatched confirmation
    mismatch = client.post(
        "/student/sessions/password",
        data={
            "csrf_token": sess1.csrf_token,
            "current_password": "StudentSecretPassword123!",
            "new_password": "NewStrongPassword123!",
            "confirm_password": "DifferentPassword123!",
        },
        cookies={SESSION_COOKIE_NAME: tok1},
        follow_redirects=False,
    )
    assert mismatch.status_code == 303
    assert "do%20not%20match" in mismatch.headers["location"]

    # Valid update succeeds, keeps current session active, and revokes other sessions
    ok = client.post(
        "/student/sessions/password",
        data={
            "csrf_token": sess1.csrf_token,
            "current_password": "StudentSecretPassword123!",
            "new_password": "NewStrongPassword123!",
            "confirm_password": "NewStrongPassword123!",
        },
        cookies={SESSION_COOKIE_NAME: tok1},
        follow_redirects=False,
    )
    assert ok.status_code == 303
    assert "msg=" in ok.headers["location"]

    db_session.expire_all()
    db_session.refresh(sess1)
    db_session.refresh(sess2)
    assert sess1.is_revoked is False
    assert sess2.is_revoked is True

    # Old password rejected, new password works
    old_login = client.post(
        "/auth/login",
        data={"identifier": student_user.username, "password": "StudentSecretPassword123!"},
        follow_redirects=False,
    )
    assert old_login.status_code == 401

    new_login = client.post(
        "/auth/login",
        data={"identifier": student_user.username, "password": "NewStrongPassword123!"},
        follow_redirects=False,
    )
    assert new_login.status_code == 303
    assert new_login.headers["location"] == "/student/dashboard"


def test_pwa_manifest_service_worker_and_mobile_install_prompt(
    client: TestClient,
    db_session: Session,
    student_user,
):
    sw_resp = client.get("/sw.js")
    assert sw_resp.status_code == 200
    assert "javascript" in sw_resp.headers.get("content-type", "")
    assert sw_resp.headers.get("service-worker-allowed") == "/"

    manifest_resp = client.get("/icons/site.webmanifest")
    assert manifest_resp.status_code == 200
    manifest = manifest_resp.json()
    assert manifest["start_url"] == "/"
    assert manifest["display"] == "standalone"
    purposes = {icon.get("purpose") for icon in manifest["icons"]}
    assert {"any", "maskable"}.issubset(purposes)

    js_resp = client.get("/static/js/pwa-install.js")
    assert js_resp.status_code == 200
    assert "beforeinstallprompt" in js_resp.text
    assert "detectMobilePlatform" in js_resp.text

    # Login page (LTR EN & RTL FA) includes the polished iOS + Android PWA install card
    login_en = client.get("/auth/login", cookies={"valhalla_locale": "en"})
    assert login_en.status_code == 200
    assert 'id="vt-pwa-install"' in login_en.text
    assert 'id="vt-pwa-ios-panel"' in login_en.text
    assert 'id="vt-pwa-android-panel"' in login_en.text
    assert "Add to Home Screen" in login_en.text
    assert 'name="apple-mobile-web-app-capable"' in login_en.text

    login_fa = client.get("/auth/login", cookies={"valhalla_locale": "fa"})
    assert login_fa.status_code == 200
    assert 'id="vt-pwa-install"' in login_fa.text
    assert "نصب اپلیکیشن وال‌هالا" in login_fa.text

    # Authenticated dashboard inherits base.html + PWA prompt
    st_tok, _ = auth_service.create_session(db_session, student_user, ip_address="127.0.0.1")
    dash = client.get("/student/dashboard", cookies={SESSION_COOKIE_NAME: st_tok})
    assert dash.status_code == 200
    assert 'id="vt-pwa-install"' in dash.text
    assert "/static/js/pwa-install.js" in dash.text

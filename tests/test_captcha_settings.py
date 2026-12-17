import logging
import sys
from urllib.parse import unquote

import httpx
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

import app.cli as cli_module
from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.i18n import LOCALE_COOKIE_NAME
from app.models.user import User
from app.services.captcha_service import (
    HCAPTCHA_VERIFY_URL,
    RECAPTCHA_VERIFY_URL,
    get_active_login_captcha,
    get_captcha_settings,
    update_captcha_settings,
    verify_login_captcha,
)


def test_settings_hub_navigation_and_rbac(
    client: TestClient,
    tutor_session,
    student_session,
):
    # Unauthenticated -> 401
    assert client.get("/tutor/settings", follow_redirects=False).status_code == 401
    assert client.get("/tutor/settings/captcha", follow_redirects=False).status_code == 401

    # Student -> 403
    s_token, _ = student_session
    assert client.get("/tutor/settings", cookies={SESSION_COOKIE_NAME: s_token}, follow_redirects=False).status_code == 403
    assert client.get("/tutor/settings/captcha", cookies={SESSION_COOKIE_NAME: s_token}, follow_redirects=False).status_code == 403

    t_token, t_rec = tutor_session

    # POST without CSRF -> 403
    resp_no_csrf = client.post(
        "/tutor/settings/captcha",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={"provider": "off"},
        follow_redirects=False,
    )
    assert resp_no_csrf.status_code == 403

    # GET /tutor/settings redirects to /tutor/settings/backup
    resp_hub = client.get(
        "/tutor/settings",
        cookies={SESSION_COOKIE_NAME: t_token},
        follow_redirects=False,
    )
    assert resp_hub.status_code == 303
    assert resp_hub.headers["location"] == "/tutor/settings/backup"

    # Both Backup and Captcha pages show shared Settings tabs and navbar "Settings" link
    backup_page = client.get(
        "/tutor/settings/backup",
        cookies={SESSION_COOKIE_NAME: t_token, LOCALE_COOKIE_NAME: "en"},
    )
    assert backup_page.status_code == 200
    assert "/tutor/settings/backup" in backup_page.text
    assert "/tutor/settings/captcha" in backup_page.text
    assert 'href="/tutor/settings"' in backup_page.text
    assert ">Settings<" in backup_page.text

    captcha_page = client.get(
        "/tutor/settings/captcha",
        cookies={SESSION_COOKIE_NAME: t_token, LOCALE_COOKIE_NAME: "en"},
    )
    assert captcha_page.status_code == 200
    assert "/tutor/settings/backup" in captcha_page.text
    assert "/tutor/settings/captcha" in captcha_page.text
    assert "disable-captcha" in captcha_page.text

    # Persian localization on settings hub
    fa_page = client.get(
        "/tutor/settings/captcha",
        cookies={SESSION_COOKIE_NAME: t_token, LOCALE_COOKIE_NAME: "fa"},
    )
    assert fa_page.status_code == 200
    assert "تنظیمات" in fa_page.text
    assert "کپچا" in fa_page.text
    assert "پشتیبان‌گیری" in fa_page.text


def test_captcha_settings_validation_encryption_masking_and_preservation(
    client: TestClient,
    db_session: Session,
    tutor_session,
):
    t_token, t_rec = tutor_session

    # Reject enabling hCaptcha without keys
    resp_missing = client.post(
        "/tutor/settings/captcha",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={
            "csrf_token": t_rec.csrf_token,
            "provider": "hcaptcha",
            "hcaptcha_site_key": "site-only",
            "hcaptcha_secret_key": "",
        },
        follow_redirects=False,
    )
    assert resp_missing.status_code == 303
    assert "err=" in resp_missing.headers["location"]
    assert get_active_login_captcha(db_session) == ("off", None)

    # Reject enabling reCAPTCHA without site key
    resp_missing_r = client.post(
        "/tutor/settings/captcha",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={
            "csrf_token": t_rec.csrf_token,
            "provider": "recaptcha",
            "recaptcha_site_key": "   ",
            "recaptcha_secret_key": "rec-secret-9999",
        },
        follow_redirects=False,
    )
    assert resp_missing_r.status_code == 303
    assert "err=" in resp_missing_r.headers["location"]
    assert get_active_login_captcha(db_session) == ("off", None)

    # Reject invalid provider
    resp_bad_prov = client.post(
        "/tutor/settings/captcha",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={
            "csrf_token": t_rec.csrf_token,
            "provider": "turnstile",
        },
        follow_redirects=False,
    )
    assert resp_bad_prov.status_code == 303
    assert "err=" in resp_bad_prov.headers["location"]

    # Save valid hCaptcha keys (with surrounding whitespace)
    h_secret = "0xHCAPTCHA_SECRET_NEVER_EXPOSE_1234"
    resp_save_h = client.post(
        "/tutor/settings/captcha",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={
            "csrf_token": t_rec.csrf_token,
            "provider": "hcaptcha",
            "hcaptcha_site_key": "  h-site-key-111  ",
            "hcaptcha_secret_key": f"  {h_secret}  ",
        },
        follow_redirects=False,
    )
    assert resp_save_h.status_code == 303
    assert "msg=" in resp_save_h.headers["location"]

    rec = get_captcha_settings(db_session)
    assert rec.provider == "hcaptcha"
    assert rec.hcaptcha_site_key == "h-site-key-111"
    assert rec.hcaptcha_secret_key_encrypted is not None
    assert h_secret not in rec.hcaptcha_secret_key_encrypted
    assert rec.hcaptcha_secret_key_mask == "••••1234"

    # HTML page never exposes decrypted secret
    page = client.get("/tutor/settings/captcha", cookies={SESSION_COOKIE_NAME: t_token})
    assert page.status_code == 200
    assert h_secret not in page.text
    assert "••••1234" in page.text
    assert "h-site-key-111" in page.text

    # Re-saving with blank secret preserves existing encrypted secret
    enc_before = rec.hcaptcha_secret_key_encrypted
    client.post(
        "/tutor/settings/captcha",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={
            "csrf_token": t_rec.csrf_token,
            "provider": "hcaptcha",
            "hcaptcha_site_key": "h-site-key-111",
            "hcaptcha_secret_key": "",
        },
        follow_redirects=False,
    )
    db_session.refresh(rec)
    assert rec.hcaptcha_secret_key_encrypted == enc_before

    # Save reCAPTCHA keys while preserving hCaptcha keys
    r_secret = "6LeRECAPTCHA_SECRET_KEEP_HIDDEN_5678"
    resp_save_r = client.post(
        "/tutor/settings/captcha",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={
            "csrf_token": t_rec.csrf_token,
            "provider": "recaptcha",
            "hcaptcha_site_key": "h-site-key-111",
            "recaptcha_site_key": "r-site-key-222",
            "recaptcha_secret_key": r_secret,
        },
        follow_redirects=False,
    )
    assert resp_save_r.status_code == 303
    assert "msg=" in resp_save_r.headers["location"]
    db_session.refresh(rec)
    assert rec.provider == "recaptcha"
    assert rec.hcaptcha_site_key == "h-site-key-111"
    assert rec.hcaptcha_secret_key_encrypted == enc_before
    assert rec.recaptcha_site_key == "r-site-key-222"
    assert rec.recaptcha_secret_key_mask == "••••5678"
    assert r_secret not in rec.recaptcha_secret_key_encrypted

    # Clear reCAPTCHA secret while switching back to off
    client.post(
        "/tutor/settings/captcha",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={
            "csrf_token": t_rec.csrf_token,
            "provider": "off",
            "hcaptcha_site_key": "h-site-key-111",
            "recaptcha_site_key": "r-site-key-222",
            "clear_recaptcha_secret": "1",
        },
        follow_redirects=False,
    )
    db_session.refresh(rec)
    assert rec.provider == "off"
    assert rec.recaptcha_secret_key_encrypted is None
    assert rec.recaptcha_secret_key_mask is None
    assert rec.hcaptcha_secret_key_encrypted == enc_before


def test_verify_login_captcha_off_hcaptcha_and_recaptcha(
    db_session: Session,
    caplog,
):
    caplog.set_level(logging.WARNING)

    # Provider off -> immediately True
    ok, reason = verify_login_captcha(db_session, {})
    assert (ok, reason) == (True, None)

    # Configure hCaptcha
    h_secret = "hcaptcha-super-secret-xyz"
    update_captcha_settings(
        db_session,
        provider="hcaptcha",
        hcaptcha_site_key="h-site-1",
        hcaptcha_secret_key=h_secret,
    )

    # Missing token
    assert verify_login_captcha(db_session, {"h-captcha-response": "   "}) == (False, "missing")

    # Mocked pass
    captured = {}

    def handler_ok(req: httpx.Request) -> httpx.Response:
        captured["url"] = str(req.url)
        captured["body"] = req.content.decode("utf-8")
        return httpx.Response(200, json={"success": True})

    with httpx.Client(transport=httpx.MockTransport(handler_ok)) as mock_client:
        ok, reason = verify_login_captcha(
            db_session,
            {"h-captcha-response": "tok-123"},
            remote_ip="203.0.113.10",
            client=mock_client,
        )
    assert (ok, reason) == (True, None)
    assert captured["url"] == HCAPTCHA_VERIFY_URL
    assert "sitekey=h-site-1" in captured["body"]
    assert "remoteip=203.0.113.10" in captured["body"]
    assert f"secret={h_secret}" in captured["body"]

    # Mocked fail (success=False)
    def handler_fail(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": False, "error-codes": ["invalid-input-response"]})

    with httpx.Client(transport=httpx.MockTransport(handler_fail)) as mock_client:
        assert verify_login_captcha(db_session, {"h-captcha-response": "bad"}, client=mock_client) == (False, "failed")

    # Mocked timeout
    def handler_timeout(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=req)

    with httpx.Client(transport=httpx.MockTransport(handler_timeout)) as mock_client:
        assert verify_login_captcha(db_session, {"h-captcha-response": "tok"}, client=mock_client) == (False, "error")

    # Configure reCAPTCHA
    r_secret = "recaptcha-super-secret-abc"
    update_captcha_settings(
        db_session,
        provider="recaptcha",
        recaptcha_site_key="r-site-2",
        recaptcha_secret_key=r_secret,
    )

    assert verify_login_captcha(db_session, {}) == (False, "missing")

    captured_r = {}

    def handler_r_ok(req: httpx.Request) -> httpx.Response:
        captured_r["url"] = str(req.url)
        captured_r["body"] = req.content.decode("utf-8")
        return httpx.Response(200, json={"success": True})

    with httpx.Client(transport=httpx.MockTransport(handler_r_ok)) as mock_client:
        ok, reason = verify_login_captcha(
            db_session,
            {"g-recaptcha-response": "rtok-456"},
            remote_ip="198.51.100.7",
            client=mock_client,
        )
    assert (ok, reason) == (True, None)
    assert captured_r["url"] == RECAPTCHA_VERIFY_URL
    assert "remoteip=198.51.100.7" in captured_r["body"]
    assert f"secret={r_secret}" in captured_r["body"]

    with httpx.Client(transport=httpx.MockTransport(handler_fail)) as mock_client:
        assert verify_login_captcha(db_session, {"g-recaptcha-response": "bad"}, client=mock_client) == (False, "failed")

    with httpx.Client(transport=httpx.MockTransport(handler_timeout)) as mock_client:
        assert verify_login_captcha(db_session, {"g-recaptcha-response": "tok"}, client=mock_client) == (False, "error")

    # Secrets must never appear in logs
    assert h_secret not in caplog.text
    assert r_secret not in caplog.text


def test_cli_disable_captcha_resets_provider_to_off(
    db_session: Session,
    monkeypatch,
    capsys,
):
    update_captcha_settings(
        db_session,
        provider="hcaptcha",
        hcaptcha_site_key="h-site",
        hcaptcha_secret_key="h-secret",
    )
    assert get_active_login_captcha(db_session) == ("hcaptcha", "h-site")

    class _NoCloseSessionProxy:
        def __init__(self, session: Session):
            self._session = session

        def __getattr__(self, item):
            return getattr(self._session, item)

        def close(self):
            pass

    monkeypatch.setattr(cli_module, "SessionLocal", lambda: _NoCloseSessionProxy(db_session))
    monkeypatch.setattr(sys, "argv", ["app.cli", "disable-captcha"])

    cli_module.main()
    out = capsys.readouterr().out
    assert "off" in out.lower()

    rec = get_captcha_settings(db_session)
    assert rec.provider == "off"
    assert rec.hcaptcha_site_key == "h-site"
    assert rec.hcaptcha_secret_key_encrypted is not None


def test_login_integration_and_dynamic_csp(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    monkeypatch,
):
    # 1. Default provider == off: no captcha scripts, strict CSP
    health_resp = client.get("/health")
    health_csp = health_resp.headers["Content-Security-Policy"]
    assert "hcaptcha.com" not in health_csp
    assert "recaptcha.net" not in health_csp
    assert "google.com" not in health_csp
    assert "frame-ancestors 'self'" in health_csp

    login_off = client.get("/auth/login")
    assert login_off.status_code == 200
    assert "hcaptcha.com" not in login_off.text
    assert "recaptcha/api.js" not in login_off.text
    off_csp = login_off.headers["Content-Security-Policy"]
    assert "'unsafe-eval'" not in off_csp
    assert "hcaptcha.com" not in off_csp
    assert "recaptcha.net" not in off_csp
    assert "frame-ancestors 'self'" in off_csp

    # 2. Provider == hcaptcha
    update_captcha_settings(
        db_session,
        provider="hcaptcha",
        hcaptcha_site_key="site-h-test",
        hcaptcha_secret_key="secret-h-test",
    )
    login_h = client.get("/auth/login", cookies={LOCALE_COOKIE_NAME: "en"})
    assert login_h.status_code == 200
    assert "https://js.hcaptcha.com/1/api.js?hl=en" in login_h.text
    assert 'class="h-captcha"' in login_h.text
    assert 'data-sitekey="site-h-test"' in login_h.text
    h_csp = login_h.headers["Content-Security-Policy"]
    assert "https://hcaptcha.com https://*.hcaptcha.com" in h_csp
    assert "frame-src 'self' https://hcaptcha.com https://*.hcaptcha.com" in h_csp
    assert "www.google.com" not in h_csp
    assert "'unsafe-eval'" not in h_csp
    assert "frame-ancestors 'self'" in h_csp

    # Non-login route still excludes captcha domains
    assert "hcaptcha.com" not in client.get("/health").headers["Content-Security-Policy"]

    # POST /auth/login must check captcha BEFORE authenticate_user
    auth_called = False

    def spy_auth(*args, **kwargs):
        nonlocal auth_called
        auth_called = True
        return tutor_user, None

    monkeypatch.setattr("app.routers.auth.authenticate_user_with_status", spy_auth)

    # Missing captcha -> 400, username preserved, authenticate_user NOT called
    bad_post = client.post(
        "/auth/login",
        cookies={LOCALE_COOKIE_NAME: "en"},
        data={"identifier": "headtutor", "password": "TutorSecretPassword123!"},
    )
    assert bad_post.status_code == 400
    assert auth_called is False
    assert "Please complete the captcha challenge." in bad_post.text
    assert 'value="headtutor"' in bad_post.text
    assert "TutorSecretPassword123!" not in bad_post.text
    assert 'class="h-captcha"' in bad_post.text

    # Mock verify_login_captcha failing -> 400, remote_ip extracted from X-Forwarded-For
    seen_ips = []

    def fake_verify_fail(db, form_data, remote_ip=None, client=None):
        seen_ips.append(remote_ip)
        return False, "failed"

    monkeypatch.setattr("app.routers.auth.verify_login_captcha", fake_verify_fail)
    with TestClient(client.app, client=("127.0.0.1", 50000)) as proxied_client:
        fail_post = proxied_client.post(
            "/auth/login",
            cookies={LOCALE_COOKIE_NAME: "en"},
            headers={"X-Forwarded-For": "198.51.100.42"},
            data={
                "identifier": "headtutor",
                "password": "TutorSecretPassword123!",
                "h-captcha-response": "bad-token",
            },
        )
    assert fail_post.status_code == 400
    assert auth_called is False
    assert seen_ips == ["198.51.100.42"]
    assert "Captcha verification failed. Please try again." in fail_post.text

    # Mock verify_login_captcha passing -> proceeds to authenticate_user and logs in
    monkeypatch.setattr("app.routers.auth.verify_login_captcha", lambda db, form_data, remote_ip=None, client=None: (True, None))
    ok_post = client.post(
        "/auth/login",
        data={
            "identifier": "headtutor",
            "password": "TutorSecretPassword123!",
            "h-captcha-response": "valid-token",
        },
        follow_redirects=False,
    )
    assert ok_post.status_code == 303
    assert auth_called is True
    assert SESSION_COOKIE_NAME in ok_post.cookies

    # 3. Provider == recaptcha (v2 checkbox)
    update_captcha_settings(
        db_session,
        provider="recaptcha",
        recaptcha_version="v2",
        recaptcha_site_key="site-r-test",
        recaptcha_secret_key="secret-r-test",
    )
    login_r = client.get("/auth/login", cookies={LOCALE_COOKIE_NAME: "fa"})
    assert login_r.status_code == 200
    assert "https://www.google.com/recaptcha/api.js?hl=fa" in login_r.text
    assert 'class="g-recaptcha"' in login_r.text
    assert 'data-sitekey="site-r-test"' in login_r.text
    r_csp = login_r.headers["Content-Security-Policy"]
    assert "https://www.google.com https://www.gstatic.com https://www.recaptcha.net" in r_csp
    assert "frame-src 'self' https://www.google.com https://www.recaptcha.net" in r_csp
    assert "https://www.gstatic.com" in r_csp
    assert "hcaptcha.com" not in r_csp
    assert "'unsafe-eval'" not in r_csp
    assert "frame-ancestors 'self'" in r_csp

    # 4. Provider == recaptcha (v3 score-based)
    update_captcha_settings(
        db_session,
        provider="recaptcha",
        recaptcha_version="v3",
        recaptcha_v3_min_score=0.7,
        recaptcha_site_key="site-r3-test",
        recaptcha_secret_key="secret-r3-test",
    )
    login_r3 = client.get("/auth/login", cookies={LOCALE_COOKIE_NAME: "en"})
    assert login_r3.status_code == 200
    assert "https://www.google.com/recaptcha/api.js?render=site-r3-test&hl=en" in login_r3.text
    assert 'id="recaptchaResponseInput"' in login_r3.text
    assert 'class="g-recaptcha"' not in login_r3.text
    assert "https://www.google.com https://www.gstatic.com https://www.recaptcha.net" in login_r3.headers["Content-Security-Policy"]


def test_recaptcha_v3_settings_validation_and_score_verification(
    client: TestClient,
    db_session: Session,
    tutor_session,
):
    t_token, t_rec = tutor_session

    # Reject invalid version & out-of-range score
    bad_ver = client.post(
        "/tutor/settings/captcha",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={
            "csrf_token": t_rec.csrf_token,
            "provider": "recaptcha",
            "recaptcha_version": "v4",
            "recaptcha_v3_min_score": "0.5",
            "recaptcha_site_key": "r3-site",
            "recaptcha_secret_key": "r3-secret-1234",
        },
        follow_redirects=False,
    )
    assert bad_ver.status_code == 303
    assert "err=" in bad_ver.headers["location"]

    bad_score = client.post(
        "/tutor/settings/captcha",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={
            "csrf_token": t_rec.csrf_token,
            "provider": "recaptcha",
            "recaptcha_version": "v3",
            "recaptcha_v3_min_score": "1.5",
            "recaptcha_site_key": "r3-site",
            "recaptcha_secret_key": "r3-secret-1234",
        },
        follow_redirects=False,
    )
    assert bad_score.status_code == 303
    assert "err=" in bad_score.headers["location"]

    # Save valid reCAPTCHA v3 config via UI route
    ok_save = client.post(
        "/tutor/settings/captcha",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={
            "csrf_token": t_rec.csrf_token,
            "provider": "recaptcha",
            "recaptcha_version": "v3",
            "recaptcha_v3_min_score": "0.6",
            "recaptcha_site_key": "r3-site",
            "recaptcha_secret_key": "r3-secret-1234",
        },
        follow_redirects=False,
    )
    assert ok_save.status_code == 303
    assert "msg=" in ok_save.headers["location"]
    rec = get_captcha_settings(db_session)
    assert rec.provider == "recaptcha"
    assert rec.recaptcha_version == "v3"
    assert rec.recaptcha_v3_min_score == 0.6

    # Pass when score >= 0.6 and action == "login"
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json={"success": True, "score": 0.8, "action": "login"})
        )
    ) as mock_client:
        assert verify_login_captcha(db_session, {"g-recaptcha-response": "tok"}, client=mock_client) == (True, None)

    # Reject when score < 0.6
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json={"success": True, "score": 0.3, "action": "login"})
        )
    ) as mock_client:
        assert verify_login_captcha(db_session, {"g-recaptcha-response": "tok"}, client=mock_client) == (False, "low_score")

    # Reject when action != "login"
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json={"success": True, "score": 0.9, "action": "signup"})
        )
    ) as mock_client:
        assert verify_login_captcha(db_session, {"g-recaptcha-response": "tok"}, client=mock_client) == (False, "action_mismatch")


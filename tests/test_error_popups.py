import json
from urllib.parse import unquote

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.i18n import LOCALE_COOKIE_NAME
from app.main import app


def test_api_and_htmx_still_receive_json_errors(client: TestClient, student_session):
    s_token, _ = student_session
    client.cookies.set(LOCALE_COOKIE_NAME, "en")

    # 1. Default Accept (*/*) receives JSON 401/403
    r_api = client.get("/tutor/students")
    assert r_api.status_code == 401
    assert r_api.json()["detail"] == "Not authenticated"

    # 2. Explicit application/json receives JSON 403
    r_json = client.get(
        "/tutor/students",
        cookies={SESSION_COOKIE_NAME: s_token},
        headers={"Accept": "application/json"},
    )
    assert r_json.status_code == 403
    assert r_json.json()["detail"] == "Tutor privileges required"

    # 3. HTMX request (even with text/html Accept) receives JSON 403 so base.html htmx:responseError pops up
    r_htmx = client.get(
        "/tutor/students",
        cookies={SESSION_COOKIE_NAME: s_token},
        headers={"Accept": "text/html", "HX-Request": "true"},
    )
    assert r_htmx.status_code == 403
    assert r_htmx.json()["detail"] == "Tutor privileges required"


def test_browser_get_errors_render_popup_html_instead_of_raw_json(
    client: TestClient,
    student_session,
):
    html_headers = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}

    # 1. 401 with stale session cookie -> HTML popup + deletes stale session cookie
    r_401 = client.get(
        "/tutor/students",
        cookies={SESSION_COOKIE_NAME: "stale-expired-token", LOCALE_COOKIE_NAME: "en"},
        headers=html_headers,
        follow_redirects=False,
    )
    assert r_401.status_code == 401
    assert "text/html" in r_401.headers.get("content-type", "")
    assert 'role="alertdialog"' in r_401.text
    assert "Inactive or invalid session" in r_401.text
    assert 'href="/auth/login"' in r_401.text
    assert "max-age=0" in r_401.headers.get("set-cookie", "").lower()

    # 2. 403 Forbidden in Persian RTL -> localized popup HTML
    s_token, _ = student_session
    r_403_fa = client.get(
        "/tutor/students",
        cookies={SESSION_COOKIE_NAME: s_token, LOCALE_COOKIE_NAME: "fa"},
        headers=html_headers,
    )
    assert r_403_fa.status_code == 403
    assert "text/html" in r_403_fa.headers.get("content-type", "")
    assert 'dir="rtl"' in r_403_fa.text
    assert "عدم دسترسی" in r_403_fa.text

    # 3. 404 Not Found -> styled popup HTML
    r_404 = client.get(
        "/does-not-exist-anywhere",
        headers=html_headers,
    )
    assert r_404.status_code == 404
    assert "text/html" in r_404.headers.get("content-type", "")
    assert 'role="alertdialog"' in r_404.text
    assert "HTTP 404" in r_404.text


def test_browser_post_errors_redirect_back_with_popup_cookie_and_block_open_redirect(
    client: TestClient,
    tutor_session,
    student_session,
):
    t_token, t_rec = tutor_session
    s_token, s_rec = student_session
    html_headers = {
        "Accept": "text/html,application/xhtml+xml",
        "Referer": "http://testserver/tutor/settings/captcha",
    }

    # Same-origin POST error (missing CSRF -> 403) redirects 303 back to Referer with vt_error_popup cookie
    resp = client.post(
        "/tutor/settings/captcha",
        cookies={SESSION_COOKIE_NAME: t_token, LOCALE_COOKIE_NAME: "en"},
        headers=html_headers,
        data={"provider": "off"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/tutor/settings/captcha"
    cookie_val = resp.cookies.get("vt_error_popup")
    assert cookie_val is not None
    payload = json.loads(unquote(cookie_val))
    assert payload["status"] == 403
    assert "CSRF" in payload["message"]

    # Resulting page contains global popup dialog + cookie consumer
    page = client.get("/tutor/settings/captcha", cookies={SESSION_COOKIE_NAME: t_token})
    assert page.status_code == 200
    assert 'id="vt-error-modal"' in page.text
    assert "vtShowErrorPopup" in page.text
    assert "consumeValhallaPopupErrorCookie" in page.text

    # RequestValidationError (422) from authenticated student browser POST form redirects + sets popup cookie
    bad_422 = client.post(
        "/student/assignments/not-a-uuid/complete",
        cookies={SESSION_COOKIE_NAME: s_token},
        headers={
            "Accept": "text/html",
            "Referer": "http://testserver/student/dashboard",
        },
        data={"csrf_token": s_rec.csrf_token},
        follow_redirects=False,
    )
    assert bad_422.status_code == 303
    assert bad_422.headers["location"] == "/student/dashboard"
    payload_422 = json.loads(unquote(bad_422.cookies.get("vt_error_popup") or "{}"))
    assert payload_422["status"] == 422
    assert payload_422["message"]

    # External Referer must NEVER redirect (anti-open-redirect guard) -> renders 403 popup page directly
    ext_resp = client.post(
        "/tutor/settings/captcha",
        cookies={SESSION_COOKIE_NAME: t_token},
        headers={
            "Accept": "text/html",
            "Referer": "https://evil.example/phish",
        },
        data={"provider": "off"},
        follow_redirects=False,
    )
    assert ext_resp.status_code == 403
    assert "text/html" in ext_resp.headers.get("content-type", "")
    assert 'role="alertdialog"' in ext_resp.text


def test_unhandled_500_shows_safe_popup_without_leaking_secrets(monkeypatch):
    route_path = "/__test_boom_popup_check"

    def _boom():
        raise RuntimeError("secret postgresql://user:SuperSecretPass@db/prod leaked")

    app.add_api_route(route_path, _boom, methods=["GET"], include_in_schema=False)
    monkeypatch.setattr(app, "debug", False)
    monkeypatch.setattr(app, "middleware_stack", app.build_middleware_stack())
    try:
        with TestClient(app, raise_server_exceptions=False) as tc:
            tc.cookies.set(LOCALE_COOKIE_NAME, "en")
            r_html = tc.get(route_path, headers={"Accept": "text/html"})
            assert r_html.status_code == 500
            assert "SuperSecretPass" not in r_html.text
            assert 'role="alertdialog"' in r_html.text
            assert "An unexpected internal error occurred." in r_html.text

            r_json = tc.get(route_path)
            assert r_json.status_code == 500
            assert "SuperSecretPass" not in r_json.text
            assert r_json.json()["detail"] == "An unexpected internal error occurred."
    finally:
        app.router.routes = [r for r in app.router.routes if getattr(r, "path", None) != route_path]

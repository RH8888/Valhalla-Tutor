import hashlib
from pathlib import Path
from urllib.parse import quote

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.i18n import LOCALE_COOKIE_NAME
from app.core.templates import clear_static_url_cache, static_url
from app.services.ai_support_service import update_ai_support_settings


def test_mobile_navigation_keeps_report_button_in_footer(client: TestClient, student_session):
    token, _ = student_session
    client.cookies.set(SESSION_COOKIE_NAME, token)
    client.cookies.set(LOCALE_COOKIE_NAME, "fa")
    response = client.get("/student/dashboard")
    assert response.status_code == 200
    html = response.text
    mobile_controls = html.split("vt-mobile-controls", 1)[1].split("</nav>", 1)[0]
    drawer = html.split('id="mobile-menu"', 1)[1].split("<main", 1)[0]
    footer = html.split("<footer", 1)[1].split("</footer>", 1)[0]

    assert 'id="mobile-menu-btn"' in mobile_controls
    assert "data-bug-report-open" not in mobile_controls
    assert "data-bug-report-open" not in drawer
    assert "data-bug-report-open" in footer
    assert "data-cp-open" in drawer
    for control in ("cp-close", "cp-back", "cp-clear", "cp-commands"):
        assert f'id="{control}"' in html


def test_student_chat_has_one_mobile_nav_with_chat_selected(client: TestClient, student_session):
    token, _ = student_session
    client.cookies.set(SESSION_COOKIE_NAME, token)
    response = client.get("/student/chat")
    assert response.status_code == 200
    assert response.text.count('class="st-bottom-nav"') == 1
    nav = response.text.split('class="st-bottom-nav"', 1)[1].split("</nav>", 1)[0]
    chat_link = nav.split('href="/student/chat"', 1)[1].split(">", 1)[0]
    assert 'aria-current="page"' in chat_link
    assert "is-active" in chat_link


def test_static_url_deterministic_content_hash(client: TestClient, db_session: Session, student_session):
    clear_static_url_cache()
    css_path = Path("app/static/css/persian-ui.css")
    expected_hash = hashlib.sha256(css_path.read_bytes()).hexdigest()[:10]

    versioned = static_url("/static/css/persian-ui.css")
    assert versioned == f"/static/css/persian-ui.css?v={expected_hash}"
    # Re-calling strips prior query params and stays deterministic
    assert static_url(versioned) == versioned

    # Path traversal outside /static must not leak a file hash
    assert static_url("/static/../../.env") == "/static/../../.env"
    assert "?v=" not in static_url("/static/does-not-exist.js")

    stu_token, _ = student_session
    client.cookies.set(SESSION_COOKIE_NAME, stu_token)
    dash = client.get("/student/dashboard")
    assert dash.status_code == 200
    assert versioned in dash.text
    assert static_url("/static/js/nav-smooth.js") in dash.text
    assert static_url("/static/js/i18n.js") in dash.text


def test_static_icons_and_sw_cache_headers(client: TestClient):
    clear_static_url_cache()
    versioned_url = static_url("/static/css/persian-ui.css")

    resp_ver = client.get(versioned_url)
    assert resp_ver.status_code == 200
    assert resp_ver.headers.get("Cache-Control") == "public, max-age=31536000, immutable"

    resp_unver = client.get("/static/css/persian-ui.css")
    assert resp_unver.status_code == 200
    assert resp_unver.headers.get("Cache-Control") == "public, max-age=3600, stale-while-revalidate=86400"

    resp_empty_v = client.get("/static/css/persian-ui.css?v=")
    assert resp_empty_v.status_code == 200
    assert resp_empty_v.headers.get("Cache-Control") == "public, max-age=3600, stale-while-revalidate=86400"

    resp_missing = client.get("/static/nonexistent-asset-xyz.js?v=12345")
    assert resp_missing.status_code == 404
    assert resp_missing.headers.get("Cache-Control") == "private, no-store"

    resp_icon = client.get("/icons/site.webmanifest")
    assert resp_icon.status_code == 200
    assert resp_icon.headers.get("Cache-Control") == "public, max-age=86400, stale-while-revalidate=604800"

    resp_fav = client.get("/favicon.ico")
    assert resp_fav.status_code == 200
    assert resp_fav.headers.get("Cache-Control") == "public, max-age=86400, stale-while-revalidate=604800"

    resp_sw = client.get("/sw.js")
    assert resp_sw.status_code == 200
    assert resp_sw.headers.get("Cache-Control") == "no-cache"
    assert resp_sw.headers.get("Service-Worker-Allowed") == "/"

    nginx_conf = Path("nginx/valhalla.conf").read_text(encoding="utf-8")
    assert "$vt_static_cache_control" in nginx_conf
    assert "location /static/" in nginx_conf
    assert "location ~ ^/(icons/|favicon\\.ico$)" in nginx_conf
    assert "location = /sw.js" in nginx_conf


def test_dynamic_html_auth_api_and_health_never_cached_on_cdn(
    client: TestClient,
    db_session: Session,
    student_session,
    tutor_session,
):
    # Unauthenticated HTML & auth routes
    for path in ("/", "/auth/login"):
        resp = client.get(path, headers={"Accept": "text/html"})
        assert resp.status_code == 200
        assert resp.headers.get("Cache-Control") == "private, no-store"
        assert "Cookie" in resp.headers.get("Vary", "")

    # Health endpoints
    for path in ("/health", "/health/live", "/health/db"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert resp.headers.get("Cache-Control") == "private, no-store"

    # Student authenticated pages & API fragments
    stu_token, _ = student_session
    client.cookies.set(SESSION_COOKIE_NAME, stu_token)
    for path in ("/student/dashboard", "/student/chat/unread-count", "/student/exams"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert resp.headers.get("Cache-Control") == "private, no-store"
        if "text/html" in (resp.headers.get("content-type") or "").lower():
            assert "Cookie" in resp.headers.get("Vary", "")

    # Tutor authenticated pages
    tut_token, _ = tutor_session
    client.cookies.set(SESSION_COOKIE_NAME, tut_token)
    for path in ("/tutor/students", "/tutor/settings/ai-support"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert resp.headers.get("Cache-Control") == "private, no-store"
        assert "Cookie" in resp.headers.get("Vary", "")


def test_language_switch_navigation_and_rtl_widget_sync(
    client: TestClient,
    db_session: Session,
    student_session,
):
    client.base_url = "https://testserver"
    update_ai_support_settings(
        db_session,
        mode="gemini_only",
        gemini_api_key="AIzaNavSyncTestKey",
    )

    next_path = "/student/exams?filter=wrong&tab=analysis#section-1"
    sw_fa = client.get(
        f"/set-language?lang=fa&redirect_url={quote(next_path, safe='')}",
        follow_redirects=False,
    )
    assert sw_fa.status_code == 303
    assert sw_fa.headers["location"] == next_path
    assert "no-store" in sw_fa.headers.get("Cache-Control", "")
    assert "Cookie" in sw_fa.headers.get("Vary", "")
    assert client.cookies.get(LOCALE_COOKIE_NAME) == "fa"

    # Open redirect protection
    for bad_target in ("https://evil.example/phish", "//evil.example/phish", "javascript:alert(1)"):
        bad_resp = client.get(
            f"/set-language?lang=fa&redirect_url={quote(bad_target, safe='')}",
            follow_redirects=False,
        )
        assert bad_resp.status_code == 303
        assert bad_resp.headers["location"] == "/"

    # Unauthenticated landing & login pages also load theme.js via static_url
    login_html = client.get("/auth/login").text
    assert static_url("/static/js/theme.js") in login_html

    landing_html = client.get("/", headers={"Accept": "text/html"}).text
    assert static_url("/static/js/theme.js") in landing_html

    # Authenticated Persian RTL page renders synced dir, switcher attributes, and bottom-left widget
    stu_token, _ = student_session
    client.cookies.set(SESSION_COOKIE_NAME, stu_token)
    client.cookies.set(LOCALE_COOKIE_NAME, "fa")
    dash_fa = client.get("/student/dashboard")
    assert dash_fa.status_code == 200
    assert 'lang="fa"' in dash_fa.text
    assert 'dir="rtl"' in dash_fa.text
    assert 'data-lang-switch="en"' in dash_fa.text
    assert 'data-position="bottom-left"' in dash_fa.text

    # Verify static JS/CSS rules cleanly enforce CSP-safe language sync, view transitions,
    # committed-press prefetching, and RTL widget alignment
    i18n_js = Path("app/static/js/i18n.js").read_text(encoding="utf-8")
    assert "data-lang-switch" in i18n_js
    assert "pageshow" in i18n_js
    assert "valhalla_locale" in i18n_js

    nav_js = Path("app/static/js/nav-smooth.js").read_text(encoding="utf-8")
    assert "pointerdown" in nav_js
    assert 'link.rel = "prefetch"' in nav_js
    assert '"/set-language"' in nav_js
    assert '"/auth/"' in nav_js
    assert '"/api/"' in nav_js

    persian_css = Path("app/static/css/persian-ui.css").read_text(encoding="utf-8")
    assert "@view-transition" in persian_css
    assert "vt-lang-switching" in persian_css
    assert "html.vt-theme-switching" in persian_css
    assert "transition: none !important;" in persian_css

    # CSP-safe unified theme controller (no inline onclick="toggleValhallaTheme()")
    base_html = Path("app/templates/base.html").read_text(encoding="utf-8")
    assert "toggleValhallaTheme" not in base_html
    assert 'data-action="theme"' in base_html
    assert static_url("/static/js/theme.js") in dash_fa.text

    theme_js = Path("app/static/js/theme.js").read_text(encoding="utf-8")
    assert "startViewTransition" in theme_js
    assert "skipTransition" in theme_js
    assert "vt-theme-switching" in theme_js
    assert "pageshow" in theme_js
    assert "pagehide" in theme_js
    assert "window.applyValhallaTheme" in theme_js
    assert "window.toggleValhallaTheme" in theme_js

import re
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models.user import User
from app.services.appearance_service import (
    PRESET_DEFINITIONS,
    compute_accent_contrast,
    contrast_ratio,
    render_user_theme_style_block,
    resolve_theme_css_from_prefs,
)
from app.schemas.preferences import AppearancePreferences


def _extract_user_theme_style(html: str) -> str:
    match = re.search(
        r'<style id="user-theme-vars">(.*?)</style>',
        html,
        flags=re.DOTALL,
    )
    assert match is not None, "Expected <style id=\"user-theme-vars\"> block in HTML <head>"
    return match.group(1)


def _extract_html_tag(html: str) -> str:
    match = re.search(r"<html\b[^>]*>", html, flags=re.IGNORECASE)
    assert match is not None, "Expected <html> opening tag"
    return match.group(0)


def _auth_client(client: TestClient, token: str) -> TestClient:
    client.cookies.set("valhalla_session", token)
    client.base_url = "https://testserver"
    return client


def test_wcag_auto_contrast_and_sidebar_resolution():
    # High luminance accent -> dark foreground
    assert compute_accent_contrast("#facc15") == "#09090b"
    assert contrast_ratio("#facc15", "#09090b") >= 4.5

    # Low luminance accent -> white foreground
    assert compute_accent_contrast("#1d4ed8") == "#ffffff"
    assert contrast_ratio("#1d4ed8", "#ffffff") >= 4.5

    # All 12 presets and sidebar variants produce valid distinct light and dark sidebar/canvas surfaces
    assert len(PRESET_DEFINITIONS) == 12
    for preset_name in PRESET_DEFINITIONS:
        unified = resolve_theme_css_from_prefs(
            AppearancePreferences(preset=preset_name, sidebar_style="unified")
        )
        contrasted = resolve_theme_css_from_prefs(
            AppearancePreferences(preset=preset_name, sidebar_style="contrasted")
        )
        tinted = resolve_theme_css_from_prefs(
            AppearancePreferences(preset=preset_name, accent_color="#facc15", sidebar_style="tinted")
        )
        light_res = resolve_theme_css_from_prefs(
            AppearancePreferences(preset=preset_name), mode_override="light"
        )
        dark_res = resolve_theme_css_from_prefs(
            AppearancePreferences(preset=preset_name), mode_override="dark"
        )
        assert light_res["--bg-canvas"] != dark_res["--bg-canvas"]
        assert unified["--bg-sidebar"] != contrasted["--bg-sidebar"]
        assert tinted["--bg-sidebar"] != unified["--bg-sidebar"]
        assert "--accent-contrast" in tinted
        assert "--radius-card" in tinted
        assert "--density-scale" in tinted


def test_student_appearance_persistence_zero_fouc_and_reset(
    client: TestClient,
    db_session: Session,
    student_user: User,
    student_session,
):
    raw_token, session_rec = student_session
    _auth_client(client, raw_token)

    # Default state: no locked theme attribute, clean default Indigo CSS variables (white button text)
    resp_default = client.get("/student/dashboard")
    assert resp_default.status_code == 200
    assert "data-vt-locked-theme" not in _extract_html_tag(resp_default.text)
    default_style = _extract_user_theme_style(resp_default.text)
    assert "--radius-card: 12px;" in default_style
    assert "--accent: #4f46e5;" in default_style
    assert "--accent-contrast: #ffffff;" in default_style

    # No template references nonexistent --radius-button
    from pathlib import Path

    for tpl in Path("app/templates").rglob("*.html"):
        assert "--radius-button" not in tpl.read_text(encoding="utf-8"), f"Found --radius-button in {tpl}"

    # Save custom dark theme + gold accent + pill + compact
    payload = {
        "preset": "midnight_slate",
        "accent_color": "#facc15",
        "sidebar_style": "tinted",
        "radius": "pill",
        "density": "compact",
    }
    resp_save = client.post(
        "/api/settings/appearance",
        json=payload,
        headers={"X-CSRF-Token": session_rec.csrf_token},
    )
    assert resp_save.status_code == 200
    body = resp_save.json()
    assert body["saved"] is True
    assert body["reset"] is False
    assert body["mode"] == "dark"
    assert body["accent_contrast"] == "#09090b"
    expected_saved = {**payload, "mode": "dark", "liquid_glass": False}
    assert body["preferences"] == expected_saved

    db_session.refresh(student_user)
    assert student_user.ui_preferences == expected_saved

    # SSR Zero-FOUC verification on student pages (both light & dark theme scopes included)
    for path in ("/student/dashboard", "/student/appearance", "/student/sessions"):
        page = client.get(path)
        assert page.status_code == 200
        html_tag = _extract_html_tag(page.text)
        assert 'data-vt-locked-theme="dark"' in html_tag
        assert 'data-theme="dark"' in html_tag
        if path == "/student/dashboard":
            assert "removeAttribute('data-vt-locked-theme')" not in page.text
        style_block = _extract_user_theme_style(page.text)
        assert 'html[data-vt-locked-theme][data-theme="dark"]' in style_block
        assert 'html[data-vt-locked-theme][data-theme="light"]' in style_block
        assert "--bg-canvas: #070b14;" in style_block
        assert "--bg-canvas: #f1f5f9;" in style_block
        assert "--accent: #facc15;" in style_block
        assert "--accent-contrast: #09090b;" in style_block
        assert "--radius-card: 20px;" in style_block
        assert "--radius-btn: 9999px;" in style_block
        assert "--density-scale: 0.85;" in style_block

    # Toggling ONLY mode (light <-> dark) preserves the chosen design template & settings
    resp_toggle_light = client.post(
        "/api/settings/appearance",
        json={"mode": "light"},
        headers={"X-CSRF-Token": session_rec.csrf_token},
    )
    assert resp_toggle_light.status_code == 200
    toggled_body = resp_toggle_light.json()
    assert toggled_body["mode"] == "light"
    assert toggled_body["preferences"]["preset"] == "midnight_slate"
    assert toggled_body["preferences"]["accent_color"] == "#facc15"
    assert toggled_body["preferences"]["radius"] == "pill"
    assert toggled_body["preferences"]["density"] == "compact"
    page_light = client.get("/student/dashboard")
    assert 'data-vt-locked-theme="light"' in _extract_html_tag(page_light.text)
    assert "--bg-canvas: #f1f5f9;" in _extract_user_theme_style(page_light.text)

    # Reset via DELETE restores defaults
    resp_del = client.delete(
        "/api/settings/appearance",
        headers={"X-CSRF-Token": session_rec.csrf_token},
    )
    assert resp_del.status_code == 200
    assert resp_del.json()["reset"] is True

    db_session.refresh(student_user)
    assert student_user.ui_preferences is None

    resp_after_reset = client.get("/student/dashboard")
    assert resp_after_reset.status_code == 200
    assert "data-vt-locked-theme" not in _extract_html_tag(resp_after_reset.text)

    # Re-save and reset via POST reset=true flag
    resp_save2 = client.post(
        "/api/settings/appearance",
        json={"preset": "emerald_noir", "accent_color": "#10b981"},
        headers={"X-CSRF-Token": session_rec.csrf_token},
    )
    assert resp_save2.status_code == 200
    resp_reset_flag = client.post(
        "/api/settings/appearance",
        json={"reset": True},
        headers={"X-CSRF-Token": session_rec.csrf_token},
    )
    assert resp_reset_flag.status_code == 200
    assert resp_reset_flag.json()["reset"] is True
    db_session.refresh(student_user)
    assert student_user.ui_preferences is None


def test_tutor_appearance_customization_and_isolation(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    student_user: User,
    tutor_session,
    student_session,
):
    tutor_token, tutor_sess = tutor_session
    student_token, student_sess = student_session

    # Tutor cannot be blocked from appearance endpoints; student cannot access tutor page
    _auth_client(client, student_token)
    assert client.get("/tutor/settings/appearance").status_code == 403

    _auth_client(client, tutor_token)
    tutor_page = client.get("/tutor/settings/appearance")
    assert tutor_page.status_code == 200
    assert "Appearance &amp; Theme" in tutor_page.text

    resp_save = client.post(
        "/api/settings/appearance",
        json={
            "preset": "warm_paper",
            "accent_color": "#1d4ed8",
            "sidebar_style": "contrasted",
            "radius": "sharp",
            "density": "comfortable",
        },
        headers={"X-CSRF-Token": tutor_sess.csrf_token},
    )
    assert resp_save.status_code == 200
    assert resp_save.json()["mode"] == "light"
    assert resp_save.json()["accent_contrast"] == "#ffffff"

    tutor_students = client.get("/tutor/students")
    assert tutor_students.status_code == 200
    assert 'data-theme="light"' in tutor_students.text
    tutor_style = _extract_user_theme_style(tutor_students.text)
    assert "--bg-canvas: #faf8f5;" in tutor_style
    assert "--bg-sidebar: #f2ede3;" in tutor_style
    assert "--accent: #1d4ed8;" in tutor_style
    assert "--accent-contrast: #ffffff;" in tutor_style
    assert "--radius-card: 0px;" in tutor_style

    # Verify student user's own preferences remained unaffected
    db_session.refresh(student_user)
    assert student_user.ui_preferences is None
    _auth_client(client, student_token)
    assert "data-vt-locked-theme" not in _extract_html_tag(client.get("/student/dashboard").text)


def test_appearance_validation_csrf_and_xss_prevention(
    client: TestClient,
    db_session: Session,
    student_user: User,
    student_session,
):
    raw_token, session_rec = student_session

    # Unauthenticated access rejected
    unauth = client.get("/api/settings/appearance")
    assert unauth.status_code in (401, 403)

    _auth_client(client, raw_token)

    # Missing CSRF token fails with 403
    no_csrf = client.post(
        "/api/settings/appearance",
        json={"preset": "apple_dark", "accent_color": "#3b82f6"},
    )
    assert no_csrf.status_code == 403

    malicious_payloads = [
        {"accent_color": "red; }</style><script>alert(1)</script>"},
        {"accent_color": "expression(alert(1))"},
        {"accent_color": "#123"},
        {"accent_color": "#gggggg"},
        {"preset": "not_a_real_preset"},
        {"sidebar_style": "floating_hack"},
        {"radius": "999px"},
        {"density": "ultra_packed"},
        {"preset": "apple_dark", "unexpected_field": "evil"},
    ]
    for bad in malicious_payloads:
        resp = client.post(
            "/api/settings/appearance",
            json=bad,
            headers={"X-CSRF-Token": session_rec.csrf_token},
        )
        assert resp.status_code == 422, f"Expected 422 for payload {bad!r}, got {resp.status_code}"

    db_session.refresh(student_user)
    assert student_user.ui_preferences is None

    # Even if corrupted JSON exists directly in DB, SSR style renderer sanitizes to safe defaults
    student_user.ui_preferences = {"accent_color": "red; }</style><script>alert(1)</script>"}
    rendered = str(render_user_theme_style_block(student_user))
    assert "<script>" not in rendered
    assert "expression" not in rendered
    assert "data-vt-locked-theme" not in rendered


def test_appearance_page_renders_in_persian_rtl(
    client: TestClient,
    tutor_session,
    student_session,
):
    tutor_token, _ = tutor_session
    student_token, _ = student_session

    _auth_client(client, student_token)
    client.cookies.set("valhalla_locale", "fa")
    student_page = client.get("/student/appearance")
    assert student_page.status_code == 200
    assert 'dir="rtl"' in student_page.text
    assert "مینیمال اپل" in student_page.text
    assert "یاقوت بنفش" in student_page.text
    assert "شخصی‌سازی ظاهر و تم" in student_page.text

    _auth_client(client, tutor_token)
    client.cookies.set("valhalla_locale", "fa")
    tutor_page = client.get("/tutor/settings/appearance")
    assert tutor_page.status_code == 200
    assert 'dir="rtl"' in tutor_page.text
    assert "کاغذی و اسپرسو" in tutor_page.text
    assert "شفق قطبی" in tutor_page.text
    assert "مخمل یاقوتی" in tutor_page.text
    assert "شن‌های طلایی" in tutor_page.text
    assert "ظاهر و تم" in tutor_page.text


def test_liquid_glass_opt_in_toggle_and_reset(
    client: TestClient,
    db_session: Session,
    student_user: User,
    student_session,
):
    raw_token, session_rec = student_session
    _auth_client(client, raw_token)

    # Off by default
    dash_off = client.get("/student/dashboard")
    assert dash_off.status_code == 200
    assert 'data-vt-liquid-glass="on"' not in _extract_html_tag(dash_off.text)
    assert "/static/css/glisse-theme.css" in dash_off.text
    assert "/static/js/glisse-glass.js" in dash_off.text
    assert "data-glisse-backdrop" in dash_off.text

    # Appearance page renders the pure Glisse opt-in switch & live preview (for both student and tutor)
    app_page = client.get("/student/appearance")
    assert app_page.status_code == 200
    assert 'id="vt-liquid-glass-toggle"' in app_page.text
    assert 'data-lg-preview="off"' in app_page.text

    # Turn Liquid Glass ON
    resp_on = client.post(
        "/api/settings/appearance",
        json={"liquid_glass": True},
        headers={"X-CSRF-Token": session_rec.csrf_token},
    )
    assert resp_on.status_code == 200
    assert resp_on.json()["preferences"]["liquid_glass"] is True
    for expected_token in ("--lg-glass", "--lg-blur", "--lg-transparency", "--lg-rim-light", "--lg-fill"):
        assert expected_token in resp_on.json()["css_vars"]

    dash_on = client.get("/student/dashboard")
    assert dash_on.status_code == 200
    assert 'data-vt-liquid-glass="on"' in _extract_html_tag(dash_on.text)

    # Turn Liquid Glass OFF explicitly
    resp_off = client.post(
        "/api/settings/appearance",
        json={"liquid_glass": False},
        headers={"X-CSRF-Token": session_rec.csrf_token},
    )
    assert resp_off.status_code == 200
    assert resp_off.json()["preferences"]["liquid_glass"] is False
    assert 'data-vt-liquid-glass="on"' not in _extract_html_tag(client.get("/student/dashboard").text)

    # Reset also clears liquid_glass back to False
    client.post(
        "/api/settings/appearance",
        json={"liquid_glass": True},
        headers={"X-CSRF-Token": session_rec.csrf_token},
    )
    resp_reset = client.delete(
        "/api/settings/appearance",
        headers={"X-CSRF-Token": session_rec.csrf_token},
    )
    assert resp_reset.status_code == 200
    assert resp_reset.json()["preferences"]["liquid_glass"] is False
    assert 'data-vt-liquid-glass="on"' not in _extract_html_tag(client.get("/student/dashboard").text)


def test_legacy_saved_preferences_without_liquid_glass_still_render(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    tutor_session,
):
    tutor_token, tutor_sess = tutor_session
    # Legacy JSON saved before liquid_glass existed
    tutor_user.ui_preferences = {
        "preset": "midnight_slate",
        "mode": "dark",
        "accent_color": "#38bdf8",
        "sidebar_style": "tinted",
        "radius": "modern",
        "density": "comfortable",
    }
    db_session.commit()

    _auth_client(client, tutor_token)
    tutor_app = client.get("/tutor/settings/appearance")
    assert tutor_app.status_code == 200
    assert 'id="vt-liquid-glass-toggle"' in tutor_app.text

    del_resp = client.delete(
        "/api/settings/appearance",
        headers={"X-CSRF-Token": tutor_sess.csrf_token},
    )
    assert del_resp.status_code == 200
    assert del_resp.json()["reset"] is True


def test_liquid_glass_renders_across_major_pages(
    client: TestClient,
    db_session: Session,
    student_user: User,
    tutor_user: User,
    student_session,
    tutor_session,
):
    student_token, student_sess = student_session
    tutor_token, tutor_sess = tutor_session

    _auth_client(client, student_token)
    resp_student_save = client.post(
        "/api/settings/appearance",
        json={
            "preset": "midnight_slate",
            "mode": "dark",
            "accent_color": "#38bdf8",
            "liquid_glass": True,
        },
        headers={"X-CSRF-Token": student_sess.csrf_token},
    )
    assert resp_student_save.status_code == 200
    assert resp_student_save.json()["preferences"]["liquid_glass"] is True

    student_pages = (
        "/student/dashboard",
        "/student/progress",
        "/student/exams",
        "/student/billing",
        "/student/chat",
        "/student/settings/appearance",
    )
    for path in student_pages:
        resp = client.get(path)
        assert resp.status_code == 200, f"Unexpected status on {path}: {resp.status_code}"
        html_tag = _extract_html_tag(resp.text)
        assert 'data-vt-liquid-glass="on"' in html_tag, f"Missing data-vt-liquid-glass on {path}"
        assert 'data-theme="dark"' in html_tag, f"Missing dark theme on {path}"
        assert "glisse-theme.css" in resp.text
        assert "glisse-glass.js" in resp.text
        assert "data-glisse-backdrop" in resp.text
        assert "--lg-fill: #38bdf8;" in resp.text
        assert "content-security-policy" in {k.lower() for k in resp.headers.keys()}

    _auth_client(client, tutor_token)
    resp_tutor_save = client.post(
        "/api/settings/appearance",
        json={
            "preset": "clean_light",
            "mode": "light",
            "accent_color": "#4f46e5",
            "liquid_glass": True,
        },
        headers={"X-CSRF-Token": tutor_sess.csrf_token},
    )
    assert resp_tutor_save.status_code == 200
    assert resp_tutor_save.json()["preferences"]["liquid_glass"] is True

    tutor_pages = (
        "/tutor/students",
        "/tutor/analytics",
        "/tutor/billing",
        "/tutor/messages",
        "/tutor/settings/appearance",
    )
    for path in tutor_pages:
        resp = client.get(path)
        assert resp.status_code == 200, f"Unexpected status on {path}: {resp.status_code}"
        html_tag = _extract_html_tag(resp.text)
        assert 'data-vt-liquid-glass="on"' in html_tag, f"Missing data-vt-liquid-glass on {path}"
        assert 'data-theme="light"' in html_tag, f"Missing light theme on {path}"
        assert "glisse-theme.css" in resp.text
        assert "glisse-glass.js" in resp.text
        assert "data-glisse-backdrop" in resp.text
        assert "--lg-fill: #4f46e5;" in resp.text
        assert "content-security-policy" in {k.lower() for k in resp.headers.keys()}

    # Reset both users
    assert client.delete(
        "/api/settings/appearance",
        headers={"X-CSRF-Token": tutor_sess.csrf_token},
    ).status_code == 200
    _auth_client(client, student_token)
    assert client.delete(
        "/api/settings/appearance",
        headers={"X-CSRF-Token": student_sess.csrf_token},
    ).status_code == 200
    db_session.refresh(student_user)
    db_session.refresh(tutor_user)
    assert student_user.ui_preferences is None
    assert tutor_user.ui_preferences is None





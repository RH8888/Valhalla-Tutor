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
        json={"preset": "forest_sage", "accent_color": "#7bae7f"},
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
    tutor_page = client.get("/tutor/settings/appearance", cookies={"valhalla_locale": "en"})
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
    assert "اقیانوس نیمه‌شب" in student_page.text
    assert "مینیمال کلاسیک" in student_page.text
    assert "سیاه و سفید خالص" in student_page.text
    assert "یخ‌زده نورد" in student_page.text
    assert "کتپوچین" in student_page.text
    assert "رز پاین" in student_page.text
    assert "شخصی‌سازی ظاهر و تم" in student_page.text

    _auth_client(client, tutor_token)
    client.cookies.set("valhalla_locale", "fa")
    tutor_page = client.get("/tutor/settings/appearance")
    assert tutor_page.status_code == 200
    assert 'dir="rtl"' in tutor_page.text
    assert "کاغذی و اسپرسو" in tutor_page.text
    assert "مریم‌گلی جنگلی" in tutor_page.text
    assert "ابسیدین طلایی" in tutor_page.text
    assert "مرجانی غروب" in tutor_page.text
    assert "لیمو الکتریک" in tutor_page.text
    assert "ظاهر و تم" in tutor_page.text


def test_liquid_glass_opt_in_persistence_ssr_isolation_and_reset(
    client: TestClient,
    db_session: Session,
    student_user: User,
    tutor_user: User,
    student_session,
    tutor_session,
):
    student_token, student_sess = student_session
    tutor_token, tutor_sess = tutor_session

    # 1. Default state: Glisse assets and <canvas data-glisse-backdrop> present, Liquid Glass OFF
    _auth_client(client, student_token)
    dash_off = client.get("/student/dashboard")
    assert dash_off.status_code == 200
    assert 'data-vt-liquid-glass="on"' not in _extract_html_tag(dash_off.text)
    assert "/static/css/glisse-theme.css" in dash_off.text
    assert "/static/js/glisse-glass.js" in dash_off.text
    assert "ValhallaGlisse.paintBackdrop()" not in dash_off.text
    assert '<canvas id="vt-glisse-backdrop" data-glisse-backdrop=""' in dash_off.text

    app_page = client.get("/student/appearance")
    assert app_page.status_code == 200
    assert 'id="vt-liquid-glass-toggle"' in app_page.text
    assert 'aria-disabled="true"' not in app_page.text
    assert 'data-lg-preview="off"' in app_page.text

    # 2. Turning Liquid Glass ON via API persists and enables SSR zero-FOUC
    resp_on = client.post(
        "/api/settings/appearance",
        json={"preset": "midnight_slate", "mode": "dark", "liquid_glass": True},
        headers={"X-CSRF-Token": student_sess.csrf_token},
    )
    assert resp_on.status_code == 200
    assert resp_on.json()["preferences"]["liquid_glass"] is True

    for path in (
        "/student/dashboard",
        "/student/progress",
        "/student/exams",
        "/student/billing",
        "/student/chat",
        "/student/settings/appearance",
    ):
        resp = client.get(path)
        assert resp.status_code == 200, f"Unexpected status on {path}: {resp.status_code}"
        html_tag = _extract_html_tag(resp.text)
        assert 'data-vt-liquid-glass="on"' in html_tag, f"Expected liquid glass enabled on {path}"
        assert 'data-theme="dark"' in html_tag
        assert resp.text.count("/static/js/glisse-glass.js") == 1
        assert re.search(r'<script src="/static/js/glisse-glass.js[^"]*"></script>', resp.text.split("</head>")[0])
        assert resp.text.index('id="vt-glisse-backdrop"') < resp.text.index(
            "ValhallaGlisse.paintBackdrop()"
        ) < resp.text.index('<main ')

    api_state = client.get("/api/settings/appearance")
    assert api_state.status_code == 200
    assert api_state.json()["liquid_glass"] is True
    assert api_state.json()["preferences"]["liquid_glass"] is True

    # Appearance page reflects active switch + live preview ON
    app_on = client.get("/student/appearance")
    assert app_on.status_code == 200
    assert 'data-lg-preview="on"' in app_on.text
    assert 'aria-checked="true"' in app_on.text

    # Light mode Liquid Glass on Tutor account (isolated per user)
    _auth_client(client, tutor_token)
    assert 'data-vt-liquid-glass="on"' not in _extract_html_tag(client.get("/tutor/students").text)
    resp_tutor_on = client.post(
        "/api/settings/appearance",
        json={"preset": "clean_light", "mode": "light", "liquid_glass": True},
        headers={"X-CSRF-Token": tutor_sess.csrf_token},
    )
    assert resp_tutor_on.status_code == 200
    assert resp_tutor_on.json()["preferences"]["liquid_glass"] is True
    for path in (
        "/tutor/students",
        "/tutor/analytics",
        "/tutor/billing",
        "/tutor/messages",
        "/tutor/settings/appearance",
    ):
        resp = client.get(path)
        assert resp.status_code == 200
        assert 'data-vt-liquid-glass="on"' in _extract_html_tag(resp.text)

    # Turning Liquid Glass OFF removes data-vt-liquid-glass="on" cleanly
    resp_off = client.post(
        "/api/settings/appearance",
        json={"liquid_glass": False},
        headers={"X-CSRF-Token": tutor_sess.csrf_token},
    )
    assert resp_off.status_code == 200
    assert resp_off.json()["preferences"]["liquid_glass"] is False
    assert 'data-vt-liquid-glass="on"' not in _extract_html_tag(client.get("/tutor/students").text)

    # Reset both users cleanly
    assert client.delete(
        "/api/settings/appearance",
        headers={"X-CSRF-Token": tutor_sess.csrf_token},
    ).status_code == 200
    _auth_client(client, student_token)
    assert client.delete(
        "/api/settings/appearance",
        headers={"X-CSRF-Token": student_sess.csrf_token},
    ).status_code == 200
    assert 'data-vt-liquid-glass="on"' not in _extract_html_tag(client.get("/student/dashboard").text)
    db_session.refresh(student_user)
    db_session.refresh(tutor_user)
    assert student_user.ui_preferences is None
    assert tutor_user.ui_preferences is None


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


def test_all_24_theme_mode_combinations_tokens_and_wcag_contrast():
    expected_presets = {
        "apple_dark",
        "midnight_slate",
        "clean_light",
        "warm_paper",
        "pure_bw",
        "nord_frost",
        "catppuccin",
        "rose_pine",
        "forest_sage",
        "obsidian_gold",
        "sunset_coral",
        "electric_lime",
    }
    assert len(PRESET_DEFINITIONS) == 12
    assert set(PRESET_DEFINITIONS.keys()) == expected_presets

    required_tokens = (
        "--bg-canvas",
        "--bg-surface",
        "--bg-surface-elevated",
        "--bg-surface-muted",
        "--bg-surface-hover",
        "--bg-sidebar",
        "--border-subtle",
        "--border-strong",
        "--text-primary",
        "--text-secondary",
        "--text-muted",
        "--accent",
        "--accent-hover",
        "--accent-soft",
        "--accent-border",
        "--accent-contrast",
        "--accent-text",
        "--accent-ring",
        "--color-success",
        "--color-success-soft",
        "--color-success-border",
        "--color-success-ink",
        "--color-warning",
        "--color-warning-soft",
        "--color-warning-border",
        "--color-warning-ink",
        "--color-danger",
        "--color-danger-soft",
        "--color-danger-border",
        "--color-danger-ink",
        "--color-info",
        "--color-info-soft",
        "--color-info-border",
        "--color-info-ink",
        "--chart-1",
        "--chart-2",
        "--chart-3",
        "--chart-4",
        "--chart-5",
        "--chart-6",
        "--chart-grid",
        "--chart-text",
        "--heat-0",
        "--heat-4",
        "--chat-bubble-in-bg",
        "--chat-bubble-in-ink",
        "--chat-bubble-out-bg",
        "--chat-bubble-out-ink",
        "--chat-read-tick",
        "--triage-bg",
        "--triage-ink",
    )

    for preset_key, preset_def in PRESET_DEFINITIONS.items():
        sig_accent = preset_def["recommended_accent"]
        light_vars = resolve_theme_css_from_prefs(
            AppearancePreferences(preset=preset_key, accent_color=sig_accent),
            mode_override="light",
        )
        dark_vars = resolve_theme_css_from_prefs(
            AppearancePreferences(preset=preset_key, accent_color=sig_accent),
            mode_override="dark",
        )
        assert light_vars["--bg-canvas"] != dark_vars["--bg-canvas"], preset_key
        assert light_vars["--bg-surface"] != dark_vars["--bg-surface"] or preset_key == "pure_bw"

        for mode, v in (("light", light_vars), ("dark", dark_vars)):
            label = f"{preset_key}/{mode}"
            for tok in required_tokens:
                assert tok in v, f"Missing {tok} in {label}"
            assert contrast_ratio(v["--text-primary"], v["--bg-canvas"]) >= 7.0, label
            assert contrast_ratio(v["--text-primary"], v["--bg-surface"]) >= 7.0, label
            assert contrast_ratio(v["--text-secondary"], v["--bg-surface"]) >= 4.5, label
            assert contrast_ratio(v["--accent"], v["--accent-contrast"]) >= 4.5, label
            assert contrast_ratio(v["--accent-text"], v["--bg-surface"]) >= 4.5, label
            for sem in ("success", "warning", "danger", "info"):
                assert contrast_ratio(v[f"--color-{sem}-ink"], v["--bg-surface"]) >= 4.5, f"{label}:{sem}"

    # Pure B&W must be true OLED black / pure white and clearly distinct from Clean Monochrome
    pbw_dark = resolve_theme_css_from_prefs(
        AppearancePreferences(preset="pure_bw", accent_color="#ffffff"), mode_override="dark"
    )
    pbw_light = resolve_theme_css_from_prefs(
        AppearancePreferences(preset="pure_bw", accent_color="#ffffff"), mode_override="light"
    )
    clean_dark = resolve_theme_css_from_prefs(
        AppearancePreferences(preset="clean_light", accent_color="#6366f1"), mode_override="dark"
    )
    clean_light = resolve_theme_css_from_prefs(
        AppearancePreferences(preset="clean_light", accent_color="#6366f1"), mode_override="light"
    )
    assert pbw_dark["--bg-canvas"] == "#000000"
    assert pbw_dark["--accent"] == "#ffffff"
    assert pbw_dark["--accent-contrast"] == "#000000"
    assert pbw_light["--bg-canvas"] == "#ffffff"
    assert pbw_light["--accent"] == "#000000"
    assert pbw_light["--accent-contrast"] == "#ffffff"
    assert pbw_dark["--bg-canvas"] != clean_dark["--bg-canvas"]
    assert pbw_light["--bg-canvas"] != clean_light["--bg-canvas"]

    # Pure B&W light mode must avoid harsh large black blocks (light triage, light chat bubbles, graphite charts)
    from app.services.appearance_service import relative_luminance

    assert relative_luminance(pbw_light["--triage-bg"]) >= 0.85
    assert contrast_ratio(pbw_light["--triage-ink"], pbw_light["--triage-bg"]) >= 7.0
    assert contrast_ratio(pbw_light["--triage-ink"], pbw_light["--triage-surface"]) >= 7.0
    assert contrast_ratio(pbw_light["--triage-secondary"], pbw_light["--triage-bg"]) >= 4.5
    assert contrast_ratio(pbw_light["--triage-muted"], pbw_light["--triage-bg"]) >= 4.5
    assert contrast_ratio(pbw_light["--triage-btn-ink"], pbw_light["--triage-btn-bg"]) >= 7.0
    assert relative_luminance(pbw_light["--chat-bubble-out-bg"]) >= 0.75
    assert pbw_light["--chat-bubble-out-bg"] != pbw_light["--chat-bubble-in-bg"]
    assert contrast_ratio(pbw_light["--chat-bubble-out-ink"], pbw_light["--chat-bubble-out-bg"]) >= 7.0
    assert contrast_ratio(pbw_light["--chat-read-tick"], pbw_light["--chat-bubble-out-bg"]) >= 4.5
    assert pbw_light["--chart-1"] != "#000000"
    assert "--lg-preview-orb-1" in pbw_light

    # Pure B&W light with a custom chromatic accent keeps the user's accent on outgoing chat bubbles
    pbw_light_blue = resolve_theme_css_from_prefs(
        AppearancePreferences(preset="pure_bw", accent_color="#2563eb"), mode_override="light"
    )
    assert pbw_light_blue["--chat-bubble-out-bg"] == "#2563eb"
    assert pbw_light_blue["--chat-bubble-out-border"] == "transparent"


def test_retired_themes_safely_migrate_and_cannot_be_selected(
    client: TestClient,
    db_session: Session,
    student_user: User,
    student_session,
):
    from app.services.appearance_service import (
        RETIRED_PRESET_FALLBACK_MAP,
        has_saved_appearance_preferences,
        parse_user_preferences,
    )

    raw_token, session_rec = student_session
    _auth_client(client, raw_token)

    for retired_key, (expected_fallback, expected_mode) in RETIRED_PRESET_FALLBACK_MAP.items():
        # Cannot be newly selected via API
        bad = client.post(
            "/api/settings/appearance",
            json={"preset": retired_key},
            headers={"X-CSRF-Token": session_rec.csrf_token},
        )
        assert bad.status_code == 422, f"Expected 422 for retired preset {retired_key}"

        # Stored DB preference migrates gracefully without losing custom radius/density/mode
        student_user.ui_preferences = {
            "preset": retired_key,
            "mode": "light",
            "accent_color": "#3b82f6",
            "sidebar_style": "contrasted",
            "radius": "sharp",
            "density": "compact",
            "liquid_glass": False,
        }
        db_session.commit()
        assert has_saved_appearance_preferences(student_user) is True
        migrated = parse_user_preferences(student_user)
        assert migrated.preset == expected_fallback
        assert migrated.mode == "light"
        assert migrated.radius == "sharp"
        assert migrated.density == "compact"
        assert migrated.sidebar_style == "contrasted"
        rendered = str(render_user_theme_style_block(student_user))
        assert 'html[data-vt-locked-theme][data-theme="light"]' in rendered

        # Missing mode falls back to retired theme's default mode
        student_user.ui_preferences = {"preset": retired_key}
        assert parse_user_preferences(student_user).mode == expected_mode

    # Page renders cleanly with retired preset stored
    student_user.ui_preferences = {"preset": "royal_amethyst", "mode": "dark"}
    db_session.commit()
    resp = client.get("/student/dashboard")
    assert resp.status_code == 200
    assert 'data-vt-locked-theme="dark"' in _extract_html_tag(resp.text)

    student_user.ui_preferences = None
    db_session.commit()


def test_theme_selection_independent_from_light_dark_mode(
    client: TestClient,
    student_session,
):
    raw_token, session_rec = student_session
    _auth_client(client, raw_token)

    # Save Catppuccin explicitly in LIGHT mode
    r1 = client.post(
        "/api/settings/appearance",
        json={"preset": "catppuccin", "mode": "light", "accent_color": "#cba6f7"},
        headers={"X-CSRF-Token": session_rec.csrf_token},
    )
    assert r1.status_code == 200
    assert r1.json()["mode"] == "light"
    assert r1.json()["preferences"]["preset"] == "catppuccin"

    # Switch ONLY preset to Obsidian Gold (default_mode is dark) -> mode MUST stay light!
    r2 = client.post(
        "/api/settings/appearance",
        json={"preset": "obsidian_gold", "accent_color": "#d4af37"},
        headers={"X-CSRF-Token": session_rec.csrf_token},
    )
    assert r2.status_code == 200
    assert r2.json()["mode"] == "light"
    assert r2.json()["preferences"]["preset"] == "obsidian_gold"

    # Toggle ONLY mode to dark -> preset MUST stay obsidian_gold!
    r3 = client.post(
        "/api/settings/appearance",
        json={"mode": "dark"},
        headers={"X-CSRF-Token": session_rec.csrf_token},
    )
    assert r3.status_code == 200
    assert r3.json()["mode"] == "dark"
    assert r3.json()["preferences"]["preset"] == "obsidian_gold"
    assert r3.json()["css_vars"]["--bg-canvas"] == "#101010"
    assert r3.json()["css_vars"]["--accent"] == "#d4af37"

    # Reset cleanly
    assert client.delete(
        "/api/settings/appearance",
        headers={"X-CSRF-Token": session_rec.csrf_token},
    ).status_code == 200


def test_liquid_metal_tokens_all_24_modes_and_custom_accents():
    lm_required = (
        "--lm-face-top",
        "--lm-face-bottom",
        "--lm-face-sheen",
        "--lm-ink",
        "--lm-shader-tint",
        "--lm-shader-back",
        "--lm-shader-hi",
        "--lm-shader-chroma",
        "--lm-ripple",
        "--lm-ring-edge",
        "--lm-ring-edge-hover",
        "--lm-ring-edge-press",
        "--lm-shadow-rgb",
        "--lm-fallback-border",
    )

    for preset_key, preset_def in PRESET_DEFINITIONS.items():
        sig_accent = preset_def["recommended_accent"]
        for mode in ("light", "dark"):
            v = resolve_theme_css_from_prefs(
                AppearancePreferences(preset=preset_key, accent_color=sig_accent),
                mode_override=mode,
            )
            label = f"{preset_key}/{mode}"
            for tok in lm_required:
                assert tok in v, f"Missing {tok} in {label}"
            assert contrast_ratio(v["--lm-ink"], v["--lm-face-top"]) >= 7.0, label
            assert contrast_ratio(v["--lm-ink"], v["--lm-face-bottom"]) >= 7.0, label

    # Custom chromatic accent synthesizes distinct tinted metal with >= 7.0 ink contrast
    custom = resolve_theme_css_from_prefs(
        AppearancePreferences(preset="apple_dark", accent_color="#e11d48"),
        mode_override="dark",
    )
    default_apple = resolve_theme_css_from_prefs(
        AppearancePreferences(preset="apple_dark", accent_color="#3b82f6"),
        mode_override="dark",
    )
    assert custom["--lm-shader-tint"] != default_apple["--lm-shader-tint"]
    assert contrast_ratio(custom["--lm-ink"], custom["--lm-face-top"]) >= 7.0
    assert contrast_ratio(custom["--lm-ink"], custom["--lm-face-bottom"]) >= 7.0

    # Pure achromatic custom accent resolves to mirror chrome
    achromatic = resolve_theme_css_from_prefs(
        AppearancePreferences(preset="midnight_slate", accent_color="#000000"),
        mode_override="light",
    )
    pure_bw_light = resolve_theme_css_from_prefs(
        AppearancePreferences(preset="pure_bw", accent_color="#000000"),
        mode_override="light",
    )
    assert achromatic["--lm-shader-tint"] == pure_bw_light["--lm-shader-tint"]


def test_liquid_metal_assets_and_placements_render(
    client: TestClient,
    db_session: Session,
    student_user: User,
    tutor_user: User,
    student_session,
    tutor_session,
):
    # Public pages (landing + login) do NOT load Liquid Metal at all
    for pub_path in ("/", "/auth/login"):
        r = client.get(pub_path)
        assert r.status_code == 200, pub_path
        assert "liquid-metal-button" not in r.text, pub_path
        assert "vt-lm-btn" not in r.text, pub_path

    # Student with Glisse OFF: JS engine is NOT loaded on dashboard, IS loaded on /appearance preview
    student_token, _ = student_session
    student_user.ui_preferences = None
    db_session.commit()
    _auth_client(client, student_token)
    r_off = client.get("/student/dashboard")
    assert r_off.status_code == 200
    assert "liquid-metal-button.js" not in r_off.text
    r_app = client.get("/student/appearance")
    assert r_app.status_code == 200
    assert "liquid-metal-button.js" in r_app.text

    # Student with Glisse ON: JS engine IS loaded and data-vt-liquid-glass="on" is set
    student_user.ui_preferences = {
        "preset": "midnight_slate",
        "mode": "dark",
        "accent_color": "#38bdf8",
        "sidebar_style": "unified",
        "radius": "modern",
        "density": "comfortable",
        "liquid_glass": True,
    }
    db_session.commit()
    r_on = client.get("/student/dashboard")
    assert r_on.status_code == 200
    assert 'data-vt-liquid-glass="on"' in _extract_html_tag(r_on.text)
    assert "liquid-metal-button.js" in r_on.text
    assert "vt-lm-btn" in r_on.text
    student_user.ui_preferences = None
    db_session.commit()

    # Tutor with Glisse OFF vs ON
    tutor_token, _ = tutor_session
    tutor_user.ui_preferences = None
    db_session.commit()
    _auth_client(client, tutor_token)
    rt_off = client.get("/tutor/students")
    assert rt_off.status_code == 200
    assert "liquid-metal-button.js" not in rt_off.text
    rt_app = client.get("/tutor/settings/appearance")
    assert rt_app.status_code == 200
    assert "liquid-metal-button.js" in rt_app.text

    tutor_user.ui_preferences = {
        "preset": "apple_dark",
        "mode": "dark",
        "accent_color": "#3b82f6",
        "sidebar_style": "unified",
        "radius": "modern",
        "density": "comfortable",
        "liquid_glass": True,
    }
    db_session.commit()
    rt_on = client.get("/tutor/students")
    assert rt_on.status_code == 200
    assert 'data-vt-liquid-glass="on"' in _extract_html_tag(rt_on.text)
    assert "liquid-metal-button.js" in rt_on.text
    assert "vt-lm-btn" in rt_on.text
    tutor_user.ui_preferences = None
    db_session.commit()






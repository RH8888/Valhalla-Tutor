import io
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.core.config import settings
from app.core.dependencies import SESSION_COOKIE_NAME
from app.services import branding_service


def _make_png_bytes(width: int = 256, height: int = 256, color=(14, 116, 144, 255)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGBA", (width, height), color)
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
def isolated_branding_dir(monkeypatch, tmp_path: Path):
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(upload_dir))
    branding_service.clear_branding_cache()
    yield upload_dir
    branding_service.clear_branding_cache()


def _csrf_headers(token: str) -> dict[str, str]:
    return {"X-CSRF-Token": token}


def test_default_valhalla_branding_without_config(client: TestClient, isolated_branding_dir: Path):
    cfg = branding_service.load_branding_config()
    assert branding_service.is_branding_customized(cfg) is False
    assert cfg.app_name_en == "Valhalla Tutor"

    landing = client.get("/", headers={"Accept": "text/html"})
    assert landing.status_code == 200
    assert "Valhalla" in landing.text
    assert "/icons/site.webmanifest?v=" in landing.text
    assert 'href="https://github.com/RH8888"' in landing.text

    login = client.get("/auth/login")
    assert login.status_code == 200
    assert "Valhalla Education" in login.text or "Valhalla Tutor" in login.text
    assert "vt-brand-vars" not in login.text

    manifest = client.get("/icons/site.webmanifest")
    assert manifest.status_code == 200
    assert manifest.headers["content-type"].startswith("application/manifest+json")
    data = manifest.json()
    assert data["name"] == "Valhalla Tutor"
    assert data["short_name"] == "Valhalla"


def test_system_branding_permission_registered_as_owner_only():
    from app.core.permissions import (
        BUILTIN_ROLE_TEMPLATES_BY_SLUG,
        OWNER_ONLY_PERMISSIONS,
        PERMISSION_REGISTRY,
    )

    assert "system.branding" in PERMISSION_REGISTRY
    defn = PERMISSION_REGISTRY["system.branding"]
    assert defn.domain == "system_owner"
    assert defn.is_owner_only is True
    assert defn.is_sensitive is True
    assert "system.branding" in OWNER_ONLY_PERMISSIONS
    assert "system.branding" in BUILTIN_ROLE_TEMPLATES_BY_SLUG["owner"].permissions
    for slug, tpl in BUILTIN_ROLE_TEMPLATES_BY_SLUG.items():
        if slug != "owner":
            assert "system.branding" not in tpl.permissions, f"{slug} must not have system.branding"


def test_branding_settings_requires_owner_permission(
    client: TestClient,
    isolated_branding_dir: Path,
    student_session,
    tutor_session,
    db_session,
):
    stu_token, _ = student_session
    client.cookies.set(SESSION_COOKIE_NAME, stu_token)
    assert client.get("/tutor/settings/branding").status_code == 403

    tut_token, tut_sess = tutor_session
    tut_user = tut_sess.user
    client.cookies.set(SESSION_COOKIE_NAME, tut_token)

    # Non-owner tutor must be blocked
    orig_owner = bool(tut_user.is_owner)
    tut_user.is_owner = False
    db_session.commit()
    try:
        assert client.get("/tutor/settings/branding").status_code == 403
        assert (
            client.post(
                "/tutor/settings/branding/reset",
                headers=_csrf_headers("invalid"),
            ).status_code
            in (403, 400)
        )
    finally:
        tut_user.is_owner = orig_owner
        db_session.commit()

    # Owner succeeds
    resp = client.get("/tutor/settings/branding")
    assert resp.status_code == 200
    assert "White-Label Branding" in resp.text or "برندسازی" in resp.text


def test_full_branding_customization_and_attribution_preserved(
    client: TestClient,
    isolated_branding_dir: Path,
    tutor_session,
    student_session,
    db_session,
):
    tut_token, tut_user = tutor_session
    # Retrieve CSRF token from rendered page
    client.cookies.set(SESSION_COOKIE_NAME, tut_token)
    page = client.get("/tutor/settings/branding")
    assert page.status_code == 200
    import re
    m = re.search(r'name="csrf-token"\s+content="([^"]+)"', page.text)
    assert m is not None
    csrf = m.group(1)

    png_bytes = _make_png_bytes(256, 256, (13, 148, 136, 255))
    post_resp = client.post(
        "/tutor/settings/branding",
        data={
            "csrf_token": csrf,
            "org_name_fa": "آکادمی آلفا",
            "org_name_en": "Alpha Academy",
            "app_name_fa": "پورتال آلفا",
            "app_name_en": "Alpha Portal",
            "short_name": "Alpha",
            "tagline_fa": "همراه موفقیت تحصیلی",
            "tagline_en": "Your Academic Partner",
            "primary_color": "#0d9488",
            "secondary_color": "#0f766e",
            "copyright_holder_fa": "موسسه آلفا",
            "copyright_holder_en": "Alpha Institute",
            "footer_text_fa": "تمامی حقوق محفوظ است",
            "footer_text_en": "All rights reserved",
            "support_email": "help@alpha.example",
            "social_telegram": "@alpha_academy",
        },
        files={
            "logo_light_file": ("logo.png", png_bytes, "image/png"),
            "pwa_icon_file": ("icon.png", png_bytes, "image/png"),
        },
        follow_redirects=False,
    )
    assert post_resp.status_code == 303
    assert "msg=" in post_resp.headers["location"]

    # Check persistence in upload dir (independent of Git)
    cfg_path = isolated_branding_dir / "branding" / "branding.json"
    assert cfg_path.is_file()
    cfg = branding_service.load_branding_config()
    assert cfg.app_name_en == "Alpha Portal"
    assert cfg.social_telegram == "https://t.me/alpha_academy"
    assert cfg.logo_light is not None
    assert cfg.pwa_icon_192 is not None
    assert cfg.pwa_icon_512 is not None
    assert cfg.apple_touch_icon is not None
    assert cfg.favicon is not None
    assert cfg.favicon_ico is not None

    # Asset serving security & cache headers
    asset_resp = client.get(f"/branding/assets/{cfg.logo_light}?v={cfg.version}")
    assert asset_resp.status_code == 200
    assert asset_resp.headers["x-content-type-options"] == "nosniff"
    assert "immutable" in asset_resp.headers["cache-control"]

    # Dynamic PWA manifest
    manifest = client.get("/icons/site.webmanifest").json()
    assert manifest["name"] == "Alpha Portal"
    assert manifest["short_name"] == "Alpha"
    assert manifest["theme_color"] == "#0d9488"
    assert f"/branding/assets/{cfg.pwa_icon_192}" in manifest["icons"][0]["src"]

    # Favicon route serves custom ICO
    fav_resp = client.get("/favicon.ico")
    assert fav_resp.status_code == 200

    # Staff dashboard reflects custom brand (FA default) + independent Valhalla attribution
    dash_fa = client.get("/tutor/students")
    assert dash_fa.status_code == 200
    assert "پورتال آلفا" in dash_fa.text
    assert "--brand-primary:#0d9488" in dash_fa.text
    assert 'href="https://github.com/RH8888"' in dash_fa.text
    assert "طراحی و توسعه توسط" in dash_fa.text

    # Switch to EN and verify English custom brand
    client.get("/set-language?lang=en&redirect_url=/tutor/students", follow_redirects=False)
    dash = client.get("/tutor/students")
    assert dash.status_code == 200
    assert "Alpha Portal" in dash.text
    assert "--brand-primary:#0d9488" in dash.text
    assert 'href="https://github.com/RH8888"' in dash.text
    assert "Designed &amp; Developed by" in dash.text

    # Student dashboard reflects custom brand too
    stu_token, _ = student_session
    client.cookies.set(SESSION_COOKIE_NAME, stu_token)
    s_dash = client.get("/student/dashboard")
    assert s_dash.status_code == 200
    assert "Alpha Portal" in s_dash.text
    assert "Alpha Institute" in s_dash.text
    assert 'href="https://github.com/RH8888"' in s_dash.text

    # Public landing & login reflect custom brand + preserve developer attribution
    client.cookies.clear()
    client.get("/set-language?lang=en&redirect_url=/", follow_redirects=False)
    landing = client.get("/", headers={"Accept": "text/html"})
    assert landing.status_code == 200
    assert "Alpha Academy" in landing.text
    assert 'href="https://github.com/RH8888"' in landing.text

    login = client.get("/auth/login")
    assert login.status_code == 200
    assert "Alpha Portal" in login.text
    assert "Alpha Academy" in login.text
    assert 'href="https://github.com/RH8888"' in login.text

    # Reset restores Valhalla defaults cleanly
    client.cookies.set(SESSION_COOKIE_NAME, tut_token)
    reset_resp = client.post(
        "/tutor/settings/branding/reset",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert reset_resp.status_code == 303
    assert branding_service.is_branding_customized() is False
    assert not cfg_path.exists()


def test_branding_security_validation_rejects_svg_and_bad_inputs(isolated_branding_dir: Path):
    with pytest.raises(branding_service.BrandingValidationError):
        branding_service.save_branding_asset(
            "logo_light",
            b"<svg><script>alert(1)</script></svg>",
            filename="evil.svg",
            content_type="image/svg+xml",
        )

    with pytest.raises(branding_service.BrandingValidationError):
        branding_service.save_branding_asset(
            "logo_light",
            b"not-a-png",
            filename="fake.png",
            content_type="image/png",
        )

    with pytest.raises(branding_service.BrandingValidationError):
        branding_service.save_branding_config({"primary_color": "red; background:url(x)"})

    with pytest.raises(branding_service.BrandingValidationError):
        branding_service.save_branding_config({"website_url": "javascript:alert(1)"})

    # Path traversal blocked on asset resolver
    assert branding_service.resolve_public_asset_file("../branding.json") is None
    assert branding_service.resolve_public_asset_file("../../etc/passwd") is None


def test_corrupted_branding_json_falls_back_gracefully(isolated_branding_dir: Path):
    cfg_path = isolated_branding_dir / "branding" / "branding.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text("{corrupt json!!!", encoding="utf-8")
    branding_service.clear_branding_cache()

    cfg = branding_service.load_branding_config()
    assert cfg.app_name_en == "Valhalla Tutor"
    assert branding_service.is_branding_customized(cfg) is False


def test_branding_cli_apply_env_and_backup_archive_compatibility(
    isolated_branding_dir: Path,
    monkeypatch,
    tmp_path: Path,
):
    monkeypatch.setenv("VALHALLA_BRAND_ORG_NAME_EN", "CLI Academy")
    monkeypatch.setenv("VALHALLA_BRAND_APP_NAME_EN", "CLI Portal")
    monkeypatch.setenv("VALHALLA_BRAND_PRIMARY_COLOR", "#059669")
    rc = branding_service._cli_main(["--apply-env"])
    assert rc == 0

    branding_service.clear_branding_cache()
    cfg = branding_service.load_branding_config()
    assert cfg.org_name_en == "CLI Academy"
    assert cfg.app_name_en == "CLI Portal"
    assert cfg.primary_color == "#059669"

    # Confirm uploads/branding archives cleanly like scripts/backup.sh
    tar_path = tmp_path / "uploads.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        tf.add(isolated_branding_dir, arcname="uploads")
    with tarfile.open(tar_path, "r:gz") as tf:
        names = tf.getnames()
    assert "uploads/branding/branding.json" in names

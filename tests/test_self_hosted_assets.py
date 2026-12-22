import re
from pathlib import Path

from fastapi.testclient import TestClient

from app.core.dependencies import SESSION_COOKIE_NAME

FORBIDDEN_CDN_HOSTS = (
    "cdn.tailwindcss.com",
    "unpkg.com",
    "cdn.jsdelivr.net",
    "cdnjs.cloudflare.com",
    "fonts.googleapis.com",
    "fonts.gstatic.com",
)


def _iter_frontend_files():
    for root in (
        Path("app/templates"),
        Path("app/static/css"),
        Path("app/static/js"),
        Path("icons"),
    ):
        if root.exists():
            for path in root.rglob("*"):
                if path.is_file() and path.suffix.lower() in (
                    ".html",
                    ".css",
                    ".js",
                    ".mjs",
                    ".json",
                    ".webmanifest",
                    ".svg",
                ):
                    yield path


def test_no_forbidden_cdn_references_in_frontend_source():
    offenders = []
    for path in _iter_frontend_files():
        text = path.read_text(encoding="utf-8", errors="ignore")
        for host in FORBIDDEN_CDN_HOSTS:
            if host in text:
                offenders.append(f"{path}: {host}")
    assert offenders == [], f"External CDN references remain: {offenders}"


def test_vendored_assets_and_licenses_exist():
    required_files = [
        "app/static/css/tailwind.css",
        "app/static/css/fonts.css",
        "app/static/fonts/Vazirmatn-Variable.woff2",
        "app/static/fonts/vazirmatn-arabic-wght-normal.woff2",
        "app/static/fonts/geist-latin-wght-normal.woff2",
        "app/static/fonts/vazirmatn-LICENSE.txt",
        "app/static/fonts/geist-LICENSE.txt",
        "app/static/vendor/htmx/htmx.min.js",
        "app/static/vendor/htmx/LICENSE",
        "app/static/vendor/chartjs/chart.umd.min.js",
        "app/static/vendor/chartjs/LICENSE.md",
        "app/static/vendor/html-to-image/html-to-image.js",
        "app/static/vendor/html-to-image/LICENSE",
        "app/static/vendor/THIRD_PARTY_LICENSES.txt",
    ]
    for rel in required_files:
        p = Path(rel)
        assert p.is_file(), f"Missing required self-hosted asset: {rel}"
        assert p.stat().st_size > 0, f"Self-hosted asset is empty: {rel}"


def test_compiled_tailwind_css_contains_core_and_dynamic_utilities():
    css = Path("app/static/css/tailwind.css").read_text(encoding="utf-8")
    assert len(css) > 10_000
    for token in (
        ".dark",
        "@media",
        "rtl",
        ".shadow-xs",
        ".shadow-2xs",
        ".rounded-xs",
        ".backdrop-blur-xs",
        ".bg-indigo-600",
        ".flex",
        ".hidden",
        ".inline-flex",
        ".opacity-50",
        ".bg-emerald-50",
        ".bg-amber-50",
        ".bg-rose-50",
    ):
        assert token in css, f"Expected token '{token}' missing from compiled tailwind.css"


def test_pages_serve_self_hosted_assets_with_caching_gzip_and_strict_csp(
    client: TestClient,
    student_session,
    tutor_session,
):
    health_csp = client.get("/health").headers["Content-Security-Policy"]
    assert "'unsafe-eval'" not in health_csp
    assert "font-src 'self' data:;" in health_csp
    for host in FORBIDDEN_CDN_HOSTS:
        assert host not in health_csp

    # Public pages
    for path in ("/", "/auth/login"):
        resp = client.get(path)
        assert resp.status_code == 200
        for host in FORBIDDEN_CDN_HOSTS:
            assert host not in resp.text, f"{host} found in {path}"
        csp = resp.headers["Content-Security-Policy"]
        assert "'unsafe-eval'" not in csp
        assert "font-src 'self' data:;" in csp
        for host in FORBIDDEN_CDN_HOSTS:
            assert host not in csp

    # Authenticated student & tutor portals
    stu_token, _ = student_session
    tut_token, _ = tutor_session
    referenced_static_urls = set()

    for token, path in ((stu_token, "/student/dashboard"), (tut_token, "/tutor/students")):
        client.cookies.set(SESSION_COOKIE_NAME, token)
        resp = client.get(path)
        assert resp.status_code == 200
        for host in FORBIDDEN_CDN_HOSTS:
            assert host not in resp.text, f"{host} found in {path}"
        assert "/static/css/tailwind.css" in resp.text
        assert "/static/css/fonts.css" in resp.text
        assert "/static/vendor/htmx/htmx.min.js" in resp.text
        csp = resp.headers["Content-Security-Policy"]
        assert "'unsafe-eval'" not in csp
        assert "font-src 'self' data:;" in csp
        for host in FORBIDDEN_CDN_HOSTS:
            assert host not in csp

        for match in re.findall(r"""(?:href|src)=["'](/static/[^"']+)["']""", resp.text):
            referenced_static_urls.add(match)

    assert referenced_static_urls
    for url in sorted(referenced_static_urls):
        asset_resp = client.get(url, headers={"Accept-Encoding": "gzip"})
        assert asset_resp.status_code == 200, f"Referenced asset failed: {url}"
        if "?v=" in url:
            assert asset_resp.headers.get("Cache-Control") == "public, max-age=31536000, immutable"
        if url.split("?", 1)[0].endswith(("/tailwind.css", "/htmx.min.js")):
            assert asset_resp.headers.get("Content-Encoding") == "gzip"


def test_docker_packaging_is_offline_self_hosted():
    dockerfile = Path("Dockerfile").read_text(encoding="utf-8")
    for forbidden in ("npm ", "npx ", "cdn.tailwindcss.com", "unpkg.com", "jsdelivr.net"):
        assert forbidden not in dockerfile

    dockerignore = Path(".dockerignore").read_text(encoding="utf-8")
    lines = [line.strip() for line in dockerignore.splitlines() if line.strip() and not line.strip().startswith("#")]
    assert "node_modules/" in lines
    assert "app/static/" not in lines
    assert "app/static" not in lines

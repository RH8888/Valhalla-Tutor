from pathlib import Path

from app.core.i18n import localize_html_content

ROOT_DIR = Path(__file__).resolve().parent.parent


def test_nginx_and_docker_compose_ports_aligned():
    compose_text = (ROOT_DIR / "docker-compose.yml").read_text(encoding="utf-8")
    nginx_text = (ROOT_DIR / "nginx" / "valhalla.conf").read_text(encoding="utf-8")

    assert "/etc/nginx/snippets/valhalla-upstream.conf" in nginx_text
    assert "proxy_pass http://valhalla_backend;" in nginx_text
    assert "127.0.0.1:${BLUE_PORT:-8001}:8000" in compose_text
    assert "127.0.0.1:${GREEN_PORT:-8002}:8000" in compose_text
    assert "127.0.0.1:${PORT:-8000}:8000" in compose_text
    assert "127.0.0.1:18000:8000" not in compose_text


def test_practice_exam_auto_submit_does_not_disable_choice_radios():
    runner_html = (
        ROOT_DIR / "app" / "templates" / "student" / "practice_exams" / "runner.html"
    ).read_text(encoding="utf-8")

    auto_submit_block = runner_html.split("async function triggerAutomaticSubmission()")[1].split(
        "{% if attempt.is_timed"
    )[0]
    assert ".choice-radio').forEach(r => r.disabled = true)" not in auto_submit_block
    assert "r.disabled = true" not in auto_submit_block
    assert "form.submit()" in auto_submit_block
    assert "isSubmitting = true" in auto_submit_block
    assert "pointer-events-none" in auto_submit_block


def test_i18n_localize_html_blocks_placeholder_injection_xss():
    html = (
        '<html><body>'
        '<div class="user-note">Hello ___VALHALLA_PROTECTED_0___ world</div>'
        '<input placeholder="___VALHALLA_PROTECTED_0___">'
        '<script>console.log("legit");</script>'
        '</body></html>'
    )
    rendered = localize_html_content(html, locale="fa")

    # Legitimate script tag is preserved exactly once at the end
    assert rendered.count("<script>") == 1
    assert rendered.count("</script>") == 1
    assert '<script>console.log("legit");</script>' in rendered

    # User-supplied legacy placeholder string must NOT be replaced with <script>
    assert '<div class="user-note">Hello ___VALHALLA_PROTECTED_0___ world</div>' in rendered
    assert 'placeholder="___VALHALLA_PROTECTED_0___"' in rendered


def test_no_async_route_handlers_block_event_loop_in_routers():
    routers_dir = ROOT_DIR / "app" / "routers"
    allowed_async = {
        "auth.py:134",           # post_login awaits request.form()
        "billing_webhook.py:80", # receive_forapp_sms_webhook awaits request.body()
        "tutor_settings.py:811", # offloads via asyncio.to_thread
        "tutor_settings.py:887", # offloads via asyncio.to_thread
        "tutor_settings.py:915", # offloads via asyncio.to_thread
        "tutor_settings.py:977", # offloads via asyncio.to_thread
        "ws.py:128",             # WebSocket endpoint
    }
    async_routes = []
    for py_file in routers_dir.glob("*.py"):
        for lineno, line in enumerate(py_file.read_text(encoding="utf-8").splitlines(), start=1):
            if line.lstrip().startswith("async def "):
                loc = f"{py_file.name}:{lineno}"
                if loc not in allowed_async:
                    async_routes.append(loc)
    assert async_routes == [], f"Found unexpected async def route handlers: {async_routes}"


def test_database_pool_settings_configured():
    from app.core.config import Settings

    cfg = Settings()
    assert 1 <= cfg.DB_POOL_SIZE <= 3
    assert 0 <= cfg.DB_MAX_OVERFLOW <= 2
    assert cfg.DB_POOL_TIMEOUT == 15
    assert cfg.DB_POOL_RECYCLE == 1800

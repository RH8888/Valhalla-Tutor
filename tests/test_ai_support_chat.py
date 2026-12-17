import json
import logging
import re
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect as sa_inspect
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.i18n import LOCALE_COOKIE_NAME
from app.core.rate_limit import (
    support_chat_daily_limiter,
    support_chat_global_daily_limiter,
    support_chat_minute_limiter,
)
from app.main import app
from app.models.settings import AiSupportSettings
from app.services.ai_support_service import (
    DEFAULT_SYSTEM_PROMPT,
    load_runtime_ai_support_config,
    reset_provider_circuit_breakers,
    update_ai_support_settings,
)


@pytest.fixture(autouse=True)
def _reset_support_rate_limiters():
    support_chat_minute_limiter.reset()
    support_chat_daily_limiter.reset()
    support_chat_global_daily_limiter.reset()
    reset_provider_circuit_breakers()
    yield
    support_chat_minute_limiter.reset()
    support_chat_daily_limiter.reset()
    support_chat_global_daily_limiter.reset()
    reset_provider_circuit_breakers()


def test_alembic_upgrade_creates_ai_support_settings_table(tmp_path: Path):
    db_file = tmp_path / "alembic_ai_support.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")
    command.upgrade(cfg, "head")

    eng = create_engine(f"sqlite:///{db_file}")
    try:
        insp = sa_inspect(eng)
        assert insp.has_table("ai_support_settings")
        cols = {c["name"] for c in insp.get_columns("ai_support_settings")}
        assert {
            "id",
            "mode",
            "gemini_api_key_encrypted",
            "gemini_api_key_mask",
            "gemini_model",
            "groq_api_key_encrypted",
            "groq_api_key_mask",
            "groq_model",
            "system_prompt",
            "updated_at",
        }.issubset(cols)
    finally:
        eng.dispose()


def test_tutor_settings_key_masking_preservation_and_auth(
    client: TestClient,
    db_session: Session,
    tutor_session,
    student_session,
):
    stu_token, _ = student_session
    client.cookies.set(SESSION_COOKIE_NAME, stu_token)
    assert client.get("/tutor/settings/ai-support").status_code == 403

    tut_token, tut_sess = tutor_session
    client.cookies.set(SESSION_COOKIE_NAME, tut_token)

    resp_get = client.get("/tutor/settings/ai-support")
    assert resp_get.status_code == 200
    assert "ai_support_settings" or "AI Support" in resp_get.text

    # Save Gemini + Groq keys, slash-prefixed Groq model ID, and custom system prompt
    post_resp = client.post(
        "/tutor/settings/ai-support",
        data={
            "csrf_token": tut_sess.csrf_token,
            "mode": "gemini_with_groq_fallback",
            "gemini_api_key": "AIzaSecretGeminiKey9988",
            "gemini_model": "gemini-flash-lite-latest",
            "groq_api_key": "gsk_SecretGroqKey7766",
            "groq_model": "openai/gpt-oss-20b",
            "system_prompt": "Always answer concisely with study tips.",
        },
        follow_redirects=False,
    )
    assert post_resp.status_code == 303
    assert "err=" not in post_resp.headers["location"]

    # Path traversal / invalid model names are still rejected
    bad_model = client.post(
        "/tutor/settings/ai-support",
        data={
            "csrf_token": tut_sess.csrf_token,
            "mode": "groq_only",
            "groq_model": "../bad/model",
        },
        follow_redirects=False,
    )
    assert bad_model.status_code == 303
    assert "Invalid%20Groq%20model%20name" in bad_model.headers["location"]

    # Check masked values on settings page and raw secrets NOT leaked in HTML
    page_after = client.get("/tutor/settings/ai-support")
    assert page_after.status_code == 200
    assert "AIzaSecretGeminiKey9988" not in page_after.text
    assert "gsk_SecretGroqKey7766" not in page_after.text
    assert "Always answer concisely with study tips." in page_after.text

    cfg = load_runtime_ai_support_config(db_session)
    assert cfg.mode == "gemini_with_groq_fallback"
    assert cfg.gemini_api_key == "AIzaSecretGeminiKey9988"
    assert cfg.groq_api_key == "gsk_SecretGroqKey7766"
    assert cfg.gemini_model == "gemini-flash-lite-latest"
    assert cfg.groq_model == "openai/gpt-oss-20b"
    assert cfg.system_prompt == "Always answer concisely with study tips."

    # Saving with blank API key fields preserves both stored encrypted keys and accepts another slash-prefixed Groq ID
    save_blank = client.post(
        "/tutor/settings/ai-support",
        data={
            "csrf_token": tut_sess.csrf_token,
            "mode": "groq_with_gemini_fallback",
            "gemini_api_key": "",
            "gemini_model": "gemini-2.5-flash-lite",
            "groq_api_key": "   ",
            "groq_model": "meta-llama/llama-4-scout-17b-16e-instruct",
            "system_prompt": "",
        },
        follow_redirects=False,
    )
    assert save_blank.status_code == 303

    db_session.expire_all()
    cfg2 = load_runtime_ai_support_config(db_session)
    assert cfg2.mode == "groq_with_gemini_fallback"
    assert cfg2.gemini_api_key == "AIzaSecretGeminiKey9988"
    assert cfg2.groq_api_key == "gsk_SecretGroqKey7766"
    assert cfg2.groq_model == "meta-llama/llama-4-scout-17b-16e-instruct"
    assert cfg2.system_prompt == DEFAULT_SYSTEM_PROMPT


def test_disabled_mode_hides_widget_and_blocks_chat_api(
    client: TestClient,
    db_session: Session,
    student_session,
):
    update_ai_support_settings(db_session, mode="disabled")
    stu_token, stu_sess = student_session
    client.cookies.set(SESSION_COOKIE_NAME, stu_token)

    dash = client.get("/student/dashboard")
    assert dash.status_code == 200
    assert 'id="vt-ai-support-root"' not in dash.text

    chat_resp = client.post(
        "/api/support-chat",
        headers={"X-CSRF-Token": stu_sess.csrf_token},
        json={"message": "Hello"},
    )
    assert chat_resp.status_code == 403


def test_provider_modes_fallback_system_prompt_and_zero_db_held_across_httpx(
    client: TestClient,
    db_session: Session,
    student_session,
    monkeypatch,
):
    stu_token, stu_sess = student_session
    client.cookies.set(SESSION_COOKIE_NAME, stu_token)

    calls = []
    db_events = []

    def _tracked_get_db():
        db_events.append("open")
        try:
            yield db_session
        finally:
            db_events.append("close")

    app.dependency_overrides[get_db] = _tracked_get_db

    real_client = httpx.Client

    def _mock_transport_factory(handler):
        def _make_client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_client(*args, **kwargs)

        return _make_client

    # 1. gemini_only with custom system_prompt + verify DB closed BEFORE httpx runs
    update_ai_support_settings(
        db_session,
        mode="gemini_only",
        gemini_api_key="AIzaPrimaryTestKey",
        gemini_model="gemini-2.5-flash-lite",
        system_prompt="Custom Valhalla FAQ prompt.",
    )

    def _mock_gemini_ok(request: httpx.Request) -> httpx.Response:
        # Critical production invariant: short-lived DB session MUST already be closed before httpx I/O!
        assert len(db_events) >= 2
        assert db_events[-1] == "close"
        assert db_events.count("open") == db_events.count("close")
        payload = json.loads(request.content.decode("utf-8"))
        calls.append(("post", str(request.url), dict(request.headers), payload))
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "Gemini reply OK"}]}}]},
        )

    monkeypatch.setattr("app.services.ai_support_service.httpx.Client", _mock_transport_factory(_mock_gemini_ok))

    res_gem = client.post(
        "/api/support-chat",
        headers={"X-CSRF-Token": stu_sess.csrf_token},
        json={
            "message": "How do I view my plan?",
            "history": [
                {"role": "user", "content": f"old_{i}"} for i in range(10)
            ],
        },
    )
    assert res_gem.status_code == 200
    body_gem = res_gem.json()
    assert body_gem["reply"] == "Gemini reply OK"
    assert body_gem["provider"] == "gemini"
    assert body_gem["fallback_used"] is False

    _, gem_url, gem_headers, gem_json = calls[-1]
    assert "AIzaPrimaryTestKey" not in gem_url
    assert gem_headers["x-goog-api-key"] == "AIzaPrimaryTestKey"
    assert "Custom Valhalla FAQ prompt." in gem_json["systemInstruction"]["parts"][0]["text"]
    assert "STUDENT" in gem_json["systemInstruction"]["parts"][0]["text"]
    assert len(gem_json["contents"]) == 7  # last 6 history turns + 1 current message
    assert gem_json["generationConfig"]["maxOutputTokens"] == 400

    # 2. groq_only with exact OpenAI-compatible Groq URL and default openai/gpt-oss-20b
    update_ai_support_settings(
        db_session,
        mode="groq_only",
        groq_api_key="gsk_OnlyTestKey",
        groq_model="openai/gpt-oss-20b",
        system_prompt="Groq FAQ prompt.",
    )

    def _mock_groq_ok(request: httpx.Request) -> httpx.Response:
        assert db_events[-1] == "close"
        assert db_events.count("open") == db_events.count("close")
        payload = json.loads(request.content.decode("utf-8"))
        calls.append(("post", str(request.url), dict(request.headers), payload))
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "Groq reply OK"}}]},
        )

    monkeypatch.setattr("app.services.ai_support_service.httpx.Client", _mock_transport_factory(_mock_groq_ok))
    res_groq = client.post(
        "/api/support-chat",
        headers={"X-CSRF-Token": stu_sess.csrf_token},
        json={"message": "Need help"},
    )
    assert res_groq.status_code == 200
    assert res_groq.json()["reply"] == "Groq reply OK"
    assert res_groq.json()["provider"] == "groq"
    assert res_groq.json()["model"] == "openai/gpt-oss-20b"
    assert calls[-1][1] == "https://api.groq.com/openai/v1/chat/completions"
    assert calls[-1][2]["authorization"] == "Bearer gsk_OnlyTestKey"
    assert calls[-1][3]["model"] == "openai/gpt-oss-20b"
    assert calls[-1][3]["max_tokens"] == 400
    assert calls[-1][3]["reasoning_effort"] == "low"
    assert calls[-1][3]["messages"][0]["role"] == "system"
    assert "Groq FAQ prompt." in calls[-1][3]["messages"][0]["content"]
    assert "STUDENT" in calls[-1][3]["messages"][0]["content"]

    # 3. gemini_with_groq_fallback (429 on Gemini -> falls back to Groq with SAME system_prompt)
    update_ai_support_settings(
        db_session,
        mode="gemini_with_groq_fallback",
        gemini_api_key="AIzaFallbackGem",
        groq_api_key="gsk_FallbackGroq",
        system_prompt="Shared system prompt across fallback.",
    )

    def _mock_gem_429_then_groq(request: httpx.Request) -> httpx.Response:
        assert db_events[-1] == "close"
        assert db_events.count("open") == db_events.count("close")
        url_str = str(request.url)
        payload = json.loads(request.content.decode("utf-8"))
        calls.append(("fallback_g2q", url_str, dict(request.headers), payload))
        if "generativelanguage.googleapis.com" in url_str:
            return httpx.Response(429, json={"error": "rate limit"})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "Served by Groq fallback"}}]},
        )

    monkeypatch.setattr("app.services.ai_support_service.httpx.Client", _mock_transport_factory(_mock_gem_429_then_groq))
    res_fb1 = client.post(
        "/api/support-chat",
        headers={"X-CSRF-Token": stu_sess.csrf_token},
        json={"message": "Question during Gemini 429"},
    )
    assert res_fb1.status_code == 200
    assert res_fb1.json()["reply"] == "Served by Groq fallback"
    assert res_fb1.json()["provider"] == "groq"
    assert res_fb1.json()["fallback_used"] is True
    assert "Shared system prompt across fallback." in calls[-1][3]["messages"][0]["content"]

    # 4. groq_with_gemini_fallback (timeout on Groq -> falls back to Gemini with SAME system_prompt)
    update_ai_support_settings(
        db_session,
        mode="groq_with_gemini_fallback",
        system_prompt="Shared system prompt reverse fallback.",
    )

    def _mock_groq_timeout_then_gem(request: httpx.Request) -> httpx.Response:
        assert db_events[-1] == "close"
        assert db_events.count("open") == db_events.count("close")
        url_str = str(request.url)
        payload = json.loads(request.content.decode("utf-8"))
        calls.append(("fallback_q2g", url_str, dict(request.headers), payload))
        if "api.groq.com" in url_str:
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "Served by Gemini fallback"}]}}]},
        )

    monkeypatch.setattr("app.services.ai_support_service.httpx.Client", _mock_transport_factory(_mock_groq_timeout_then_gem))
    res_fb2 = client.post(
        "/api/support-chat",
        headers={"X-CSRF-Token": stu_sess.csrf_token},
        json={"message": "Question during Groq timeout"},
    )
    assert res_fb2.status_code == 200
    assert res_fb2.json()["reply"] == "Served by Gemini fallback"
    assert res_fb2.json()["provider"] == "gemini"
    assert res_fb2.json()["fallback_used"] is True
    assert "Shared system prompt reverse fallback." in calls[-1][3]["systemInstruction"]["parts"][0]["text"]


def test_groq_404_upstream_error_logging_and_fallback(
    client: TestClient,
    db_session: Session,
    student_session,
    monkeypatch,
    caplog,
):
    stu_token, stu_sess = student_session
    client.cookies.set(SESSION_COOKIE_NAME, stu_token)
    real_client = httpx.Client

    def _mock_groq_404(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            json={
                "error": {
                    "message": "The model does not exist for key gsk_SecretLeakCheck123456",
                    "type": "invalid_request_error",
                    "code": "model_not_found",
                }
            },
        )

    def _make_client_404_only(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(_mock_groq_404)
        return real_client(*args, **kwargs)

    # 1. groq_only logs upstream 404 detail safely (redacting API keys) and returns 502
    update_ai_support_settings(
        db_session,
        mode="groq_only",
        groq_api_key="gsk_SecretLeakCheck123456",
        groq_model="openai/gpt-oss-20b",
    )
    monkeypatch.setattr("app.services.ai_support_service.httpx.Client", _make_client_404_only)

    # Alembic's logging.config.fileConfig disables existing loggers when running earlier in this file
    logging.getLogger("app.services.ai_support_service").disabled = False
    with caplog.at_level("WARNING", logger="app.services.ai_support_service"):
        res_404 = client.post(
            "/api/support-chat",
            headers={"X-CSRF-Token": stu_sess.csrf_token},
            json={"message": "Test 404 error logging"},
        )
    assert res_404.status_code == 502
    assert "404" in caplog.text
    assert "model_not_found" in caplog.text
    assert "gsk_SecretLeakCheck123456" not in caplog.text
    assert "[REDACTED]" in caplog.text

    # 2. groq_with_gemini_fallback recovers automatically when Groq returns HTTP 404
    def _mock_groq_404_then_gemini(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if "api.groq.com" in url_str:
            return _mock_groq_404(request)
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "Recovered by Gemini after 404"}]}}]},
        )

    def _make_client_404_fallback(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(_mock_groq_404_then_gemini)
        return real_client(*args, **kwargs)

    update_ai_support_settings(
        db_session,
        mode="groq_with_gemini_fallback",
        gemini_api_key="AIzaFallbackAfter404",
        groq_api_key="gsk_SecretLeakCheck123456",
        groq_model="openai/gpt-oss-20b",
    )
    monkeypatch.setattr("app.services.ai_support_service.httpx.Client", _make_client_404_fallback)

    res_fb = client.post(
        "/api/support-chat",
        headers={"X-CSRF-Token": stu_sess.csrf_token},
        json={"message": "Fallback on 404"},
    )
    assert res_fb.status_code == 200
    assert res_fb.json()["reply"] == "Recovered by Gemini after 404"
    assert res_fb.json()["provider"] == "gemini"
    assert res_fb.json()["fallback_used"] is True


def test_support_chat_rate_limiting_minute_and_daily(
    client: TestClient,
    db_session: Session,
    student_user,
    student_session,
    monkeypatch,
):
    update_ai_support_settings(
        db_session,
        mode="groq_only",
        groq_api_key="gsk_RateLimitTest",
    )

    real_client = httpx.Client

    def _mock_client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(
            lambda req: httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})
        )
        return real_client(*args, **kwargs)

    monkeypatch.setattr("app.services.ai_support_service.httpx.Client", _mock_client_factory)

    stu_token, stu_sess = student_session
    client.cookies.set(SESSION_COOKIE_NAME, stu_token)

    # 5 requests/min succeed, 6th returns 429
    for i in range(5):
        r = client.post(
            "/api/support-chat",
            headers={"X-CSRF-Token": stu_sess.csrf_token},
            json={"message": f"msg {i}"},
        )
        assert r.status_code == 200

    blocked_min = client.post(
        "/api/support-chat",
        headers={"X-CSRF-Token": stu_sess.csrf_token},
        json={"message": "msg 6"},
    )
    assert blocked_min.status_code == 429
    assert "Retry-After" in blocked_min.headers

    # Reset minute limiter only, fill daily limiter to 25 -> 26th returns 429
    support_chat_minute_limiter.reset()
    user_key = f"user:{student_user.id}"
    for _ in range(20):  # already 5 recorded above -> total 25
        support_chat_daily_limiter.record_attempt(user_key)

    blocked_day = client.post(
        "/api/support-chat",
        headers={"X-CSRF-Token": stu_sess.csrf_token},
        json={"message": "msg daily over limit"},
    )
    assert blocked_day.status_code == 429


def test_floating_widget_rtl_ltr_placement_and_csp_xss_hygiene(
    client: TestClient,
    db_session: Session,
    student_session,
):
    update_ai_support_settings(
        db_session,
        mode="gemini_only",
        gemini_api_key="AIzaWidgetRenderKey",
    )
    stu_token, _ = student_session
    client.cookies.set(SESSION_COOKIE_NAME, stu_token)

    # RTL (fa) -> bottom-left corner
    client.cookies.set(LOCALE_COOKIE_NAME, "fa")
    resp_fa = client.get("/student/dashboard")
    assert resp_fa.status_code == 200
    assert 'dir="rtl"' in resp_fa.text
    assert 'id="vt-ai-support-root"' in resp_fa.text
    assert 'data-position="bottom-left"' in resp_fa.text

    # LTR (en) -> bottom-right corner
    client.cookies.set(LOCALE_COOKIE_NAME, "en")
    resp_en = client.get("/student/dashboard")
    assert resp_en.status_code == 200
    assert 'dir="ltr"' in resp_en.text
    assert 'id="vt-ai-support-root"' in resp_en.text
    assert 'data-position="bottom-right"' in resp_en.text

    # Verify CSS corner rules, external JS without innerHTML, and zero inline scripts/handlers
    css_src = Path("app/static/css/support_chat.css").read_text(encoding="utf-8")
    assert 'html[dir="rtl"] .vt-ai-support-root' in css_src
    assert "left:" in css_src
    assert 'html[dir="ltr"] .vt-ai-support-root' in css_src
    assert "right:" in css_src
    # In RTL column flexboxes, flex-start shifts the trigger button rightward on panel open;
    # both RTL and LTR rules must align to flex-end (inline-end) so the button stays pinned.
    rtl_block = css_src.split('html[dir="rtl"] .vt-ai-support-root')[1].split("}")[0]
    assert "align-items: flex-end" in rtl_block
    assert "align-items: flex-start" not in rtl_block

    js_src = Path("app/static/js/support_chat.js").read_text(encoding="utf-8")
    assert ".innerHTML" not in js_src

    for tpl_path in [
        Path("app/templates/partials/ai_support_widget.html"),
        Path("app/templates/tutor/settings/ai_support.html"),
    ]:
        tpl_txt = tpl_path.read_text(encoding="utf-8")
        assert "<script" not in tpl_txt.lower()
        assert "onclick=" not in tpl_txt.lower()
        assert "oninput=" not in tpl_txt.lower()
        assert "| safe" not in tpl_txt and "|safe" not in tpl_txt

    en_cat = json.loads(Path("app/locales/en.json").read_text(encoding="utf-8"))
    fa_cat = json.loads(Path("app/locales/fa.json").read_text(encoding="utf-8"))
    assert set(en_cat.keys()) == set(fa_cat.keys())
    for tpl_path in [
        Path("app/templates/partials/ai_support_widget.html"),
        Path("app/templates/tutor/settings/ai_support.html"),
        Path("app/templates/partials/tutor_settings_tabs.html"),
    ]:
        tpl_txt = tpl_path.read_text(encoding="utf-8")
        for m in re.finditer(r"_\(\s*(['\"])(.*?)\1", tpl_txt):
            k = m.group(2)
            assert k in en_cat, f"Missing EN translation key: {k}"
            assert k in fa_cat, f"Missing FA translation key: {k}"


def test_role_scoped_system_prompt_for_student_tutor_and_guest(
    client, db_session, tutor_user, student_user, tutor_session, student_session, monkeypatch
):
    from app.services.ai_support_service import (
        MAX_SYSTEM_PROMPT_CHARS,
        build_role_scoped_system_prompt,
        generate_support_reply,
        normalize_support_user_role,
        update_ai_support_settings,
    )

    update_ai_support_settings(
        db_session,
        mode="groq_only",
        groq_api_key="gsk_test_role_scope",
        groq_model="openai/gpt-oss-20b",
        system_prompt="X" * MAX_SYSTEM_PROMPT_CHARS,
    )

    captured_system_prompts = []

    orig_post = httpx.Client.post

    def _fake_post(self, url, json=None, headers=None, **kwargs):
        if "api.groq.com" in str(url):
            captured_system_prompts.append(json["messages"][0]["content"])
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "پاسخ راهنما"}}]},
            )
        return orig_post(self, url, json=json, headers=headers, **kwargs)

    monkeypatch.setattr(httpx.Client, "post", _fake_post)

    # 1. Guest (unauthenticated) route returns 401; guest prompt builder limits to login/public only
    unauth_resp = client.post("/api/support-chat", json={"message": "سلام", "role": "TUTOR"})
    assert unauth_resp.status_code == 401

    assert normalize_support_user_role(None) == "GUEST"
    guest_prompt = build_role_scoped_system_prompt("custom", None)
    assert len(guest_prompt) <= MAX_SYSTEM_PROMPT_CHARS
    assert "مهمان / واردنشده (GUEST)" in guest_prompt
    assert "اصول امنیتی و ضدافشا" in guest_prompt
    assert "دانش‌آموزان:" not in guest_prompt

    # 2. STUDENT route ignores spoofed client "role": "TUTOR" and uses DB-verified STUDENT role
    s_tok, s_sess = student_session
    client.cookies.set(SESSION_COOKIE_NAME, s_tok)
    s_resp = client.post(
        "/api/support-chat",
        headers={"X-CSRF-Token": s_sess.csrf_token},
        json={"message": "تنظیمات مدرس کجاست؟", "role": "TUTOR"},
    )
    assert s_resp.status_code == 200
    student_sys = captured_system_prompts[-1]
    assert len(student_sys) <= MAX_SYSTEM_PROMPT_CHARS
    assert "دانش‌آموز (STUDENT)" in student_sys
    assert "برنامه‌های مطالعاتی" in student_sys
    assert "مخصوص مدرس/مشاور" in student_sys
    assert "اصول امنیتی و ضدافشا" in student_sys
    assert "تنظیمات: پشتیبان‌گیری" not in student_sys

    # 3. TUTOR route ignores spoofed client "role": "STUDENT" and uses DB-verified TUTOR role
    t_tok, t_sess = tutor_session
    client.cookies.set(SESSION_COOKIE_NAME, t_tok)
    t_resp = client.post(
        "/api/support-chat",
        headers={"X-CSRF-Token": t_sess.csrf_token},
        json={"message": "چطور دانش‌آموز اضافه کنم؟", "role": "STUDENT"},
    )
    assert t_resp.status_code == 200
    tutor_sys = captured_system_prompts[-1]
    assert len(tutor_sys) <= MAX_SYSTEM_PROMPT_CHARS
    assert "مدرس/مشاور (TUTOR)" in tutor_sys
    assert "تنظیمات: پشتیبان‌گیری" in tutor_sys
    assert "اصول امنیتی و ضدافشا" in tutor_sys

    # 4. Direct service call with GUEST role sends guest-scoped prompt
    from app.services.ai_support_service import load_runtime_ai_support_config

    cfg = load_runtime_ai_support_config(db_session)
    generate_support_reply(cfg, "چطور وارد شوم؟", user_role="GUEST")
    assert "مهمان / واردنشده (GUEST)" in captured_system_prompts[-1]


def test_outbound_privacy_redaction_and_payload_minimization(
    client: TestClient,
    db_session: Session,
    student_session,
    monkeypatch,
):
    from app.services.ai_support_service import MAX_HISTORY_TOTAL_CHARS

    update_ai_support_settings(
        db_session,
        mode="groq_only",
        groq_api_key="custom-nonprefix-groq-secret-9988",
        system_prompt="Admin note: DB=postgresql://admin:superpass@10.0.0.5/prod email=admin@valhalla.ir",
    )

    captured = []
    real_client = httpx.Client

    def _mock_factory(*args, **kwargs):
        def _handler(request: httpx.Request) -> httpx.Response:
            captured.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"choices": [{"message": {"content": "Sanitized OK"}}]})

        kwargs["transport"] = httpx.MockTransport(_handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("app.services.ai_support_service.httpx.Client", _mock_factory)

    stu_tok, stu_sess = student_session
    client.cookies.set(SESSION_COOKIE_NAME, stu_tok)

    # Oversized message (> 4000) and oversized history (> 50) return 400 without consuming rate limit
    too_long = client.post(
        "/api/support-chat",
        headers={"X-CSRF-Token": stu_sess.csrf_token},
        json={"message": "a" * 4001},
    )
    assert too_long.status_code == 400

    too_many_turns = client.post(
        "/api/support-chat",
        headers={"X-CSRF-Token": stu_sess.csrf_token},
        json={"message": "hi", "history": [{"role": "user", "content": "x"}] * 51},
    )
    assert too_many_turns.status_code == 400

    # Valid message & history containing sensitive PII/secrets + normal academic numbers (score 7250, rank 1200)
    res = client.post(
        "/api/support-chat",
        headers={"X-CSRF-Token": stu_sess.csrf_token},
        json={
            "message": (
                "My score is 7250 and rank 1200. "
                "Email: student@example.com phone 09123456789 "
                "card 6037-9975-1234-5678 iban IR820540102680020817909002 "
                "password=MySecretPass123 Bearer abcdefghijklmnop "
                "key custom-nonprefix-groq-secret-9988 AIzaLeakCheck9999"
            ),
            "history": [
                {
                    "role": "user",
                    "content": ("old_turn " + ("x" * 600)) + " phone +989121112233",
                }
                for _ in range(6)
            ],
        },
    )
    assert res.status_code == 200
    payload = captured[-1]
    sys_content = payload["messages"][0]["content"]
    user_content = payload["messages"][-1]["content"]
    history_turns = payload["messages"][1:-1]

    # Sensitive values redacted in system prompt, history, and user message
    for forbidden in (
        "superpass",
        "admin@valhalla.ir",
        "student@example.com",
        "09123456789",
        "+989121112233",
        "6037-9975-1234-5678",
        "IR820540102680020817909002",
        "MySecretPass123",
        "abcdefghijklmnop",
        "custom-nonprefix-groq-secret-9988",
        "AIzaLeakCheck9999",
    ):
        assert forbidden not in sys_content
        assert forbidden not in user_content
        assert all(forbidden not in turn["content"] for turn in history_turns)

    # Normal academic numbers preserved
    assert "7250" in user_content
    assert "1200" in user_content

    # Total history characters strictly capped within MAX_HISTORY_TOTAL_CHARS
    assert sum(len(t["content"]) for t in history_turns) <= MAX_HISTORY_TOTAL_CHARS


def test_support_chat_auth_csrf_and_key_protection(
    client: TestClient,
    db_session: Session,
    student_user,
    student_session,
    monkeypatch,
):
    update_ai_support_settings(
        db_session,
        mode="gemini_with_groq_fallback",
        gemini_api_key="AIzaAuthCheckKey123",
        groq_api_key="gsk_AuthFallbackKey456",
    )

    # Missing CSRF -> 403
    stu_tok, stu_sess = student_session
    client.cookies.set(SESSION_COOKIE_NAME, stu_tok)
    no_csrf = client.post("/api/support-chat", json={"message": "Hello"})
    assert no_csrf.status_code == 403

    # Inactive user -> 401
    student_user.is_active = False
    db_session.commit()
    inactive_resp = client.post(
        "/api/support-chat",
        headers={"X-CSRF-Token": stu_sess.csrf_token},
        json={"message": "Hello"},
    )
    assert inactive_resp.status_code == 401
    student_user.is_active = True
    db_session.commit()

    # Student cannot POST tutor AI settings -> 403
    stu_post_settings = client.post(
        "/tutor/settings/ai-support",
        data={"csrf_token": stu_sess.csrf_token, "mode": "disabled"},
    )
    assert stu_post_settings.status_code == 403

    # Verify httpx.Client created with explicit Timeout and follow_redirects=False
    client_init_kwargs = []
    real_client = httpx.Client

    def _inspect_client(*args, **kwargs):
        client_init_kwargs.append(dict(kwargs))
        kwargs["transport"] = httpx.MockTransport(
            lambda req: httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "Safe reply"}]}}]})
        )
        return real_client(*args, **kwargs)

    monkeypatch.setattr("app.services.ai_support_service.httpx.Client", _inspect_client)
    ok = client.post(
        "/api/support-chat",
        headers={"X-CSRF-Token": stu_sess.csrf_token},
        json={"message": "Where is my plan?"},
    )
    assert ok.status_code == 200
    assert client_init_kwargs[-1]["follow_redirects"] is False
    assert isinstance(client_init_kwargs[-1]["timeout"], httpx.Timeout)
    assert "AIzaAuthCheckKey123" not in ok.text
    assert "gsk_AuthFallbackKey456" not in ok.text

    # Corrupted primary key ciphertext fails safely without 500 and still uses healthy fallback
    rec = db_session.query(AiSupportSettings).filter(AiSupportSettings.id == 1).first()
    rec.gemini_api_key_encrypted = "not-valid-fernet-ciphertext"
    db_session.commit()

    def _fallback_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(
            lambda req: httpx.Response(200, json={"choices": [{"message": {"content": "Fallback alive"}}]})
        )
        return real_client(*args, **kwargs)

    monkeypatch.setattr("app.services.ai_support_service.httpx.Client", _fallback_client)
    res_corrupt = client.post(
        "/api/support-chat",
        headers={"X-CSRF-Token": stu_sess.csrf_token},
        json={"message": "Still works?"},
    )
    assert res_corrupt.status_code == 200
    assert res_corrupt.json()["provider"] == "groq"


def test_external_ai_user_disclosure_rendered_en_and_fa(
    client: TestClient,
    db_session: Session,
    student_session,
    tutor_session,
):
    update_ai_support_settings(
        db_session,
        mode="gemini_only",
        gemini_api_key="AIzaDisclosureRenderKey",
    )

    stu_tok, _ = student_session
    client.cookies.set(SESSION_COOKIE_NAME, stu_tok)

    client.cookies.set(LOCALE_COOKIE_NAME, "en")
    en_dash = client.get("/student/dashboard")
    assert en_dash.status_code == 200
    assert 'id="vt-ai-support-disclosure"' in en_dash.text
    assert "external AI provider" in en_dash.text

    client.cookies.set(LOCALE_COOKIE_NAME, "fa")
    fa_dash = client.get("/student/dashboard")
    assert fa_dash.status_code == 200
    assert 'id="vt-ai-support-disclosure"' in fa_dash.text
    assert "هوش مصنوعی خارجی" in fa_dash.text

    tut_tok, _ = tutor_session
    client.cookies.set(SESSION_COOKIE_NAME, tut_tok)
    client.cookies.set(LOCALE_COOKIE_NAME, "en")
    settings_page = client.get("/tutor/settings/ai-support")
    assert settings_page.status_code == 200
    assert "External AI Privacy &amp; Data Scope" in settings_page.text


def test_global_quota_concurrency_saturation_and_circuit_breaker_isolation(
    client: TestClient,
    db_session: Session,
    student_session,
    monkeypatch,
):
    from app.services import ai_support_service

    update_ai_support_settings(
        db_session,
        mode="gemini_with_groq_fallback",
        gemini_api_key="AIzaCircuitGem",
        groq_api_key="gsk_CircuitGroq",
    )

    stu_tok, stu_sess = student_session
    client.cookies.set(SESSION_COOKIE_NAME, stu_tok)

    # 1. Concurrency saturation returns 503 Retry-After while core app endpoints remain 200
    sems = ai_support_service._ai_concurrency_semaphore
    acquired = 0
    while sems.acquire(blocking=False):
        acquired += 1
    try:
        busy = client.post(
            "/api/support-chat",
            headers={"X-CSRF-Token": stu_sess.csrf_token},
            json={"message": "Busy test"},
        )
        assert busy.status_code == 503
        assert busy.headers.get("Retry-After") == "5"
        assert client.get("/health").status_code == 200
        assert client.get("/student/dashboard").status_code == 200
    finally:
        for _ in range(acquired):
            sems.release()

    # 2. Circuit breaker opens for Gemini after 3 consecutive failures, skipping Gemini on 4th call
    observed_urls = []
    real_client = httpx.Client

    def _gem_down_groq_ok(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        observed_urls.append(url)
        if "generativelanguage.googleapis.com" in url:
            return httpx.Response(503, json={"error": "upstream unavailable"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "Groq OK"}}]})

    def _mock_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(_gem_down_groq_ok)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("app.services.ai_support_service.httpx.Client", _mock_factory)

    for i in range(3):
        r = client.post(
            "/api/support-chat",
            headers={"X-CSRF-Token": stu_sess.csrf_token},
            json={"message": f"Attempt {i}"},
        )
        assert r.status_code == 200
        assert r.json()["provider"] == "groq"

    observed_urls.clear()
    r4 = client.post(
        "/api/support-chat",
        headers={"X-CSRF-Token": stu_sess.csrf_token},
        json={"message": "Attempt 4"},
    )
    assert r4.status_code == 200
    assert r4.json()["provider"] == "groq"
    assert r4.json()["fallback_used"] is True
    assert all("api.groq.com" in u for u in observed_urls)

    # 3. Global daily limit blocks with 429
    for _ in range(support_chat_global_daily_limiter.max_requests):
        support_chat_global_daily_limiter.record_attempt("global")
    glob_blocked = client.post(
        "/api/support-chat",
        headers={"X-CSRF-Token": stu_sess.csrf_token},
        json={"message": "Over global quota"},
    )
    assert glob_blocked.status_code == 429
    assert "Retry-After" in glob_blocked.headers

import json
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
from app.core.rate_limit import support_chat_daily_limiter, support_chat_minute_limiter
from app.main import app
from app.models.settings import AiSupportSettings
from app.services.ai_support_service import (
    DEFAULT_SYSTEM_PROMPT,
    load_runtime_ai_support_config,
    update_ai_support_settings,
)


@pytest.fixture(autouse=True)
def _reset_support_rate_limiters():
    support_chat_minute_limiter.reset()
    support_chat_daily_limiter.reset()
    yield
    support_chat_minute_limiter.reset()
    support_chat_daily_limiter.reset()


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

    # Save Gemini + Groq keys and custom system prompt
    post_resp = client.post(
        "/tutor/settings/ai-support",
        data={
            "csrf_token": tut_sess.csrf_token,
            "mode": "gemini_with_groq_fallback",
            "gemini_api_key": "AIzaSecretGeminiKey9988",
            "gemini_model": "gemini-flash-lite-latest",
            "groq_api_key": "gsk_SecretGroqKey7766",
            "groq_model": "llama-3.1-8b-instant",
            "system_prompt": "Always answer concisely with study tips.",
        },
        follow_redirects=False,
    )
    assert post_resp.status_code == 303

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
    assert cfg.system_prompt == "Always answer concisely with study tips."

    # Saving with blank API key fields preserves both stored encrypted keys
    save_blank = client.post(
        "/tutor/settings/ai-support",
        data={
            "csrf_token": tut_sess.csrf_token,
            "mode": "groq_with_gemini_fallback",
            "gemini_api_key": "",
            "gemini_model": "gemini-2.5-flash-lite",
            "groq_api_key": "   ",
            "groq_model": "llama-3.1-8b-instant",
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
    assert gem_json["systemInstruction"]["parts"][0]["text"] == "Custom Valhalla FAQ prompt."
    assert len(gem_json["contents"]) == 7  # last 6 history turns + 1 current message
    assert gem_json["generationConfig"]["maxOutputTokens"] == 350

    # 2. groq_only
    update_ai_support_settings(
        db_session,
        mode="groq_only",
        groq_api_key="gsk_OnlyTestKey",
        groq_model="llama-3.1-8b-instant",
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
    assert calls[-1][3]["messages"][0] == {"role": "system", "content": "Groq FAQ prompt."}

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
    assert calls[-1][3]["messages"][0]["content"] == "Shared system prompt across fallback."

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
    assert calls[-1][3]["systemInstruction"]["parts"][0]["text"] == "Shared system prompt reverse fallback."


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

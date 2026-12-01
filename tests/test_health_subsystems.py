from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from jinja2 import TemplateNotFound
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.services.health_service import clear_telegram_health_cache
from app.services.system_service import set_maintenance_state
from app.services.telegram_backup_service import update_telegram_settings


class _FakeHttpxClient:
    def __init__(self, handler, calls: list):
        self._handler = handler
        self._calls = calls

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def get(self, url: str, timeout: float = 3.0):
        self._calls.append((url, timeout))
        return self._handler(url)


def test_health_live_endpoint(client: TestClient):
    res = client.get("/health/live")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "ok"
    assert data["app_name"] == settings.APP_NAME
    assert "timestamp_utc" in data


def test_health_db_healthy_and_failure_injection(client: TestClient, db_session: Session):
    # Healthy migrated DB
    res = client.get("/health/db")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "healthy"
    assert data["ok"] is True
    assert data["database_connected"] is True
    assert data["reason"] is None
    assert isinstance(data["latency_ms"], (int, float))

    # 1. OperationalError / DB down -> 503 db_unreachable, never leaks internal IP
    with patch(
        "app.routers.health.check_db_connectivity",
        side_effect=lambda *a, **kw: (False, str(OperationalError("SELECT 1", {}, Exception("connection to 10.20.30.40 timed out")))),
    ):
        down_res = client.get("/health/db")
        assert down_res.status_code == 503
        down_data = down_res.json()
        assert down_data["status"] == "unhealthy"
        assert down_data["ok"] is False
        assert down_data["database_connected"] is False
        assert down_data["reason"] == "db_unreachable"
        assert down_data["database_error"] == "Database connection unavailable"
        assert "10.20.30.40" not in down_res.text

    # 2. Real unmigrated DB (missing `users` table) -> 503 schema_not_ready
    db_session.execute(text("DROP TABLE users"))
    db_session.commit()
    unmigrated_res = client.get("/health/db")
    assert unmigrated_res.status_code == 503
    unmigrated_data = unmigrated_res.json()
    assert unmigrated_data["status"] == "unhealthy"
    assert unmigrated_data["database_connected"] is False
    assert unmigrated_data["reason"] == "schema_not_ready"


def test_health_storage_healthy_and_failure_injection(client: TestClient, monkeypatch, tmp_path):
    uploads_dir = tmp_path / "uploads"
    data_dir = tmp_path / "data"
    uploads_dir.mkdir()
    data_dir.mkdir()
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(uploads_dir))
    monkeypatch.setattr(settings, "DATA_DIR", str(data_dir))

    ok_res = client.get("/health/storage")
    assert ok_res.status_code == 200
    ok_data = ok_res.json()
    assert ok_data["status"] == "ok"
    assert ok_data["writable"] is True
    assert not list(uploads_dir.glob(".health_probe_*"))

    # Missing uploads directory -> 503 storage_not_writable
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path / "nonexistent_uploads"))
    missing_res = client.get("/health/storage")
    assert missing_res.status_code == 503
    assert missing_res.json()["status"] == "error"
    assert missing_res.json()["reason"] == "storage_not_writable"

    # PermissionError / OSError during write probe -> 503 storage_not_writable
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(uploads_dir))
    with patch("app.services.health_service._probe_dir_writable", side_effect=PermissionError("Read-only filesystem")):
        perm_res = client.get("/health/storage")
        assert perm_res.status_code == 503
        assert perm_res.json()["status"] == "error"
        assert perm_res.json()["reason"] == "storage_not_writable"

    # Disk full (> 95%) -> 503 disk_full
    with patch(
        "app.services.health_service.shutil.disk_usage",
        return_value=SimpleNamespace(total=1000, used=960, free=40),
    ):
        full_res = client.get("/health/storage")
        assert full_res.status_code == 503
        full_data = full_res.json()
        assert full_data["status"] == "error"
        assert full_data["reason"] == "disk_full"
        assert full_data["disk_used_percent"] == 96.0


def test_health_telegram_disabled_healthy_cached_and_failures(client: TestClient, db_session: Session):
    clear_telegram_health_cache()

    # 1. Disabled/unconfigured -> 200 status=disabled
    dis_res = client.get("/health/telegram")
    assert dis_res.status_code == 200
    assert dis_res.json()["status"] == "disabled"
    assert dis_res.json()["configured"] is False

    # Configure enabled Telegram bot token
    secret_tok = "999888777:SECRET_HEALTH_TEST_TOKEN"
    update_telegram_settings(
        db_session,
        enabled=True,
        chat_id="123456",
        new_bot_token=secret_tok,
    )

    # 2. Healthy getMe -> 200 + cached on 2nd poll
    calls = []
    with patch(
        "app.services.health_service.httpx.Client",
        side_effect=lambda **kw: _FakeHttpxClient(
            lambda url: httpx.Response(200, json={"ok": True, "result": {"username": "valhalla_test_bot"}}),
            calls,
        ),
    ):
        ok_res = client.get("/health/telegram")
        assert ok_res.status_code == 200
        ok_data = ok_res.json()
        assert ok_data["status"] == "ok"
        assert ok_data["configured"] is True
        assert ok_data["bot_username"] == "valhalla_test_bot"
        assert secret_tok not in ok_res.text
        assert len(calls) == 1

        cached_res = client.get("/health/telegram")
        assert cached_res.status_code == 200
        assert cached_res.json().get("cached") is True
        assert len(calls) == 1

    # 3. HTTP 401 from Telegram -> 503 telegram_api_error
    clear_telegram_health_cache()
    with patch(
        "app.services.health_service.httpx.Client",
        side_effect=lambda **kw: _FakeHttpxClient(
            lambda url: httpx.Response(401, json={"ok": False, "description": "Unauthorized"}),
            calls,
        ),
    ):
        unauth_res = client.get("/health/telegram")
        assert unauth_res.status_code == 503
        unauth_data = unauth_res.json()
        assert unauth_data["status"] == "error"
        assert unauth_data["reason"] == "telegram_api_error"
        assert secret_tok not in unauth_res.text

    # 4. Network timeout from Telegram -> 503 telegram_unreachable
    clear_telegram_health_cache()

    def _raise_timeout(url: str):
        raise httpx.ReadTimeout("timed out")

    with patch(
        "app.services.health_service.httpx.Client",
        side_effect=lambda **kw: _FakeHttpxClient(_raise_timeout, calls),
    ):
        timeout_res = client.get("/health/telegram")
        assert timeout_res.status_code == 503
        timeout_data = timeout_res.json()
        assert timeout_data["status"] == "error"
        assert timeout_data["reason"] == "telegram_unreachable"
        assert secret_tok not in timeout_res.text

    clear_telegram_health_cache()


def test_health_ui_healthy_and_failure_injection(client: TestClient, tmp_path):
    ok_res = client.get("/health/ui")
    assert ok_res.status_code == 200
    ok_data = ok_res.json()
    assert ok_data["status"] == "ok"
    assert ok_data["templates_ok"] is True
    assert ok_data["static_assets_ok"] is True

    # Missing template -> 503 ui_assets_broken
    with patch("app.core.templates.templates.env.get_template", side_effect=TemplateNotFound("auth/login.html")):
        tpl_res = client.get("/health/ui")
        assert tpl_res.status_code == 503
        assert tpl_res.json()["status"] == "error"
        assert tpl_res.json()["reason"] == "ui_assets_broken"

    # Missing static folder -> 503 ui_assets_broken
    with patch("app.services.health_service.get_static_dir_path", return_value=tmp_path / "missing_static"):
        static_res = client.get("/health/ui")
        assert static_res.status_code == 503
        assert static_res.json()["status"] == "error"
        assert static_res.json()["reason"] == "ui_assets_broken"


def test_health_deep_aggregation_and_single_subsystem_failure(client: TestClient, db_session: Session, monkeypatch, tmp_path):
    clear_telegram_health_cache()
    uploads_dir = tmp_path / "uploads"
    data_dir = tmp_path / "data"
    uploads_dir.mkdir()
    data_dir.mkdir()
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(uploads_dir))
    monkeypatch.setattr(settings, "DATA_DIR", str(data_dir))

    # Enable maintenance mode to prove /health/deep remains accessible to Uptime Kuma
    set_maintenance_state(db_session, enabled=True, message="Planned maintenance")

    ok_deep = client.get("/health/deep")
    assert ok_deep.status_code == 200
    ok_data = ok_deep.json()
    assert ok_data["status"] == "ok"
    assert ok_data["failed_subsystems"] == []
    assert ok_data["checks"]["db"]["status"] == "ok"
    assert ok_data["checks"]["storage"]["status"] == "ok"
    assert ok_data["checks"]["ui"]["status"] == "ok"
    assert ok_data["checks"]["telegram"]["status"] == "disabled"

    # Inject failure ONLY in storage while DB, UI, and Telegram remain healthy
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path / "broken_uploads"))
    degraded_deep = client.get("/health/deep")
    assert degraded_deep.status_code == 503
    deg_data = degraded_deep.json()
    assert deg_data["status"] == "degraded"
    assert deg_data["failed_subsystems"] == ["storage"]
    assert deg_data["checks"]["storage"]["status"] == "error"
    assert deg_data["checks"]["storage"]["reason"] == "storage_not_writable"
    assert deg_data["checks"]["db"]["status"] == "ok"
    assert deg_data["checks"]["ui"]["status"] == "ok"

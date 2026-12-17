import pytest

from app.core.config import Settings


def test_settings_default_values():
    settings = Settings(
        POSTGRES_SERVER="db.example.com",
        POSTGRES_PORT=5432,
        POSTGRES_USER="myuser",
        POSTGRES_PASSWORD="mypassword",
        POSTGRES_DB="testdb",
    )
    assert settings.DEFAULT_TIMEZONE == "Asia/Tehran"
    assert settings.PORT == 8000
    assert settings.sync_database_url == (
        "postgresql+psycopg2://myuser:mypassword@db.example.com:5432/testdb"
    )


def test_settings_custom_database_url():
    settings = Settings(
        DATABASE_URL="postgresql://user:pass@localhost:5432/custom_db"
    )
    assert settings.sync_database_url == (
        "postgresql+psycopg2://user:pass@localhost:5432/custom_db"
    )


def test_production_settings_reject_wildcard_proxies(monkeypatch):
    valid_kwargs = {
        "ENVIRONMENT": "production",
        "SECRET_KEY": "a" * 32,
        "POSTGRES_PASSWORD": "StrongSyntheticDbPassword!123",
        "TRUSTED_PROXIES": "127.0.0.1,::1,172.16.0.0/12,10.0.0.0/8",
    }
    monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)
    Settings(**valid_kwargs).validate_production_settings()

    with pytest.raises(RuntimeError, match="TRUSTED_PROXIES"):
        Settings(**{**valid_kwargs, "TRUSTED_PROXIES": "*"}).validate_production_settings()

    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "127.0.0.1, *")
    with pytest.raises(RuntimeError, match="FORWARDED_ALLOW_IPS"):
        Settings(**valid_kwargs).validate_production_settings()


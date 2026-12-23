from datetime import datetime
from typing import Optional
from sqlalchemy import Boolean, CheckConstraint, DateTime, Float, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.timezone import now_utc
from app.models.base import Base


class TelegramBackupSettings(Base):
    """Singleton configuration and status for off-site Telegram backup delivery."""

    __tablename__ = "telegram_backup_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    singleton_key: Mapped[str] = mapped_column(
        String(32),
        unique=True,
        nullable=False,
        default="default",
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    encrypted_bot_token: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    bot_token_mask: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    chat_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    last_backup_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_backup_success: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    last_backup_message: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    schedule_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    schedule_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="daily")
    interval_value: Mapped[int] = mapped_column(Integer, nullable=False, default=24)
    interval_unit: Mapped[str] = mapped_column(String(16), nullable=False, default="hours")
    daily_time: Mapped[str] = mapped_column(String(5), nullable=False, default="00:00")
    next_run_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=now_utc,
        onupdate=now_utc,
    )


class CaptchaSettings(Base):
    """Singleton configuration for login captcha protection (Off, hCaptcha, reCAPTCHA)."""

    __tablename__ = "captcha_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="singleton"),
        CheckConstraint(
            "provider IN ('off', 'hcaptcha', 'recaptcha')",
            name="provider",
        ),
        CheckConstraint(
            "recaptcha_version IN ('v2', 'v3')",
            name="recaptcha_version",
        ),
        CheckConstraint(
            "recaptcha_v3_min_score >= 0.0 AND recaptcha_v3_min_score <= 1.0",
            name="recaptcha_v3_min_score",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False, default=1)
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="off")
    hcaptcha_site_key: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    hcaptcha_secret_key_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    hcaptcha_secret_key_mask: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    recaptcha_version: Mapped[str] = mapped_column(String(8), nullable=False, default="v2")
    recaptcha_v3_min_score: Mapped[float] = mapped_column(Float, nullable=False, default=0.5)
    recaptcha_site_key: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    recaptcha_secret_key_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    recaptcha_secret_key_mask: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=now_utc,
        onupdate=now_utc,
    )


class SystemSettings(Base):
    """Singleton configuration for runtime system state such as Maintenance Mode."""

    __tablename__ = "system_settings"
    __table_args__ = (CheckConstraint("id = 1", name="singleton"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False, default=1)
    maintenance_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    maintenance_message: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    analytics_weak_threshold: Mapped[float] = mapped_column(Float, nullable=False, default=60.0, server_default="60.0")
    analytics_mastered_threshold: Mapped[float] = mapped_column(Float, nullable=False, default=80.0, server_default="80.0")
    analytics_drop_threshold: Mapped[float] = mapped_column(Float, nullable=False, default=10.0, server_default="10.0")
    analytics_cache_ttl_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=120, server_default="120")
    student_preview_ttl_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=30, server_default="30")
    command_palette_max_results: Mapped[int] = mapped_column(Integer, nullable=False, default=6, server_default="6")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=now_utc,
        onupdate=now_utc,
    )


class AiSupportSettings(Base):
    """Singleton configuration for the floating AI Support Assistant widget."""

    __tablename__ = "ai_support_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="singleton"),
        CheckConstraint(
            "mode IN ('disabled', 'gemini_only', 'groq_only', 'gemini_with_groq_fallback', 'groq_with_gemini_fallback')",
            name="mode",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False, default=1)
    mode: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        default="disabled",
        server_default="disabled",
    )
    gemini_api_key_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    gemini_api_key_mask: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    gemini_model: Mapped[str] = mapped_column(
        String(120),
        nullable=False,
        default="gemini-2.5-flash-lite",
        server_default="gemini-2.5-flash-lite",
    )
    groq_api_key_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    groq_api_key_mask: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    groq_model: Mapped[str] = mapped_column(
        String(120),
        nullable=False,
        default="openai/gpt-oss-20b",
        server_default="openai/gpt-oss-20b",
    )
    system_prompt: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=now_utc,
        onupdate=now_utc,
    )

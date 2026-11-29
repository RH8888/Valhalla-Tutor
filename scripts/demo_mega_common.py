"""Shared configuration, deterministic helpers, batched SQL inserts, and PDF utilities for mega demo data."""
from __future__ import annotations

import os
import random
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from sqlalchemy import insert
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.storage import FilePathTraversalError, get_upload_base_path
from scripts.demo_pdf import create_minimal_pdf_bytes

DEMO_TITLE_PREFIX = "[دمو]"
DEMO_TAG_MARKER = "[دمو]"
DEFAULT_DEMO_PASSWORD = "DemoPass123!"
DEMO_EMAIL_DOMAIN = "valhalla.test"
BATCH_SIZE = 1000


@dataclass(frozen=True)
class ScaleConfig:
    name: str
    total_students: int
    books_count: int
    courses_count: int
    archived_plans_per_student: int
    draft_plan_ratio: float
    sessions_per_series: int
    practice_exams_count: int
    total_meetings_target: int
    heavy_chat_threads: int
    history_months: int = 12


SCALE_PRESETS: dict[str, ScaleConfig] = {
    "standard": ScaleConfig(
        name="standard",
        total_students=100,
        books_count=45,
        courses_count=35,
        archived_plans_per_student=6,
        draft_plan_ratio=0.30,
        sessions_per_series=14,
        practice_exams_count=24,
        total_meetings_target=350,
        heavy_chat_threads=10,
        history_months=12,
    ),
    "mega": ScaleConfig(
        name="mega",
        total_students=250,
        books_count=65,
        courses_count=50,
        archived_plans_per_student=8,
        draft_plan_ratio=0.30,
        sessions_per_series=18,
        practice_exams_count=36,
        total_meetings_target=650,
        heavy_chat_threads=15,
        history_months=12,
    ),
    "extreme": ScaleConfig(
        name="extreme",
        total_students=500,
        books_count=85,
        courses_count=65,
        archived_plans_per_student=10,
        draft_plan_ratio=0.30,
        sessions_per_series=20,
        practice_exams_count=48,
        total_meetings_target=1100,
        heavy_chat_threads=20,
        history_months=12,
    ),
}


@dataclass
class MegaStats:
    table_counts: dict[str, int] = field(default_factory=dict)
    pdf_files_created: int = 0
    pdf_bytes_written: int = 0

    def add(self, table_name: str, count: int) -> None:
        if count:
            self.table_counts[table_name] = self.table_counts.get(table_name, 0) + count

    def add_pdf(self, size_bytes: int) -> None:
        self.pdf_files_created += 1
        self.pdf_bytes_written += size_bytes


def check_environment_guard(force_production: bool) -> None:
    """Refuse to run when ENVIRONMENT=production unless --force-production is explicitly supplied."""
    env_cfg = (settings.ENVIRONMENT or "").strip().lower()
    env_os = (os.environ.get("ENVIRONMENT") or "").strip().lower()
    if (env_cfg == "production" or env_os == "production") and not force_production:
        raise RuntimeError(
            "Safety guard: ENVIRONMENT=production detected. "
            "Refusing to run mega demo generator without --force-production."
        )


def deterministic_uuid(rng: random.Random) -> uuid.UUID:
    """Generate a valid deterministic UUIDv4 from a seeded Random instance."""
    raw = bytearray(rng.getrandbits(8) for _ in range(16))
    raw[6] = (raw[6] & 0x0F) | 0x40
    raw[8] = (raw[8] & 0x3F) | 0x80
    return uuid.UUID(bytes=bytes(raw))


def batched_insert(
    db: Session,
    target: Any,
    rows: Sequence[dict[str, Any]],
    stats: MegaStats | None = None,
    table_label: str | None = None,
    chunk_size: int = BATCH_SIZE,
) -> int:
    """Insert rows in clean chunks using SQLAlchemy 2.0 batched Core insert."""
    if not rows:
        return 0
    total = len(rows)
    for start in range(0, total, chunk_size):
        chunk = rows[start : start + chunk_size]
        db.execute(insert(target), chunk)
    if stats is not None:
        label = table_label or getattr(target, "__tablename__", getattr(target, "name", str(target)))
        stats.add(label, total)
    return total


def write_mega_pdf(
    subfolder: str,
    filename_prefix: str,
    title: str,
    subtitle: str = "",
    stats: MegaStats | None = None,
    rng: random.Random | None = None,
    cached_bytes: bytes | None = None,
) -> tuple[str, str]:
    """Write a lightweight valid demo PDF inside uploads/ and return (relative_path, display_name)."""
    upload_base = get_upload_base_path().resolve()
    clean_sub = (subfolder or "").strip()
    if not clean_sub:
        raise FilePathTraversalError("Invalid subfolder.")

    sub_path = Path(clean_sub)
    if sub_path.is_absolute() or ".." in sub_path.parts:
        raise FilePathTraversalError("Path traversal or absolute paths are not permitted in subfolder.")

    folder_path = (upload_base / sub_path).resolve()
    if not folder_path.is_relative_to(upload_base):
        raise FilePathTraversalError("Subfolder path escapes upload directory.")
    folder_path.mkdir(parents=True, exist_ok=True)

    safe_prefix = os.path.basename(filename_prefix.strip()).replace("/", "").replace("\\", "")
    if not safe_prefix or ".." in safe_prefix:
        safe_prefix = "mega"

    suffix = deterministic_uuid(rng).hex[:12] if rng is not None else uuid.uuid4().hex[:12]
    storage_name = f"demo_{safe_prefix}_{suffix}.pdf"
    target_path = (folder_path / storage_name).resolve()
    if not target_path.is_relative_to(upload_base) or not target_path.is_relative_to(folder_path):
        raise FilePathTraversalError("Target path escapes upload directory.")

    pdf_bytes = cached_bytes if cached_bytes is not None else create_minimal_pdf_bytes(title, subtitle)
    with open(target_path, "wb") as f:
        f.write(pdf_bytes)

    if stats is not None:
        stats.add_pdf(len(pdf_bytes))

    rel_path = str(target_path.relative_to(upload_base)).replace("\\", "/")
    return rel_path, f"{safe_prefix}.pdf"


PERSIAN_FIRST_NAMES = [
    "امیرحسین", "علی", "محمد", "حسین", "مهدی", "رضا", "پارسا", "سینا", "دانیال", "آرمین",
    "پویا", "کیان", "سپهر", "مانی", "ایلیا", "ماهان", "سروش", "نیما", "عرفان", "طاها",
    "فاطمه", "زهرا", "سارا", "مریم", "نیلوفر", "نازنین", "هستی", "ستایش", "یاسمین", "نگار",
    "مهسا", "الناز", "پریسا", "آوا", "روژین", "ملیکا", "درسا", "تارا", "شقایق", "غزل",
    "محمدرضا", "امیرعلی", "متین", "شایان", "کسری", "آرش", "بهراد", "فرهاد", "سبحان", "یوسف",
    "ریحانه", "محدثه", "زهره", "حنانه", "صبا", "کیمیا", "آیناز", "باران", "تینا", "سما",
]

PERSIAN_LAST_NAMES = [
    "محمدی", "احمدی", "حسینی", "رضایی", "کریمی", "موسوی", "صادقی", "طاهری", "ابراهیمی", "کاظمی",
    "قاسم‌پور", "شریفی", "رستمی", "نادری", "مرادی", "جعفری", "اکبری", "حیدری", "سلیمانی", "نعمتی",
    "رحیمی", "باقری", "یزدانی", "فرهادی", "اسماعیلی", "توکلی", "زاهدی", "عزیزی", "صفری", "مهدوی",
    "امینی", "گودرزی", "شعبانی", "ملکی", "غلامی", "رشیدی", "فلاح", "شیرزاد", "پاکدل", "منصوری",
    "بهرامی", "سعیدی", "خسروی", "نوروزی", "قربانی", "میرزایی", "عباسی", "پناهی", "جمشیدی", "وفایی",
]

"""Models for Student Comparison settings, intelligent subject equivalence, and saved groups."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.timezone import now_utc
from app.models.base import Base

DEFAULT_SCORING_WEIGHTS: Dict[str, float] = {
    "exam_score": 0.35,
    "improvement": 0.25,
    "completion": 0.20,
    "consistency": 0.20,
}

DEFAULT_SUBJECT_FAMILIES: List[Dict[str, Any]] = [
    {
        "slug": "math",
        "name_fa": "ریاضی و حسابان",
        "name_en": "Mathematics & Calculus",
        "description": "Includes mathematics, calculus, and applied math variants across grades and tracks.",
        "aliases": [
            "ریاضی",
            "ریاضیات",
            "حسابان",
            "ریاضی و آمار",
            "ریاضی عمومی",
            "ریاضی تجربی",
            "math",
            "mathematics",
            "calculus",
        ],
        "display_order": 10,
    },
    {
        "slug": "physics",
        "name_fa": "فیزیک",
        "name_en": "Physics",
        "description": "Comparable physics courses across grades and academic tracks.",
        "aliases": ["فیزیک", "physics"],
        "display_order": 20,
    },
    {
        "slug": "chemistry",
        "name_fa": "شیمی",
        "name_en": "Chemistry",
        "description": "Chemistry courses across grades and academic tracks.",
        "aliases": ["شیمی", "chemistry"],
        "display_order": 30,
    },
    {
        "slug": "biology",
        "name_fa": "زیست‌شناسی",
        "name_en": "Biology",
        "description": "Biology courses across grades and tracks.",
        "aliases": ["زیست", "زیست شناسی", "زیست‌شناسی", "biology"],
        "display_order": 40,
    },
    {
        "slug": "geometry",
        "name_fa": "هندسه",
        "name_en": "Geometry",
        "description": "Geometry courses across grades.",
        "aliases": ["هندسه", "geometry"],
        "display_order": 50,
    },
    {
        "slug": "discrete_stats",
        "name_fa": "آمار، احتمال و گسسته",
        "name_en": "Statistics & Discrete Math",
        "description": "Statistics, probability, and discrete mathematics courses.",
        "aliases": ["آمار و احتمال", "آمار", "گسسته", "ریاضیات گسسته", "statistics", "discrete"],
        "display_order": 60,
    },
    {
        "slug": "geology",
        "name_fa": "زمین‌شناسی",
        "name_en": "Geology",
        "description": "Geology and earth science courses.",
        "aliases": ["زمین شناسی", "زمین‌شناسی", "geology"],
        "display_order": 70,
    },
    {
        "slug": "persian",
        "name_fa": "ادبیات فارسی",
        "name_en": "Persian Literature",
        "description": "Persian literature and reading/writing courses.",
        "aliases": ["ادبیات", "فارسی", "ادبیات فارسی", "persian", "literature"],
        "display_order": 80,
    },
    {
        "slug": "arabic",
        "name_fa": "عربی",
        "name_en": "Arabic",
        "description": "Arabic language courses.",
        "aliases": ["عربی", "زبان قرآن", "arabic"],
        "display_order": 90,
    },
    {
        "slug": "english",
        "name_fa": "زبان انگلیسی",
        "name_en": "English",
        "description": "English / foreign language courses.",
        "aliases": ["انگلیسی", "زبان انگلیسی", "زبان خارجی", "english"],
        "display_order": 100,
    },
    {
        "slug": "religion",
        "name_fa": "دین و زندگی",
        "name_en": "Religion",
        "description": "Religious studies and ethics courses.",
        "aliases": ["دینی", "دین و زندگی", "معارف", "religion"],
        "display_order": 110,
    },
]


def default_scoring_weights() -> Dict[str, float]:
    return dict(DEFAULT_SCORING_WEIGHTS)


class ComparisonSettings(Base):
    """Singleton configurable defaults, thresholds, and weights for Student Comparison."""

    __tablename__ = "comparison_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    default_range_key: Mapped[str] = mapped_column(String(20), nullable=False, default="30d", server_default="30d")
    default_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="overall", server_default="overall")
    min_exam_samples: Mapped[int] = mapped_column(Integer, nullable=False, default=2, server_default="2")
    min_study_days: Mapped[int] = mapped_column(Integer, nullable=False, default=5, server_default="5")
    min_questions_for_efficiency: Mapped[int] = mapped_column(Integer, nullable=False, default=20, server_default="20")
    meaningful_diff_score_pct: Mapped[float] = mapped_column(Float, nullable=False, default=8.0, server_default="8.0")
    meaningful_diff_hours: Mapped[float] = mapped_column(Float, nullable=False, default=2.0, server_default="2.0")
    meaningful_diff_completion_pct: Mapped[float] = mapped_column(
        Float, nullable=False, default=12.0, server_default="12.0"
    )
    weak_subject_threshold: Mapped[float] = mapped_column(Float, nullable=False, default=60.0, server_default="60.0")
    strong_subject_threshold: Mapped[float] = mapped_column(Float, nullable=False, default=80.0, server_default="80.0")
    enable_composite_score: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    scoring_weights_json: Mapped[Dict[str, float]] = mapped_column(
        JSON, nullable=False, default=default_scoring_weights
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )


class SubjectEquivalenceFamily(Base):
    """Canonical subject comparison family grouping equivalent subjects across grades/tracks."""

    __tablename__ = "subject_equivalence_families"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    slug: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    name_fa: Mapped[str] = mapped_column(String(120), nullable=False)
    name_en: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(String(400), nullable=True)
    aliases_json: Mapped[List[str]] = mapped_column(JSON, nullable=False, default=list)
    is_builtin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    display_order: Mapped[int] = mapped_column(Integer, nullable=False, default=100, server_default="100")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now_utc)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )

    overrides: Mapped[List["SubjectEquivalenceOverride"]] = relationship(
        "SubjectEquivalenceOverride",
        back_populates="family",
        cascade="all, delete-orphan",
    )


class SubjectEquivalenceOverride(Base):
    """Manual override mapping a Subject record or normalized name to a comparison family."""

    __tablename__ = "subject_equivalence_overrides"
    __table_args__ = (
        CheckConstraint(
            "subject_id IS NOT NULL OR normalized_name IS NOT NULL",
            name="ck_subject_equiv_override_target",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    subject_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid, ForeignKey("subjects.id", ondelete="CASCADE"), unique=True, nullable=True, index=True
    )
    normalized_name: Mapped[Optional[str]] = mapped_column(
        String(120), unique=True, nullable=True, index=True
    )
    family_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("subject_equivalence_families.id", ondelete="CASCADE"), nullable=False, index=True
    )
    notes: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now_utc)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )

    family: Mapped["SubjectEquivalenceFamily"] = relationship(
        "SubjectEquivalenceFamily", back_populates="overrides"
    )
    subject: Mapped[Optional["Subject"]] = relationship("Subject")


class SavedComparisonGroup(Base):
    """Saved set of 2–6 students for quick repeat comparisons."""

    __tablename__ = "saved_comparison_groups"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    student_ids_json: Mapped[List[str]] = mapped_column(JSON, nullable=False, default=list)
    default_range_key: Mapped[str] = mapped_column(String(20), nullable=False, default="30d", server_default="30d")
    default_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="overall", server_default="overall")
    is_shared: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now_utc)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=now_utc, onupdate=now_utc
    )

    owner: Mapped["User"] = relationship("User")

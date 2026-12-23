"""Intelligent Persian/English subject equivalence matching across grades and tracks."""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.core.i18n import to_ascii_digits
from app.core.timezone import now_utc
from app.models.comparison import (
    DEFAULT_SUBJECT_FAMILIES,
    SubjectEquivalenceFamily,
    SubjectEquivalenceOverride,
)
from app.models.subject import Subject

# Arabic -> Persian character normalization
_CHAR_MAP = str.maketrans(
    {
        "\u064a": "\u06cc",  # ي -> ی
        "\u0643": "\u06a9",  # ك -> ک
        "\u0629": "\u0647",  # ة -> ه
        "\u0623": "\u0627",  # أ -> ا
        "\u0625": "\u0627",  # إ -> ا
        "\u0622": "\u0627",  # آ -> ا
        "\u0624": "\u0648",  # ؤ -> و
        "\u0626": "\u06cc",  # ئ -> ی
        "\u200c": " ",       # ZWNJ -> space
        "\u200b": "",        # ZWSP -> strip
        "\ufeff": "",        # BOM -> strip
    }
)
_DIACRITICS_RE = re.compile(r"[\u064b-\u065f\u0670\u0640]")
_PUNCT_RE = re.compile(r"[^\w\s\u0600-\u06ff]+", re.UNICODE)
_MULTI_SPACE_RE = re.compile(r"\s+")

# Grade / track / curriculum descriptors removed when stripping suffixes (never wiping whole name)
_ALWAYS_STRIP_TOKENS = frozenset(
    {
        "دهم",
        "یازدهم",
        "دوازدهم",
        "پایه",
        "کنکور",
        "کنکوری",
        "تجربی",
        "انسانی",
        "جامع",
        "تخصصی",
        "عمومی",
        "رشته",
        "جلد",
        "بخش",
        "فصل",
        "درس",
        "سطح",
        "مقدماتی",
        "پیشرفته",
        "grade",
        "track",
        "part",
        "level",
        "vol",
        "volume",
        "experimental",
        "humanities",
        "1",
        "2",
        "3",
        "4",
        "10",
        "11",
        "12",
        "i",
        "ii",
        "iii",
    }
)
# Only stripped when another core token remains (so standalone "ریاضی" stays "ریاضی"!)
_CONDITIONAL_TRACK_TOKENS = frozenset({"ریاضی", "math"})


class SubjectMatchingError(Exception):
    pass


class SubjectMatchingValidationError(SubjectMatchingError):
    pass


class SubjectMatchingNotFoundError(SubjectMatchingError):
    pass


@dataclass(frozen=True)
class ResolvedFamily:
    key: str
    slug: str
    label_fa: str
    label_en: str
    is_custom_family: bool
    match_method: str  # override_id | override_name | exact_alias | substring_alias | raw

    def label(self, locale: str = "fa") -> str:
        return self.label_fa if locale == "fa" else self.label_en


def normalize_subject_base(raw: str) -> str:
    """Normalize Arabic/Persian variants, digits, ZWNJ, diacritics, and punctuation."""
    if not raw:
        return ""
    s = to_ascii_digits(str(raw).strip().lower())
    s = s.translate(_CHAR_MAP)
    s = _DIACRITICS_RE.sub("", s)
    s = _PUNCT_RE.sub(" ", s)
    s = _MULTI_SPACE_RE.sub(" ", s).strip()
    return s


def normalize_subject_name(raw: str) -> str:
    """Normalize and strip Iranian curriculum grade/track/part suffixes without erasing core names."""
    base = normalize_subject_base(raw)
    if not base:
        return ""
    tokens = [t for t in base.split(" ") if t]
    # First remove unconditional grade/track/part descriptors
    core = [t for t in tokens if t not in _ALWAYS_STRIP_TOKENS]
    if not core:
        return base
    # Remove trailing conditional track modifiers ("ریاضی") only if another core token remains
    while len(core) > 1 and core[-1] in _CONDITIONAL_TRACK_TOKENS:
        core.pop()
    return " ".join(core) if core else base


def _clean_slug(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_]+", "_", (raw or "").strip().lower()).strip("_")
    return cleaned[:64]


def _clean_aliases(aliases: Sequence[str] | str) -> List[str]:
    if isinstance(aliases, str):
        parts = re.split(r"[,،\n]+", aliases)
    else:
        parts = list(aliases or [])
    out: List[str] = []
    seen = set()
    for p in parts:
        txt = str(p or "").strip()[:100]
        norm = normalize_subject_base(txt)
        if not txt or not norm or norm in seen:
            continue
        seen.add(norm)
        out.append(txt)
    return out[:60]


def ensure_default_subject_families(db: Session, *, commit: bool = False) -> int:
    """Idempotently seed built-in subject equivalence families."""
    existing_slugs = {
        r[0] for r in db.query(SubjectEquivalenceFamily.slug).all()
    }
    created = 0
    for item in DEFAULT_SUBJECT_FAMILIES:
        if item["slug"] in existing_slugs:
            continue
        db.add(
            SubjectEquivalenceFamily(
                slug=item["slug"],
                name_fa=item["name_fa"],
                name_en=item["name_en"],
                description=item.get("description"),
                aliases_json=list(item.get("aliases") or []),
                is_builtin=True,
                display_order=int(item.get("display_order", 100)),
            )
        )
        created += 1
    if created:
        try:
            if commit:
                db.commit()
            else:
                db.flush()
        except IntegrityError:
            db.rollback()
    return created


class SubjectMatcher:
    """In-memory matcher compiled once per comparison request from DB families & overrides."""

    def __init__(
        self,
        families: Sequence[SubjectEquivalenceFamily],
        overrides: Sequence[SubjectEquivalenceOverride],
    ):
        self._families_by_id: Dict[uuid.UUID, SubjectEquivalenceFamily] = {
            f.id: f for f in families
        }
        self._override_by_subject_id: Dict[uuid.UUID, SubjectEquivalenceFamily] = {}
        self._override_by_norm: Dict[str, SubjectEquivalenceFamily] = {}

        for ov in overrides:
            fam = self._families_by_id.get(ov.family_id)
            if fam is None:
                continue
            if ov.subject_id is not None:
                self._override_by_subject_id[ov.subject_id] = fam
            if ov.normalized_name:
                self._override_by_norm[normalize_subject_base(ov.normalized_name)] = fam
                self._override_by_norm[normalize_subject_name(ov.normalized_name)] = fam

        # Build alias lookup sorted by descending normalized length so specific aliases win first
        # (e.g. "ریاضیات گسسته" matches discrete_stats before "ریاضی" matches math).
        alias_pairs: List[Tuple[str, SubjectEquivalenceFamily]] = []
        self._exact_alias_map: Dict[str, SubjectEquivalenceFamily] = {}
        for fam in sorted(families, key=lambda x: (x.display_order, x.slug)):
            candidates = list(fam.aliases_json or []) + [fam.name_fa, fam.name_en, fam.slug]
            for raw_alias in candidates:
                for norm in {normalize_subject_base(raw_alias), normalize_subject_name(raw_alias)}:
                    if not norm:
                        continue
                    self._exact_alias_map.setdefault(norm, fam)
                    alias_pairs.append((norm, fam))
        # Deduplicate preserving longest-first order
        seen_pairs = set()
        self._ordered_aliases: List[Tuple[str, SubjectEquivalenceFamily]] = []
        for norm, fam in sorted(alias_pairs, key=lambda pair: (-len(pair[0]), pair[1].display_order)):
            key = (norm, fam.id)
            if key not in seen_pairs:
                seen_pairs.add(key)
                self._ordered_aliases.append((norm, fam))

    @classmethod
    def from_db(cls, db: Session) -> "SubjectMatcher":
        ensure_default_subject_families(db, commit=False)
        families = (
            db.query(SubjectEquivalenceFamily)
            .order_by(SubjectEquivalenceFamily.display_order.asc(), SubjectEquivalenceFamily.slug.asc())
            .all()
        )
        overrides = db.query(SubjectEquivalenceOverride).all()
        return cls(families, overrides)

    @staticmethod
    def _wrap_family(fam: SubjectEquivalenceFamily, method: str) -> ResolvedFamily:
        return ResolvedFamily(
            key=fam.slug,
            slug=fam.slug,
            label_fa=fam.name_fa,
            label_en=fam.name_en,
            is_custom_family=not bool(fam.is_builtin),
            match_method=method,
        )

    def resolve(
        self,
        subject_id: Optional[uuid.UUID],
        raw_name: str,
    ) -> ResolvedFamily:
        clean_raw = (raw_name or "").strip() or "General"
        norm_full = normalize_subject_base(clean_raw)
        norm_stripped = normalize_subject_name(clean_raw)

        # 1. Explicit subject_id override
        if subject_id is not None and subject_id in self._override_by_subject_id:
            return self._wrap_family(self._override_by_subject_id[subject_id], "override_id")

        # 2. Explicit normalized name override
        for cand in (norm_full, norm_stripped):
            if cand and cand in self._override_by_norm:
                return self._wrap_family(self._override_by_norm[cand], "override_name")

        # 3. Exact alias match (stripped first so "ریاضیات گسسته دوازدهم" -> "ریاضیات گسسته")
        for cand in (norm_stripped, norm_full):
            if cand and cand in self._exact_alias_map:
                return self._wrap_family(self._exact_alias_map[cand], "exact_alias")

        # 4. Token / phrase substring match (longest alias first)
        for cand in (norm_stripped, norm_full):
            if not cand:
                continue
            padded_cand = f" {cand} "
            for alias_norm, fam in self._ordered_aliases:
                if len(alias_norm) < 2:
                    continue
                if f" {alias_norm} " in padded_cand:
                    return self._wrap_family(fam, "substring_alias")

        # 5. Fallback preserves original name as standalone family
        fallback_slug = norm_stripped or norm_full or clean_raw.lower()
        return ResolvedFamily(
            key=f"raw:{fallback_slug}",
            slug=fallback_slug,
            label_fa=clean_raw,
            label_en=clean_raw,
            is_custom_family=False,
            match_method="raw",
        )


# ---------------------------------------------------------------------------
# Configuration CRUD Helpers
# ---------------------------------------------------------------------------

def list_subject_families(db: Session) -> List[SubjectEquivalenceFamily]:
    ensure_default_subject_families(db, commit=False)
    return (
        db.query(SubjectEquivalenceFamily)
        .options(joinedload(SubjectEquivalenceFamily.overrides).joinedload(SubjectEquivalenceOverride.subject))
        .order_by(SubjectEquivalenceFamily.display_order.asc(), SubjectEquivalenceFamily.slug.asc())
        .all()
    )


def list_subject_overrides(db: Session) -> List[SubjectEquivalenceOverride]:
    return (
        db.query(SubjectEquivalenceOverride)
        .options(
            joinedload(SubjectEquivalenceOverride.family),
            joinedload(SubjectEquivalenceOverride.subject),
        )
        .order_by(SubjectEquivalenceOverride.created_at.desc())
        .all()
    )


def upsert_subject_family(
    db: Session,
    *,
    slug: str,
    name_fa: str,
    name_en: str,
    aliases: Sequence[str] | str,
    description: Optional[str] = None,
    display_order: int = 100,
    family_id: Optional[uuid.UUID] = None,
) -> SubjectEquivalenceFamily:
    clean_fa = (name_fa or "").strip()[:120]
    clean_en = (name_en or "").strip()[:120]
    if not clean_fa and not clean_en:
        raise SubjectMatchingValidationError("Provide at least one family name (Persian or English).")
    clean_fa = clean_fa or clean_en
    clean_en = clean_en or clean_fa
    clean_alias_list = _clean_aliases(aliases)
    clean_desc = (description or "").strip()[:400] or None

    if family_id is not None:
        fam = db.get(SubjectEquivalenceFamily, family_id)
        if fam is None:
            raise SubjectMatchingNotFoundError("Subject family not found.")
        fam.name_fa = clean_fa
        fam.name_en = clean_en
        fam.description = clean_desc
        fam.aliases_json = clean_alias_list
        fam.display_order = max(1, min(999, int(display_order or 100)))
        fam.updated_at = now_utc()
        db.commit()
        db.refresh(fam)
        return fam

    clean_slug = _clean_slug(slug)
    if not clean_slug:
        raise SubjectMatchingValidationError("Family slug must contain lowercase letters, numbers, or underscores.")
    existing = db.query(SubjectEquivalenceFamily).filter(SubjectEquivalenceFamily.slug == clean_slug).first()
    if existing is not None:
        existing.name_fa = clean_fa
        existing.name_en = clean_en
        existing.description = clean_desc
        existing.aliases_json = clean_alias_list
        existing.display_order = max(1, min(999, int(display_order or existing.display_order)))
        existing.updated_at = now_utc()
        db.commit()
        db.refresh(existing)
        return existing

    fam = SubjectEquivalenceFamily(
        slug=clean_slug,
        name_fa=clean_fa,
        name_en=clean_en,
        description=clean_desc,
        aliases_json=clean_alias_list,
        is_builtin=False,
        display_order=max(1, min(999, int(display_order or 100))),
    )
    db.add(fam)
    db.commit()
    db.refresh(fam)
    return fam


def delete_subject_family(db: Session, family_id: uuid.UUID) -> None:
    fam = db.get(SubjectEquivalenceFamily, family_id)
    if fam is None:
        raise SubjectMatchingNotFoundError("Subject family not found.")
    if fam.is_builtin:
        raise SubjectMatchingValidationError("Built-in subject families cannot be deleted; edit their aliases instead.")
    db.delete(fam)
    db.commit()


def set_subject_override(
    db: Session,
    *,
    family_id: uuid.UUID,
    subject_id: Optional[uuid.UUID] = None,
    raw_name: Optional[str] = None,
    notes: Optional[str] = None,
) -> SubjectEquivalenceOverride:
    fam = db.get(SubjectEquivalenceFamily, family_id)
    if fam is None:
        raise SubjectMatchingNotFoundError("Target subject family not found.")
    if subject_id is None and not (raw_name or "").strip():
        raise SubjectMatchingValidationError("Select a subject or enter a subject name to override.")

    clean_notes = (notes or "").strip()[:300] or None
    if subject_id is not None:
        subj = db.get(Subject, subject_id)
        if subj is None:
            raise SubjectMatchingNotFoundError("Subject not found.")
        existing = (
            db.query(SubjectEquivalenceOverride)
            .filter(SubjectEquivalenceOverride.subject_id == subject_id)
            .first()
        )
        if existing is not None:
            existing.family_id = fam.id
            existing.notes = clean_notes
            existing.updated_at = now_utc()
            db.commit()
            db.refresh(existing)
            return existing
        ov = SubjectEquivalenceOverride(
            subject_id=subject_id,
            normalized_name=None,
            family_id=fam.id,
            notes=clean_notes,
        )
        db.add(ov)
        db.commit()
        db.refresh(ov)
        return ov

    norm = normalize_subject_name(str(raw_name))
    if not norm:
        raise SubjectMatchingValidationError("Invalid subject name.")
    existing = (
        db.query(SubjectEquivalenceOverride)
        .filter(SubjectEquivalenceOverride.normalized_name == norm)
        .first()
    )
    if existing is not None:
        existing.family_id = fam.id
        existing.notes = clean_notes
        existing.updated_at = now_utc()
        db.commit()
        db.refresh(existing)
        return existing
    ov = SubjectEquivalenceOverride(
        subject_id=None,
        normalized_name=norm,
        family_id=fam.id,
        notes=clean_notes,
    )
    db.add(ov)
    db.commit()
    db.refresh(ov)
    return ov


def delete_subject_override(db: Session, override_id: uuid.UUID) -> None:
    ov = db.get(SubjectEquivalenceOverride, override_id)
    if ov is None:
        raise SubjectMatchingNotFoundError("Subject override not found.")
    db.delete(ov)
    db.commit()

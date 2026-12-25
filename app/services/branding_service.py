"""Deployment-level White-Label Branding service.

Stores client-specific branding configuration and uploaded raster assets inside
`<UPLOAD_DIR>/branding/` (persistent, gitignored, mounted in Docker volume
`uploads_data`, and automatically included in backup/restore workflows).

Whenever no custom branding is configured or persisted files are missing/corrupt,
this service falls back cleanly to complete Valhalla defaults with zero DB queries.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import logging
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse

from markupsafe import Markup
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field

from app.core.storage import get_upload_base_path, validate_magic_bytes

logger = logging.getLogger(__name__)

# Cap image decompression size to mitigate image bomb payloads
Image.MAX_IMAGE_PIXELS = 16_000_000

BRANDING_SUBDIR = "branding"
BRANDING_ASSETS_SUBDIR = "assets"
BRANDING_CONFIG_FILENAME = "branding.json"

DEFAULT_ORG_NAME_FA = "سامانه آموزش وال‌هالا"
DEFAULT_ORG_NAME_EN = "Valhalla Education"
DEFAULT_APP_NAME_FA = "والهالا توتور"
DEFAULT_APP_NAME_EN = "Valhalla Tutor"
DEFAULT_SHORT_NAME = "Valhalla"
DEFAULT_TAGLINE_FA = "سامانه هوشمند برنامه‌ریزی تحصیلی"
DEFAULT_TAGLINE_EN = "Smart Academic Planning & Tutoring Platform"
DEFAULT_PRIMARY_COLOR = "#4f46e5"
DEFAULT_SECONDARY_COLOR = "#1e40af"

MAX_LOGO_BYTES = 2 * 1024 * 1024  # 2 MB
MAX_FAVICON_BYTES = 1 * 1024 * 1024  # 1 MB
MIN_IMAGE_DIM = 16
MAX_IMAGE_DIM = 2048
MIN_PWA_ICON_DIM = 128

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_SAFE_FILENAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,95}$")
_HANDLE_RE = re.compile(r"^[A-Za-z0-9._-]{2,64}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE_RE = re.compile(r"^[+\d\s()\-]{4,32}$")

_FORBIDDEN_UPLOAD_EXTS = {".svg", ".svgz", ".html", ".htm", ".xhtml", ".js", ".mjs", ".xml", ".css"}
_FORBIDDEN_UPLOAD_MIMES = {
    "image/svg+xml",
    "text/html",
    "application/xhtml+xml",
    "application/javascript",
    "text/javascript",
    "text/xml",
    "application/xml",
}
_LOGO_ALLOWED_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
_FAVICON_ALLOWED_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".ico"}

VALID_ASSET_SLOTS = {"logo_light", "logo_dark", "pwa_icon", "favicon"}

_SLOT_FILE_KEYS: dict[str, tuple[str, ...]] = {
    "logo_light": ("logo_light",),
    "logo_dark": ("logo_dark",),
    "pwa_icon": ("pwa_icon_192", "pwa_icon_512", "apple_touch_icon"),
    "favicon": ("favicon", "favicon_ico"),
}

_BRAND_CACHE: dict[str, Any] = {
    "key": None,
    "config": None,
}


class BrandingValidationError(ValueError):
    """Raised when branding settings or uploaded assets fail validation."""


class BrandingConfig(BaseModel):
    """Validated deployment-level white-label branding configuration."""

    model_config = ConfigDict(extra="ignore")

    org_name_fa: str = DEFAULT_ORG_NAME_FA
    org_name_en: str = DEFAULT_ORG_NAME_EN
    app_name_fa: str = DEFAULT_APP_NAME_FA
    app_name_en: str = DEFAULT_APP_NAME_EN
    short_name: str = DEFAULT_SHORT_NAME
    tagline_fa: str = DEFAULT_TAGLINE_FA
    tagline_en: str = DEFAULT_TAGLINE_EN

    login_headline_fa: str = ""
    login_headline_en: str = ""
    landing_subtitle_fa: str = ""
    landing_subtitle_en: str = ""

    copyright_holder_fa: str = ""
    copyright_holder_en: str = ""
    footer_text_fa: str = ""
    footer_text_en: str = ""

    primary_color: str = DEFAULT_PRIMARY_COLOR
    secondary_color: str = DEFAULT_SECONDARY_COLOR

    support_email: str = ""
    support_phone: str = ""
    website_url: str = ""
    social_telegram: str = ""
    social_instagram: str = ""
    social_linkedin: str = ""

    logo_light: Optional[str] = None
    logo_dark: Optional[str] = None
    favicon: Optional[str] = None
    favicon_ico: Optional[str] = None
    pwa_icon_192: Optional[str] = None
    pwa_icon_512: Optional[str] = None
    apple_touch_icon: Optional[str] = None

    version: str = Field(default="default")
    updated_at: Optional[str] = None


# ---------------------------------------------------------------------------
# Path & Cache Helpers
# ---------------------------------------------------------------------------

def get_branding_dir() -> Path:
    return get_upload_base_path() / BRANDING_SUBDIR


def get_branding_assets_dir() -> Path:
    return get_branding_dir() / BRANDING_ASSETS_SUBDIR


def get_branding_config_path() -> Path:
    return get_branding_dir() / BRANDING_CONFIG_FILENAME


def clear_branding_cache() -> None:
    _BRAND_CACHE["key"] = None
    _BRAND_CACHE["config"] = None


def _safe_asset_path(filename: Optional[str]) -> Optional[Path]:
    if not filename or not isinstance(filename, str):
        return None
    name = filename.strip()
    if not _SAFE_FILENAME_RE.match(name) or ".." in name:
        return None
    base = get_branding_assets_dir().resolve()
    target = (base / name).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        return None
    return target if target.is_file() else None


def resolve_public_asset_file(filename: str) -> Optional[Path]:
    """Safely resolve a requested branding asset filename for HTTP serving."""
    return _safe_asset_path(filename)


# ---------------------------------------------------------------------------
# Validation & Normalization
# ---------------------------------------------------------------------------

def _clean_text(raw: Any, *, field_name: str, max_len: int, default: str = "") -> str:
    if raw is None:
        return default
    text = str(raw)
    # Strip ASCII control characters (except spaces) and HTML angle brackets
    text = re.sub(r"[\x00-\x1f\x7f]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        raise BrandingValidationError(f"{field_name} must be at most {max_len} characters.")
    return text or default


def validate_hex_color(raw: Any, *, field_name: str, default: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return default
    if not _HEX_COLOR_RE.match(text):
        raise BrandingValidationError(f"{field_name} must be a 6-digit hex color (e.g. #4f46e5).")
    return text.lower()


def _validate_http_url(raw: Any, *, field_name: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if len(text) > 300:
        raise BrandingValidationError(f"{field_name} is too long.")
    if re.search(r"[\x00-\x1f\x7f\s\"'<>]", text):
        raise BrandingValidationError(f"{field_name} contains invalid characters.")
    parsed = urlparse(text)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise BrandingValidationError(f"{field_name} must start with http:// or https://.")
    return text


def _validate_social_url(raw: Any, *, field_name: str, handle_base: Optional[str] = None) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if handle_base and text.startswith("@"):
        handle = text[1:].strip()
        if not _HANDLE_RE.match(handle):
            raise BrandingValidationError(f"{field_name} handle is invalid.")
        return f"{handle_base}{handle}"
    if handle_base and "://" not in text and "/" not in text and _HANDLE_RE.match(text):
        return f"{handle_base}{text}"
    return _validate_http_url(text, field_name=field_name)


def _validate_email(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if len(text) > 160 or not _EMAIL_RE.match(text):
        raise BrandingValidationError("Support email address is invalid.")
    return text


def _validate_phone(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if not _PHONE_RE.match(text):
        raise BrandingValidationError("Support phone number is invalid.")
    return text


def _compute_version(cfg: BrandingConfig) -> str:
    payload = cfg.model_dump(exclude={"version", "updated_at"})
    serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    digest = hashlib.sha256(serialized)
    for field in (
        "logo_light",
        "logo_dark",
        "favicon",
        "favicon_ico",
        "pwa_icon_192",
        "pwa_icon_512",
        "apple_touch_icon",
    ):
        fname = getattr(cfg, field, None)
        path = _safe_asset_path(fname)
        if path is not None:
            try:
                digest.update(path.read_bytes())
            except OSError:
                pass
    return digest.hexdigest()[:10]


def _normalize_config_dict(data: Dict[str, Any], *, base: Optional[BrandingConfig] = None) -> BrandingConfig:
    cur = base or BrandingConfig()
    merged = cur.model_dump()

    cfg = BrandingConfig(
        org_name_fa=_clean_text(data.get("org_name_fa", merged["org_name_fa"]), field_name="Persian organization name", max_len=120, default=DEFAULT_ORG_NAME_FA),
        org_name_en=_clean_text(data.get("org_name_en", merged["org_name_en"]), field_name="English organization name", max_len=120, default=DEFAULT_ORG_NAME_EN),
        app_name_fa=_clean_text(data.get("app_name_fa", merged["app_name_fa"]), field_name="Persian app name", max_len=80, default=DEFAULT_APP_NAME_FA),
        app_name_en=_clean_text(data.get("app_name_en", merged["app_name_en"]), field_name="English app name", max_len=80, default=DEFAULT_APP_NAME_EN),
        short_name=_clean_text(data.get("short_name", merged["short_name"]), field_name="Short name", max_len=32, default=DEFAULT_SHORT_NAME),
        tagline_fa=_clean_text(data.get("tagline_fa", merged["tagline_fa"]), field_name="Persian tagline", max_len=180, default=""),
        tagline_en=_clean_text(data.get("tagline_en", merged["tagline_en"]), field_name="English tagline", max_len=180, default=""),
        login_headline_fa=_clean_text(data.get("login_headline_fa", merged["login_headline_fa"]), field_name="Persian login headline", max_len=240, default=""),
        login_headline_en=_clean_text(data.get("login_headline_en", merged["login_headline_en"]), field_name="English login headline", max_len=240, default=""),
        landing_subtitle_fa=_clean_text(data.get("landing_subtitle_fa", merged["landing_subtitle_fa"]), field_name="Persian landing subtitle", max_len=280, default=""),
        landing_subtitle_en=_clean_text(data.get("landing_subtitle_en", merged["landing_subtitle_en"]), field_name="English landing subtitle", max_len=280, default=""),
        copyright_holder_fa=_clean_text(data.get("copyright_holder_fa", merged["copyright_holder_fa"]), field_name="Persian copyright holder", max_len=140, default=""),
        copyright_holder_en=_clean_text(data.get("copyright_holder_en", merged["copyright_holder_en"]), field_name="English copyright holder", max_len=140, default=""),
        footer_text_fa=_clean_text(data.get("footer_text_fa", merged["footer_text_fa"]), field_name="Persian footer text", max_len=200, default=""),
        footer_text_en=_clean_text(data.get("footer_text_en", merged["footer_text_en"]), field_name="English footer text", max_len=200, default=""),
        primary_color=validate_hex_color(data.get("primary_color", merged["primary_color"]), field_name="Primary color", default=DEFAULT_PRIMARY_COLOR),
        secondary_color=validate_hex_color(data.get("secondary_color", merged["secondary_color"]), field_name="Secondary color", default=DEFAULT_SECONDARY_COLOR),
        support_email=_validate_email(data.get("support_email", merged["support_email"])),
        support_phone=_validate_phone(data.get("support_phone", merged["support_phone"])),
        website_url=_validate_http_url(data.get("website_url", merged["website_url"]), field_name="Website URL"),
        social_telegram=_validate_social_url(data.get("social_telegram", merged["social_telegram"]), field_name="Telegram URL", handle_base="https://t.me/"),
        social_instagram=_validate_social_url(data.get("social_instagram", merged["social_instagram"]), field_name="Instagram URL", handle_base="https://instagram.com/"),
        social_linkedin=_validate_http_url(data.get("social_linkedin", merged["social_linkedin"]), field_name="LinkedIn URL"),
        logo_light=merged["logo_light"] if "logo_light" not in data else data.get("logo_light"),
        logo_dark=merged["logo_dark"] if "logo_dark" not in data else data.get("logo_dark"),
        favicon=merged["favicon"] if "favicon" not in data else data.get("favicon"),
        favicon_ico=merged["favicon_ico"] if "favicon_ico" not in data else data.get("favicon_ico"),
        pwa_icon_192=merged["pwa_icon_192"] if "pwa_icon_192" not in data else data.get("pwa_icon_192"),
        pwa_icon_512=merged["pwa_icon_512"] if "pwa_icon_512" not in data else data.get("pwa_icon_512"),
        apple_touch_icon=merged["apple_touch_icon"] if "apple_touch_icon" not in data else data.get("apple_touch_icon"),
        updated_at=datetime.now(timezone.utc).isoformat(),
    )

    # Clear asset filenames that are unsafe or missing on disk
    for field in (
        "logo_light",
        "logo_dark",
        "favicon",
        "favicon_ico",
        "pwa_icon_192",
        "pwa_icon_512",
        "apple_touch_icon",
    ):
        val = getattr(cfg, field)
        if val and _safe_asset_path(val) is None:
            setattr(cfg, field, None)

    cfg.version = _compute_version(cfg)
    return cfg


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    encoded = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
    try:
        tmp_path.write_bytes(encoded)
        os.replace(tmp_path, path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Color Math Helpers (zero external deps)
# ---------------------------------------------------------------------------

def _hex_to_rgb(hex_color: str) -> Tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _rgb_to_hex(r: int, g: int, b: int) -> str:
    return f"#{max(0, min(255, r)):02x}{max(0, min(255, g)):02x}{max(0, min(255, b)):02x}"


def _darken_hex(hex_color: str, factor: float = 0.84) -> str:
    r, g, b = _hex_to_rgb(hex_color)
    return _rgb_to_hex(round(r * factor), round(g * factor), round(b * factor))


def _contrast_ink(hex_color: str) -> str:
    r, g, b = _hex_to_rgb(hex_color)
    luminance = (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0
    return "#0f172a" if luminance > 0.6 else "#ffffff"


def _rgba(hex_color: str, alpha: float) -> str:
    r, g, b = _hex_to_rgb(hex_color)
    return f"rgba({r}, {g}, {b}, {alpha:.2f})"


# ---------------------------------------------------------------------------
# Load / Save / Reset API
# ---------------------------------------------------------------------------

def load_branding_config() -> BrandingConfig:
    """Load and cache branding config from `<UPLOAD_DIR>/branding/branding.json`.

    Always falls back gracefully to Valhalla defaults if missing or invalid.
    """
    try:
        cfg_path = get_branding_config_path()
    except OSError:
        return BrandingConfig()

    if not cfg_path.is_file():
        cache_key = (str(cfg_path), None, None)
        if _BRAND_CACHE["key"] == cache_key and _BRAND_CACHE["config"] is not None:
            return _BRAND_CACHE["config"]
        default_cfg = BrandingConfig()
        _BRAND_CACHE["key"] = cache_key
        _BRAND_CACHE["config"] = default_cfg
        return default_cfg

    try:
        st = cfg_path.stat()
        cache_key = (str(cfg_path), st.st_mtime_ns, st.st_size)
        if _BRAND_CACHE["key"] == cache_key and _BRAND_CACHE["config"] is not None:
            return _BRAND_CACHE["config"]

        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("Branding config root must be an object.")
        cfg = _normalize_config_dict(raw)
        cfg.updated_at = raw.get("updated_at") or cfg.updated_at
        _BRAND_CACHE["key"] = cache_key
        _BRAND_CACHE["config"] = cfg
        return cfg
    except Exception as exc:
        logger.warning("Invalid branding config at %s; falling back to defaults (%s).", cfg_path, exc)
        fallback = BrandingConfig()
        _BRAND_CACHE["key"] = None
        _BRAND_CACHE["config"] = None
        return fallback


def save_branding_config(data: Dict[str, Any]) -> BrandingConfig:
    """Validate and atomically persist branding text/color/contact fields."""
    current = load_branding_config()
    cfg = _normalize_config_dict(data, base=current)
    _atomic_write_json(get_branding_config_path(), cfg.model_dump())
    clear_branding_cache()
    return cfg


def _remove_file_quiet(filename: Optional[str]) -> None:
    if not filename:
        return
    path = _safe_asset_path(filename)
    if path is not None:
        try:
            path.unlink()
        except OSError:
            pass


def _decode_raster_image(file_bytes: bytes, *, ext: str, min_dim: int = MIN_IMAGE_DIM) -> Image.Image:
    if ext == ".ico":
        try:
            img = Image.open(io.BytesIO(file_bytes))
            img.load()
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
            raise BrandingValidationError("Uploaded favicon is not a valid ICO/image file.") from exc
    else:
        if not validate_magic_bytes(file_bytes[:1024], ext):
            raise BrandingValidationError(f"Uploaded file content does not match the '{ext}' signature.")
        try:
            img = Image.open(io.BytesIO(file_bytes))
            img.load()
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
            raise BrandingValidationError("Uploaded file is not a valid PNG, JPEG, or WebP image.") from exc

    w, h = img.size
    if w < min_dim or h < min_dim:
        raise BrandingValidationError(f"Image dimensions must be at least {min_dim}×{min_dim} pixels (got {w}×{h}).")
    if w > MAX_IMAGE_DIM or h > MAX_IMAGE_DIM:
        raise BrandingValidationError(f"Image dimensions must not exceed {MAX_IMAGE_DIM}×{MAX_IMAGE_DIM} pixels (got {w}×{h}).")

    if img.mode != "RGBA":
        img = img.convert("RGBA")
    return img


def _fit_square_rgba(img: Image.Image, size: int) -> Image.Image:
    """Contain an image centered on a transparent square canvas of `size x size`."""
    resampling = getattr(Image, "Resampling", Image).LANCZOS
    contained = ImageOps.contain(img, (size, size), method=resampling)
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    offset = ((size - contained.width) // 2, (size - contained.height) // 2)
    canvas.paste(contained, offset, contained)
    return canvas


def _write_png(path: Path, img: Image.Image) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    try:
        img.save(tmp, format="PNG", optimize=True)
        os.replace(tmp, path)
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


def _write_ico(path: Path, img: Image.Image) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    try:
        square = _fit_square_rgba(img, 256)
        square.save(tmp, format="ICO", sizes=[(16, 16), (32, 32), (48, 48)])
        os.replace(tmp, path)
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


def save_branding_asset(
    slot: str,
    file_bytes: bytes,
    filename: str,
    content_type: str = "",
) -> BrandingConfig:
    """Validate, re-encode, and store a branding asset under `<UPLOAD_DIR>/branding/assets/`."""
    if slot not in VALID_ASSET_SLOTS:
        raise BrandingValidationError(f"Unsupported branding asset slot: {slot}")
    if not file_bytes:
        raise BrandingValidationError("Uploaded image file is empty.")

    safe_name = os.path.basename(filename or "")
    ext = os.path.splitext(safe_name)[1].lower()
    raw_ct = (content_type or "").split(";")[0].strip().lower()

    if ext in _FORBIDDEN_UPLOAD_EXTS or raw_ct in _FORBIDDEN_UPLOAD_MIMES:
        raise BrandingValidationError(
            "SVG, HTML, and script files are not allowed for branding assets. Please upload a PNG, JPEG, or WebP image."
        )

    allowed_exts = _FAVICON_ALLOWED_EXTS if slot == "favicon" else _LOGO_ALLOWED_EXTS
    max_bytes = MAX_FAVICON_BYTES if slot == "favicon" else MAX_LOGO_BYTES
    if ext not in allowed_exts:
        raise BrandingValidationError(
            f"Unsupported file type '{ext or 'unknown'}'. Allowed: {', '.join(sorted(allowed_exts))}."
        )
    if len(file_bytes) > max_bytes:
        limit_mb = max_bytes // (1024 * 1024)
        raise BrandingValidationError(f"Asset exceeds maximum allowed size of {limit_mb} MB.")

    min_dim = MIN_PWA_ICON_DIM if slot == "pwa_icon" else MIN_IMAGE_DIM
    img = _decode_raster_image(file_bytes, ext=ext, min_dim=min_dim)

    assets_dir = get_branding_assets_dir()
    assets_dir.mkdir(parents=True, exist_ok=True)
    current = load_branding_config()
    updates: Dict[str, Any] = {}
    token = uuid.uuid4().hex[:8]
    resampling = getattr(Image, "Resampling", Image).LANCZOS

    if slot in ("logo_light", "logo_dark"):
        _remove_file_quiet(getattr(current, slot))
        # Resize oversized logos gently while preserving aspect ratio (max height 256, max width 1024)
        if img.width > 1024 or img.height > 256:
            img = ImageOps.contain(img, (1024, 256), method=resampling)
        out_name = f"{slot}_{token}.png"
        _write_png(assets_dir / out_name, img)
        updates[slot] = out_name

    elif slot == "pwa_icon":
        for key in _SLOT_FILE_KEYS["pwa_icon"]:
            _remove_file_quiet(getattr(current, key))
        name_512 = f"icon_512_{token}.png"
        name_192 = f"icon_192_{token}.png"
        name_apple = f"apple_touch_{token}.png"
        _write_png(assets_dir / name_512, _fit_square_rgba(img, 512))
        _write_png(assets_dir / name_192, _fit_square_rgba(img, 192))
        _write_png(assets_dir / name_apple, _fit_square_rgba(img, 180))
        updates["pwa_icon_512"] = name_512
        updates["pwa_icon_192"] = name_192
        updates["apple_touch_icon"] = name_apple

        # If no separate favicon has been uploaded yet, also generate favicon from PWA icon
        if not current.favicon and not current.favicon_ico:
            fav_png = f"favicon_96_{token}.png"
            fav_ico = f"favicon_{token}.ico"
            _write_png(assets_dir / fav_png, _fit_square_rgba(img, 96))
            _write_ico(assets_dir / fav_ico, img)
            updates["favicon"] = fav_png
            updates["favicon_ico"] = fav_ico

    elif slot == "favicon":
        for key in _SLOT_FILE_KEYS["favicon"]:
            _remove_file_quiet(getattr(current, key))
        fav_png = f"favicon_96_{token}.png"
        fav_ico = f"favicon_{token}.ico"
        _write_png(assets_dir / fav_png, _fit_square_rgba(img, 96))
        _write_ico(assets_dir / fav_ico, img)
        updates["favicon"] = fav_png
        updates["favicon_ico"] = fav_ico

    cfg = _normalize_config_dict(updates, base=current)
    _atomic_write_json(get_branding_config_path(), cfg.model_dump())
    clear_branding_cache()
    return cfg


def delete_branding_asset(slot: str) -> BrandingConfig:
    """Remove an uploaded branding asset slot and restore its default."""
    if slot not in VALID_ASSET_SLOTS:
        raise BrandingValidationError(f"Unsupported branding asset slot: {slot}")
    current = load_branding_config()
    updates: Dict[str, Any] = {}
    for key in _SLOT_FILE_KEYS[slot]:
        _remove_file_quiet(getattr(current, key))
        updates[key] = None
    cfg = _normalize_config_dict(updates, base=current)
    _atomic_write_json(get_branding_config_path(), cfg.model_dump())
    clear_branding_cache()
    return cfg


def reset_branding_config() -> BrandingConfig:
    """Delete persisted branding config and all uploaded branding assets."""
    assets_dir = get_branding_assets_dir()
    if assets_dir.is_dir():
        for child in assets_dir.iterdir():
            if child.is_file():
                try:
                    child.unlink()
                except OSError:
                    pass
    cfg_path = get_branding_config_path()
    if cfg_path.is_file():
        try:
            cfg_path.unlink()
        except OSError:
            pass
    clear_branding_cache()
    return BrandingConfig()


# ---------------------------------------------------------------------------
# Resolved View & Rendering Helpers
# ---------------------------------------------------------------------------

def is_branding_customized(cfg: Optional[BrandingConfig] = None) -> bool:
    c = cfg or load_branding_config()
    return any(
        (
            c.org_name_fa != DEFAULT_ORG_NAME_FA,
            c.org_name_en != DEFAULT_ORG_NAME_EN,
            c.app_name_fa != DEFAULT_APP_NAME_FA,
            c.app_name_en != DEFAULT_APP_NAME_EN,
            c.short_name != DEFAULT_SHORT_NAME,
            c.tagline_fa != DEFAULT_TAGLINE_FA,
            c.tagline_en != DEFAULT_TAGLINE_EN,
            bool(c.login_headline_fa or c.login_headline_en),
            bool(c.landing_subtitle_fa or c.landing_subtitle_en),
            bool(c.copyright_holder_fa or c.copyright_holder_en),
            bool(c.footer_text_fa or c.footer_text_en),
            c.primary_color.lower() != DEFAULT_PRIMARY_COLOR,
            c.secondary_color.lower() != DEFAULT_SECONDARY_COLOR,
            bool(c.support_email or c.support_phone or c.website_url),
            bool(c.social_telegram or c.social_instagram or c.social_linkedin),
            bool(
                c.logo_light
                or c.logo_dark
                or c.favicon
                or c.favicon_ico
                or c.pwa_icon_192
                or c.pwa_icon_512
                or c.apple_touch_icon
            ),
        )
    )


def get_brand_app_name(locale: str = "en") -> str:
    cfg = load_branding_config()
    return cfg.app_name_fa if locale == "fa" else cfg.app_name_en


def get_brand_org_name(locale: str = "en") -> str:
    cfg = load_branding_config()
    return cfg.org_name_fa if locale == "fa" else cfg.org_name_en


def _asset_url(filename: Optional[str], version: str, fallback: str) -> str:
    if filename and _safe_asset_path(filename) is not None:
        return f"/branding/assets/{filename}?v={version}"
    return fallback


def get_branding_view(locale: str = "fa") -> Dict[str, Any]:
    """Return locale-resolved branding dictionary safe for templates."""
    cfg = load_branding_config()
    fa = locale == "fa"
    customized = is_branding_customized(cfg)
    ver = cfg.version or "default"

    has_logo_light = bool(cfg.logo_light and _safe_asset_path(cfg.logo_light) is not None)
    has_logo_dark = bool(cfg.logo_dark and _safe_asset_path(cfg.logo_dark) is not None)
    has_favicon = bool(cfg.favicon and _safe_asset_path(cfg.favicon) is not None)
    has_favicon_ico = bool(cfg.favicon_ico and _safe_asset_path(cfg.favicon_ico) is not None)
    has_pwa_icon = bool(cfg.pwa_icon_192 and _safe_asset_path(cfg.pwa_icon_192) is not None)

    logo_light_url = (
        f"/branding/assets/{cfg.logo_light}?v={ver}"
        if has_logo_light
        else (f"/branding/assets/{cfg.logo_dark}?v={ver}" if has_logo_dark else "/icons/favicon-96x96.png")
    )
    logo_dark_url = (
        f"/branding/assets/{cfg.logo_dark}?v={ver}"
        if has_logo_dark
        else logo_light_url
    )

    org_name = cfg.org_name_fa if fa else cfg.org_name_en
    app_name = cfg.app_name_fa if fa else cfg.app_name_en
    tagline = cfg.tagline_fa if fa else cfg.tagline_en
    copyright_holder = (cfg.copyright_holder_fa if fa else cfg.copyright_holder_en) or org_name
    footer_text = (cfg.footer_text_fa if fa else cfg.footer_text_en) or ""
    login_headline = (cfg.login_headline_fa if fa else cfg.login_headline_en) or ""
    landing_subtitle = (cfg.landing_subtitle_fa if fa else cfg.landing_subtitle_en) or ""

    socials = []
    if cfg.website_url:
        socials.append({"key": "website", "label": "وب‌سایت" if fa else "Website", "url": cfg.website_url})
    if cfg.social_telegram:
        socials.append({"key": "telegram", "label": "تلگرام" if fa else "Telegram", "url": cfg.social_telegram})
    if cfg.social_instagram:
        socials.append({"key": "instagram", "label": "اینستاگرام" if fa else "Instagram", "url": cfg.social_instagram})
    if cfg.social_linkedin:
        socials.append({"key": "linkedin", "label": "لینکدین" if fa else "LinkedIn", "url": cfg.social_linkedin})

    return {
        "is_customized": customized,
        "version": ver,
        "org_name": org_name,
        "app_name": app_name,
        "short_name": cfg.short_name,
        "tagline": tagline,
        "login_headline": login_headline,
        "landing_subtitle": landing_subtitle,
        "copyright_holder": copyright_holder,
        "footer_text": footer_text,
        "primary_color": cfg.primary_color,
        "secondary_color": cfg.secondary_color,
        "has_custom_colors": (
            cfg.primary_color.lower() != DEFAULT_PRIMARY_COLOR
            or cfg.secondary_color.lower() != DEFAULT_SECONDARY_COLOR
        ),
        "has_custom_logo": has_logo_light or has_logo_dark,
        "has_custom_logo_light": has_logo_light,
        "has_custom_logo_dark": has_logo_dark,
        "has_custom_favicon": has_favicon,
        "has_custom_pwa_icon": has_pwa_icon,
        "logo_light_url": logo_light_url,
        "logo_dark_url": logo_dark_url,
        "favicon_url": _asset_url(cfg.favicon, ver, "/icons/favicon-96x96.png"),
        "favicon_ico_url": f"/favicon.ico?v={ver}" if has_favicon_ico else "/icons/favicon.ico",
        "favicon_svg_url": "" if has_favicon else "/icons/favicon.svg",
        "apple_touch_icon_url": _asset_url(cfg.apple_touch_icon, ver, "/icons/apple-touch-icon.png"),
        "pwa_icon_192_url": _asset_url(cfg.pwa_icon_192, ver, "/icons/web-app-manifest-192x192.png"),
        "pwa_icon_512_url": _asset_url(cfg.pwa_icon_512, ver, "/icons/web-app-manifest-512x512.png"),
        "manifest_url": f"/icons/site.webmanifest?v={ver}",
        "support_email": cfg.support_email,
        "support_phone": cfg.support_phone,
        "website_url": cfg.website_url,
        "socials": socials,
        "raw": cfg,
    }


def render_brand_style_block() -> Markup:
    """Emit a safe, token-scoped `<style>` block when custom brand colors are configured."""
    cfg = load_branding_config()
    p = cfg.primary_color.lower()
    s = cfg.secondary_color.lower()
    if p == DEFAULT_PRIMARY_COLOR and s == DEFAULT_SECONDARY_COLOR:
        return Markup("")
    # Double-check regex defensively before interpolating into <style>
    if not _HEX_COLOR_RE.match(p) or not _HEX_COLOR_RE.match(s):
        return Markup("")

    p_hover = _darken_hex(p, 0.85)
    p_soft = _rgba(p, 0.10)
    p_border = _rgba(p, 0.28)
    p_contrast = _contrast_ink(p)
    s_soft = _rgba(s, 0.10)

    css = (
        f'<style id="vt-brand-vars">'
        f':root{{'
        f'--brand-primary:{p};'
        f'--brand-secondary:{s};'
        f'--brand-primary-hover:{p_hover};'
        f'--brand-primary-soft:{p_soft};'
        f'--brand-primary-border:{p_border};'
        f'--brand-primary-contrast:{p_contrast};'
        f'--brand-secondary-soft:{s_soft};'
        f'--primary:{p};'
        f'--primary-hover:{p_hover};'
        f'--vs-accent:{p};'
        f'--vs-accent-soft:{p_soft};'
        f'--vs-accent-border:{p_border};'
        f'--vd-accent:{p};'
        f'--vd-accent-hover:{p_hover};'
        f'--vd-accent-soft:{p_soft};'
        f'--vd-accent-border:{p_border};'
        f'--vd-accent-contrast:{p_contrast};'
        f'}}'
        f'html[data-theme="dark"]{{'
        f'--brand-primary:{p};'
        f'--brand-secondary:{s};'
        f'--vs-accent:{p};'
        f'--vs-accent-soft:{_rgba(p, 0.18)};'
        f'--vd-accent:{p};'
        f'--vd-accent-soft:{_rgba(p, 0.18)};'
        f'}}'
        f'</style>'
    )
    return Markup(css)


def build_web_manifest() -> Dict[str, Any]:
    """Generate dynamic PWA manifest JSON reflecting active deployment branding."""
    cfg = load_branding_config()
    ver = cfg.version or "default"
    icon_192 = _asset_url(cfg.pwa_icon_192, ver, "/icons/web-app-manifest-192x192.png")
    icon_512 = _asset_url(cfg.pwa_icon_512, ver, "/icons/web-app-manifest-512x512.png")
    return {
        "name": cfg.app_name_en,
        "short_name": cfg.short_name,
        "start_url": "/",
        "scope": "/",
        "icons": [
            {"src": icon_192, "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": icon_192, "sizes": "192x192", "type": "image/png", "purpose": "maskable"},
            {"src": icon_512, "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": icon_512, "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
        "theme_color": cfg.primary_color,
        "background_color": "#070b14",
        "display": "standalone",
    }


def _cli_main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Manage Valhalla Tutor deployment branding.")
    parser.add_argument("--apply-env", action="store_true", help="Apply VALHALLA_BRAND_* env vars to branding.json")
    parser.add_argument("--reset", action="store_true", help="Reset branding back to Valhalla defaults")
    args = parser.parse_args(argv)

    if args.reset:
        reset_branding_config()
        print("Branding reset to Valhalla defaults.")
        return 0

    if args.apply_env:
        env_map = {
            "org_name_fa": "VALHALLA_BRAND_ORG_NAME_FA",
            "org_name_en": "VALHALLA_BRAND_ORG_NAME_EN",
            "app_name_fa": "VALHALLA_BRAND_APP_NAME_FA",
            "app_name_en": "VALHALLA_BRAND_APP_NAME_EN",
            "short_name": "VALHALLA_BRAND_SHORT_NAME",
            "tagline_fa": "VALHALLA_BRAND_TAGLINE_FA",
            "tagline_en": "VALHALLA_BRAND_TAGLINE_EN",
            "copyright_holder_fa": "VALHALLA_BRAND_COPYRIGHT_FA",
            "copyright_holder_en": "VALHALLA_BRAND_COPYRIGHT_EN",
            "footer_text_fa": "VALHALLA_BRAND_FOOTER_FA",
            "footer_text_en": "VALHALLA_BRAND_FOOTER_EN",
            "primary_color": "VALHALLA_BRAND_PRIMARY_COLOR",
            "secondary_color": "VALHALLA_BRAND_SECONDARY_COLOR",
            "support_email": "VALHALLA_BRAND_SUPPORT_EMAIL",
            "support_phone": "VALHALLA_BRAND_SUPPORT_PHONE",
            "website_url": "VALHALLA_BRAND_WEBSITE_URL",
            "social_telegram": "VALHALLA_BRAND_TELEGRAM",
            "social_instagram": "VALHALLA_BRAND_INSTAGRAM",
            "social_linkedin": "VALHALLA_BRAND_LINKEDIN",
        }
        payload: Dict[str, Any] = {}
        for field_key, env_key in env_map.items():
            val = os.getenv(env_key)
            if val is not None and val.strip() != "":
                payload[field_key] = val.strip()
        if not payload:
            print("No VALHALLA_BRAND_* variables provided; keeping existing branding.")
            return 0
        try:
            cfg = save_branding_config(payload)
            print(f"Branding saved (version={cfg.version}, app_name_en={cfg.app_name_en}).")
            return 0
        except BrandingValidationError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

    cfg = load_branding_config()
    print(json.dumps(cfg.model_dump(), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())

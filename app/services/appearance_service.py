import re
from typing import Any, Dict, Optional, Tuple

from markupsafe import Markup
from sqlalchemy.orm import Session

from app.models.user import User
from app.schemas.preferences import (
    HEX_COLOR_RE,
    AppearancePreferences,
    LayoutDensity,
    RadiusScale,
    SidebarStyle,
    ThemePreset,
)

_SAFE_CSS_KEY_RE = re.compile(r"^--[a-z0-9-]+$")
_SAFE_CSS_VAL_RE = re.compile(r"^[#a-zA-Z0-9(),.%\s-]+$")

PRESET_DEFINITIONS: dict[ThemePreset, dict[str, Any]] = {
    "apple_dark": {
        "mode": "dark",
        "label_en": "Apple Dark",
        "label_fa": "تیره مینیمال اپل",
        "desc_en": "Deep carbon black canvas with subtle zinc elevation",
        "desc_fa": "مشکی کربنی عمیق با کنتراست بالا",
        "canvas": "#09090b",
        "surface": "#111114",
        "elevated": "#18181b",
        "muted": "#1f1f23",
        "hover": "#27272a",
        "sidebar_unified": "#09090b",
        "sidebar_contrasted": "#040406",
        "border_subtle": "#27272a",
        "border_strong": "#3f3f46",
        "text_primary": "#fafafa",
        "text_secondary": "#a1a1aa",
        "text_muted": "#71717a",
    },
    "midnight_slate": {
        "mode": "dark",
        "label_en": "Midnight Slate",
        "label_fa": "سرمه‌ای نیمه‌شب",
        "desc_en": "Rich deep navy slate surfaces for calm night focus",
        "desc_fa": "سرمه‌ای تیره با آرامش بصری بالا",
        "canvas": "#070b14",
        "surface": "#0f172a",
        "elevated": "#1e293b",
        "muted": "#172033",
        "hover": "#293548",
        "sidebar_unified": "#070b14",
        "sidebar_contrasted": "#04070e",
        "border_subtle": "#1e293b",
        "border_strong": "#334155",
        "text_primary": "#f8fafc",
        "text_secondary": "#cbd5e1",
        "text_muted": "#94a3b8",
    },
    "emerald_noir": {
        "mode": "dark",
        "label_en": "Emerald Noir",
        "label_fa": "زمردی تیره",
        "desc_en": "Forest-charcoal surfaces with crisp emerald highlights",
        "desc_fa": "زغالی مایل به زمردی با خوانایی بالا",
        "canvas": "#04110e",
        "surface": "#081c17",
        "elevated": "#0f2922",
        "muted": "#0b221c",
        "hover": "#15362c",
        "sidebar_unified": "#04110e",
        "sidebar_contrasted": "#020a08",
        "border_subtle": "#14382e",
        "border_strong": "#1f4f42",
        "text_primary": "#ecfdf5",
        "text_secondary": "#a7f3d0",
        "text_muted": "#6ee7b7",
    },
    "clean_light": {
        "mode": "light",
        "label_en": "Clean Light",
        "label_fa": "روشن کلاسیک",
        "desc_en": "Crisp snow white surfaces with balanced cool slate borders",
        "desc_fa": "سفید شفاف و کلاسیک با حاشیه‌های ظریف",
        "canvas": "#f8fafc",
        "surface": "#ffffff",
        "elevated": "#f1f5f9",
        "muted": "#f1f5f9",
        "hover": "#e2e8f0",
        "sidebar_unified": "#ffffff",
        "sidebar_contrasted": "#f1f5f9",
        "border_subtle": "#e2e8f0",
        "border_strong": "#cbd5e1",
        "text_primary": "#0f172a",
        "text_secondary": "#334155",
        "text_muted": "#64748b",
    },
    "warm_paper": {
        "mode": "light",
        "label_en": "Warm Paper",
        "label_fa": "کاغذی گرم",
        "desc_en": "Eye-friendly ivory stone paper tones for long reading",
        "desc_fa": "رنگ کاغذی ملایم و ضد خستگی چشم",
        "canvas": "#faf8f5",
        "surface": "#fffdf9",
        "elevated": "#f3efe6",
        "muted": "#f4f0e8",
        "hover": "#ebe5d9",
        "sidebar_unified": "#fffdf9",
        "sidebar_contrasted": "#f2ede3",
        "border_subtle": "#e6dfd3",
        "border_strong": "#d5cbbd",
        "text_primary": "#1c1917",
        "text_secondary": "#44403c",
        "text_muted": "#78716c",
    },
}

RADIUS_MAP: dict[RadiusScale, dict[str, str]] = {
    "sharp": {"card": "0px", "input": "0px", "btn": "0px", "badge": "0px"},
    "subtle": {"card": "6px", "input": "6px", "btn": "6px", "badge": "4px"},
    "modern": {"card": "12px", "input": "10px", "btn": "10px", "badge": "9999px"},
    "pill": {"card": "20px", "input": "14px", "btn": "9999px", "badge": "9999px"},
}

DENSITY_MAP: dict[LayoutDensity, dict[str, str]] = {
    "comfortable": {"scale": "1", "pad": "1rem"},
    "compact": {"scale": "0.85", "pad": "0.72rem"},
}

CURATED_ACCENTS: list[dict[str, str]] = [
    {"hex": "#3b82f6", "name_en": "Blue", "name_fa": "آبی"},
    {"hex": "#6366f1", "name_en": "Indigo", "name_fa": "نیلی"},
    {"hex": "#10b981", "name_en": "Emerald", "name_fa": "زمردی"},
    {"hex": "#f59e0b", "name_en": "Amber", "name_fa": "کهربایی"},
    {"hex": "#facc15", "name_en": "Gold", "name_fa": "طلایی"},
    {"hex": "#ec4899", "name_en": "Rose", "name_fa": "سرخابی"},
    {"hex": "#8b5cf6", "name_en": "Violet", "name_fa": "بنفش"},
]


def _hex_to_rgb(hex_color: str) -> Tuple[int, int, int]:
    cleaned = hex_color.strip().lstrip("#")
    return int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16)


def relative_luminance(hex_color: str) -> float:
    """Compute WCAG 2.1 relative luminance for a 6-digit hex color."""
    r, g, b = _hex_to_rgb(hex_color)
    channels = []
    for ch in (r / 255.0, g / 255.0, b / 255.0):
        channels.append(ch / 12.92 if ch <= 0.03928 else ((ch + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def contrast_ratio(hex_a: str, hex_b: str) -> float:
    """Compute WCAG contrast ratio (1.0 .. 21.0) between two hex colors."""
    la = relative_luminance(hex_a)
    lb = relative_luminance(hex_b)
    lighter, darker = max(la, lb), min(la, lb)
    return (lighter + 0.05) / (darker + 0.05)


def compute_accent_contrast(accent_hex: str) -> str:
    """Return '#09090b' or '#ffffff' ensuring maximum WCAG readability on `accent_hex`."""
    ratio_white = contrast_ratio(accent_hex, "#ffffff")
    ratio_dark = contrast_ratio(accent_hex, "#09090b")
    return "#09090b" if ratio_dark > ratio_white else "#ffffff"


def mix_hex_colors(base_hex: str, overlay_hex: str, overlay_weight: float) -> str:
    """Blend `overlay_hex` onto `base_hex` by `overlay_weight` (0..1)."""
    w = max(0.0, min(1.0, overlay_weight))
    br, bg, bb = _hex_to_rgb(base_hex)
    orr, og, ob = _hex_to_rgb(overlay_hex)
    r = round(br * (1.0 - w) + orr * w)
    g = round(bg * (1.0 - w) + og * w)
    b = round(bb * (1.0 - w) + ob * w)
    return f"#{r:02x}{g:02x}{b:02x}"


def parse_user_preferences(user: Optional[User]) -> AppearancePreferences:
    """Safely parse and validate stored `user.ui_preferences`, falling back to defaults."""
    if user is None or not isinstance(getattr(user, "ui_preferences", None), dict):
        return AppearancePreferences()
    raw = user.ui_preferences
    if not raw:
        return AppearancePreferences()
    try:
        return AppearancePreferences.model_validate(raw)
    except Exception:
        return AppearancePreferences()


def has_saved_appearance_preferences(user: Optional[User]) -> bool:
    if user is None:
        return False
    raw = getattr(user, "ui_preferences", None)
    if not isinstance(raw, dict) or not raw:
        return False
    try:
        AppearancePreferences.model_validate(raw)
        return True
    except Exception:
        return False


def get_user_theme_mode(user: Optional[User]) -> Optional[str]:
    """Return 'light' or 'dark' when user saved a preset, or None if using browser default."""
    if not has_saved_appearance_preferences(user):
        return None
    prefs = parse_user_preferences(user)
    return str(PRESET_DEFINITIONS[prefs.preset]["mode"])


def resolve_theme_css_from_prefs(prefs: AppearancePreferences) -> Dict[str, str]:
    """Resolve validated `AppearancePreferences` into sanitized CSS custom properties."""
    p = PRESET_DEFINITIONS[prefs.preset]
    accent = prefs.accent_color if HEX_COLOR_RE.fullmatch(prefs.accent_color) else "#3b82f6"
    ar, ag, ab = _hex_to_rgb(accent)
    accent_contrast = compute_accent_contrast(accent)
    is_dark = p["mode"] == "dark"
    accent_hover = mix_hex_colors(accent, "#ffffff" if is_dark else "#000000", 0.14)
    accent_soft = f"rgba({ar}, {ag}, {ab}, {0.16 if is_dark else 0.12})"
    accent_ring = f"rgba({ar}, {ag}, {ab}, {0.32 if is_dark else 0.24})"

    if prefs.sidebar_style == "contrasted":
        sidebar_bg = p["sidebar_contrasted"]
    elif prefs.sidebar_style == "tinted":
        sidebar_bg = mix_hex_colors(p["surface"], accent, 0.10 if is_dark else 0.08)
    else:
        sidebar_bg = p["sidebar_unified"]

    radii = RADIUS_MAP[prefs.radius]
    density = DENSITY_MAP[prefs.density]

    raw_vars: Dict[str, str] = {
        "--bg-canvas": p["canvas"],
        "--bg-surface": p["surface"],
        "--bg-surface-elevated": p["elevated"],
        "--bg-surface-muted": p["muted"],
        "--bg-sidebar": sidebar_bg,
        "--border-subtle": p["border_subtle"],
        "--border-strong": p["border_strong"],
        "--text-primary": p["text_primary"],
        "--text-secondary": p["text_secondary"],
        "--text-muted": p["text_muted"],
        "--accent": accent,
        "--accent-hover": accent_hover,
        "--accent-soft": accent_soft,
        "--accent-contrast": accent_contrast,
        "--accent-ring": accent_ring,
        "--radius-card": radii["card"],
        "--radius-input": radii["input"],
        "--radius-btn": radii["btn"],
        "--radius-badge": radii["badge"],
        "--density-scale": density["scale"],
        "--density-pad": density["pad"],
        # Synchronize legacy --vt-* theme variables seamlessly
        "--vt-bg": p["canvas"],
        "--vt-surface": p["surface"],
        "--vt-surface-muted": p["muted"],
        "--vt-surface-subtle": p["elevated"],
        "--vt-surface-hover": p["hover"],
        "--vt-text": p["text_primary"],
        "--vt-text-secondary": p["text_secondary"],
        "--vt-text-muted": p["text_muted"],
        "--vt-border": p["border_subtle"],
        "--vt-border-strong": p["border_strong"],
        "--vt-accent": accent,
    }

    safe_vars: Dict[str, str] = {}
    for key, val in raw_vars.items():
        if _SAFE_CSS_KEY_RE.fullmatch(key) and _SAFE_CSS_VAL_RE.fullmatch(val):
            safe_vars[key] = val
    return safe_vars


def resolve_user_theme_css(user: Optional[User]) -> Dict[str, str]:
    """Resolve CSS custom properties for `user` (returning defaults if unset)."""
    prefs = parse_user_preferences(user)
    return resolve_theme_css_from_prefs(prefs)


def render_user_theme_style_block(user: Optional[User]) -> Markup:
    """
    Build `<style id="user-theme-vars">` for `<head>` of `base.html` (Zero-FOUC).
    All keys and values are strictly regex-validated so CSS/HTML injection is impossible.
    """
    has_custom = has_saved_appearance_preferences(user)
    css_vars = resolve_user_theme_css(user)
    if not has_custom:
        # Emit neutral geometry/accent/contrast vars cleanly without overriding default light/dark surfaces
        default_lines = "\n".join(
            f"  {k}: {v};"
            for k, v in css_vars.items()
            if k.startswith(("--accent", "--radius-", "--density-"))
        )
        return Markup(f'<style id="user-theme-vars">\n:root {{\n{default_lines}\n}}\n</style>')

    decl_lines = "\n".join(f"  {k}: {v};" for k, v in css_vars.items())
    mode = get_user_theme_mode(user) or "dark"
    return Markup(
        f'<style id="user-theme-vars">\n'
        f':root,\n'
        f'html[data-vt-locked-theme][data-theme="{mode}"],\n'
        f'html[data-vt-locked-theme] {{\n'
        f'{decl_lines}\n'
        f'  color-scheme: {mode};\n'
        f'}}\n'
        f'</style>'
    )


def save_user_appearance(
    db: Session,
    user: User,
    prefs: AppearancePreferences,
) -> Dict[str, Any]:
    """Persist validated `prefs` onto `user.ui_preferences` and return resolved theme state."""
    user.ui_preferences = prefs.model_dump()
    db.commit()
    db.refresh(user)
    css_vars = resolve_theme_css_from_prefs(prefs)
    accent = prefs.accent_color
    contrast_color = css_vars["--accent-contrast"]
    return {
        "saved": True,
        "reset": False,
        "mode": PRESET_DEFINITIONS[prefs.preset]["mode"],
        "preferences": prefs.model_dump(),
        "css_vars": css_vars,
        "accent_contrast": contrast_color,
        "contrast_ratio": round(contrast_ratio(accent, contrast_color), 2),
    }


def reset_user_appearance(db: Session, user: User) -> Dict[str, Any]:
    """Clear `user.ui_preferences` back to system defaults."""
    user.ui_preferences = None
    db.commit()
    db.refresh(user)
    defaults = AppearancePreferences()
    css_vars = resolve_theme_css_from_prefs(defaults)
    return {
        "saved": True,
        "reset": True,
        "mode": None,
        "preferences": defaults.model_dump(),
        "css_vars": css_vars,
        "accent_contrast": css_vars["--accent-contrast"],
        "contrast_ratio": round(contrast_ratio(defaults.accent_color, css_vars["--accent-contrast"]), 2),
    }


def get_appearance_customizer_context(user: User) -> Dict[str, Any]:
    """Build full template & JSON bootstrap context for the interactive Appearance customizer."""
    prefs = parse_user_preferences(user)
    has_custom = has_saved_appearance_preferences(user)
    css_vars = resolve_theme_css_from_prefs(prefs)
    preset_payload = {
        key: {
            "mode": val["mode"],
            "label_en": val["label_en"],
            "label_fa": val["label_fa"],
            "desc_en": val["desc_en"],
            "desc_fa": val["desc_fa"],
            "canvas": val["canvas"],
            "surface": val["surface"],
            "elevated": val["elevated"],
            "muted": val["muted"],
            "hover": val["hover"],
            "sidebar_unified": val["sidebar_unified"],
            "sidebar_contrasted": val["sidebar_contrasted"],
            "border_subtle": val["border_subtle"],
            "border_strong": val["border_strong"],
            "text_primary": val["text_primary"],
            "text_secondary": val["text_secondary"],
            "text_muted": val["text_muted"],
        }
        for key, val in PRESET_DEFINITIONS.items()
    }
    return {
        "appearance_has_custom": has_custom,
        "appearance_prefs": prefs.model_dump(),
        "appearance_css_vars": css_vars,
        "appearance_presets": preset_payload,
        "appearance_accents": CURATED_ACCENTS,
        "appearance_radii": RADIUS_MAP,
        "appearance_densities": DENSITY_MAP,
        "appearance_contrast_ratio": round(
            contrast_ratio(prefs.accent_color, css_vars["--accent-contrast"]), 2
        ),
    }

import re
from typing import Any, Dict, Optional, Tuple

from markupsafe import Markup
from sqlalchemy.orm import Session

from app.models.user import User
from app.schemas.preferences import (
    HEX_COLOR_RE,
    AppearancePreferences,
    ColorMode,
    LayoutDensity,
    RadiusScale,
    ThemePreset,
)

_SAFE_CSS_KEY_RE = re.compile(r"^--[a-z0-9-]+$")
_SAFE_CSS_VAL_RE = re.compile(r"^[#a-zA-Z0-9(),.%\s-]+$")

# Temporary feature gate: keeps all Liquid Glass CSS/JS/preference code intact
# while preventing activation and forcing normal rendering even if previously enabled.
LIQUID_GLASS_TEMPORARILY_DISABLED = True

PRESET_DEFINITIONS: dict[ThemePreset, dict[str, Any]] = {
    "apple_dark": {
        "default_mode": "dark",
        "recommended_accent": "#3b82f6",
        "label_en": "Apple Minimal",
        "label_fa": "مینیمال اپل",
        "desc_en": "Porcelain neutral light or deep carbon zinc in dark mode",
        "desc_fa": "سفید مینیمال در روز و مشکی کربنی عمیق در شب",
        "light": {
            "canvas": "#f5f5f7",
            "surface": "#ffffff",
            "elevated": "#ebebef",
            "muted": "#efeff4",
            "hover": "#e4e4e7",
            "sidebar_unified": "#ffffff",
            "sidebar_contrasted": "#ececf0",
            "border_subtle": "#e4e4e7",
            "border_strong": "#d4d4d8",
            "text_primary": "#09090b",
            "text_secondary": "#3f3f46",
            "text_muted": "#71717a",
        },
        "dark": {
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
    },
    "midnight_slate": {
        "default_mode": "dark",
        "recommended_accent": "#38bdf8",
        "label_en": "Midnight Ocean",
        "label_fa": "اقیانوس نیمه‌شب",
        "desc_en": "Crisp coastal sky slate or deep midnight navy focus",
        "desc_fa": "آسمانی شفاف در روز و سرمه‌ای عمیق برای تمرکز شبانه",
        "light": {
            "canvas": "#f1f5f9",
            "surface": "#ffffff",
            "elevated": "#e2e8f0",
            "muted": "#eef2f7",
            "hover": "#dce4ef",
            "sidebar_unified": "#ffffff",
            "sidebar_contrasted": "#e6edf5",
            "border_subtle": "#dbe4ee",
            "border_strong": "#cbd5e1",
            "text_primary": "#0f172a",
            "text_secondary": "#334155",
            "text_muted": "#64748b",
        },
        "dark": {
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
    },
    "emerald_noir": {
        "default_mode": "dark",
        "recommended_accent": "#10b981",
        "label_en": "Emerald Forest",
        "label_fa": "جنگل زمردی",
        "desc_en": "Fresh mint botanical light or deep forest obsidian",
        "desc_fa": "نعنایی روشن و شاداب یا زغالی زمردی عمیق",
        "light": {
            "canvas": "#f0fdf9",
            "surface": "#ffffff",
            "elevated": "#dcfce7",
            "muted": "#e7f9f2",
            "hover": "#d1fae5",
            "sidebar_unified": "#ffffff",
            "sidebar_contrasted": "#e2f7ee",
            "border_subtle": "#cceee0",
            "border_strong": "#a7f3d0",
            "text_primary": "#062c22",
            "text_secondary": "#16503e",
            "text_muted": "#3f7a68",
        },
        "dark": {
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
    },
    "clean_light": {
        "default_mode": "light",
        "recommended_accent": "#6366f1",
        "label_en": "Clean Monochrome",
        "label_fa": "مینیمال کلاسیک",
        "desc_en": "Crisp snow white editorial clarity with cool graphite night",
        "desc_fa": "سفید شفاف کلاسیک در روز و گرافیت متعادل در شب",
        "light": {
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
        "dark": {
            "canvas": "#111317",
            "surface": "#181b20",
            "elevated": "#22262e",
            "muted": "#1d2027",
            "hover": "#2b303a",
            "sidebar_unified": "#181b20",
            "sidebar_contrasted": "#0d0f13",
            "border_subtle": "#292e37",
            "border_strong": "#3a414e",
            "text_primary": "#f3f4f6",
            "text_secondary": "#cbd5e1",
            "text_muted": "#9ca3af",
        },
    },
    "warm_paper": {
        "default_mode": "light",
        "recommended_accent": "#d97706",
        "label_en": "Warm Paper",
        "label_fa": "کاغذی و اسپرسو",
        "desc_en": "Soft ivory reading paper by day, warm sepia espresso by night",
        "desc_fa": "کاغذی ملایم برای مطالعه طولانی و اسپرسوی گرم در شب",
        "light": {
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
        "dark": {
            "canvas": "#14110f",
            "surface": "#1c1815",
            "elevated": "#27211d",
            "muted": "#211c18",
            "hover": "#312a24",
            "sidebar_unified": "#14110f",
            "sidebar_contrasted": "#0d0b09",
            "border_subtle": "#2e2722",
            "border_strong": "#443a32",
            "text_primary": "#faf5ef",
            "text_secondary": "#d6cdc2",
            "text_muted": "#a89f94",
        },
    },
    "royal_amethyst": {
        "default_mode": "dark",
        "recommended_accent": "#8b5cf6",
        "label_en": "Royal Amethyst",
        "label_fa": "یاقوت بنفش",
        "desc_en": "Soft lavender mist or deep velvet violet sanctuary",
        "desc_fa": "اسطوخودوس ملایم در روز و مخمل بنفش تیره در شب",
        "light": {
            "canvas": "#f7f5ff",
            "surface": "#ffffff",
            "elevated": "#ede9fe",
            "muted": "#f1eeff",
            "hover": "#e4ddfd",
            "sidebar_unified": "#ffffff",
            "sidebar_contrasted": "#efeafc",
            "border_subtle": "#e1daf9",
            "border_strong": "#c8baf5",
            "text_primary": "#1b1136",
            "text_secondary": "#42326e",
            "text_muted": "#72649a",
        },
        "dark": {
            "canvas": "#0c0816",
            "surface": "#140f24",
            "elevated": "#201836",
            "muted": "#19132b",
            "hover": "#2a2046",
            "sidebar_unified": "#0c0816",
            "sidebar_contrasted": "#07040e",
            "border_subtle": "#271e42",
            "border_strong": "#3a2d61",
            "text_primary": "#f5f3ff",
            "text_secondary": "#ddd6fe",
            "text_muted": "#a78bfa",
        },
    },
    "rose_blush": {
        "default_mode": "light",
        "recommended_accent": "#ec4899",
        "label_en": "Rose Quartz",
        "label_fa": "رز کوارتز",
        "desc_en": "Warm blossom blush by day or velvet bordeaux by night",
        "desc_fa": "صورتی ملایم شکوفه‌ای در روز و زرشکی مخملی در شب",
        "light": {
            "canvas": "#fff6f9",
            "surface": "#ffffff",
            "elevated": "#fce7f3",
            "muted": "#fdf0f6",
            "hover": "#f8d8ea",
            "sidebar_unified": "#ffffff",
            "sidebar_contrasted": "#fcebf3",
            "border_subtle": "#f5d7e6",
            "border_strong": "#eab9d2",
            "text_primary": "#331022",
            "text_secondary": "#642847",
            "text_muted": "#965877",
        },
        "dark": {
            "canvas": "#160910",
            "surface": "#210f19",
            "elevated": "#301725",
            "muted": "#27121e",
            "hover": "#3d1e30",
            "sidebar_unified": "#160910",
            "sidebar_contrasted": "#0e050a",
            "border_subtle": "#3b1b2d",
            "border_strong": "#552841",
            "text_primary": "#fdf2f8",
            "text_secondary": "#fbcfe8",
            "text_muted": "#d68ab2",
        },
    },
    "arctic_teal": {
        "default_mode": "dark",
        "recommended_accent": "#06b6d4",
        "label_en": "Arctic Aurora",
        "label_fa": "شفق قطبی",
        "desc_en": "Glacier cyan ice or abyssal teal horizon",
        "desc_fa": "یخی شفاف در روز و فیروزه‌ای قطبی در شب",
        "light": {
            "canvas": "#f0fdfa",
            "surface": "#ffffff",
            "elevated": "#cffafe",
            "muted": "#e6faf8",
            "hover": "#bceff5",
            "sidebar_unified": "#ffffff",
            "sidebar_contrasted": "#e2f7f7",
            "border_subtle": "#c8ecef",
            "border_strong": "#9be0e8",
            "text_primary": "#082930",
            "text_secondary": "#154f59",
            "text_muted": "#427b85",
        },
        "dark": {
            "canvas": "#041014",
            "surface": "#091c22",
            "elevated": "#102a33",
            "muted": "#0c2229",
            "hover": "#163844",
            "sidebar_unified": "#041014",
            "sidebar_contrasted": "#02090c",
            "border_subtle": "#153640",
            "border_strong": "#204f5e",
            "text_primary": "#ecfeff",
            "text_secondary": "#a5f3fc",
            "text_muted": "#67c8d6",
        },
    },
    "copper_dusk": {
        "default_mode": "dark",
        "recommended_accent": "#f97316",
        "label_en": "Copper Sunset",
        "label_fa": "غروب مسی",
        "desc_en": "Warm terracotta sandstone or volcanic embers at dusk",
        "desc_fa": "ماسه مسی گرم در روز و کهربای آتشفشانی در شب",
        "light": {
            "canvas": "#fff7f2",
            "surface": "#ffffff",
            "elevated": "#ffedd5",
            "muted": "#fef1e6",
            "hover": "#fedec0",
            "sidebar_unified": "#ffffff",
            "sidebar_contrasted": "#fbece0",
            "border_subtle": "#f5dbc7",
            "border_strong": "#ebc09f",
            "text_primary": "#2e160a",
            "text_secondary": "#5c311c",
            "text_muted": "#8e5f47",
        },
        "dark": {
            "canvas": "#140b07",
            "surface": "#1f120c",
            "elevated": "#2d1b12",
            "muted": "#25160f",
            "hover": "#3b2318",
            "sidebar_unified": "#140b07",
            "sidebar_contrasted": "#0c0604",
            "border_subtle": "#3a2216",
            "border_strong": "#543221",
            "text_primary": "#fff7ed",
            "text_secondary": "#fed7aa",
            "text_muted": "#d4986d",
        },
    },
    "nordic_sage": {
        "default_mode": "light",
        "recommended_accent": "#65a30d",
        "label_en": "Nordic Olive",
        "label_fa": "زیتونی اسکاندیناوی",
        "desc_en": "Organic oat linen or calm botanical moss obsidian",
        "desc_fa": "کتان کرم گیاهی در روز و خزه زیتونی تیره در شب",
        "light": {
            "canvas": "#f6f7f2",
            "surface": "#fcfdf9",
            "elevated": "#eaede1",
            "muted": "#eff2e8",
            "hover": "#dfe4d3",
            "sidebar_unified": "#fcfdf9",
            "sidebar_contrasted": "#ecefe3",
            "border_subtle": "#dce1cf",
            "border_strong": "#c4ccb3",
            "text_primary": "#1a2013",
            "text_secondary": "#3e4830",
            "text_muted": "#687356",
        },
        "dark": {
            "canvas": "#0c1009",
            "surface": "#141a10",
            "elevated": "#1f2719",
            "muted": "#192014",
            "hover": "#283220",
            "sidebar_unified": "#0c1009",
            "sidebar_contrasted": "#070a05",
            "border_subtle": "#26301e",
            "border_strong": "#38472d",
            "text_primary": "#f7fee7",
            "text_secondary": "#d9f99d",
            "text_muted": "#9cb874",
        },
    },
    "crimson_velvet": {
        "default_mode": "dark",
        "recommended_accent": "#ef4444",
        "label_en": "Crimson Velvet",
        "label_fa": "مخمل یاقوتی",
        "desc_en": "Crisp porcelain blush or deep obsidian ruby contrast",
        "desc_fa": "سفید یاقوتی در روز و مخمل زغالی با درخشش سرخ در شب",
        "light": {
            "canvas": "#fff8f8",
            "surface": "#ffffff",
            "elevated": "#fee2e2",
            "muted": "#fef2f2",
            "hover": "#fecaca",
            "sidebar_unified": "#ffffff",
            "sidebar_contrasted": "#fdecec",
            "border_subtle": "#f8dada",
            "border_strong": "#efbdbd",
            "text_primary": "#2b0c10",
            "text_secondary": "#5c2128",
            "text_muted": "#8f5158",
        },
        "dark": {
            "canvas": "#130709",
            "surface": "#1d0c0f",
            "elevated": "#2c1317",
            "muted": "#240f13",
            "hover": "#39181e",
            "sidebar_unified": "#130709",
            "sidebar_contrasted": "#0b0405",
            "border_subtle": "#38181d",
            "border_strong": "#54252d",
            "text_primary": "#fef2f2",
            "text_secondary": "#fecaca",
            "text_muted": "#d6858c",
        },
    },
    "golden_dune": {
        "default_mode": "light",
        "recommended_accent": "#eab308",
        "label_en": "Golden Ochre",
        "label_fa": "شن‌های طلایی",
        "desc_en": "Sunlit limestone parchment or midnight bronze obsidian",
        "desc_fa": "کرمی آفتابی و طلایی در روز و برنز تیره در شب",
        "light": {
            "canvas": "#fcfaf2",
            "surface": "#ffffff",
            "elevated": "#fef3c7",
            "muted": "#fbf6e2",
            "hover": "#fde68a",
            "sidebar_unified": "#ffffff",
            "sidebar_contrasted": "#f7f1d9",
            "border_subtle": "#ece3c0",
            "border_strong": "#dcd09c",
            "text_primary": "#261f08",
            "text_secondary": "#524418",
            "text_muted": "#827240",
        },
        "dark": {
            "canvas": "#120f06",
            "surface": "#1b1709",
            "elevated": "#29230e",
            "muted": "#221d0b",
            "hover": "#362e13",
            "sidebar_unified": "#120f06",
            "sidebar_contrasted": "#0a0803",
            "border_subtle": "#332c12",
            "border_strong": "#4d421d",
            "text_primary": "#fefce8",
            "text_secondary": "#fef08a",
            "text_muted": "#c2b164",
        },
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
    {"hex": "#38bdf8", "name_en": "Sky", "name_fa": "آبی آسمانی"},
    {"hex": "#6366f1", "name_en": "Indigo", "name_fa": "نیلی"},
    {"hex": "#8b5cf6", "name_en": "Violet", "name_fa": "بنفش"},
    {"hex": "#06b6d4", "name_en": "Cyan", "name_fa": "فیروزه‌ای"},
    {"hex": "#10b981", "name_en": "Emerald", "name_fa": "زمردی"},
    {"hex": "#65a30d", "name_en": "Olive", "name_fa": "زیتونی"},
    {"hex": "#f59e0b", "name_en": "Amber", "name_fa": "کهربایی"},
    {"hex": "#facc15", "name_en": "Gold", "name_fa": "طلایی"},
    {"hex": "#f97316", "name_en": "Copper", "name_fa": "مسی"},
    {"hex": "#ef4444", "name_en": "Crimson", "name_fa": "قرمز یاقوتی"},
    {"hex": "#ec4899", "name_en": "Rose", "name_fa": "سرخابی"},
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


def get_effective_mode(prefs: AppearancePreferences) -> ColorMode:
    """Resolve active color mode ('light' or 'dark') from explicit preference or preset default."""
    if prefs.mode in ("light", "dark"):
        return prefs.mode
    return str(PRESET_DEFINITIONS[prefs.preset]["default_mode"])  # type: ignore[return-value]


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
    """Return 'light' or 'dark' when user saved a custom appearance, or None if using default."""
    if not has_saved_appearance_preferences(user):
        return None
    prefs = parse_user_preferences(user)
    return get_effective_mode(prefs)


def get_user_liquid_glass(user: Optional[User]) -> bool:
    """Return True when user enabled the Glisse-inspired Liquid Glass material."""
    if LIQUID_GLASS_TEMPORARILY_DISABLED:
        return False
    if not has_saved_appearance_preferences(user):
        return False
    return bool(parse_user_preferences(user).liquid_glass)


def resolve_theme_css_from_prefs(
    prefs: AppearancePreferences,
    *,
    mode_override: Optional[ColorMode] = None,
) -> Dict[str, str]:
    """Resolve validated `AppearancePreferences` into sanitized CSS custom properties."""
    preset_def = PRESET_DEFINITIONS[prefs.preset]
    mode: ColorMode = mode_override if mode_override in ("light", "dark") else get_effective_mode(prefs)
    p = preset_def[mode]
    is_dark = mode == "dark"

    accent = prefs.accent_color if HEX_COLOR_RE.fullmatch(prefs.accent_color) else "#3b82f6"
    ar, ag, ab = _hex_to_rgb(accent)
    accent_contrast = compute_accent_contrast(accent)
    accent_hover = mix_hex_colors(accent, "#ffffff" if is_dark else "#000000", 0.14)
    accent_soft = f"rgba({ar}, {ag}, {ab}, {0.16 if is_dark else 0.12})"
    accent_ring = f"rgba({ar}, {ag}, {ab}, {0.32 if is_dark else 0.24})"

    if prefs.sidebar_style == "contrasted":
        sidebar_bg = p["sidebar_contrasted"]
    elif prefs.sidebar_style == "tinted":
        sidebar_bg = mix_hex_colors(p["surface"], accent, 0.11 if is_dark else 0.08)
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
        "--lg-transparency": "0.58" if is_dark else "0.66",
        "--lg-blur": "22px" if is_dark else "20px",
        "--lg-saturate": "1.72" if is_dark else "1.85",
        "--lg-contrast": "1.06" if is_dark else "1.04",
        "--lg-brightness": "1.06" if is_dark else "1.03",
        "--lg-fill": accent,
        "--lg-on": "#30d158" if is_dark else "#34c759",
        "--lg-foreground": p["text_primary"],
        "--lg-glass": "rgba(26, 29, 38, 0.62)" if is_dark else "rgba(255, 255, 255, 0.66)",
        "--lg-glass-tinted": f"rgba({ar}, {ag}, {ab}, {0.22 if is_dark else 0.14})",
        "--lg-glass-clear": "rgba(255, 255, 255, 0.10)" if is_dark else "rgba(255, 255, 255, 0.24)",
        "--lg-rim-light": "rgba(255, 255, 255, 0.22)" if is_dark else "rgba(255, 255, 255, 0.88)",
        "--lg-rim-inner": "rgba(255, 255, 255, 0.05)" if is_dark else "rgba(15, 23, 42, 0.06)",
        "--lg-edge": "rgba(255, 255, 255, 0.15)" if is_dark else "rgba(255, 255, 255, 0.65)",
        "--lg-rim-shine": "0.45" if is_dark else "0.65",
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
    Emits coordinated light AND dark scopes for the user's chosen design template so
    navbar Dark/Light switching keeps the template without falling back to the base theme.
    """
    has_custom = has_saved_appearance_preferences(user)
    prefs = parse_user_preferences(user)
    if not has_custom:
        css_vars = resolve_theme_css_from_prefs(prefs)
        default_accent_vars = {
            "--accent": "#4f46e5",
            "--accent-hover": "#4338ca",
            "--accent-soft": "rgba(79, 70, 229, 0.12)",
            "--accent-contrast": "#ffffff",
            "--accent-ring": "rgba(79, 70, 229, 0.24)",
        }
        lines = [f"  {k}: {v};" for k, v in default_accent_vars.items()]
        for k, v in css_vars.items():
            if k.startswith(("--radius-", "--density-")):
                lines.append(f"  {k}: {v};")
        default_lines = "\n".join(lines)
        return Markup(f'<style id="user-theme-vars">\n:root {{\n{default_lines}\n}}\n</style>')

    active_mode = get_effective_mode(prefs)
    active_vars = resolve_theme_css_from_prefs(prefs, mode_override=active_mode)
    light_vars = resolve_theme_css_from_prefs(prefs, mode_override="light")
    dark_vars = resolve_theme_css_from_prefs(prefs, mode_override="dark")

    root_lines = "\n".join(f"  {k}: {v};" for k, v in active_vars.items())
    light_lines = "\n".join(f"  {k}: {v};" for k, v in light_vars.items())
    dark_lines = "\n".join(f"  {k}: {v};" for k, v in dark_vars.items())

    return Markup(
        f'<style id="user-theme-vars">\n'
        f':root {{\n'
        f'{root_lines}\n'
        f'  color-scheme: {active_mode};\n'
        f'}}\n'
        f'html[data-vt-locked-theme][data-theme="light"] {{\n'
        f'{light_lines}\n'
        f'  color-scheme: light;\n'
        f'}}\n'
        f'html[data-vt-locked-theme][data-theme="dark"] {{\n'
        f'{dark_lines}\n'
        f'  color-scheme: dark;\n'
        f'}}\n'
        f'</style>'
    )


def save_user_appearance(
    db: Session,
    user: User,
    prefs: AppearancePreferences,
) -> Dict[str, Any]:
    """Persist validated `prefs` onto `user.ui_preferences` and return resolved theme state."""
    effective_mode = get_effective_mode(prefs)
    stored = AppearancePreferences(
        preset=prefs.preset,
        mode=effective_mode,
        accent_color=prefs.accent_color,
        sidebar_style=prefs.sidebar_style,
        radius=prefs.radius,
        density=prefs.density,
        liquid_glass=(
            False
            if LIQUID_GLASS_TEMPORARILY_DISABLED
            else bool(prefs.liquid_glass)
        ),
    )
    user.ui_preferences = stored.model_dump()
    db.commit()
    db.refresh(user)
    css_vars = resolve_theme_css_from_prefs(stored, mode_override=effective_mode)
    accent = stored.accent_color
    contrast_color = css_vars["--accent-contrast"]
    return {
        "saved": True,
        "reset": False,
        "mode": effective_mode,
        "preferences": stored.model_dump(),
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
        "preferences": {**defaults.model_dump(), "mode": get_effective_mode(defaults)},
        "css_vars": css_vars,
        "accent_contrast": css_vars["--accent-contrast"],
        "contrast_ratio": round(contrast_ratio(defaults.accent_color, css_vars["--accent-contrast"]), 2),
    }


def get_appearance_customizer_context(user: User) -> Dict[str, Any]:
    """Build full template & JSON bootstrap context for the interactive Appearance customizer."""
    prefs = parse_user_preferences(user)
    has_custom = has_saved_appearance_preferences(user)
    effective_mode = get_effective_mode(prefs)
    css_vars = resolve_theme_css_from_prefs(prefs, mode_override=effective_mode)
    prefs_dict = prefs.model_dump()
    prefs_dict["mode"] = effective_mode
    if LIQUID_GLASS_TEMPORARILY_DISABLED:
        prefs_dict["liquid_glass"] = False

    preset_payload = {
        key: {
            "default_mode": val["default_mode"],
            "recommended_accent": val["recommended_accent"],
            "label_en": val["label_en"],
            "label_fa": val["label_fa"],
            "desc_en": val["desc_en"],
            "desc_fa": val["desc_fa"],
            "light": dict(val["light"]),
            "dark": dict(val["dark"]),
        }
        for key, val in PRESET_DEFINITIONS.items()
    }
    return {
        "appearance_has_custom": has_custom,
        "appearance_mode": effective_mode,
        "appearance_prefs": prefs_dict,
        "liquid_glass_available": not LIQUID_GLASS_TEMPORARILY_DISABLED,
        "appearance_css_vars": css_vars,
        "appearance_presets": preset_payload,
        "appearance_accents": CURATED_ACCENTS,
        "appearance_radii": RADIUS_MAP,
        "appearance_densities": DENSITY_MAP,
        "appearance_contrast_ratio": round(
            contrast_ratio(prefs.accent_color, css_vars["--accent-contrast"]), 2
        ),
    }

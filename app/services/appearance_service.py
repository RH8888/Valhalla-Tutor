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

# Feature gate: Liquid Glass (Glisse optical engine) is enabled as an opt-in user material.
LIQUID_GLASS_TEMPORARILY_DISABLED = False

# Safe migration map from retired preset IDs to preserved defaults (preserving user mode when set).
RETIRED_PRESET_FALLBACK_MAP: dict[str, tuple[ThemePreset, ColorMode]] = {
    "emerald_noir": ("apple_dark", "dark"),
    "royal_amethyst": ("apple_dark", "dark"),
    "arctic_teal": ("apple_dark", "dark"),
    "copper_dusk": ("apple_dark", "dark"),
    "crimson_velvet": ("apple_dark", "dark"),
    "rose_blush": ("clean_light", "light"),
    "nordic_sage": ("clean_light", "light"),
    "golden_dune": ("warm_paper", "light"),
}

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
            "text_muted": "#52525b",
            "accent": "#2563eb",
            "accent_text": "#1d4ed8",
            "success": "#15803d",
            "warning": "#a16207",
            "danger": "#b91c1c",
            "info": "#0369a1",
            "chart": ["#2563eb", "#0f766e", "#7c3aed", "#b45309", "#be123c", "#475569"],
            "triage_bg": "#111114",
            "triage_surface": "#18181b",
            "triage_border": "rgba(250, 250, 250, 0.12)",
            "triage_ink": "#fafafa",
            "triage_muted": "#a1a1aa",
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
            "text_muted": "#8e8e98",
            "accent": "#3b82f6",
            "accent_text": "#60a5fa",
            "success": "#34d399",
            "warning": "#fbbf24",
            "danger": "#fb7185",
            "info": "#38bdf8",
            "chart": ["#60a5fa", "#34d399", "#a78bfa", "#fbbf24", "#fb7185", "#94a3b8"],
            "triage_bg": "#111114",
            "triage_surface": "#18181b",
            "triage_border": "rgba(250, 250, 250, 0.10)",
            "triage_ink": "#fafafa",
            "triage_muted": "#a1a1aa",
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
            "text_muted": "#475569",
            "accent": "#0284c7",
            "accent_text": "#0369a1",
            "success": "#0f766e",
            "warning": "#a16207",
            "danger": "#be123c",
            "info": "#0369a1",
            "chart": ["#0284c7", "#0f766e", "#4f46e5", "#d97706", "#e11d48", "#475569"],
            "triage_bg": "#0f172a",
            "triage_surface": "#1e293b",
            "triage_border": "rgba(248, 250, 252, 0.12)",
            "triage_ink": "#f8fafc",
            "triage_muted": "#94a3b8",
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
            "accent": "#38bdf8",
            "accent_text": "#7dd3fc",
            "success": "#34d399",
            "warning": "#fbbf24",
            "danger": "#fb7185",
            "info": "#38bdf8",
            "chart": ["#38bdf8", "#34d399", "#818cf8", "#fbbf24", "#fb7185", "#94a3b8"],
            "triage_bg": "#0f172a",
            "triage_surface": "#182338",
            "triage_border": "rgba(148, 163, 184, 0.16)",
            "triage_ink": "#f8fafc",
            "triage_muted": "#94a3b8",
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
            "text_muted": "#475569",
            "accent": "#4f46e5",
            "accent_text": "#4338ca",
            "success": "#047857",
            "warning": "#a16207",
            "danger": "#b91c1c",
            "info": "#1d4ed8",
            "chart": ["#4f46e5", "#0f766e", "#0284c7", "#d97706", "#be123c", "#475569"],
            "triage_bg": "#131822",
            "triage_surface": "#1c2434",
            "triage_border": "rgba(248, 250, 252, 0.12)",
            "triage_ink": "#f8fafc",
            "triage_muted": "#94a3b8",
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
            "accent": "#818cf8",
            "accent_text": "#a5b4fc",
            "success": "#34d399",
            "warning": "#fbbf24",
            "danger": "#fb7185",
            "info": "#60a5fa",
            "chart": ["#818cf8", "#34d399", "#38bdf8", "#fbbf24", "#fb7185", "#9ca3af"],
            "triage_bg": "#181b20",
            "triage_surface": "#22262e",
            "triage_border": "rgba(243, 244, 246, 0.11)",
            "triage_ink": "#f3f4f6",
            "triage_muted": "#9ca3af",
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
            "text_muted": "#57534e",
            "accent": "#b45309",
            "accent_text": "#92400e",
            "success": "#166534",
            "warning": "#9a3412",
            "danger": "#9f1239",
            "info": "#1e4b6e",
            "chart": ["#b45309", "#1e4b6e", "#2d6a4f", "#7c2d12", "#6d28d9", "#57534e"],
            "triage_bg": "#1c1917",
            "triage_surface": "#292524",
            "triage_border": "rgba(250, 245, 239, 0.12)",
            "triage_ink": "#faf5ef",
            "triage_muted": "#a8a29e",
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
            "accent": "#d97706",
            "accent_text": "#fbbf24",
            "success": "#6ee7b7",
            "warning": "#fcd34d",
            "danger": "#fda4af",
            "info": "#93c5fd",
            "chart": ["#f59e0b", "#6ee7b7", "#93c5fd", "#fdba74", "#fda4af", "#c4b5a6"],
            "triage_bg": "#1c1815",
            "triage_surface": "#27211d",
            "triage_border": "rgba(250, 245, 239, 0.12)",
            "triage_ink": "#faf5ef",
            "triage_muted": "#a89f94",
        },
    },
    "pure_bw": {
        "default_mode": "dark",
        "recommended_accent": "#ffffff",
        "label_en": "Pure Black & White",
        "label_fa": "سیاه و سفید خالص",
        "desc_en": "Geist-inspired OLED black and pure white with razor contrast",
        "desc_fa": "سیاه خالص OLED و سفید مطلق با کنتراست حداکثری",
        "light": {
            "canvas": "#ffffff",
            "surface": "#ffffff",
            "elevated": "#f5f5f5",
            "muted": "#ededed",
            "hover": "#e5e5e5",
            "sidebar_unified": "#ffffff",
            "sidebar_contrasted": "#f7f7f7",
            "border_subtle": "#e5e5e5",
            "border_strong": "#a3a3a3",
            "text_primary": "#000000",
            "text_secondary": "#3f3f46",
            "text_muted": "#52525b",
            "accent": "#000000",
            "accent_text": "#000000",
            "success": "#15803d",
            "warning": "#a16207",
            "danger": "#b91c1c",
            "info": "#1d4ed8",
            "chart": ["#000000", "#52525b", "#71717a", "#27272a", "#a1a1aa", "#3f3f46"],
            "triage_bg": "#000000",
            "triage_surface": "#171717",
            "triage_border": "rgba(255, 255, 255, 0.16)",
            "triage_ink": "#ffffff",
            "triage_muted": "#a1a1aa",
        },
        "dark": {
            "canvas": "#000000",
            "surface": "#0a0a0a",
            "elevated": "#171717",
            "muted": "#141414",
            "hover": "#262626",
            "sidebar_unified": "#000000",
            "sidebar_contrasted": "#0c0c0c",
            "border_subtle": "#262626",
            "border_strong": "#404040",
            "text_primary": "#ffffff",
            "text_secondary": "#d4d4d8",
            "text_muted": "#a1a1aa",
            "accent": "#ffffff",
            "accent_text": "#ffffff",
            "success": "#4ade80",
            "warning": "#facc15",
            "danger": "#f87171",
            "info": "#60a5fa",
            "chart": ["#ffffff", "#a1a1aa", "#d4d4d8", "#71717a", "#e4e4e7", "#52525b"],
            "triage_bg": "#0a0a0a",
            "triage_surface": "#171717",
            "triage_border": "rgba(255, 255, 255, 0.14)",
            "triage_ink": "#ffffff",
            "triage_muted": "#a1a1aa",
        },
    },
    "nord_frost": {
        "default_mode": "dark",
        "recommended_accent": "#88c0d0",
        "label_en": "Nord Frost",
        "label_fa": "یخ‌زده نورد",
        "desc_en": "Cool arctic blues, snow storm neutrals, and understated calm",
        "desc_fa": "آبی قطبی خنک و خاکستری برفی الهام‌گرفته از پالت Nord",
        "light": {
            "canvas": "#eceff4",
            "surface": "#f8fafc",
            "elevated": "#e5e9f0",
            "muted": "#e2e7f0",
            "hover": "#d8dee9",
            "sidebar_unified": "#f8fafc",
            "sidebar_contrasted": "#e5e9f0",
            "border_subtle": "#d8dee9",
            "border_strong": "#b8c3d4",
            "text_primary": "#2e3440",
            "text_secondary": "#3b4252",
            "text_muted": "#4c566a",
            "accent": "#4c7099",
            "accent_text": "#3b5d85",
            "success": "#3d6e47",
            "warning": "#8f5c10",
            "danger": "#a63a46",
            "info": "#3e6b89",
            "chart": ["#5e81ac", "#4c8a8a", "#81a1c1", "#6c8f59", "#c06c55", "#8f6587"],
            "triage_bg": "#2e3440",
            "triage_surface": "#3b4252",
            "triage_border": "rgba(236, 239, 244, 0.14)",
            "triage_ink": "#eceff4",
            "triage_muted": "#b8c3d4",
        },
        "dark": {
            "canvas": "#2e3440",
            "surface": "#353c4a",
            "elevated": "#3b4252",
            "muted": "#384050",
            "hover": "#434c5e",
            "sidebar_unified": "#2e3440",
            "sidebar_contrasted": "#272c36",
            "border_subtle": "#434c5e",
            "border_strong": "#566178",
            "text_primary": "#eceff4",
            "text_secondary": "#d8dee9",
            "text_muted": "#aeb7c8",
            "accent": "#88c0d0",
            "accent_text": "#88c0d0",
            "success": "#a3be8c",
            "warning": "#ebcb8b",
            "danger": "#e07a84",
            "info": "#81a1c1",
            "chart": ["#88c0d0", "#81a1c1", "#8fbcbb", "#a3be8c", "#ebcb8b", "#b48ead"],
            "triage_bg": "#272c36",
            "triage_surface": "#353c4a",
            "triage_border": "rgba(236, 239, 244, 0.12)",
            "triage_ink": "#eceff4",
            "triage_muted": "#aeb7c8",
        },
    },
    "catppuccin": {
        "default_mode": "dark",
        "recommended_accent": "#cba6f7",
        "label_en": "Catppuccin",
        "label_fa": "کتپوچین",
        "desc_en": "Soothing Latte and Mocha pastels with lavender harmony",
        "desc_fa": "پاستل‌های لطیف Latte و Mocha با هارمونی اسطوخودوس",
        "light": {
            "canvas": "#eff1f5",
            "surface": "#ffffff",
            "elevated": "#e6e9ef",
            "muted": "#e9ecf2",
            "hover": "#dce0e8",
            "sidebar_unified": "#ffffff",
            "sidebar_contrasted": "#e6e9ef",
            "border_subtle": "#dce0e8",
            "border_strong": "#bcc0cc",
            "text_primary": "#3b3e54",
            "text_secondary": "#4c4f69",
            "text_muted": "#5c5f77",
            "accent": "#7c3aed",
            "accent_text": "#6d28d9",
            "success": "#2d7d26",
            "warning": "#9f5807",
            "danger": "#c21536",
            "info": "#1e66f5",
            "chart": ["#8839ef", "#1e66f5", "#179299", "#d63384", "#40a02b", "#df8e1d"],
            "triage_bg": "#1e1e2e",
            "triage_surface": "#313244",
            "triage_border": "rgba(205, 214, 244, 0.14)",
            "triage_ink": "#cdd6f4",
            "triage_muted": "#a6adc8",
        },
        "dark": {
            "canvas": "#1e1e2e",
            "surface": "#252538",
            "elevated": "#313244",
            "muted": "#2a2b3d",
            "hover": "#3b3d52",
            "sidebar_unified": "#181825",
            "sidebar_contrasted": "#11111b",
            "border_subtle": "#313244",
            "border_strong": "#45475a",
            "text_primary": "#cdd6f4",
            "text_secondary": "#bac2de",
            "text_muted": "#9399b2",
            "accent": "#cba6f7",
            "accent_text": "#cba6f7",
            "success": "#a6e3a1",
            "warning": "#f9e2af",
            "danger": "#f38ba8",
            "info": "#89b4fa",
            "chart": ["#cba6f7", "#89b4fa", "#94e2d5", "#f5c2e7", "#a6e3a1", "#fab387"],
            "triage_bg": "#181825",
            "triage_surface": "#252538",
            "triage_border": "rgba(205, 214, 244, 0.12)",
            "triage_ink": "#cdd6f4",
            "triage_muted": "#9399b2",
        },
    },
    "rose_pine": {
        "default_mode": "dark",
        "recommended_accent": "#ebbcba",
        "label_en": "Rosé Pine",
        "label_fa": "رز پاین",
        "desc_en": "Muted rose, plum, gold, and pine across Dawn and Main",
        "desc_fa": "رز ملایم، آلو، طلایی و کاج در دو حالت سپیده‌دم و شب",
        "light": {
            "canvas": "#faf4ed",
            "surface": "#fffaf3",
            "elevated": "#f2e9e1",
            "muted": "#f4ede6",
            "hover": "#eae0d6",
            "sidebar_unified": "#fffaf3",
            "sidebar_contrasted": "#f2e9e1",
            "border_subtle": "#e5dcd3",
            "border_strong": "#cecacd",
            "text_primary": "#433f5e",
            "text_secondary": "#575279",
            "text_muted": "#6e6a86",
            "accent": "#9e4d63",
            "accent_text": "#9e4d63",
            "success": "#286983",
            "warning": "#9c5f12",
            "danger": "#a63d5a",
            "info": "#376f7a",
            "chart": ["#b4637a", "#907aa9", "#286983", "#c46b67", "#c47d1d", "#56949f"],
            "triage_bg": "#191724",
            "triage_surface": "#26233a",
            "triage_border": "rgba(224, 222, 244, 0.14)",
            "triage_ink": "#e0def4",
            "triage_muted": "#908caa",
        },
        "dark": {
            "canvas": "#191724",
            "surface": "#1f1d2e",
            "elevated": "#26233a",
            "muted": "#232034",
            "hover": "#2e2a45",
            "sidebar_unified": "#191724",
            "sidebar_contrasted": "#13111c",
            "border_subtle": "#2e2a45",
            "border_strong": "#443f61",
            "text_primary": "#e0def4",
            "text_secondary": "#b8b4d1",
            "text_muted": "#908caa",
            "accent": "#ebbcba",
            "accent_text": "#ebbcba",
            "success": "#9ccfd8",
            "warning": "#f6c177",
            "danger": "#eb6f92",
            "info": "#c4a7e7",
            "chart": ["#ebbcba", "#c4a7e7", "#9ccfd8", "#f6c177", "#31748f", "#eb6f92"],
            "triage_bg": "#13111c",
            "triage_surface": "#1f1d2e",
            "triage_border": "rgba(224, 222, 244, 0.12)",
            "triage_ink": "#e0def4",
            "triage_muted": "#908caa",
        },
    },
    "forest_sage": {
        "default_mode": "dark",
        "recommended_accent": "#7bae7f",
        "label_en": "Forest Sage",
        "label_fa": "مریم‌گلی جنگلی",
        "desc_en": "Natural forest pine, botanical sage, and warm ivory paper",
        "desc_fa": "سبز جنگلی و مریم‌گلی طبیعی همراه با عاجی گرم",
        "light": {
            "canvas": "#f5f5e9",
            "surface": "#fcfcf6",
            "elevated": "#eaeed9",
            "muted": "#edf0e0",
            "hover": "#dfe6cd",
            "sidebar_unified": "#fcfcf6",
            "sidebar_contrasted": "#eaeed9",
            "border_subtle": "#d6dec8",
            "border_strong": "#b4c3a4",
            "text_primary": "#142d24",
            "text_secondary": "#284b3c",
            "text_muted": "#476557",
            "accent": "#285943",
            "accent_text": "#224e3a",
            "success": "#236342",
            "warning": "#946110",
            "danger": "#b33240",
            "info": "#245d73",
            "chart": ["#285943", "#4c8462", "#7bae7f", "#946110", "#2f6b7a", "#607d57"],
            "triage_bg": "#142d24",
            "triage_surface": "#1f4235",
            "triage_border": "rgba(245, 245, 233, 0.14)",
            "triage_ink": "#f5f5e9",
            "triage_muted": "#a7c4ad",
        },
        "dark": {
            "canvas": "#142d24",
            "surface": "#1a382d",
            "elevated": "#23493b",
            "muted": "#1e4033",
            "hover": "#285943",
            "sidebar_unified": "#142d24",
            "sidebar_contrasted": "#0f231b",
            "border_subtle": "#285241",
            "border_strong": "#3b6e59",
            "text_primary": "#f5f5e9",
            "text_secondary": "#cadaba",
            "text_muted": "#9bb89e",
            "accent": "#7bae7f",
            "accent_text": "#98cc9c",
            "success": "#86d496",
            "warning": "#e6c373",
            "danger": "#f08a8a",
            "info": "#85c7d4",
            "chart": ["#7bae7f", "#cadaba", "#589674", "#e6c373", "#85c7d4", "#a7c99b"],
            "triage_bg": "#0f231b",
            "triage_surface": "#1a382d",
            "triage_border": "rgba(245, 245, 233, 0.12)",
            "triage_ink": "#f5f5e9",
            "triage_muted": "#9bb89e",
        },
    },
    "obsidian_gold": {
        "default_mode": "dark",
        "recommended_accent": "#d4af37",
        "label_en": "Obsidian Gold",
        "label_fa": "ابسیدین طلایی",
        "desc_en": "Restrained luxury charcoal with refined champagne gold",
        "desc_fa": "زغالی مجلل و آرام همراه با جزئیات طلایی شامپاینی",
        "light": {
            "canvas": "#f7f2e8",
            "surface": "#fdfaf4",
            "elevated": "#eee6d6",
            "muted": "#f1eadc",
            "hover": "#e6dcc8",
            "sidebar_unified": "#fdfaf4",
            "sidebar_contrasted": "#eee6d6",
            "border_subtle": "#dfd5c2",
            "border_strong": "#c2b49b",
            "text_primary": "#181614",
            "text_secondary": "#3f3a34",
            "text_muted": "#5f584e",
            "accent": "#8c650b",
            "accent_text": "#7d5908",
            "success": "#256947",
            "warning": "#9a5b0c",
            "danger": "#ad2c39",
            "info": "#255880",
            "chart": ["#9a7010", "#b8902c", "#5c5346", "#256947", "#255880", "#8f4d36"],
            "triage_bg": "#101010",
            "triage_surface": "#242220",
            "triage_border": "rgba(247, 242, 232, 0.14)",
            "triage_ink": "#f7f2e8",
            "triage_muted": "#b4a998",
        },
        "dark": {
            "canvas": "#101010",
            "surface": "#191816",
            "elevated": "#242220",
            "muted": "#1f1d1b",
            "hover": "#2e2b27",
            "sidebar_unified": "#101010",
            "sidebar_contrasted": "#0a0a09",
            "border_subtle": "#2c2925",
            "border_strong": "#454039",
            "text_primary": "#f7f2e8",
            "text_secondary": "#d9d0c1",
            "text_muted": "#a69d8e",
            "accent": "#d4af37",
            "accent_text": "#e8cf91",
            "success": "#6cc98d",
            "warning": "#e8cf91",
            "danger": "#f07c7c",
            "info": "#7db3e0",
            "chart": ["#d4af37", "#e8cf91", "#a89878", "#6cc98d", "#7db3e0", "#d48b6a"],
            "triage_bg": "#0a0a09",
            "triage_surface": "#191816",
            "triage_border": "rgba(212, 175, 55, 0.20)",
            "triage_ink": "#f7f2e8",
            "triage_muted": "#a69d8e",
        },
    },
    "sunset_coral": {
        "default_mode": "dark",
        "recommended_accent": "#e76f51",
        "label_en": "Sunset Coral",
        "label_fa": "مرجانی غروب",
        "desc_en": "Warm coral and amber balanced with deep coastal teal",
        "desc_fa": "مرجانی و کهربایی گرم در تعادل با آبی‌سبز عمیق",
        "light": {
            "canvas": "#fdf7f2",
            "surface": "#ffffff",
            "elevated": "#f5eae0",
            "muted": "#f7eee6",
            "hover": "#eddcd0",
            "sidebar_unified": "#ffffff",
            "sidebar_contrasted": "#f5eae0",
            "border_subtle": "#e8d8ca",
            "border_strong": "#cfb8a5",
            "text_primary": "#1f353f",
            "text_secondary": "#2f4e5c",
            "text_muted": "#4d6773",
            "accent": "#b84329",
            "accent_text": "#a63b23",
            "success": "#1c7a6f",
            "warning": "#995c0f",
            "danger": "#b82e3c",
            "info": "#264653",
            "chart": ["#b84329", "#2a9d8f", "#264653", "#c97428", "#a87e18", "#7a516c"],
            "triage_bg": "#152933",
            "triage_surface": "#264653",
            "triage_border": "rgba(249, 243, 236, 0.14)",
            "triage_ink": "#f9f3ec",
            "triage_muted": "#a8bdc7",
        },
        "dark": {
            "canvas": "#152933",
            "surface": "#1d3642",
            "elevated": "#264653",
            "muted": "#213d4a",
            "hover": "#2f5463",
            "sidebar_unified": "#152933",
            "sidebar_contrasted": "#102028",
            "border_subtle": "#2b4e5c",
            "border_strong": "#3f697a",
            "text_primary": "#f9f3ec",
            "text_secondary": "#d3dde2",
            "text_muted": "#9bb0ba",
            "accent": "#f08568",
            "accent_text": "#f4a261",
            "success": "#4fd1c0",
            "warning": "#e9c46a",
            "danger": "#f58a8a",
            "info": "#7ec8e3",
            "chart": ["#f08568", "#2a9d8f", "#e9c46a", "#f4a261", "#7ec8e3", "#d6a4c2"],
            "triage_bg": "#102028",
            "triage_surface": "#1d3642",
            "triage_border": "rgba(249, 243, 236, 0.12)",
            "triage_ink": "#f9f3ec",
            "triage_muted": "#9bb0ba",
        },
    },
    "electric_lime": {
        "default_mode": "dark",
        "recommended_accent": "#bef264",
        "label_en": "Electric Lime",
        "label_fa": "لیمو الکتریک",
        "desc_en": "Modern graphite surfaces with crisp, restrained lime accents",
        "desc_fa": "گرافیت مدرن با رنگ تاکیدی لیمویی شارپ و بدون شلوغی",
        "light": {
            "canvas": "#f4f7ef",
            "surface": "#ffffff",
            "elevated": "#e8efe0",
            "muted": "#ecf2e5",
            "hover": "#dde7d2",
            "sidebar_unified": "#ffffff",
            "sidebar_contrasted": "#e8efe0",
            "border_subtle": "#d7e2cb",
            "border_strong": "#b3c5a0",
            "text_primary": "#111411",
            "text_secondary": "#2f382f",
            "text_muted": "#4e5c4e",
            "accent": "#46700c",
            "accent_text": "#3f650a",
            "success": "#2d6e32",
            "warning": "#94600c",
            "danger": "#b82838",
            "info": "#205d7d",
            "chart": ["#4d7c0f", "#65a30d", "#2d6e32", "#205d7d", "#94600c", "#576557"],
            "triage_bg": "#111411",
            "triage_surface": "#202520",
            "triage_border": "rgba(244, 247, 239, 0.14)",
            "triage_ink": "#f4f7ef",
            "triage_muted": "#a2ae9c",
        },
        "dark": {
            "canvas": "#111411",
            "surface": "#181d18",
            "elevated": "#202520",
            "muted": "#1c211c",
            "hover": "#293029",
            "sidebar_unified": "#111411",
            "sidebar_contrasted": "#0b0d0b",
            "border_subtle": "#282f28",
            "border_strong": "#3c463c",
            "text_primary": "#f4f7ef",
            "text_secondary": "#cad4c2",
            "text_muted": "#95a18e",
            "accent": "#bef264",
            "accent_text": "#bef264",
            "success": "#86efac",
            "warning": "#fde047",
            "danger": "#fb7185",
            "info": "#7dd3fc",
            "chart": ["#bef264", "#84cc16", "#86efac", "#7dd3fc", "#fde047", "#a3b599"],
            "triage_bg": "#0b0d0b",
            "triage_surface": "#181d18",
            "triage_border": "rgba(190, 242, 100, 0.16)",
            "triage_ink": "#f4f7ef",
            "triage_muted": "#95a18e",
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

# Curated Liquid Metal material definitions for all 12 themes x (light / dark).
# Each palette tunes capsule face, specular sheen, WebGL rim alloys, dispersion chroma,
# ripple tint, edge ring, and shadow color together with WCAG >= 7:1 ink readability.
LIQUID_METAL_PRESETS: dict[ThemePreset, dict[str, dict[str, str]]] = {
    "pure_bw": {
        "light": {
            "face_top": "#262626",
            "face_bottom": "#080808",
            "face_sheen": "rgba(255, 255, 255, 0.30)",
            "ink": "#ffffff",
            "shader_tint": "#d4d4d8",
            "shader_back": "#0a0a0a",
            "shader_hi": "#ffffff",
            "shader_chroma": "0.14",
            "ripple": "rgba(255, 255, 255, 0.44)",
            "ring_edge": "rgba(0, 0, 0, 0.34)",
            "ring_edge_hover": "rgba(0, 0, 0, 0.46)",
            "ring_edge_press": "rgba(0, 0, 0, 0.60)",
            "shadow_rgb": "0, 0, 0",
        },
        "dark": {
            "face_top": "#202020",
            "face_bottom": "#000000",
            "face_sheen": "rgba(255, 255, 255, 0.28)",
            "ink": "#ffffff",
            "shader_tint": "#e4e4e7",
            "shader_back": "#050505",
            "shader_hi": "#ffffff",
            "shader_chroma": "0.12",
            "ripple": "rgba(255, 255, 255, 0.42)",
            "ring_edge": "rgba(255, 255, 255, 0.26)",
            "ring_edge_hover": "rgba(255, 255, 255, 0.44)",
            "ring_edge_press": "rgba(255, 255, 255, 0.20)",
            "shadow_rgb": "0, 0, 0",
        },
    },
    "apple_dark": {
        "light": {
            "face_top": "#25262b",
            "face_bottom": "#0f1014",
            "face_sheen": "rgba(244, 244, 248, 0.26)",
            "ink": "#fafafa",
            "shader_tint": "#c7cbd6",
            "shader_back": "#18191f",
            "shader_hi": "#f8f9fc",
            "shader_chroma": "0.28",
            "ripple": "rgba(219, 234, 254, 0.44)",
            "ring_edge": "rgba(24, 24, 27, 0.30)",
            "ring_edge_hover": "rgba(37, 99, 235, 0.42)",
            "ring_edge_press": "rgba(9, 9, 11, 0.54)",
            "shadow_rgb": "15, 23, 42",
        },
        "dark": {
            "face_top": "#1c1f26",
            "face_bottom": "#090a0e",
            "face_sheen": "rgba(228, 234, 246, 0.24)",
            "ink": "#fafafa",
            "shader_tint": "#b8c2d6",
            "shader_back": "#0e1017",
            "shader_hi": "#f4f7ff",
            "shader_chroma": "0.34",
            "ripple": "rgba(191, 219, 254, 0.44)",
            "ring_edge": "rgba(161, 161, 170, 0.24)",
            "ring_edge_hover": "rgba(96, 165, 250, 0.46)",
            "ring_edge_press": "rgba(0, 0, 0, 0.62)",
            "shadow_rgb": "0, 0, 0",
        },
    },
    "midnight_slate": {
        "light": {
            "face_top": "#14273e",
            "face_bottom": "#071222",
            "face_sheen": "rgba(186, 230, 253, 0.28)",
            "ink": "#f0f9ff",
            "shader_tint": "#7dd3fc",
            "shader_back": "#0b192c",
            "shader_hi": "#e0f2fe",
            "shader_chroma": "0.68",
            "ripple": "rgba(125, 211, 252, 0.46)",
            "ring_edge": "rgba(15, 23, 42, 0.34)",
            "ring_edge_hover": "rgba(2, 132, 199, 0.50)",
            "ring_edge_press": "rgba(7, 18, 34, 0.60)",
            "shadow_rgb": "15, 23, 42",
        },
        "dark": {
            "face_top": "#0f213a",
            "face_bottom": "#050b16",
            "face_sheen": "rgba(186, 230, 253, 0.28)",
            "ink": "#f8fafc",
            "shader_tint": "#60b8f0",
            "shader_back": "#060e1f",
            "shader_hi": "#e0f2fe",
            "shader_chroma": "0.78",
            "ripple": "rgba(56, 189, 248, 0.46)",
            "ring_edge": "rgba(56, 189, 248, 0.26)",
            "ring_edge_hover": "rgba(125, 211, 252, 0.52)",
            "ring_edge_press": "rgba(0, 0, 0, 0.65)",
            "shadow_rgb": "2, 6, 23",
        },
    },
    "clean_light": {
        "light": {
            "face_top": "#23253a",
            "face_bottom": "#0f1120",
            "face_sheen": "rgba(224, 231, 255, 0.28)",
            "ink": "#f8fafc",
            "shader_tint": "#a5b4fc",
            "shader_back": "#15172a",
            "shader_hi": "#eef2ff",
            "shader_chroma": "0.62",
            "ripple": "rgba(199, 210, 254, 0.46)",
            "ring_edge": "rgba(15, 23, 42, 0.30)",
            "ring_edge_hover": "rgba(79, 70, 229, 0.48)",
            "ring_edge_press": "rgba(15, 23, 42, 0.56)",
            "shadow_rgb": "15, 23, 42",
        },
        "dark": {
            "face_top": "#1d2133",
            "face_bottom": "#0d0f1a",
            "face_sheen": "rgba(224, 231, 255, 0.26)",
            "ink": "#f3f4f6",
            "shader_tint": "#b4bdfc",
            "shader_back": "#111320",
            "shader_hi": "#eef2ff",
            "shader_chroma": "0.66",
            "ripple": "rgba(165, 180, 252, 0.44)",
            "ring_edge": "rgba(129, 140, 248, 0.24)",
            "ring_edge_hover": "rgba(165, 180, 252, 0.48)",
            "ring_edge_press": "rgba(0, 0, 0, 0.62)",
            "shadow_rgb": "0, 0, 0",
        },
    },
    "warm_paper": {
        "light": {
            "face_top": "#35281e",
            "face_bottom": "#1a130e",
            "face_sheen": "rgba(253, 230, 178, 0.28)",
            "ink": "#faf5ef",
            "shader_tint": "#d9b982",
            "shader_back": "#241911",
            "shader_hi": "#fdf0d0",
            "shader_chroma": "0.42",
            "ripple": "rgba(245, 208, 138, 0.44)",
            "ring_edge": "rgba(68, 48, 32, 0.34)",
            "ring_edge_hover": "rgba(180, 83, 9, 0.48)",
            "ring_edge_press": "rgba(28, 20, 14, 0.58)",
            "shadow_rgb": "41, 28, 18",
        },
        "dark": {
            "face_top": "#2b2017",
            "face_bottom": "#120d09",
            "face_sheen": "rgba(253, 224, 155, 0.28)",
            "ink": "#faf5ef",
            "shader_tint": "#e3b868",
            "shader_back": "#19120c",
            "shader_hi": "#fff3d1",
            "shader_chroma": "0.46",
            "ripple": "rgba(251, 191, 36, 0.42)",
            "ring_edge": "rgba(217, 159, 68, 0.28)",
            "ring_edge_hover": "rgba(251, 191, 36, 0.52)",
            "ring_edge_press": "rgba(0, 0, 0, 0.64)",
            "shadow_rgb": "0, 0, 0",
        },
    },
    "nord_frost": {
        "light": {
            "face_top": "#2e3746",
            "face_bottom": "#1a202c",
            "face_sheen": "rgba(216, 238, 245, 0.26)",
            "ink": "#eceff4",
            "shader_tint": "#98c2d2",
            "shader_back": "#202733",
            "shader_hi": "#e6f2f6",
            "shader_chroma": "0.34",
            "ripple": "rgba(136, 192, 208, 0.44)",
            "ring_edge": "rgba(46, 52, 64, 0.30)",
            "ring_edge_hover": "rgba(76, 112, 153, 0.48)",
            "ring_edge_press": "rgba(30, 36, 46, 0.56)",
            "shadow_rgb": "30, 36, 48",
        },
        "dark": {
            "face_top": "#2a313e",
            "face_bottom": "#171b24",
            "face_sheen": "rgba(216, 238, 245, 0.24)",
            "ink": "#eceff4",
            "shader_tint": "#8fc4d4",
            "shader_back": "#1e2430",
            "shader_hi": "#e5f3f7",
            "shader_chroma": "0.38",
            "ripple": "rgba(136, 192, 208, 0.44)",
            "ring_edge": "rgba(136, 192, 208, 0.24)",
            "ring_edge_hover": "rgba(136, 192, 208, 0.48)",
            "ring_edge_press": "rgba(0, 0, 0, 0.58)",
            "shadow_rgb": "15, 19, 26",
        },
    },
    "catppuccin": {
        "light": {
            "face_top": "#312848",
            "face_bottom": "#191426",
            "face_sheen": "rgba(233, 213, 255, 0.28)",
            "ink": "#f5f3ff",
            "shader_tint": "#c4b0f7",
            "shader_back": "#1e1730",
            "shader_hi": "#f3e8ff",
            "shader_chroma": "0.78",
            "ripple": "rgba(203, 166, 247, 0.46)",
            "ring_edge": "rgba(49, 40, 72, 0.30)",
            "ring_edge_hover": "rgba(124, 58, 237, 0.48)",
            "ring_edge_press": "rgba(25, 20, 38, 0.56)",
            "shadow_rgb": "30, 22, 46",
        },
        "dark": {
            "face_top": "#28233b",
            "face_bottom": "#131020",
            "face_sheen": "rgba(229, 214, 255, 0.28)",
            "ink": "#eef0fc",
            "shader_tint": "#cba6f7",
            "shader_back": "#181426",
            "shader_hi": "#f5eaff",
            "shader_chroma": "0.84",
            "ripple": "rgba(203, 166, 247, 0.48)",
            "ring_edge": "rgba(203, 166, 247, 0.26)",
            "ring_edge_hover": "rgba(203, 166, 247, 0.52)",
            "ring_edge_press": "rgba(0, 0, 0, 0.62)",
            "shadow_rgb": "10, 8, 18",
        },
    },
    "rose_pine": {
        "light": {
            "face_top": "#3e2632",
            "face_bottom": "#1f121a",
            "face_sheen": "rgba(250, 218, 218, 0.28)",
            "ink": "#faf4ed",
            "shader_tint": "#e0aeb4",
            "shader_back": "#26151e",
            "shader_hi": "#fde8e8",
            "shader_chroma": "0.48",
            "ripple": "rgba(235, 188, 186, 0.46)",
            "ring_edge": "rgba(62, 38, 50, 0.30)",
            "ring_edge_hover": "rgba(158, 77, 99, 0.50)",
            "ring_edge_press": "rgba(31, 18, 26, 0.58)",
            "shadow_rgb": "38, 20, 30",
        },
        "dark": {
            "face_top": "#312333",
            "face_bottom": "#15101b",
            "face_sheen": "rgba(248, 215, 213, 0.26)",
            "ink": "#f5eff7",
            "shader_tint": "#ebbcba",
            "shader_back": "#1c1321",
            "shader_hi": "#ffecea",
            "shader_chroma": "0.52",
            "ripple": "rgba(235, 188, 186, 0.46)",
            "ring_edge": "rgba(235, 188, 186, 0.26)",
            "ring_edge_hover": "rgba(235, 188, 186, 0.50)",
            "ring_edge_press": "rgba(0, 0, 0, 0.62)",
            "shadow_rgb": "10, 7, 15",
        },
    },
    "forest_sage": {
        "light": {
            "face_top": "#1c382c",
            "face_bottom": "#0c1c15",
            "face_sheen": "rgba(198, 232, 204, 0.26)",
            "ink": "#f5f5e9",
            "shader_tint": "#8cbf93",
            "shader_back": "#11241c",
            "shader_hi": "#e5f5e6",
            "shader_chroma": "0.34",
            "ripple": "rgba(123, 174, 127, 0.44)",
            "ring_edge": "rgba(20, 45, 36, 0.34)",
            "ring_edge_hover": "rgba(40, 89, 67, 0.52)",
            "ring_edge_press": "rgba(12, 28, 21, 0.60)",
            "shadow_rgb": "16, 36, 28",
        },
        "dark": {
            "face_top": "#1a382c",
            "face_bottom": "#0a1913",
            "face_sheen": "rgba(198, 232, 204, 0.26)",
            "ink": "#f5f5e9",
            "shader_tint": "#8ac292",
            "shader_back": "#0e2119",
            "shader_hi": "#e6f5e7",
            "shader_chroma": "0.38",
            "ripple": "rgba(123, 174, 127, 0.46)",
            "ring_edge": "rgba(123, 174, 127, 0.26)",
            "ring_edge_hover": "rgba(152, 204, 156, 0.50)",
            "ring_edge_press": "rgba(0, 0, 0, 0.62)",
            "shadow_rgb": "5, 14, 10",
        },
    },
    "obsidian_gold": {
        "light": {
            "face_top": "#262119",
            "face_bottom": "#100e0a",
            "face_sheen": "rgba(246, 216, 134, 0.30)",
            "ink": "#f7f2e8",
            "shader_tint": "#d4af37",
            "shader_back": "#19150d",
            "shader_hi": "#fff2c2",
            "shader_chroma": "0.38",
            "ripple": "rgba(232, 207, 145, 0.46)",
            "ring_edge": "rgba(42, 34, 22, 0.38)",
            "ring_edge_hover": "rgba(168, 125, 22, 0.54)",
            "ring_edge_press": "rgba(16, 14, 10, 0.64)",
            "shadow_rgb": "24, 19, 12",
        },
        "dark": {
            "face_top": "#211d15",
            "face_bottom": "#0b0a07",
            "face_sheen": "rgba(246, 216, 134, 0.30)",
            "ink": "#f7f2e8",
            "shader_tint": "#d8b444",
            "shader_back": "#120f09",
            "shader_hi": "#fff4cc",
            "shader_chroma": "0.42",
            "ripple": "rgba(212, 175, 55, 0.44)",
            "ring_edge": "rgba(212, 175, 55, 0.30)",
            "ring_edge_hover": "rgba(232, 207, 145, 0.54)",
            "ring_edge_press": "rgba(0, 0, 0, 0.66)",
            "shadow_rgb": "0, 0, 0",
        },
    },
    "sunset_coral": {
        "light": {
            "face_top": "#243b46",
            "face_bottom": "#101e25",
            "face_sheen": "rgba(253, 203, 180, 0.28)",
            "ink": "#f9f3ec",
            "shader_tint": "#e98a6b",
            "shader_back": "#162a33",
            "shader_hi": "#ffe6da",
            "shader_chroma": "0.64",
            "ripple": "rgba(240, 133, 104, 0.46)",
            "ring_edge": "rgba(21, 41, 51, 0.34)",
            "ring_edge_hover": "rgba(184, 67, 41, 0.52)",
            "ring_edge_press": "rgba(16, 30, 37, 0.62)",
            "shadow_rgb": "18, 32, 40",
        },
        "dark": {
            "face_top": "#203641",
            "face_bottom": "#0e1b22",
            "face_sheen": "rgba(253, 203, 180, 0.28)",
            "ink": "#f9f3ec",
            "shader_tint": "#f08d6e",
            "shader_back": "#12232c",
            "shader_hi": "#ffeadf",
            "shader_chroma": "0.70",
            "ripple": "rgba(244, 162, 97, 0.46)",
            "ring_edge": "rgba(240, 133, 104, 0.28)",
            "ring_edge_hover": "rgba(244, 162, 97, 0.52)",
            "ring_edge_press": "rgba(0, 0, 0, 0.64)",
            "shadow_rgb": "6, 12, 16",
        },
    },
    "electric_lime": {
        "light": {
            "face_top": "#22291c",
            "face_bottom": "#0f130c",
            "face_sheen": "rgba(217, 249, 157, 0.28)",
            "ink": "#f4f7ef",
            "shader_tint": "#a3d94e",
            "shader_back": "#151a11",
            "shader_hi": "#ecfccb",
            "shader_chroma": "0.52",
            "ripple": "rgba(190, 242, 100, 0.44)",
            "ring_edge": "rgba(17, 20, 17, 0.34)",
            "ring_edge_hover": "rgba(70, 112, 12, 0.52)",
            "ring_edge_press": "rgba(15, 19, 12, 0.62)",
            "shadow_rgb": "17, 20, 17",
        },
        "dark": {
            "face_top": "#1d2417",
            "face_bottom": "#0c0f09",
            "face_sheen": "rgba(217, 249, 157, 0.28)",
            "ink": "#f4f7ef",
            "shader_tint": "#bef264",
            "shader_back": "#11160d",
            "shader_hi": "#f4ffe0",
            "shader_chroma": "0.58",
            "ripple": "rgba(190, 242, 100, 0.46)",
            "ring_edge": "rgba(190, 242, 100, 0.28)",
            "ring_edge_hover": "rgba(190, 242, 100, 0.54)",
            "ring_edge_press": "rgba(0, 0, 0, 0.64)",
            "shadow_rgb": "0, 0, 0",
        },
    },
}

CURATED_ACCENTS: list[dict[str, str]] = [
    {"hex": "#3b82f6", "name_en": "Apple Blue", "name_fa": "آبی اپل"},
    {"hex": "#38bdf8", "name_en": "Ocean Sky", "name_fa": "آبی اقیانوسی"},
    {"hex": "#6366f1", "name_en": "Indigo", "name_fa": "نیلی"},
    {"hex": "#d97706", "name_en": "Warm Amber", "name_fa": "کهربایی گرم"},
    {"hex": "#000000", "name_en": "Pure Black", "name_fa": "سیاه خالص"},
    {"hex": "#ffffff", "name_en": "Pure White", "name_fa": "سفید خالص"},
    {"hex": "#88c0d0", "name_en": "Nord Frost", "name_fa": "آبی نورد"},
    {"hex": "#cba6f7", "name_en": "Catppuccin Mauve", "name_fa": "اسطوخودوس"},
    {"hex": "#ebbcba", "name_en": "Rosé Pine", "name_fa": "رز ملایم"},
    {"hex": "#7bae7f", "name_en": "Forest Sage", "name_fa": "مریم‌گلی"},
    {"hex": "#d4af37", "name_en": "Obsidian Gold", "name_fa": "طلایی شامپاینی"},
    {"hex": "#e76f51", "name_en": "Sunset Coral", "name_fa": "مرجانی غروب"},
    {"hex": "#bef264", "name_en": "Electric Lime", "name_fa": "لیمو الکتریک"},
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


def compute_accent_contrast(accent_hex: str, *, pure_bw: bool = False) -> str:
    """Return high-contrast dark ('#09090b' / '#000000') or white ('#ffffff') text on `accent_hex`."""
    dark_ink = "#000000" if pure_bw else "#09090b"
    ratio_white = contrast_ratio(accent_hex, "#ffffff")
    ratio_dark = contrast_ratio(accent_hex, dark_ink)
    return dark_ink if ratio_dark > ratio_white else "#ffffff"


def mix_hex_colors(base_hex: str, overlay_hex: str, overlay_weight: float) -> str:
    """Blend `overlay_hex` onto `base_hex` by `overlay_weight` (0..1)."""
    w = max(0.0, min(1.0, overlay_weight))
    br, bg, bb = _hex_to_rgb(base_hex)
    orr, og, ob = _hex_to_rgb(overlay_hex)
    r = round(br * (1.0 - w) + orr * w)
    g = round(bg * (1.0 - w) + og * w)
    b = round(bb * (1.0 - w) + ob * w)
    return f"#{r:02x}{g:02x}{b:02x}"


def _ensure_min_contrast(
    fg_hex: str,
    bg_hex: str,
    *,
    is_dark: bool,
    min_ratio: float = 4.5,
) -> str:
    """Shift `fg_hex` toward white (dark mode) or ink (light mode) until contrast >= min_ratio."""
    if contrast_ratio(fg_hex, bg_hex) >= min_ratio:
        return fg_hex
    target = "#ffffff" if is_dark else "#09090b"
    for step in range(1, 21):
        candidate = mix_hex_colors(fg_hex, target, step * 0.05)
        if contrast_ratio(candidate, bg_hex) >= min_ratio:
            return candidate
    return target


def _rgba_hex(hex_color: str, alpha: float) -> str:
    r, g, b = _hex_to_rgb(hex_color)
    return f"rgba({r}, {g}, {b}, {alpha:.2f})"


def _normalize_raw_preferences(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Migrate retired theme preset IDs to preserved defaults without touching valid user fields."""
    data = dict(raw)
    preset = data.get("preset")
    if isinstance(preset, str) and preset in RETIRED_PRESET_FALLBACK_MAP:
        fallback_preset, fallback_mode = RETIRED_PRESET_FALLBACK_MAP[preset]
        data["preset"] = fallback_preset
        if data.get("mode") not in ("light", "dark"):
            data["mode"] = fallback_mode
    return data


def _is_preset_signature_accent(preset_def: dict[str, Any], accent_hex: str) -> bool:
    low = accent_hex.lower()
    sigs = {
        str(preset_def.get("recommended_accent", "")).lower(),
        str(preset_def["light"].get("accent", "")).lower(),
        str(preset_def["dark"].get("accent", "")).lower(),
    }
    return low in sigs


def get_effective_mode(prefs: AppearancePreferences) -> ColorMode:
    """Resolve active color mode ('light' or 'dark') from explicit preference or preset default."""
    if prefs.mode in ("light", "dark"):
        return prefs.mode
    return str(PRESET_DEFINITIONS[prefs.preset]["default_mode"])  # type: ignore[return-value]


def parse_user_preferences(user: Optional[User]) -> AppearancePreferences:
    """Safely parse and validate stored `user.ui_preferences`, migrating retired presets."""
    if user is None or not isinstance(getattr(user, "ui_preferences", None), dict):
        return AppearancePreferences()
    raw = user.ui_preferences
    if not raw:
        return AppearancePreferences()
    try:
        return AppearancePreferences.model_validate(_normalize_raw_preferences(raw))
    except Exception:
        return AppearancePreferences()


def has_saved_appearance_preferences(user: Optional[User]) -> bool:
    if user is None:
        return False
    raw = getattr(user, "ui_preferences", None)
    if not isinstance(raw, dict) or not raw:
        return False
    try:
        AppearancePreferences.model_validate(_normalize_raw_preferences(raw))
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


def _resolve_liquid_metal_tokens(
    preset: ThemePreset,
    mode: ColorMode,
    accent: str,
    *,
    uses_signature_accent: bool,
) -> Dict[str, str]:
    """Return theme-intelligent Liquid Metal material variables for the active preset or custom accent."""
    if uses_signature_accent and preset in LIQUID_METAL_PRESETS:
        base = LIQUID_METAL_PRESETS[preset][mode]
    else:
        ar, ag, ab = _hex_to_rgb(accent)
        is_achromatic = max(ar, ag, ab) - min(ar, ag, ab) < 18
        if is_achromatic:
            base = LIQUID_METAL_PRESETS["pure_bw"][mode]
        else:
            is_dark = mode == "dark"
            face_top = mix_hex_colors("#181b22" if is_dark else "#20242c", accent, 0.22)
            face_bottom = mix_hex_colors("#06070a" if is_dark else "#0c0e13", accent, 0.16)
            shader_tint = mix_hex_colors(accent, "#e5e7eb", 0.32)
            shader_back = mix_hex_colors("#090b10", accent, 0.26)
            shader_hi = mix_hex_colors(accent, "#ffffff", 0.78)
            base = {
                "face_top": face_top,
                "face_bottom": face_bottom,
                "face_sheen": _rgba_hex(shader_hi, 0.26),
                "ink": "#f8fafc",
                "shader_tint": shader_tint,
                "shader_back": shader_back,
                "shader_hi": shader_hi,
                "shader_chroma": "0.68" if is_dark else "0.60",
                "ripple": _rgba_hex(shader_tint, 0.46),
                "ring_edge": _rgba_hex(accent, 0.28 if is_dark else 0.34),
                "ring_edge_hover": _rgba_hex(accent, 0.52 if is_dark else 0.48),
                "ring_edge_press": "rgba(0, 0, 0, 0.62)",
                "shadow_rgb": "0, 0, 0" if is_dark else "15, 23, 42",
            }

    fallback_border = (
        f"linear-gradient(135deg, {base['shader_back']} 0%, {base['shader_hi']} 20%, "
        f"{base['shader_tint']} 42%, {base['shader_hi']} 58%, {base['shader_back']} 80%, "
        f"{base['shader_tint']} 100%)"
    )
    return {
        "--lm-face-top": base["face_top"],
        "--lm-face-bottom": base["face_bottom"],
        "--lm-face-sheen": base["face_sheen"],
        "--lm-ink": base["ink"],
        "--lm-shader-tint": base["shader_tint"],
        "--lm-shader-back": base["shader_back"],
        "--lm-shader-hi": base["shader_hi"],
        "--lm-shader-chroma": base["shader_chroma"],
        "--lm-ripple": base["ripple"],
        "--lm-ring-edge": base["ring_edge"],
        "--lm-ring-edge-hover": base["ring_edge_hover"],
        "--lm-ring-edge-press": base["ring_edge_press"],
        "--lm-shadow-rgb": base["shadow_rgb"],
        "--lm-fallback-border": fallback_border,
    }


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
    is_pure_bw = prefs.preset == "pure_bw"

    raw_accent = prefs.accent_color.lower() if HEX_COLOR_RE.fullmatch(prefs.accent_color) else str(p["accent"]).lower()
    uses_signature_accent = _is_preset_signature_accent(preset_def, raw_accent)
    accent = str(p["accent"]).lower() if uses_signature_accent else raw_accent

    ar, ag, ab = _hex_to_rgb(accent)
    accent_contrast = compute_accent_contrast(accent, pure_bw=is_pure_bw)
    accent_text_raw = str(p["accent_text"]).lower() if uses_signature_accent else accent
    accent_text = _ensure_min_contrast(accent_text_raw, p["surface"], is_dark=is_dark, min_ratio=4.5)
    accent_hover = mix_hex_colors(
        accent,
        "#000000" if (is_pure_bw and is_dark) else ("#ffffff" if (is_pure_bw and not is_dark) else ("#ffffff" if is_dark else "#000000")),
        0.14,
    )
    if is_pure_bw and not is_dark:
        accent_hover = "#262626"
    elif is_pure_bw and is_dark:
        accent_hover = "#e5e5e5"

    accent_soft = f"rgba({ar}, {ag}, {ab}, {0.16 if is_dark else 0.12})"
    accent_border = f"rgba({ar}, {ag}, {ab}, {0.34 if is_dark else 0.28})"
    accent_ring = f"rgba({ar}, {ag}, {ab}, {0.32 if is_dark else 0.24})"

    if prefs.sidebar_style == "contrasted":
        sidebar_bg = p["sidebar_contrasted"]
    elif prefs.sidebar_style == "tinted":
        sidebar_bg = mix_hex_colors(p["surface"], accent, 0.11 if is_dark else 0.08)
    else:
        sidebar_bg = p["sidebar_unified"]

    radii = RADIUS_MAP[prefs.radius]
    density = DENSITY_MAP[prefs.density]

    # Semantic status palettes (guaranteed >= 4.5:1 text contrast on surface)
    sem_vars: Dict[str, str] = {}
    for sem_name in ("success", "warning", "danger", "info"):
        base_hex = str(p[sem_name]).lower()
        ink_hex = _ensure_min_contrast(base_hex, p["surface"], is_dark=is_dark, min_ratio=4.5)
        sem_vars[f"--color-{sem_name}"] = base_hex
        sem_vars[f"--color-{sem_name}-soft"] = _rgba_hex(base_hex, 0.15 if is_dark else 0.10)
        sem_vars[f"--color-{sem_name}-border"] = _rgba_hex(base_hex, 0.34 if is_dark else 0.26)
        sem_vars[f"--color-{sem_name}-ink"] = ink_hex

    # Chart & heatmap palettes
    chart_list = list(p["chart"])
    chart_vars: Dict[str, str] = {
        f"--chart-{idx + 1}": str(chart_list[idx]) for idx in range(min(6, len(chart_list)))
    }
    chart_vars["--chart-grid"] = _rgba_hex(p["text_muted"], 0.22 if is_dark else 0.18)
    chart_vars["--chart-text"] = p["text_secondary"]
    chart_vars["--chart-tooltip-bg"] = p["triage_bg"] if not is_dark else p["elevated"]
    chart_vars["--chart-tooltip-text"] = p["triage_ink"] if not is_dark else p["text_primary"]

    heat_vars: Dict[str, str] = {
        "--heat-0": p["muted"],
        "--heat-1": mix_hex_colors(p["surface"], chart_list[0], 0.28),
        "--heat-2": mix_hex_colors(p["surface"], chart_list[0], 0.52),
        "--heat-3": mix_hex_colors(p["surface"], chart_list[0], 0.76),
        "--heat-4": chart_list[0],
    }

    # Chat bubble semantic tokens
    chat_tick_read = (
        mix_hex_colors(accent_contrast, "#38bdf8", 0.55)
        if accent_contrast == "#ffffff"
        else mix_hex_colors(accent_contrast, "#0369a1", 0.65)
    )
    chat_vars: Dict[str, str] = {
        "--chat-bubble-in-bg": p["elevated"] if is_dark else p["surface"],
        "--chat-bubble-in-ink": p["text_primary"],
        "--chat-bubble-in-border": p["border_subtle"],
        "--chat-bubble-out-bg": accent,
        "--chat-bubble-out-ink": accent_contrast,
        "--chat-read-tick": chat_tick_read,
    }

    raw_vars: Dict[str, str] = {
        "--bg-canvas": p["canvas"],
        "--bg-surface": p["surface"],
        "--bg-surface-elevated": p["elevated"],
        "--bg-surface-muted": p["muted"],
        "--bg-surface-hover": p["hover"],
        "--bg-sidebar": sidebar_bg,
        "--border-subtle": p["border_subtle"],
        "--border-strong": p["border_strong"],
        "--text-primary": p["text_primary"],
        "--text-secondary": p["text_secondary"],
        "--text-muted": p["text_muted"],
        "--accent": accent,
        "--accent-hover": accent_hover,
        "--accent-soft": accent_soft,
        "--accent-border": accent_border,
        "--accent-contrast": accent_contrast,
        "--accent-text": accent_text,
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
        "--vt-accent": accent_text,
        "--triage-bg": p["triage_bg"],
        "--triage-surface": p["triage_surface"],
        "--triage-border": p["triage_border"],
        "--triage-ink": p["triage_ink"],
        "--triage-muted": p["triage_muted"],
        "--lg-fill": accent,
        "--lg-on": sem_vars["--color-success"],
        "--lg-destructive": sem_vars["--color-danger"],
        "--lg-foreground": p["text_primary"],
    }
    raw_vars.update(sem_vars)
    raw_vars.update(chart_vars)
    raw_vars.update(heat_vars)
    raw_vars.update(chat_vars)
    raw_vars.update(
        _resolve_liquid_metal_tokens(
            prefs.preset,
            mode,
            accent,
            uses_signature_accent=uses_signature_accent,
        )
    )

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
        default_accent = "#4f46e5"
        try:
            from app.services.branding_service import is_branding_customized, load_branding_config

            if is_branding_customized():
                brand_primary = load_branding_config().primary_color
                if HEX_COLOR_RE.fullmatch(brand_primary):
                    default_accent = brand_primary.lower()
        except Exception:
            pass

        br, bg, bb = _hex_to_rgb(default_accent)
        default_contrast = compute_accent_contrast(default_accent)
        default_hover = "#4338ca" if default_accent == "#4f46e5" else mix_hex_colors(default_accent, "#000000", 0.14)
        default_accent_vars = {
            "--accent": default_accent,
            "--accent-hover": default_hover,
            "--accent-soft": f"rgba({br}, {bg}, {bb}, 0.12)",
            "--accent-border": f"rgba({br}, {bg}, {bb}, 0.28)",
            "--accent-contrast": default_contrast,
            "--accent-text": default_accent,
            "--accent-ring": f"rgba({br}, {bg}, {bb}, 0.24)",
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
    effective_accent = css_vars["--accent"]
    contrast_color = css_vars["--accent-contrast"]
    return {
        "saved": True,
        "reset": False,
        "mode": effective_mode,
        "preferences": stored.model_dump(),
        "css_vars": css_vars,
        "accent_contrast": contrast_color,
        "contrast_ratio": round(contrast_ratio(effective_accent, contrast_color), 2),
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
        "contrast_ratio": round(
            contrast_ratio(css_vars["--accent"], css_vars["--accent-contrast"]), 2
        ),
    }


def get_appearance_customizer_context(user: User) -> Dict[str, Any]:
    """Build full template & JSON bootstrap context for the interactive Appearance gallery."""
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
            "light": {**val["light"], "chart": list(val["light"]["chart"])},
            "dark": {**val["dark"], "chart": list(val["dark"]["chart"])},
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
        "appearance_lm_presets": LIQUID_METAL_PRESETS,
        "appearance_contrast_ratio": round(
            contrast_ratio(css_vars["--accent"], css_vars["--accent-contrast"]), 2
        ),
    }

import re
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

ThemePreset = Literal[
    "apple_dark",
    "midnight_slate",
    "clean_light",
    "warm_paper",
    "pure_bw",
    "nord_frost",
    "catppuccin",
    "rose_pine",
    "forest_sage",
    "obsidian_gold",
    "sunset_coral",
    "electric_lime",
]
ColorMode = Literal["light", "dark"]
SidebarStyle = Literal["unified", "contrasted", "tinted"]
RadiusScale = Literal["sharp", "subtle", "modern", "pill"]
LayoutDensity = Literal["comfortable", "compact"]

HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


class AppearancePreferences(BaseModel):
    """Strictly validated per-user appearance preferences stored in `users.ui_preferences`."""

    model_config = ConfigDict(extra="forbid")

    preset: ThemePreset = "apple_dark"
    mode: Optional[ColorMode] = None
    accent_color: str = Field(default="#3b82f6", pattern=r"^#[0-9a-fA-F]{6}$")
    sidebar_style: SidebarStyle = "unified"
    radius: RadiusScale = "modern"
    density: LayoutDensity = "comfortable"
    liquid_glass: bool = False

    @field_validator("accent_color")
    @classmethod
    def _normalize_hex(cls, value: str) -> str:
        cleaned = value.strip()
        if not HEX_COLOR_RE.fullmatch(cleaned):
            raise ValueError("accent_color must be a 6-digit hex color like #3b82f6")
        return cleaned.lower()


class AppearanceUpdateRequest(BaseModel):
    """Payload accepted by POST /api/settings/appearance."""

    model_config = ConfigDict(extra="forbid")

    reset: bool = False
    preset: Optional[ThemePreset] = None
    mode: Optional[ColorMode] = None
    accent_color: Optional[str] = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    sidebar_style: Optional[SidebarStyle] = None
    radius: Optional[RadiusScale] = None
    density: Optional[LayoutDensity] = None
    liquid_glass: Optional[bool] = None

    @field_validator("accent_color")
    @classmethod
    def _normalize_optional_hex(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if not HEX_COLOR_RE.fullmatch(cleaned):
            raise ValueError("accent_color must be a 6-digit hex color like #3b82f6")
        return cleaned.lower()

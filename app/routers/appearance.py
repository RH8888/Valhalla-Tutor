from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user, verify_csrf_token
from app.models.user import User
from app.schemas.preferences import AppearancePreferences, AppearanceUpdateRequest
from app.services.appearance_service import (
    LIQUID_GLASS_TEMPORARILY_DISABLED,
    PRESET_DEFINITIONS,
    contrast_ratio,
    get_effective_mode,
    get_user_liquid_glass,
    get_user_theme_mode,
    has_saved_appearance_preferences,
    parse_user_preferences,
    reset_user_appearance,
    resolve_user_theme_css,
    save_user_appearance,
)

router = APIRouter(prefix="/api/settings", tags=["appearance"])


@router.get("/appearance")
def get_user_appearance_settings(
    current_user: User = Depends(get_current_user),
):
    """Return the authenticated user's validated appearance preferences and resolved CSS vars."""
    prefs = parse_user_preferences(current_user)
    prefs_dict = prefs.model_dump()
    prefs_dict["mode"] = get_effective_mode(prefs)
    if LIQUID_GLASS_TEMPORARILY_DISABLED:
        prefs_dict["liquid_glass"] = False
    css_vars = resolve_user_theme_css(current_user)
    return {
        "has_custom": has_saved_appearance_preferences(current_user),
        "mode": get_user_theme_mode(current_user),
        "liquid_glass": get_user_liquid_glass(current_user),
        "preferences": prefs_dict,
        "css_vars": css_vars,
        "accent_contrast": css_vars["--accent-contrast"],
        "contrast_ratio": round(
            contrast_ratio(css_vars["--accent"], css_vars["--accent-contrast"]), 2
        ),
    }


@router.post("/appearance", dependencies=[Depends(verify_csrf_token)])
def update_user_appearance_settings(
    payload: AppearanceUpdateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Validate and save (or reset) per-user appearance preferences."""
    if payload.reset:
        return reset_user_appearance(db, current_user)

    has_custom = has_saved_appearance_preferences(current_user)
    current = parse_user_preferences(current_user)
    next_preset = payload.preset if payload.preset is not None else current.preset
    if payload.mode is not None:
        next_mode = payload.mode
    elif has_custom:
        # Theme selection stays independent from the user's chosen Light/Dark mode.
        next_mode = get_effective_mode(current)
    else:
        next_mode = PRESET_DEFINITIONS[next_preset]["default_mode"]

    merged = AppearancePreferences(
        preset=next_preset,
        mode=next_mode,
        accent_color=payload.accent_color if payload.accent_color is not None else current.accent_color,
        sidebar_style=payload.sidebar_style if payload.sidebar_style is not None else current.sidebar_style,
        radius=payload.radius if payload.radius is not None else current.radius,
        density=payload.density if payload.density is not None else current.density,
        liquid_glass=(
            False
            if LIQUID_GLASS_TEMPORARILY_DISABLED
            else (
                payload.liquid_glass
                if payload.liquid_glass is not None
                else current.liquid_glass
            )
        ),
    )
    return save_user_appearance(db, current_user, merged)


@router.delete("/appearance", dependencies=[Depends(verify_csrf_token)])
def delete_user_appearance_settings(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Reset the authenticated user's appearance preferences back to system defaults."""
    return reset_user_appearance(db, current_user)

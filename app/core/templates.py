import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Optional
from fastapi.templating import Jinja2Templates
from jinja2 import pass_context
from starlette.responses import Response

from app.core.timezone import now_utc, to_local
from app.core.i18n import (
    format_jalali,
    get_client_translations,
    get_locale_from_request,
    jinja_currency_format,
    jinja_cal_day,
    jinja_date_format,
    jinja_date_short,
    jinja_duration_format,
    jinja_get_locale,
    jinja_is_rtl,
    jinja_month_year,
    jinja_number_format,
    jinja_percent_format,
    jinja_persian_digits,
    jinja_role_format,
    jinja_status_format,
    jinja_translate,
    jinja_weekday,
    localize_html_content,
    to_persian_digits,
    translate,
)

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
ICONS_DIR = Path(__file__).resolve().parent.parent.parent / "icons"

_ASSET_VERSION_CACHE: Dict[str, str] = {}


def clear_static_url_cache() -> None:
    """Clear the cached static asset content-hash table (primarily for tests)."""
    _ASSET_VERSION_CACHE.clear()


def _resolve_asset_disk_path(clean_path: str) -> tuple[str, Optional[Path]]:
    """Map a URL path (/static/... or /icons/...) to its normalized URL and safe disk Path."""
    if clean_path.startswith("/icons/"):
        rel = clean_path[len("/icons/"):].lstrip("/")
        base_dir = ICONS_DIR.resolve()
        url_prefix = "/icons/"
    else:
        if clean_path.startswith("/static/"):
            rel = clean_path[len("/static/"):].lstrip("/")
        elif clean_path.startswith("static/"):
            rel = clean_path[len("static/"):].lstrip("/")
        else:
            rel = clean_path.lstrip("/")
        base_dir = STATIC_DIR.resolve()
        url_prefix = "/static/"

    if not rel:
        return f"{url_prefix}", None

    candidate = (base_dir / rel).resolve()
    try:
        candidate.relative_to(base_dir)
    except ValueError:
        return f"{url_prefix}{rel}", None
    return f"{url_prefix}{rel}", candidate


def static_url(asset_path: str) -> str:
    """Return a versioned static asset URL (?v=<short_sha256>) cached for process lifetime."""
    raw = (asset_path or "").strip()
    if not raw:
        return ""
    clean_path = raw.split("?", 1)[0].split("#", 1)[0]
    normalized_url, disk_path = _resolve_asset_disk_path(clean_path)

    cached_hash = _ASSET_VERSION_CACHE.get(normalized_url)
    if cached_hash is not None:
        return f"{normalized_url}?v={cached_hash}" if cached_hash else normalized_url

    digest = ""
    if disk_path is not None and disk_path.is_file():
        try:
            digest = hashlib.sha256(disk_path.read_bytes()).hexdigest()[:10]
        except OSError:
            digest = ""

    _ASSET_VERSION_CACHE[normalized_url] = digest
    return f"{normalized_url}?v={digest}" if digest else normalized_url


class ValhallaTemplates(Jinja2Templates):
    def TemplateResponse(self, *args: Any, **kwargs: Any) -> Response:
        request = kwargs.get("request")
        if not request and args and hasattr(args[0], "scope"):
            request = args[0]

        locale = get_locale_from_request(request)

        context = kwargs.get("context")
        if context is None and len(args) > 1 and isinstance(args[1], dict):
            context = args[1]

        if locale == "fa" and isinstance(context, dict):
            for k in ("msg", "message", "error", "err", "success", "warning"):
                val = context.get(k)
                if val and isinstance(val, str):
                    context[k] = translate(val, locale="fa")

        resp = super().TemplateResponse(*args, **kwargs)

        if locale == "fa" and hasattr(resp, "body"):
            try:
                raw_html = resp.body.decode("utf-8")
                localized = localize_html_content(raw_html, locale="fa")
                resp.body = localized.encode("utf-8")
                if "content-length" in resp.headers:
                    resp.headers["content-length"] = str(len(resp.body))
            except Exception:
                pass

        # Ensure responses vary by Cookie so LTR/RTL pages aren't cross-cached
        existing_vary = resp.headers.get("Vary", "")
        if "Cookie" not in existing_vary:
            resp.headers["Vary"] = f"{existing_vary}, Cookie".strip(", ")

        return resp


templates = ValhallaTemplates(directory=str(TEMPLATES_DIR))
templates.env.autoescape = True


@pass_context
def format_local_dt(context: Any, dt: Optional[datetime], tz_name: Optional[str] = None, fmt: str = "%b %d, %Y %I:%M %p") -> str:
    if not dt:
        return ""
    local = to_local(dt, tz_name)
    if jinja_get_locale(context) == "fa":
        time_str = to_persian_digits(local.strftime("%H:%M"))
        return f"{format_jalali(local)} - {time_str}"
    return local.strftime(fmt)


@pass_context
def format_chat_time(context: Any, dt: Optional[datetime], tz_name: Optional[str] = None) -> str:
    if not dt:
        return ""
    local = to_local(dt, tz_name)
    now_local = to_local(now_utc(), tz_name)
    if jinja_get_locale(context) == "fa":
        time_str = to_persian_digits(local.strftime("%H:%M"))
        if local.date() == now_local.date():
            return time_str
        return f"{format_jalali(local)} {time_str}"
    if local.date() == now_local.date():
        return local.strftime("%I:%M %p")
    if local.year == now_local.year:
        return local.strftime("%b %d, %I:%M %p")
    return local.strftime("%b %d, %Y %I:%M %p")


@pass_context
def format_chat_time_only(context: Any, dt: Optional[datetime], tz_name: Optional[str] = None) -> str:
    if not dt:
        return ""
    local = to_local(dt, tz_name)
    if jinja_get_locale(context) == "fa":
        return to_persian_digits(local.strftime("%H:%M"))
    return local.strftime("%I:%M %p").lstrip("0")


@pass_context
def format_chat_date_key(context: Any, dt: Optional[datetime], tz_name: Optional[str] = None) -> str:
    if not dt:
        return ""
    return to_local(dt, tz_name).strftime("%Y-%m-%d")


@pass_context
def format_chat_date_label(context: Any, dt: Optional[datetime], tz_name: Optional[str] = None) -> str:
    if not dt:
        return ""
    local = to_local(dt, tz_name)
    now_local = to_local(now_utc(), tz_name)
    msg_date = local.date()
    today = now_local.date()
    if jinja_get_locale(context) == "fa":
        if msg_date == today:
            return "امروز"
        if msg_date == today - timedelta(days=1):
            return "دیروز"
        return to_persian_digits(format_jalali(local))
    if msg_date == today:
        return "Today"
    if msg_date == today - timedelta(days=1):
        return "Yesterday"
    if local.year == now_local.year:
        return local.strftime("%b %d")
    return local.strftime("%b %d, %Y")


@pass_context
def jinja_country_label(context: Any, country_code: Optional[str]) -> str:
    from app.services.geoip_service import format_country_label

    return format_country_label(country_code, locale=jinja_get_locale(context))


@pass_context
def _resolve_context_user(context: Any) -> Any:
    user = context.get("current_user")
    if user is not None:
        return user
    request = context.get("request")
    if request is not None and hasattr(request, "state"):
        return getattr(request.state, "user", None)
    return None


@pass_context
def jinja_render_user_theme_vars(context: Any) -> Any:
    from app.services.appearance_service import render_user_theme_style_block

    return render_user_theme_style_block(_resolve_context_user(context))


@pass_context
def jinja_get_user_theme_mode(context: Any) -> Optional[str]:
    from app.services.appearance_service import get_user_theme_mode

    return get_user_theme_mode(_resolve_context_user(context))


@pass_context
def jinja_get_user_liquid_glass(context: Any) -> bool:
    from app.services.appearance_service import get_user_liquid_glass

    return get_user_liquid_glass(_resolve_context_user(context))


@pass_context
def jinja_is_ai_support_enabled(context: Any) -> bool:
    request = context.get("request")
    if request is not None and hasattr(request, "state"):
        return bool(getattr(request.state, "ai_support_enabled", False))
    return False


@pass_context
def jinja_has_permission(context: Any, permission_key: str) -> bool:
    user = _resolve_context_user(context)
    if user is None or not getattr(user, "is_active", False):
        return False
    if getattr(user, "is_owner", False):
        return True
    request = context.get("request")
    if request is not None and hasattr(request, "state"):
        perms = getattr(request.state, "rbac_permissions", None)
        if perms is not None:
            return permission_key in perms
    return False


@pass_context
def jinja_is_owner_user(context: Any) -> bool:
    user = _resolve_context_user(context)
    return bool(user is not None and getattr(user, "is_owner", False))


@pass_context
def jinja_has_any_permission(context: Any, *permission_keys: str) -> bool:
    user = _resolve_context_user(context)
    if user is None or not getattr(user, "is_active", False):
        return False
    if getattr(user, "is_owner", False):
        return True
    request = context.get("request")
    if request is not None and hasattr(request, "state"):
        perms = getattr(request.state, "rbac_permissions", None)
        if perms is not None:
            return any(k in perms for k in permission_keys)
    return False


@pass_context
def jinja_get_staff_badge_label(context: Any) -> str:
    user = _resolve_context_user(context)
    locale = jinja_get_locale(context)
    if user is None:
        return ""
    if getattr(user, "is_owner", False):
        return "مالک سیستم" if locale == "fa" else "Owner"
    request = context.get("request")
    if request is not None and hasattr(request, "state"):
        names = getattr(request.state, "rbac_role_names", None)
        if names:
            return translate(names[0], locale)
    role_val = getattr(user, "role", "")
    if hasattr(role_val, "value"):
        role_val = role_val.value
    if role_val == "TUTOR":
        return "مدیر" if locale == "fa" else "Staff"
    return jinja_role_format(context, role_val)


@pass_context
def jinja_is_student_preview(context: Any) -> bool:
    request = context.get("request")
    if request is not None and hasattr(request, "state"):
        return bool(getattr(request.state, "is_student_preview", False))
    return False


@pass_context
def jinja_get_preview_context(context: Any) -> Optional[dict[str, Any]]:
    request = context.get("request")
    if request is None or not hasattr(request, "state"):
        return None
    if not getattr(request.state, "is_student_preview", False):
        return None
    actor = getattr(request.state, "preview_actor", None)
    perms = getattr(request.state, "preview_actor_permissions", frozenset())
    is_owner = bool(actor is not None and getattr(actor, "is_owner", False))
    rec = getattr(request.state, "preview_session", None)
    return {
        "token": getattr(request.state, "preview_token", ""),
        "student": getattr(request.state, "preview_student", None),
        "actor": actor,
        "expires_at": getattr(rec, "expires_at", None),
        "return_url": getattr(rec, "return_url", "/tutor/students"),
        "viewport": getattr(rec, "viewport", "desktop"),
        "embed": bool(getattr(request.state, "preview_embed", False)),
        "can_view_chat": is_owner or "chat.view" in perms,
        "can_view_billing": is_owner or "billing.view" in perms,
        "can_view_qa": is_owner or "qa.view_all" in perms or "qa.view_assigned" in perms,
    }


@pass_context
def jinja_preview_url(context: Any, path: str) -> str:
    request = context.get("request")
    if request is None or not hasattr(request, "state"):
        return path
    if not getattr(request.state, "is_student_preview", False):
        return path
    from app.services.student_preview_service import append_preview_params

    return append_preview_params(
        path,
        getattr(request.state, "preview_token", ""),
        embed=bool(getattr(request.state, "preview_embed", False)),
    )


@pass_context
def jinja_get_branding(context: Any) -> dict[str, Any]:
    from app.services.branding_service import get_branding_view

    return get_branding_view(jinja_get_locale(context))


@pass_context
def jinja_render_brand_vars(context: Any) -> Any:
    from app.services.branding_service import render_brand_style_block

    return render_brand_style_block()


@pass_context
def jinja_translate_with_branding(context: Any, key: str, **kwargs: Any) -> str:
    if key == "app_name" and not kwargs:
        from app.services.branding_service import get_brand_app_name, load_branding_config, DEFAULT_APP_NAME_EN, DEFAULT_APP_NAME_FA

        cfg = load_branding_config()
        locale = jinja_get_locale(context)
        if (locale == "fa" and cfg.app_name_fa != DEFAULT_APP_NAME_FA) or (
            locale != "fa" and cfg.app_name_en != DEFAULT_APP_NAME_EN
        ):
            return get_brand_app_name(locale)
    return jinja_translate(context, key, **kwargs)


@pass_context
def client_i18n_data(context: Any) -> dict[str, str]:
    locale = jinja_get_locale(context)
    return get_client_translations(locale)


@pass_context
def client_i18n_json(context: Any) -> str:
    locale = jinja_get_locale(context)
    return json.dumps(get_client_translations(locale), ensure_ascii=False)


templates.env.filters["local_dt"] = format_local_dt
templates.env.filters["chat_time"] = format_chat_time
templates.env.filters["chat_time_only"] = format_chat_time_only
templates.env.filters["chat_date_key"] = format_chat_date_key
templates.env.filters["chat_date_label"] = format_chat_date_label
templates.env.filters["t"] = jinja_translate
templates.env.filters["fa_digits"] = jinja_persian_digits
templates.env.filters["smart_date"] = jinja_date_format
templates.env.filters["smart_date_short"] = jinja_date_short
templates.env.filters["smart_cal_day"] = jinja_cal_day
templates.env.filters["smart_weekday"] = jinja_weekday
templates.env.filters["smart_month_year"] = jinja_month_year
templates.env.filters["fa_num"] = jinja_number_format
templates.env.filters["fa_percent"] = jinja_percent_format
templates.env.filters["fa_duration"] = jinja_duration_format
templates.env.filters["fa_currency"] = jinja_currency_format
templates.env.filters["fa_role"] = jinja_role_format
templates.env.filters["fa_status"] = jinja_status_format
templates.env.filters["country_label"] = jinja_country_label

templates.env.globals["_"] = jinja_translate_with_branding
templates.env.globals["get_locale"] = jinja_get_locale
templates.env.globals["get_branding"] = jinja_get_branding
templates.env.globals["render_brand_vars"] = jinja_render_brand_vars
templates.env.globals["render_user_theme_vars"] = jinja_render_user_theme_vars
templates.env.globals["get_user_theme_mode"] = jinja_get_user_theme_mode
templates.env.globals["get_user_liquid_glass"] = jinja_get_user_liquid_glass
templates.env.globals["is_ai_support_enabled"] = jinja_is_ai_support_enabled
templates.env.globals["has_permission"] = jinja_has_permission
templates.env.globals["has_any_permission"] = jinja_has_any_permission
templates.env.globals["is_owner_user"] = jinja_is_owner_user
templates.env.globals["get_staff_badge_label"] = jinja_get_staff_badge_label
templates.env.globals["is_student_preview"] = jinja_is_student_preview
templates.env.globals["get_preview_context"] = jinja_get_preview_context
templates.env.globals["preview_url"] = jinja_preview_url
templates.env.globals["is_rtl"] = jinja_is_rtl
templates.env.globals["client_i18n_data"] = client_i18n_data
templates.env.globals["client_i18n_json"] = client_i18n_json
templates.env.globals["static_url"] = static_url



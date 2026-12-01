import ipaddress
import threading
import time
import uuid
from typing import Callable, Optional, Tuple

import httpx

GEOIP_API_URL_TEMPLATE = "https://api.country.is/{ip}"
GEOIP_TIMEOUT_SECONDS = 0.8
GEOIP_SUCCESS_TTL_SECONDS = 24 * 60 * 60
GEOIP_FAILURE_TTL_SECONDS = 15 * 60

_cache_lock = threading.Lock()
_geoip_cache: dict[str, Tuple[Optional[str], float]] = {}
_geoip_inflight: set[str] = set()

_COUNTRY_NAMES: dict[str, tuple[str, str]] = {
    "AE": ("United Arab Emirates", "امارات متحده عربی"),
    "AF": ("Afghanistan", "افغانستان"),
    "AM": ("Armenia", "ارمنستان"),
    "AT": ("Austria", "اتریش"),
    "AU": ("Australia", "استرالیا"),
    "AZ": ("Azerbaijan", "آذربایجان"),
    "BE": ("Belgium", "بلژیک"),
    "BG": ("Bulgaria", "بلغارستان"),
    "BH": ("Bahrain", "بحرین"),
    "BR": ("Brazil", "برزیل"),
    "CA": ("Canada", "کانادا"),
    "CH": ("Switzerland", "سوئیس"),
    "CN": ("China", "چین"),
    "CY": ("Cyprus", "قبرس"),
    "CZ": ("Czechia", "جمهوری چک"),
    "DE": ("Germany", "آلمان"),
    "DK": ("Denmark", "دانمارک"),
    "EE": ("Estonia", "استونی"),
    "EG": ("Egypt", "مصر"),
    "ES": ("Spain", "اسپانیا"),
    "FI": ("Finland", "فنلاند"),
    "FR": ("France", "فرانسه"),
    "GB": ("United Kingdom", "بریتانیا"),
    "GE": ("Georgia", "گرجستان"),
    "GR": ("Greece", "یونان"),
    "HK": ("Hong Kong", "هنگ‌کنگ"),
    "HU": ("Hungary", "مجارستان"),
    "IE": ("Ireland", "ایرلند"),
    "IL": ("Israel", "اسرائیل"),
    "IN": ("India", "هند"),
    "IQ": ("Iraq", "عراق"),
    "IR": ("Iran", "ایران"),
    "IT": ("Italy", "ایتالیا"),
    "JP": ("Japan", "ژاپن"),
    "KR": ("South Korea", "کره جنوبی"),
    "KW": ("Kuwait", "کویت"),
    "KZ": ("Kazakhstan", "قزاقستان"),
    "LT": ("Lithuania", "لیتوانی"),
    "LU": ("Luxembourg", "لوکزامبورگ"),
    "LV": ("Latvia", "لتونی"),
    "MY": ("Malaysia", "مالزی"),
    "NL": ("Netherlands", "هلند"),
    "NO": ("Norway", "نروژ"),
    "NZ": ("New Zealand", "نیوزیلند"),
    "OM": ("Oman", "عمان"),
    "PK": ("Pakistan", "پاکستان"),
    "PL": ("Poland", "لهستان"),
    "PT": ("Portugal", "پرتغال"),
    "QA": ("Qatar", "قطر"),
    "RO": ("Romania", "رومانی"),
    "RU": ("Russia", "روسیه"),
    "SA": ("Saudi Arabia", "عربستان سعودی"),
    "SE": ("Sweden", "سوئد"),
    "SG": ("Singapore", "سنگاپور"),
    "SK": ("Slovakia", "اسلواکی"),
    "TH": ("Thailand", "تایلند"),
    "TR": ("Turkey", "ترکیه"),
    "UA": ("Ukraine", "اوکراین"),
    "US": ("United States", "ایالات متحده"),
}


def is_public_routable_ip(ip_address: Optional[str]) -> Optional[str]:
    """Return normalized IP string if valid and publicly routable, else None."""
    if not ip_address or not isinstance(ip_address, str):
        return None
    cleaned = ip_address.strip()
    if not cleaned:
        return None
    try:
        ip_obj = ipaddress.ip_address(cleaned)
    except ValueError:
        return None

    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_reserved
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
    ):
        return None
    return str(ip_obj)


def clear_geoip_cache() -> None:
    """Clear the in-memory GeoIP cache and in-flight tracking (used by tests)."""
    with _cache_lock:
        _geoip_cache.clear()
        _geoip_inflight.clear()


def get_cached_country_code(
    ip_address: Optional[str],
    *,
    now: Optional[float] = None,
) -> Tuple[bool, Optional[str]]:
    """Check in-memory TTL cache for `ip_address`. Returns (cache_hit, country_code)."""
    public_ip = is_public_routable_ip(ip_address)
    if not public_ip:
        return True, None

    current_ts = time.monotonic() if now is None else now
    with _cache_lock:
        entry = _geoip_cache.get(public_ip)
        if entry is None:
            return False, None
        code, expires_at = entry
        if current_ts >= expires_at:
            _geoip_cache.pop(public_ip, None)
            return False, None
        return True, code


def _store_geoip_cache(
    public_ip: str,
    country_code: Optional[str],
    *,
    now: Optional[float] = None,
) -> None:
    current_ts = time.monotonic() if now is None else now
    ttl = GEOIP_SUCCESS_TTL_SECONDS if country_code else GEOIP_FAILURE_TTL_SECONDS
    with _cache_lock:
        _geoip_cache[public_ip] = (country_code, current_ts + ttl)


def lookup_country_code(
    ip_address: Optional[str],
    client: Optional[httpx.Client] = None,
    *,
    use_cache: bool = True,
    now: Optional[float] = None,
) -> Optional[str]:
    """Resolve 2-letter ISO country code via api.country.is with TTL cache, failing open on errors."""
    public_ip = is_public_routable_ip(ip_address)
    if not public_ip:
        return None

    if use_cache:
        hit, cached = get_cached_country_code(public_ip, now=now)
        if hit:
            return cached

    url = GEOIP_API_URL_TEMPLATE.format(ip=public_ip)
    resolved: Optional[str] = None
    try:
        if client is not None:
            resp = client.get(url, timeout=GEOIP_TIMEOUT_SECONDS)
        else:
            with httpx.Client(timeout=GEOIP_TIMEOUT_SECONDS) as owned_client:
                resp = owned_client.get(url, timeout=GEOIP_TIMEOUT_SECONDS)
        if resp.status_code == 200:
            payload = resp.json()
            if isinstance(payload, dict):
                country = payload.get("country")
                if isinstance(country, str):
                    code = country.strip().upper()
                    if len(code) == 2 and code.isalpha() and code.isascii():
                        resolved = code
    except (httpx.HTTPError, ValueError, TypeError):
        resolved = None
    except Exception:
        resolved = None

    if use_cache:
        _store_geoip_cache(public_ip, resolved, now=now)
    return resolved


def _run_geoip_enrichment(
    session_id: uuid.UUID,
    public_ip: str,
    db_session_factory: Optional[Callable[[], object]] = None,
    client: Optional[httpx.Client] = None,
) -> None:
    try:
        code = lookup_country_code(public_ip, client=client, use_cache=True)
        if not code:
            return
        if db_session_factory is None:
            from app.core.database import SessionLocal

            factory = SessionLocal
        else:
            factory = db_session_factory

        db = factory()
        try:
            from app.models.session import UserSession

            row = db.query(UserSession).filter(UserSession.id == session_id).first()
            if row and not row.is_revoked and row.ip_address == public_ip and row.country_code != code:
                row.country_code = code
                db.commit()
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
        finally:
            try:
                db.close()
            except Exception:
                pass
    finally:
        with _cache_lock:
            _geoip_inflight.discard(public_ip)


def schedule_geoip_enrichment(
    session_id: uuid.UUID,
    ip_address: Optional[str],
    *,
    db_session_factory: Optional[Callable[[], object]] = None,
    client: Optional[httpx.Client] = None,
) -> bool:
    """Schedule a non-blocking background GeoIP lookup + DB update for `session_id`."""
    public_ip = is_public_routable_ip(ip_address)
    if not public_ip:
        return False

    hit, _ = get_cached_country_code(public_ip)
    if hit:
        return False

    with _cache_lock:
        if public_ip in _geoip_inflight:
            return False
        _geoip_inflight.add(public_ip)

    worker = threading.Thread(
        target=_run_geoip_enrichment,
        args=(session_id, public_ip, db_session_factory, client),
        daemon=True,
    )
    worker.start()
    return True


def country_code_to_flag(country_code: Optional[str]) -> str:
    """Convert a 2-letter ISO country code into its Unicode flag emoji."""
    if not country_code or not isinstance(country_code, str):
        return ""
    code = country_code.strip().upper()
    if len(code) != 2 or not code.isalpha() or not code.isascii():
        return ""
    return "".join(chr(0x1F1E6 + ord(ch) - ord("A")) for ch in code)


def format_country_label(country_code: Optional[str], locale: str = "en") -> str:
    """Format a country code with flag emoji and localized name (or ISO code fallback)."""
    if not country_code or not isinstance(country_code, str):
        return ""
    code = country_code.strip().upper()
    if len(code) != 2 or not code.isalpha() or not code.isascii():
        return ""
    flag = country_code_to_flag(code)
    names = _COUNTRY_NAMES.get(code)
    if names:
        name = names[1] if locale == "fa" else names[0]
        return f"{flag} {name} ({code})" if flag else f"{name} ({code})"
    return f"{flag} {code}" if flag else code

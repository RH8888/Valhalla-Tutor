import ipaddress
from typing import Optional

import httpx

GEOIP_API_URL_TEMPLATE = "https://api.country.is/{ip}"
GEOIP_TIMEOUT_SECONDS = 1.5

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


def lookup_country_code(
    ip_address: Optional[str],
    client: Optional[httpx.Client] = None,
) -> Optional[str]:
    """Resolve 2-letter ISO country code via api.country.is, failing open on errors."""
    public_ip = is_public_routable_ip(ip_address)
    if not public_ip:
        return None

    url = GEOIP_API_URL_TEMPLATE.format(ip=public_ip)
    try:
        if client is not None:
            resp = client.get(url, timeout=GEOIP_TIMEOUT_SECONDS)
        else:
            with httpx.Client(timeout=GEOIP_TIMEOUT_SECONDS) as owned_client:
                resp = owned_client.get(url, timeout=GEOIP_TIMEOUT_SECONDS)
        if resp.status_code != 200:
            return None
        payload = resp.json()
        if not isinstance(payload, dict):
            return None
        country = payload.get("country")
        if isinstance(country, str):
            code = country.strip().upper()
            if len(code) == 2 and code.isalpha() and code.isascii():
                return code
        return None
    except (httpx.HTTPError, ValueError, TypeError):
        return None
    except Exception:
        return None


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

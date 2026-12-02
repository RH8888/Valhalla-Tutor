import re
from dataclasses import dataclass
from typing import Optional

from app.core.i18n import to_ascii_digits
from app.models.billing import SmsTransactionType

_NUMBER_RE = re.compile(r"\d{1,3}(?:,\d{3})+|\d{3,}")

_DEPOSIT_KEYWORDS = (
    "واریز",
    "انتقال به",
    "انتقال وجه به",
    "به حساب",
    "دریافت وجه",
    "دریافت پل",
    "بستانکار",
    "نشست",
    "افزایش موجودی",
)

_WITHDRAWAL_KEYWORDS = (
    "برداشت",
    "خرید",
    "کسر",
    "انتقال از حساب",
    "از حساب شما",
    "از حساب کم",
    "کم شد",
    "بدهکار",
    "کاهش موجودی",
    "پرداخت قبض",
    "پرداخت",
)

_OTP_KEYWORDS = (
    "رمز پویا",
    "رمز دوم",
    "یکبار مصرف",
    "کد تایید",
    "تایید هویت",
)

_KNOWN_BANK_NAMES = (
    ("بلوبانک", ("بلوبانک", "بلو")),
    ("ملت", ("بانک ملت", "ملت")),
    ("ملی", ("بانک ملی", "ملی")),
    ("صادرات", ("بانک صادرات", "صادرات")),
    ("سامان", ("بانک سامان", "سامان")),
    ("پاسارگاد", ("بانک پاسارگاد", "پاسارگاد")),
    ("تجارت", ("بانک تجارت", "تجارت")),
    ("سپه", ("بانک سپه", "سپه")),
    ("پارسیان", ("بانک پارسیان", "پارسیان")),
    ("کشاورزی", ("بانک کشاورزی", "کشاورزی")),
    ("مسکن", ("بانک مسکن", "مسکن")),
    ("رفاه", ("بانک رفاه", "رفاه")),
    ("رسالت", ("بانک رسالت", "رسالت")),
    ("شهر", ("بانک شهر", "شهر")),
    ("آینده", ("بانک آینده", "آینده")),
    ("دی", ("بانک دی",)),
    ("سینا", ("بانک سینا", "سینا")),
    ("اقتصاد نوین", ("اقتصاد نوین",)),
)


@dataclass(frozen=True)
class SmsParseResult:
    transaction_type: str
    raw_amount: Optional[int]
    unit: str  # "rial" | "toman"
    reported_amount_rials: Optional[int]
    parsed_amount_toman: Optional[int]
    detected_bank: Optional[str]


def normalize_sms_text(text: Optional[str]) -> str:
    """Normalize Persian/Arabic digits, separators, and Arabic letter variants for deterministic parsing."""
    if not text:
        return ""
    s = to_ascii_digits(text)
    s = (
        s.replace("٬", ",")
        .replace("،", ",")
        .replace("'", ",")
        .replace("ي", "ی")
        .replace("ك", "ک")
        .replace("ة", "ه")
    )
    for mark in ("\u200f", "\u200e", "\u202a", "\u202b", "\u202c", "\u202d", "\u202e", "\u2066", "\u2067", "\u2068", "\u2069"):
        s = s.replace(mark, " ")
    return s


def detect_bank_name(raw_text: Optional[str], sender: Optional[str] = None) -> Optional[str]:
    norm = normalize_sms_text(raw_text)
    for label, keywords in _KNOWN_BANK_NAMES:
        for kw in keywords:
            if kw in norm:
                return label
    norm_sender = (sender or "").lower()
    if "mellat" in norm_sender:
        return "ملت"
    if "melli" in norm_sender or "bmi" in norm_sender:
        return "ملی"
    if "blu" in norm_sender:
        return "بلوبانک"
    if "saderat" in norm_sender or "bsi" in norm_sender:
        return "صادرات"
    return None


def _is_digit_at(text: str, idx: int) -> bool:
    return 0 <= idx < len(text) and text[idx].isdigit()


def _line_start(text: str, idx: int) -> int:
    pos = text.rfind("\n", 0, idx)
    return 0 if pos < 0 else pos + 1


def _contains_any(text: str, *keywords: str) -> bool:
    return any(kw in text for kw in keywords)


def _last_index_before(text: str, keywords: tuple[str, ...], ref: int) -> int:
    best = -1
    for kw in keywords:
        idx = text.rfind(kw, 0, ref)
        if idx > best:
            best = idx
    return best


def _classify_transaction_type(text: str, amount_start: int, amount_end: int) -> str:
    if amount_start >= 0 and amount_end >= 0:
        before = text[amount_start - 1] if amount_start > 0 else " "
        after = text[amount_end] if amount_end < len(text) else " "
        pre_short = text[max(0, amount_start - 3) : amount_start].strip()
        if after == "+" or pre_short.endswith("+"):
            return SmsTransactionType.DEPOSIT.value
        if (after == "-" and not _is_digit_at(text, amount_end + 1)) or (
            pre_short.endswith("-") and not (before == "-" and _is_digit_at(text, amount_start - 2))
        ):
            return SmsTransactionType.WITHDRAWAL.value

    has_dep = any(kw in text for kw in _DEPOSIT_KEYWORDS)
    has_wd = any(kw in text for kw in _WITHDRAWAL_KEYWORDS)

    if not has_dep and any(kw in text for kw in _OTP_KEYWORDS):
        return SmsTransactionType.UNKNOWN.value

    if has_dep and not has_wd:
        return SmsTransactionType.DEPOSIT.value
    if has_wd and not has_dep:
        return SmsTransactionType.WITHDRAWAL.value
    if has_dep and has_wd:
        ref = amount_start if amount_start >= 0 else len(text)
        dep_idx = _last_index_before(text, _DEPOSIT_KEYWORDS, ref)
        wd_idx = _last_index_before(text, _WITHDRAWAL_KEYWORDS, ref)
        if dep_idx != wd_idx:
            return (
                SmsTransactionType.DEPOSIT.value
                if dep_idx > wd_idx
                else SmsTransactionType.WITHDRAWAL.value
            )
    return SmsTransactionType.UNKNOWN.value


def _detect_amount_unit(post: str, sms_amount_in_rials: bool) -> str:
    lowered = post.lower()
    if "تومان" in post or "تومن" in post or "toman" in lowered:
        return "toman"
    if "ریال" in post or "rial" in lowered or "irr" in lowered:
        return "rial"
    return "rial" if sms_amount_in_rials else "toman"


def _convert_amounts(raw_amount: Optional[int], unit: str) -> tuple[Optional[int], Optional[int]]:
    if raw_amount is None or raw_amount <= 0:
        return None, None
    if unit == "toman":
        return raw_amount * 10, raw_amount
    # Unit is rial: 1 Toman = 10 Rials (only clean multiples of 10 auto-convert for exact invoice match)
    parsed_toman = raw_amount // 10 if raw_amount % 10 == 0 else None
    return raw_amount, parsed_toman


def parse_iranian_bank_sms(
    raw_text: Optional[str],
    *,
    sms_amount_in_rials: bool = True,
    fallback_amount: Optional[int] = None,
    fallback_is_deposit: Optional[bool] = None,
    sender: Optional[str] = None,
) -> SmsParseResult:
    """Parse deposit/withdrawal classification and Toman/Rial amount from an Iranian bank SMS."""
    norm = normalize_sms_text(raw_text)
    detected_bank = detect_bank_name(raw_text, sender=sender)

    best_score = -10**9
    best_amount: Optional[int] = None
    best_start = -1
    best_end = -1
    best_post = ""
    prev_end = 0

    for match in _NUMBER_RE.finditer(norm):
        s, e = match.start(), match.end()
        before = norm[s - 1] if s > 0 else " "
        after = norm[e] if e < len(norm) else " "
        raw_token = match.group(0)
        seg_start = max(prev_end, _line_start(norm, s))
        pre = norm[max(seg_start, s - 32) : s]
        post = norm[e : min(len(norm), e + 16)].strip()
        prev_end = e

        # Skip dates, times, masked cards, and hyphenated account/card spans
        if (
            before in ("/", "*", "_")
            or after in ("/", "*", "_")
            or (before == "." and _is_digit_at(norm, s - 2))
            or (after == "." and _is_digit_at(norm, e + 1))
            or (before == ":" and _is_digit_at(norm, s - 2))
            or after == ":"
            or (before == "-" and _is_digit_at(norm, s - 2))
            or (after == "-" and _is_digit_at(norm, e + 1))
        ):
            continue

        digits = raw_token.replace(",", "")
        if not digits or len(digits) > 13:
            continue

        score = 0
        if _contains_any(pre, "مانده", "موجودی", "باقیمانده", "باقی مانده"):
            score -= 20
        if _contains_any(pre, "حساب", "کارت", "شبا", "کد", "پیگیری", "مرجع", "شماره", "رمز", "شناسه") and not _contains_any(
            pre, "مبلغ", "واریز", "انتقال به"
        ):
            score -= 8
        if "مبلغ" in pre:
            score += 8
        if _contains_any(pre, "واریز", "بستانکار", "نشست", "دریافت", "انتقال به"):
            score += 6
        if _contains_any(pre, "برداشت", "خرید", "کسر", "بدهکار", "پرداخت", "کم شد"):
            score += 4
        if pre.rstrip().endswith("+") or after == "+":
            score += 5
        if pre.rstrip().endswith("-") or after == "-":
            score += 4
        if _contains_any(post, "ریال", "تومان", "تومن") or _contains_any(post.lower(), "rial", "irr", "toman"):
            score += 4
        if "," in raw_token:
            score += 2

        if score > best_score:
            best_score = score
            best_amount = int(digits)
            best_start = s
            best_end = e
            best_post = post

    if best_score < 0:
        best_amount = None
        best_start = -1
        best_end = -1
        best_post = ""

    tx_type = _classify_transaction_type(norm, best_start, best_end)

    # Reject OTP messages explicitly even if fallback hints exist
    if not any(kw in norm for kw in _DEPOSIT_KEYWORDS) and any(kw in norm for kw in _OTP_KEYWORDS):
        tx_type = SmsTransactionType.UNKNOWN.value
        best_amount = None

    if best_amount is None and fallback_amount is not None and tx_type != SmsTransactionType.WITHDRAWAL.value:
        best_amount = int(fallback_amount) if int(fallback_amount) > 0 else None
        unit = "rial" if sms_amount_in_rials else "toman"
    else:
        unit = _detect_amount_unit(best_post, sms_amount_in_rials=sms_amount_in_rials)

    if tx_type == SmsTransactionType.UNKNOWN.value and fallback_is_deposit is not None:
        if not any(kw in norm for kw in _OTP_KEYWORDS):
            tx_type = (
                SmsTransactionType.DEPOSIT.value
                if fallback_is_deposit
                else SmsTransactionType.WITHDRAWAL.value
            )

    reported_rials, parsed_toman = _convert_amounts(best_amount, unit)
    return SmsParseResult(
        transaction_type=tx_type,
        raw_amount=best_amount,
        unit=unit,
        reported_amount_rials=reported_rials,
        parsed_amount_toman=parsed_toman,
        detected_bank=detected_bank,
    )

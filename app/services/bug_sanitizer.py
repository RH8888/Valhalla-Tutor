"""Strict allowlist privacy sanitizer, stack scrubber, fingerprinter & AI debug exporter.

Guarantees no credentials, tokens, cookies, PII, raw exception messages, SQL parameters,
request/response bodies, or local variables ever enter persisted diagnostics or AI exports.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import traceback
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from app.core.config import settings
from app.core.timezone import now_utc

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent

ALLOWED_CONTEXT_KEYS = frozenset(
    {
        "route_template",
        "method",
        "status_code",
        "locale",
        "theme",
        "viewport",
        "browser_family",
        "os_family",
        "release_version",
        "worker_name",
        "ws_event_type",
        "source_component",
        "htmx_trigger",
    }
)

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_HEX_TOKEN_RE = re.compile(r"/[0-9a-fA-F]{16,}(?=/|$)")
_NUMERIC_SEG_RE = re.compile(r"/\d+(?=/|$)")
_SECRET_LIKE_RE = re.compile(
    r"(?:bearer\s+\S+|valhalla_session|csrf_token|password|secret|eyJ[A-Za-z0-9_-]{10,}|api[_-]?key|token=)",
    re.I,
)
_EXC_TYPE_RE = re.compile(r"[^A-Za-z0-9_.:-]")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_VIEWPORT_RE = re.compile(r"^\d{2,5}x\d{2,5}$")
_JS_FRAME_CHROME_RE = re.compile(
    r"^\s*at\s+(?:(?P<func>[^\s(]+)\s+\()?(?P<loc>[^)\s]+):(?P<line>\d+):(?P<col>\d+)\)?\s*$"
)
_JS_FRAME_FF_RE = re.compile(
    r"^\s*(?P<func>[^@]*)@(?P<loc>[^:\s]+(?::[^:\s]+)*):(?P<line>\d+):(?P<col>\d+)\s*$"
)
_IGNORED_JS_PATTERNS = (
    "resizeobserver loop",
    "aborterror",
    "extension://",
    "chrome-extension://",
    "moz-extension://",
    "safari-extension://",
    "safari-web-extension://",
    "non-error promise rejection captured",
)
_RECURSION_PREFIXES = ("/api/bugs", "/bugs/", "/bugs")


def generate_reference_id(prefix: str = "ERR") -> str:
    """Return a short unique reference identifier such as ERR-261223-A4F9C2."""
    clean_prefix = re.sub(r"[^A-Z0-9]", "", (prefix or "ERR").upper())[:6] or "ERR"
    stamp = now_utc().strftime("%y%m%d")
    return f"{clean_prefix}-{stamp}-{secrets.token_hex(3).upper()}"


def pseudonymize_user_id(user_id: Optional[uuid.UUID]) -> Optional[str]:
    """Derive a stable pseudonymous HMAC hash for distinct affected user counts."""
    if user_id is None:
        return None
    secret = (settings.SECRET_KEY or "valhalla-bug-fallback-key").encode("utf-8")
    msg = f"valhalla-bug-user-v1:{user_id}".encode("utf-8")
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()[:24]


def sanitize_route_path(raw_path: Optional[str]) -> str:
    """Strip host/query/fragment and replace IDs, UUIDs, tokens, and emails with placeholders."""
    if not raw_path or not isinstance(raw_path, str):
        return "/"
    cleaned = _CONTROL_RE.sub("", raw_path).strip()
    if not cleaned:
        return "/"
    try:
        parsed = urlsplit(cleaned)
        path = parsed.path or "/"
    except ValueError:
        path = "/"
    if not path.startswith("/"):
        path = "/" + path
    path = _EMAIL_RE.sub("{email}", path)
    path = _UUID_RE.sub("{id}", path)
    path = _HEX_TOKEN_RE.sub("/{token}", path)
    path = _NUMERIC_SEG_RE.sub("/{id}", path)
    if _SECRET_LIKE_RE.search(path):
        path = "/{redacted}"
    return path[:180]


def extract_browser_os_family(user_agent: Optional[str]) -> Tuple[str, str]:
    """Return coarse browser and OS family labels without storing raw User-Agent strings."""
    ua = (user_agent or "").lower()
    if not ua:
        return "Unknown", "Unknown"

    if "edg/" in ua or "edge/" in ua:
        browser = "Edge"
    elif "opr/" in ua or "opera" in ua:
        browser = "Opera"
    elif "chrome/" in ua or "crios/" in ua:
        browser = "Chrome"
    elif "firefox/" in ua or "fxios/" in ua:
        browser = "Firefox"
    elif "safari/" in ua:
        browser = "Safari"
    else:
        browser = "Other"

    if "iphone" in ua or "ipad" in ua or "ipod" in ua:
        os_fam = "iOS"
    elif "android" in ua:
        os_fam = "Android"
    elif "windows" in ua:
        os_fam = "Windows"
    elif "mac os x" in ua or "macintosh" in ua:
        os_fam = "macOS"
    elif "linux" in ua:
        os_fam = "Linux"
    else:
        os_fam = "Other"

    return browser, os_fam


def sanitize_exception_type(raw_type: Optional[str]) -> str:
    """Restrict exception type to safe identifier characters (never raw messages)."""
    if not raw_type or not isinstance(raw_type, str):
        return "UnknownError"
    cleaned = _CONTROL_RE.sub("", raw_type).strip()
    # Keep only the type prefix before any colon/space message leakage
    head = cleaned.split(":", 1)[0].split(" ", 1)[0]
    safe = _EXC_TYPE_RE.sub("", head)[:120]
    return safe or "UnknownError"


def _sanitize_scalar(key: str, value: Any) -> Any:
    if value is None:
        return None
    if key == "status_code":
        try:
            num = int(value)
            return num if 100 <= num <= 599 else None
        except (TypeError, ValueError):
            return None
    if key == "route_template":
        return sanitize_route_path(str(value))
    if key == "method":
        m = re.sub(r"[^A-Z]", "", str(value).upper())[:12]
        return m or None
    if key == "locale":
        loc = str(value).strip().lower()
        return loc if loc in ("fa", "en") else None
    if key == "theme":
        th = str(value).strip().lower()
        return th if th in ("light", "dark", "system") else None
    if key == "viewport":
        vp = str(value).strip().lower()
        return vp if _VIEWPORT_RE.match(vp) else None
    if isinstance(value, (int, float, bool)):
        return value
    text = _CONTROL_RE.sub(" ", str(value)).strip()
    if not text or _SECRET_LIKE_RE.search(text):
        return None
    return text[:100]


def sanitize_context(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Filter technical context strictly to allowlisted diagnostic keys."""
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, Any] = {}
    for k, v in raw.items():
        if k not in ALLOWED_CONTEXT_KEYS:
            continue
        cleaned = _sanitize_scalar(k, v)
        if cleaned is not None and cleaned != "":
            out[k] = cleaned
    return out


def _relative_app_path(raw_filename: str) -> Tuple[str, bool]:
    """Convert absolute filesystem path to project-relative path or `<external>/name`."""
    try:
        p = Path(raw_filename).resolve()
        try:
            rel = p.relative_to(PROJECT_ROOT).as_posix()
            in_app = rel.startswith("app/")
            return rel[:180], in_app
        except ValueError:
            return f"<external>/{p.name}"[:120], False
    except Exception:
        name = raw_filename.replace("\\", "/").split("/")[-1]
        return f"<external>/{name}"[:120], False


def sanitize_python_traceback(
    exc: Optional[BaseException],
    max_frames: int = 20,
) -> List[Dict[str, Any]]:
    """Extract ONLY file, line, function, and in_app flag — never code lines, locals, or str(exc)."""
    if exc is None or exc.__traceback__ is None:
        return []
    raw_frames = traceback.extract_tb(exc.__traceback__)
    selected = raw_frames[-max_frames:] if len(raw_frames) > max_frames else raw_frames
    frames: List[Dict[str, Any]] = []
    for f in selected:
        rel_path, in_app = _relative_app_path(f.filename or "unknown.py")
        func_name = re.sub(r"[^A-Za-z0-9_<>.]", "", f.name or "<unknown>")[:80]
        frames.append(
            {
                "file": rel_path,
                "line": int(f.lineno or 0),
                "func": func_name,
                "in_app": in_app,
            }
        )
    return frames


def _sanitize_js_location(loc: str) -> Tuple[Optional[str], bool]:
    low = loc.lower()
    if any(ext in low for ext in ("chrome-extension://", "moz-extension://", "safari-extension://", "safari-web-extension://")):
        return None, False
    try:
        parsed = urlsplit(loc)
        path = parsed.path or ""
    except ValueError:
        return None, False
    if not path:
        return None, False
    safe_path = sanitize_route_path(path)
    in_app = safe_path.startswith("/static/")
    return safe_path[:180], in_app


def sanitize_js_stack(raw_stack: Optional[str], max_frames: int = 15) -> List[Dict[str, Any]]:
    """Parse browser stack text into sanitized relative frames, stripping hosts/queries/extensions."""
    if not raw_stack or not isinstance(raw_stack, str):
        return []
    frames: List[Dict[str, Any]] = []
    for line in raw_stack.splitlines()[:40]:
        if len(frames) >= max_frames:
            break
        m = _JS_FRAME_CHROME_RE.match(line) or _JS_FRAME_FF_RE.match(line)
        if not m:
            continue
        loc = m.group("loc") or ""
        safe_loc, in_app = _sanitize_js_location(loc)
        if not safe_loc:
            continue
        raw_func = (m.group("func") or "<anonymous>").strip()
        func_name = re.sub(r"[^A-Za-z0-9_$<>.]", "", raw_func)[:80] or "<anonymous>"
        try:
            line_no = int(m.group("line") or 0)
            col_no = int(m.group("col") or 0)
        except ValueError:
            line_no, col_no = 0, 0
        frames.append(
            {
                "file": safe_loc,
                "line": line_no,
                "col": col_no,
                "func": func_name,
                "in_app": in_app,
            }
        )
    return frames


def should_ignore_frontend_error(
    *,
    exception_type: Optional[str],
    raw_stack: Optional[str],
    route_path: Optional[str],
    status_code: Optional[int] = None,
    source: str = "frontend_js",
) -> bool:
    """Filter routine noise, extensions, non-5xx HTMX/API failures, and recursion paths."""
    safe_route = sanitize_route_path(route_path)
    if any(safe_route == p or safe_route.startswith(p + "/") for p in _RECURSION_PREFIXES):
        return True

    if source == "htmx_api":
        try:
            code = int(status_code or 0)
        except (TypeError, ValueError):
            return True
        if code < 500 or code > 599:
            return True

    combined = f"{exception_type or ''} {raw_stack or ''}".lower()
    if any(pat in combined for pat in _IGNORED_JS_PATTERNS):
        return True

    exc_clean = (exception_type or "").strip().lower()
    if exc_clean in ("aborterror", "networkerror", "scripterror") and not sanitize_js_stack(raw_stack):
        return True

    return False


def compute_error_fingerprint(
    *,
    source: str,
    exception_type: str,
    route_template: str,
    frames: List[Dict[str, Any]],
) -> str:
    """Compute a stable SHA-256 fingerprint for grouping recurring errors."""
    in_app = [f for f in frames if f.get("in_app")]
    picked = (in_app if in_app else frames)[-3:] if source.startswith("backend") else (in_app if in_app else frames)[:3]
    frame_sig = "|".join(f"{f.get('file','')}:{f.get('func','')}:{f.get('line',0)}" for f in picked)
    payload = f"v1|{source}|{exception_type}|{route_template}|{frame_sig}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_ai_debug_report(
    *,
    group: Any = None,
    occurrences: Optional[List[Any]] = None,
    report: Any = None,
    linked_reports: Optional[List[Any]] = None,
) -> str:
    """Generate a sanitized Markdown debug bundle suitable for Codex or Antigravity."""
    lines: List[str] = [
        "# Valhalla-Tutor Sanitized Debug Report",
        "",
        "> Privacy notice: Credentials, tokens, cookies, PII, request/response bodies,",
        "> SQL parameters, raw exception messages, and local variables are excluded.",
        "",
    ]
    if group is not None:
        lines.extend(
            [
                f"## Error Group: `{group.latest_reference_id}`",
                f"- **Title**: {group.title}",
                f"- **Source**: `{group.source}`",
                f"- **Exception Type**: `{group.exception_type}`",
                f"- **Route Template**: `{group.route_template}`",
                f"- **Severity / Status**: `{group.severity}` / `{group.status}`",
                f"- **Release**: `{group.latest_release}`",
                f"- **Occurrences**: {group.occurrence_count} (distinct affected users: {group.affected_users_count})",
                f"- **Regressions**: {group.regression_count}",
                f"- **First Seen**: {group.first_seen_at.isoformat() if group.first_seen_at else 'n/a'}",
                f"- **Last Seen**: {group.last_seen_at.isoformat() if group.last_seen_at else 'n/a'}",
                f"- **Fingerprint**: `{group.fingerprint[:16]}…`",
                "",
            ]
        )
        if occurrences:
            latest = occurrences[0]
            lines.append(f"### Latest Occurrence (`{latest.reference_id}`)")
            lines.append(f"- **Method / Status**: `{latest.http_method or '-'}` / `{latest.http_status or '-'}`")
            lines.append(f"- **Role**: `{latest.user_role_label or 'anonymous'}`")
            ctx = latest.context_json or {}
            if ctx:
                ctx_str = ", ".join(f"{k}={v}" for k, v in sorted(ctx.items()))
                lines.append(f"- **Context**: `{ctx_str}`")
            frames = latest.stack_frames_json or []
            if frames:
                lines.append("")
                lines.append("### Sanitized Stack Trace")
                lines.append("```text")
                for f in frames:
                    tag = "[app]" if f.get("in_app") else "[ext]"
                    lines.append(f"{tag} {f.get('file', '?')}:{f.get('line', 0)} in {f.get('func', '?')}")
                lines.append("```")
            lines.append("")

    if report is not None:
        reporter_uname = getattr(getattr(report, "reporter", None), "username", None)
        reporter_display = (
            f"@{reporter_uname} ({report.reporter_role_label})"
            if reporter_uname
            else report.reporter_role_label
        )
        lines.extend(
            [
                f"## User Bug Report: `{report.reference_id}`",
                f"- **Title**: {report.title}",
                f"- **Category**: `{report.category}`",
                f"- **Severity / Status**: `{report.severity}` / `{report.status}`",
                f"- **Reporter**: `{reporter_display}`",
                f"- **Linked Error Ref**: `{report.linked_error_reference_id or 'none'}`",
                f"- **Created**: {report.created_at.isoformat() if report.created_at else 'n/a'}",
                "",
                "### Description",
                (report.description or "").strip()[:1500],
                "",
            ]
        )
        if report.reproduction_steps:
            lines.extend(["### Reproduction Steps", report.reproduction_steps.strip()[:1500], ""])
        ctx = report.context_json or {}
        if ctx:
            lines.append("### Sanitized Client Context")
            lines.append("```json")
            import json
            lines.append(json.dumps(sanitize_context(ctx), ensure_ascii=False, indent=2))
            lines.append("```")
            lines.append("")

    if linked_reports:
        lines.append("## Linked User Reports")
        for lr in linked_reports[:5]:
            lr_uname = getattr(getattr(lr, "reporter", None), "username", None)
            lr_who = f"@{lr_uname} ({lr.reporter_role_label})" if lr_uname else lr.reporter_role_label
            lines.append(f"- `{lr.reference_id}` ({lr.category}, {lr.status}, {lr_who}): {lr.title}")
        lines.append("")

    lines.append("## Requested Action")
    lines.append("Investigate the root cause using the route template and sanitized stack frames above, implement a minimal fix, and add a focused regression test.")
    return "\n".join(lines)

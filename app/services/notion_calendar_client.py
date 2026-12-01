import re
import uuid
from datetime import datetime, time, timedelta
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx

from app.core.timezone import get_timezone, to_local, to_utc
from app.models.meeting import MeetingStatus, MeetingType, TutorMeeting

NOTION_API_BASE = "https://api.notion.com/v1"
NOTION_API_VERSION = "2022-06-28"
HTTP_TIMEOUT_SECONDS = 12.0

_HEX32_RE = re.compile(r"([0-9a-fA-F]{32})")
_UUID_RE = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)

_STATUS_LABELS = {
    MeetingStatus.SCHEDULED.value: "Scheduled",
    MeetingStatus.COMPLETED.value: "Completed",
    MeetingStatus.CANCELLED.value: "Cancelled",
    MeetingStatus.STUDENT_ABSENT.value: "Student Absent",
}


class NotionCalendarError(Exception):
    """Raised when Notion API communication fails."""


class NotionCalendarValidationError(ValueError):
    """Raised when Notion configuration values are invalid."""


def normalize_notion_database_id(raw: Optional[str]) -> Optional[str]:
    """Extract and normalize a Notion database UUID from a raw ID or Notion URL."""
    clean = (raw or "").strip()
    if not clean:
        return None

    # Parse path separately so ?v=<view_id> does not shadow the database ID
    target = clean
    if clean.startswith(("http://", "https://")):
        parsed = urlparse(clean)
        target = parsed.path or ""

    m_uuid = _UUID_RE.search(target)
    if m_uuid:
        return str(uuid.UUID(m_uuid.group(1)))

    matches = _HEX32_RE.findall(target)
    if matches:
        return str(uuid.UUID(matches[-1]))

    raise NotionCalendarValidationError("Invalid Notion database ID or URL.")


def _notion_headers(token: str) -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {token.strip()}",
        "Notion-Version": NOTION_API_VERSION,
        "Content-Type": "application/json",
    }


def _extract_notion_error(resp: httpx.Response) -> str:
    try:
        payload = resp.json()
    except Exception:
        return f"Notion API returned HTTP {resp.status_code}."
    if isinstance(payload, dict):
        msg = payload.get("message") or payload.get("code")
        if msg:
            return f"Notion API error ({resp.status_code}): {msg}"
    return f"Notion API returned HTTP {resp.status_code}."


def _extract_plain_text(rich_items: Any) -> str:
    if not isinstance(rich_items, list):
        return ""
    parts: List[str] = []
    for item in rich_items:
        if isinstance(item, dict):
            txt = item.get("plain_text")
            if txt is None and isinstance(item.get("text"), dict):
                txt = item["text"].get("content")
            if txt:
                parts.append(str(txt))
    return "".join(parts).strip()


def test_notion_token(
    *,
    token: str,
    client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """Validate a Notion integration token and return workspace/bot metadata."""
    own_client = client is None
    http_client = client or httpx.Client(timeout=HTTP_TIMEOUT_SECONDS)
    try:
        resp = http_client.get(
            f"{NOTION_API_BASE}/users/me",
            headers=_notion_headers(token),
        )
        if resp.status_code != 200:
            raise NotionCalendarError(_extract_notion_error(resp))
        data = resp.json()
        if not isinstance(data, dict):
            return {}
        bot_info = data.get("bot") if isinstance(data.get("bot"), dict) else {}
        return {
            "bot_id": data.get("id"),
            "bot_name": data.get("name"),
            "workspace_name": bot_info.get("workspace_name") or data.get("name") or "Notion Workspace",
        }
    except NotionCalendarError:
        raise
    except Exception as exc:
        raise NotionCalendarError(f"Failed to connect to Notion: {exc}") from exc
    finally:
        if own_client:
            http_client.close()


def list_notion_databases(
    *,
    token: str,
    client: Optional[httpx.Client] = None,
) -> List[Dict[str, Any]]:
    """Search Notion databases shared with this integration."""
    own_client = client is None
    http_client = client or httpx.Client(timeout=HTTP_TIMEOUT_SECONDS)
    try:
        resp = http_client.post(
            f"{NOTION_API_BASE}/search",
            headers=_notion_headers(token),
            json={
                "filter": {"value": "database", "property": "object"},
                "page_size": 50,
            },
        )
        if resp.status_code != 200:
            raise NotionCalendarError(_extract_notion_error(resp))
        data = resp.json()
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            return []
        databases: List[Dict[str, Any]] = []
        for item in results:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            title = _extract_plain_text(item.get("title")) or "Untitled Database"
            databases.append(
                {
                    "id": str(item["id"]),
                    "title": title,
                    "url": item.get("url"),
                }
            )
        return databases
    except NotionCalendarError:
        raise
    except Exception as exc:
        raise NotionCalendarError(f"Failed to list Notion databases: {exc}") from exc
    finally:
        if own_client:
            http_client.close()


def get_notion_database(
    *,
    token: str,
    database_id: str,
    client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """Fetch a Notion database object including its property schema."""
    own_client = client is None
    http_client = client or httpx.Client(timeout=HTTP_TIMEOUT_SECONDS)
    try:
        resp = http_client.get(
            f"{NOTION_API_BASE}/databases/{database_id}",
            headers=_notion_headers(token),
        )
        if resp.status_code != 200:
            raise NotionCalendarError(_extract_notion_error(resp))
        data = resp.json()
        if not isinstance(data, dict):
            raise NotionCalendarError("Invalid Notion database response.")
        return data
    except NotionCalendarError:
        raise
    except Exception as exc:
        raise NotionCalendarError(f"Failed to fetch Notion database schema: {exc}") from exc
    finally:
        if own_client:
            http_client.close()


def ensure_notion_database_columns(
    *,
    token: str,
    database_id: str,
    date_prop: str = "Date",
    status_prop: Optional[str] = "Status",
    type_prop: Optional[str] = "Type",
    student_prop: Optional[str] = "Student",
    url_prop: Optional[str] = "Meeting Link",
    location_prop: Optional[str] = "Location",
    client: Optional[httpx.Client] = None,
) -> Tuple[Dict[str, Any], List[str]]:
    """Ensure required and optional calendar columns exist on the target Notion database."""
    own_client = client is None
    http_client = client or httpx.Client(timeout=HTTP_TIMEOUT_SECONDS)
    try:
        db_obj = get_notion_database(token=token, database_id=database_id, client=http_client)
        existing_props = db_obj.get("properties") if isinstance(db_obj.get("properties"), dict) else {}

        updates: Dict[str, Any] = {}
        added: List[str] = []

        clean_date = (date_prop or "Date").strip()
        if clean_date and clean_date not in existing_props:
            updates[clean_date] = {"date": {}}
            added.append(clean_date)

        if status_prop and status_prop.strip() and status_prop.strip() not in existing_props:
            col = status_prop.strip()
            updates[col] = {
                "select": {
                    "options": [
                        {"name": "Scheduled", "color": "blue"},
                        {"name": "Completed", "color": "green"},
                        {"name": "Cancelled", "color": "gray"},
                        {"name": "Student Absent", "color": "yellow"},
                    ]
                }
            }
            added.append(col)

        if type_prop and type_prop.strip() and type_prop.strip() not in existing_props:
            col = type_prop.strip()
            updates[col] = {
                "select": {
                    "options": [
                        {"name": "Online", "color": "indigo"},
                        {"name": "Offline", "color": "default"},
                    ]
                }
            }
            added.append(col)

        if student_prop and student_prop.strip() and student_prop.strip() not in existing_props:
            col = student_prop.strip()
            updates[col] = {"rich_text": {}}
            added.append(col)

        if url_prop and url_prop.strip() and url_prop.strip() not in existing_props:
            col = url_prop.strip()
            updates[col] = {"url": {}}
            added.append(col)

        if location_prop and location_prop.strip() and location_prop.strip() not in existing_props:
            col = location_prop.strip()
            updates[col] = {"rich_text": {}}
            added.append(col)

        if not updates:
            return db_obj, []

        resp = http_client.patch(
            f"{NOTION_API_BASE}/databases/{database_id}",
            headers=_notion_headers(token),
            json={"properties": updates},
        )
        if resp.status_code != 200:
            raise NotionCalendarError(_extract_notion_error(resp))
        updated_db = resp.json()
        return (updated_db if isinstance(updated_db, dict) else db_obj), added
    except NotionCalendarError:
        raise
    except Exception as exc:
        raise NotionCalendarError(f"Failed to configure Notion database columns: {exc}") from exc
    finally:
        if own_client:
            http_client.close()


def resolve_database_property_map(
    db_schema: Dict[str, Any],
    *,
    title_prop: str = "Name",
    date_prop: str = "Date",
    status_prop: Optional[str] = "Status",
    type_prop: Optional[str] = "Type",
    student_prop: Optional[str] = "Student",
    url_prop: Optional[str] = "Meeting Link",
    location_prop: Optional[str] = "Location",
) -> Dict[str, Optional[Tuple[str, Dict[str, Any]]]]:
    """Resolve actual Notion database property names and schemas safely."""
    props = db_schema.get("properties") if isinstance(db_schema.get("properties"), dict) else {}

    def _find_by_name_or_type(preferred: Optional[str], allowed_types: Tuple[str, ...], fallback_by_type: bool) -> Optional[Tuple[str, Dict[str, Any]]]:
        clean = (preferred or "").strip()
        if clean and clean in props and isinstance(props[clean], dict):
            if props[clean].get("type") in allowed_types:
                return clean, props[clean]
        if fallback_by_type:
            for name, meta in props.items():
                if isinstance(meta, dict) and meta.get("type") in allowed_types:
                    return name, meta
        return None

    title_match = _find_by_name_or_type(title_prop, ("title",), fallback_by_type=True)
    if not title_match:
        raise NotionCalendarError("Notion database is missing a title property.")

    date_match = _find_by_name_or_type(date_prop, ("date",), fallback_by_type=True)
    if not date_match:
        raise NotionCalendarError(
            f"Notion database has no Date property (expected '{date_prop}'). Add a Date column or click Auto-Setup Database Columns."
        )

    return {
        "title": title_match,
        "date": date_match,
        "status": _find_by_name_or_type(status_prop, ("status", "select"), fallback_by_type=False),
        "type": _find_by_name_or_type(type_prop, ("select", "rich_text"), fallback_by_type=False),
        "student": _find_by_name_or_type(student_prop, ("rich_text",), fallback_by_type=False),
        "url": _find_by_name_or_type(url_prop, ("url", "rich_text"), fallback_by_type=False),
        "location": _find_by_name_or_type(location_prop, ("rich_text",), fallback_by_type=False),
    }


def _match_notion_status_option(meta: Dict[str, Any], target_label: str) -> Optional[str]:
    status_cfg = meta.get("status") if isinstance(meta.get("status"), dict) else {}
    options = status_cfg.get("options") if isinstance(status_cfg.get("options"), list) else []
    option_names = [str(opt.get("name")) for opt in options if isinstance(opt, dict) and opt.get("name")]
    if not option_names:
        return None
    for name in option_names:
        if name.lower() == target_label.lower():
            return name
    synonyms = {
        "Scheduled": ("not started", "to do", "scheduled", "upcoming", "planned"),
        "Completed": ("done", "complete", "completed", "finished"),
        "Cancelled": ("cancelled", "canceled", "archived", "skipped"),
        "Student Absent": ("absent", "missed", "no show"),
    }
    for candidate in synonyms.get(target_label, ()):
        for name in option_names:
            if name.lower() == candidate:
                return name
    return None


def build_notion_page_properties(
    meeting: TutorMeeting,
    prop_map: Dict[str, Optional[Tuple[str, Dict[str, Any]]]],
    *,
    tz_name: str,
    include_private_notes: bool = False,
) -> Dict[str, Any]:
    """Build Notion page properties payload matching the inspected database schema."""
    student_name = meeting.student.full_name if meeting.student else "Student"
    status_val = meeting.status.value if hasattr(meeting.status, "value") else str(meeting.status)
    mtype_val = (
        meeting.meeting_type.value
        if hasattr(meeting.meeting_type, "value")
        else str(meeting.meeting_type)
    )
    status_label = _STATUS_LABELS.get(status_val, status_val.title())
    type_label = "Online" if mtype_val == MeetingType.ONLINE.value else "Offline"

    title_name, _ = prop_map["title"]  # type: ignore[misc]
    date_name, _ = prop_map["date"]  # type: ignore[misc]

    if prop_map.get("status") is None and status_val != MeetingStatus.SCHEDULED.value:
        title_text = f"[{status_label}] Tutoring: {student_name}"
    else:
        title_text = f"Tutoring: {student_name}"

    local_start = to_local(meeting.start_time, tz_name)
    local_end = to_local(meeting.end_time, tz_name)

    props: Dict[str, Any] = {
        title_name: {"title": [{"text": {"content": title_text[:2000]}}]},
        date_name: {
            "date": {
                "start": local_start.isoformat(),
                "end": local_end.isoformat(),
            }
        },
    }

    if prop_map.get("status"):
        st_name, st_meta = prop_map["status"]  # type: ignore[misc]
        st_type = st_meta.get("type")
        if st_type == "select":
            props[st_name] = {"select": {"name": status_label}}
        elif st_type == "status":
            matched = _match_notion_status_option(st_meta, status_label)
            if matched:
                props[st_name] = {"status": {"name": matched}}

    if prop_map.get("type"):
        tp_name, tp_meta = prop_map["type"]  # type: ignore[misc]
        if tp_meta.get("type") == "select":
            props[tp_name] = {"select": {"name": type_label}}
        else:
            props[tp_name] = {"rich_text": [{"text": {"content": type_label}}]}

    if prop_map.get("student"):
        stu_name, _ = prop_map["student"]  # type: ignore[misc]
        props[stu_name] = {"rich_text": [{"text": {"content": student_name[:2000]}}]}

    if prop_map.get("url"):
        url_name, url_meta = prop_map["url"]  # type: ignore[misc]
        clean_url = meeting.meeting_url or None
        if url_meta.get("type") == "url":
            props[url_name] = {"url": clean_url}
        elif clean_url:
            props[url_name] = {"rich_text": [{"text": {"content": clean_url[:2000]}}]}
        else:
            props[url_name] = {"rich_text": []}

    if prop_map.get("location"):
        loc_name, _ = prop_map["location"]  # type: ignore[misc]
        loc_parts: List[str] = []
        if meeting.location:
            loc_parts.append(meeting.location)
        if include_private_notes and meeting.notes:
            loc_parts.append(f"Notes: {meeting.notes}")
        loc_text = " | ".join(loc_parts)
        props[loc_name] = (
            {"rich_text": [{"text": {"content": loc_text[:2000]}}]}
            if loc_text
            else {"rich_text": []}
        )

    return props


def upsert_notion_page(
    *,
    token: str,
    database_id: str,
    prop_map: Dict[str, Optional[Tuple[str, Dict[str, Any]]]],
    meeting: TutorMeeting,
    existing_page_id: Optional[str],
    tz_name: str,
    include_private_notes: bool = False,
    archive_on_cancel: bool = False,
    client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """Create, update, or archive a Notion database page for a TutorMeeting."""
    own_client = client is None
    http_client = client or httpx.Client(timeout=HTTP_TIMEOUT_SECONDS)
    headers = _notion_headers(token)
    status_val = meeting.status.value if hasattr(meeting.status, "value") else str(meeting.status)
    is_cancelled = status_val == MeetingStatus.CANCELLED.value

    try:
        props = build_notion_page_properties(
            meeting,
            prop_map,
            tz_name=tz_name,
            include_private_notes=include_private_notes,
        )

        if existing_page_id:
            patch_body: Dict[str, Any] = {"properties": props}
            if is_cancelled and archive_on_cancel:
                patch_body["archived"] = True
            elif not is_cancelled:
                patch_body["archived"] = False

            patch_resp = http_client.patch(
                f"{NOTION_API_BASE}/pages/{existing_page_id}",
                headers=headers,
                json=patch_body,
            )
            if patch_resp.status_code == 200:
                data = patch_resp.json()
                return data if isinstance(data, dict) else {}
            if patch_resp.status_code != 404:
                raise NotionCalendarError(_extract_notion_error(patch_resp))
            if is_cancelled and archive_on_cancel:
                return {"archived": True, "id": existing_page_id}

        if is_cancelled and archive_on_cancel and not existing_page_id:
            return {"archived": True}

        create_resp = http_client.post(
            f"{NOTION_API_BASE}/pages",
            headers=headers,
            json={
                "parent": {"database_id": database_id},
                "properties": props,
            },
        )
        if create_resp.status_code not in (200, 201):
            raise NotionCalendarError(_extract_notion_error(create_resp))
        data = create_resp.json()
        return data if isinstance(data, dict) else {}
    except NotionCalendarError:
        raise
    except Exception as exc:
        raise NotionCalendarError(f"Failed to sync meeting to Notion: {exc}") from exc
    finally:
        if own_client:
            http_client.close()


def parse_notion_date_value(
    date_obj: Optional[Dict[str, Any]],
    *,
    tz_name: str,
) -> Optional[Tuple[datetime, datetime, bool]]:
    """Parse a Notion date property dict into (start_utc, end_utc, is_all_day)."""
    if not isinstance(date_obj, dict) or not date_obj.get("start"):
        return None
    tz = get_timezone(tz_name)
    start_raw = str(date_obj["start"]).strip()
    end_raw = str(date_obj["end"]).strip() if date_obj.get("end") else None

    if "T" not in start_raw:
        s_date = datetime.strptime(start_raw[:10], "%Y-%m-%d").date()
        if end_raw and "T" not in end_raw:
            e_date_inclusive = datetime.strptime(end_raw[:10], "%Y-%m-%d").date()
            e_date = e_date_inclusive + timedelta(days=1)
        elif end_raw:
            end_dt = datetime.fromisoformat(end_raw.replace("Z", "+00:00"))
            if end_dt.tzinfo is None:
                end_dt = end_dt.replace(tzinfo=tz)
            return to_utc(datetime.combine(s_date, time.min, tzinfo=tz)), to_utc(end_dt), True
        else:
            e_date = s_date + timedelta(days=1)
        if e_date <= s_date:
            e_date = s_date + timedelta(days=1)
        return (
            to_utc(datetime.combine(s_date, time.min, tzinfo=tz)),
            to_utc(datetime.combine(e_date, time.min, tzinfo=tz)),
            True,
        )

    start_parsed = datetime.fromisoformat(start_raw.replace("Z", "+00:00"))
    if start_parsed.tzinfo is None:
        start_parsed = start_parsed.replace(tzinfo=tz)
    start_utc = to_utc(start_parsed)

    if end_raw:
        if "T" not in end_raw:
            e_date = datetime.strptime(end_raw[:10], "%Y-%m-%d").date() + timedelta(days=1)
            end_utc = to_utc(datetime.combine(e_date, time.min, tzinfo=tz))
        else:
            end_parsed = datetime.fromisoformat(end_raw.replace("Z", "+00:00"))
            if end_parsed.tzinfo is None:
                end_parsed = end_parsed.replace(tzinfo=tz)
            end_utc = to_utc(end_parsed)
    else:
        end_utc = start_utc + timedelta(hours=1)

    if end_utc <= start_utc:
        end_utc = start_utc + timedelta(minutes=30)
    return start_utc, end_utc, False


def extract_notion_page_fields(
    page: Dict[str, Any],
    prop_map: Dict[str, Optional[Tuple[str, Dict[str, Any]]]],
    *,
    tz_name: str,
) -> Optional[Dict[str, Any]]:
    """Extract normalized event fields from a Notion page response."""
    if not isinstance(page, dict) or not page.get("id"):
        return None
    if page.get("archived") or page.get("in_trash"):
        return None
    props = page.get("properties") if isinstance(page.get("properties"), dict) else {}

    title_name, _ = prop_map["title"]  # type: ignore[misc]
    date_name, _ = prop_map["date"]  # type: ignore[misc]

    date_prop_val = props.get(date_name) if isinstance(props.get(date_name), dict) else {}
    parsed_times = parse_notion_date_value(date_prop_val.get("date"), tz_name=tz_name)
    if not parsed_times:
        return None
    start_utc, end_utc, is_all_day = parsed_times

    title_prop_val = props.get(title_name) if isinstance(props.get(title_name), dict) else {}
    title = _extract_plain_text(title_prop_val.get("title")) or "Notion Event"

    status_val: Optional[str] = None
    if prop_map.get("status"):
        st_name, _ = prop_map["status"]  # type: ignore[misc]
        st_obj = props.get(st_name) if isinstance(props.get(st_name), dict) else {}
        st_type = st_obj.get("type")
        if st_type == "status" and isinstance(st_obj.get("status"), dict):
            status_val = st_obj["status"].get("name")
        elif st_type == "select" and isinstance(st_obj.get("select"), dict):
            status_val = st_obj["select"].get("name")

    location_val: Optional[str] = None
    if prop_map.get("location"):
        loc_name, _ = prop_map["location"]  # type: ignore[misc]
        loc_obj = props.get(loc_name) if isinstance(props.get(loc_name), dict) else {}
        location_val = _extract_plain_text(loc_obj.get("rich_text")) or None

    return {
        "external_id": str(page["id"]),
        "title": title[:500],
        "start_time": start_utc,
        "end_time": end_utc,
        "is_all_day": is_all_day,
        "status": status_val[:64] if status_val else None,
        "location": location_val[:500] if location_val else None,
        "external_url": page.get("url"),
        "remote_updated_at": page.get("last_edited_time"),
    }


def query_notion_events(
    *,
    token: str,
    database_id: str,
    date_prop_name: str,
    time_min: datetime,
    time_max: datetime,
    client: Optional[httpx.Client] = None,
) -> List[Dict[str, Any]]:
    """Query Notion database pages whose date falls within [time_min, time_max]."""
    own_client = client is None
    http_client = client or httpx.Client(timeout=HTTP_TIMEOUT_SECONDS)
    headers = _notion_headers(token)
    pages: List[Dict[str, Any]] = []
    start_cursor: Optional[str] = None

    try:
        for _ in range(10):
            body: Dict[str, Any] = {
                "filter": {
                    "and": [
                        {
                            "property": date_prop_name,
                            "date": {"on_or_after": to_utc(time_min).date().isoformat()},
                        },
                        {
                            "property": date_prop_name,
                            "date": {"on_or_before": to_utc(time_max).date().isoformat()},
                        },
                    ]
                },
                "page_size": 100,
            }
            if start_cursor:
                body["start_cursor"] = start_cursor

            resp = http_client.post(
                f"{NOTION_API_BASE}/databases/{database_id}/query",
                headers=headers,
                json=body,
            )
            if resp.status_code != 200:
                raise NotionCalendarError(_extract_notion_error(resp))
            data = resp.json()
            if not isinstance(data, dict):
                break
            results = data.get("results") or []
            if isinstance(results, list):
                pages.extend(item for item in results if isinstance(item, dict))
            if not data.get("has_more"):
                break
            start_cursor = data.get("next_cursor")
            if not start_cursor:
                break
        return pages
    except NotionCalendarError:
        raise
    except Exception as exc:
        raise NotionCalendarError(f"Failed to query Notion database events: {exc}") from exc
    finally:
        if own_client:
            http_client.close()

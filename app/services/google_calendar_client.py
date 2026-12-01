from datetime import datetime, time, timedelta
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlencode

import httpx

from app.core.timezone import get_timezone, to_local, to_utc
from app.models.meeting import MeetingStatus, MeetingType, TutorMeeting

GOOGLE_OAUTH_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_CALENDAR_API_BASE = "https://www.googleapis.com/calendar/v3"
GOOGLE_CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar"
HTTP_TIMEOUT_SECONDS = 12.0


class GoogleCalendarError(Exception):
    """Raised when Google Calendar API or OAuth communication fails."""


def build_google_oauth_authorize_url(
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
) -> str:
    """Build the Google OAuth 2.0 consent URL for Calendar access."""
    params = {
        "client_id": client_id.strip(),
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": GOOGLE_CALENDAR_SCOPE,
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    return f"{GOOGLE_OAUTH_AUTH_URL}?{urlencode(params)}"


def _extract_google_error_message(resp: httpx.Response) -> str:
    try:
        payload = resp.json()
    except Exception:
        return f"Google API returned HTTP {resp.status_code}."
    if isinstance(payload, dict):
        if isinstance(payload.get("error"), dict):
            msg = payload["error"].get("message") or payload["error"].get("status")
            if msg:
                return f"Google API error ({resp.status_code}): {msg}"
        desc = payload.get("error_description") or payload.get("error")
        if desc:
            return f"Google OAuth error ({resp.status_code}): {desc}"
    return f"Google API returned HTTP {resp.status_code}."


def exchange_google_auth_code(
    *,
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str,
    client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """Exchange an OAuth authorization code for access and refresh tokens."""
    own_client = client is None
    http_client = client or httpx.Client(timeout=HTTP_TIMEOUT_SECONDS)
    try:
        resp = http_client.post(
            GOOGLE_OAUTH_TOKEN_URL,
            data={
                "code": code.strip(),
                "client_id": client_id.strip(),
                "client_secret": client_secret.strip(),
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        if resp.status_code != 200:
            raise GoogleCalendarError(_extract_google_error_message(resp))
        data = resp.json()
        if not isinstance(data, dict) or not data.get("access_token"):
            raise GoogleCalendarError("Google OAuth response did not include an access token.")
        return data
    except GoogleCalendarError:
        raise
    except Exception as exc:
        raise GoogleCalendarError(f"Failed to exchange Google OAuth code: {exc}") from exc
    finally:
        if own_client:
            http_client.close()


def refresh_google_access_token(
    *,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """Use a saved refresh token to obtain a fresh Google access token."""
    own_client = client is None
    http_client = client or httpx.Client(timeout=HTTP_TIMEOUT_SECONDS)
    try:
        resp = http_client.post(
            GOOGLE_OAUTH_TOKEN_URL,
            data={
                "client_id": client_id.strip(),
                "client_secret": client_secret.strip(),
                "refresh_token": refresh_token.strip(),
                "grant_type": "refresh_token",
            },
        )
        if resp.status_code != 200:
            raise GoogleCalendarError(_extract_google_error_message(resp))
        data = resp.json()
        if not isinstance(data, dict) or not data.get("access_token"):
            raise GoogleCalendarError("Google token refresh did not return an access token.")
        return data
    except GoogleCalendarError:
        raise
    except Exception as exc:
        raise GoogleCalendarError(f"Failed to refresh Google access token: {exc}") from exc
    finally:
        if own_client:
            http_client.close()


def get_primary_calendar_info(
    *,
    access_token: str,
    client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """Fetch metadata for the authenticated Google user's primary calendar."""
    own_client = client is None
    http_client = client or httpx.Client(timeout=HTTP_TIMEOUT_SECONDS)
    try:
        resp = http_client.get(
            f"{GOOGLE_CALENDAR_API_BASE}/calendars/primary",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if resp.status_code != 200:
            raise GoogleCalendarError(_extract_google_error_message(resp))
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except GoogleCalendarError:
        raise
    except Exception as exc:
        raise GoogleCalendarError(f"Failed to fetch Google primary calendar info: {exc}") from exc
    finally:
        if own_client:
            http_client.close()


def list_google_calendars(
    *,
    access_token: str,
    client: Optional[httpx.Client] = None,
) -> List[Dict[str, Any]]:
    """List calendars accessible to the authenticated Google account."""
    own_client = client is None
    http_client = client or httpx.Client(timeout=HTTP_TIMEOUT_SECONDS)
    try:
        resp = http_client.get(
            f"{GOOGLE_CALENDAR_API_BASE}/users/me/calendarList",
            headers={"Authorization": f"Bearer {access_token}"},
            params={"minAccessRole": "reader"},
        )
        if resp.status_code != 200:
            raise GoogleCalendarError(_extract_google_error_message(resp))
        data = resp.json()
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return []
        calendars: List[Dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            calendars.append(
                {
                    "id": str(item["id"]),
                    "summary": str(item.get("summary") or item["id"]),
                    "primary": bool(item.get("primary")),
                    "access_role": str(item.get("accessRole") or ""),
                }
            )
        return calendars
    except GoogleCalendarError:
        raise
    except Exception as exc:
        raise GoogleCalendarError(f"Failed to list Google Calendars: {exc}") from exc
    finally:
        if own_client:
            http_client.close()


def build_google_event_payload(
    meeting: TutorMeeting,
    *,
    tz_name: str,
    invite_students: bool = False,
    include_private_notes: bool = False,
) -> Dict[str, Any]:
    """Convert a TutorMeeting into a Google Calendar API Event resource."""
    student_name = meeting.student.full_name if meeting.student else "Student"
    status_val = meeting.status.value if hasattr(meeting.status, "value") else str(meeting.status)
    mtype_val = (
        meeting.meeting_type.value
        if hasattr(meeting.meeting_type, "value")
        else str(meeting.meeting_type)
    )

    if status_val == MeetingStatus.COMPLETED.value:
        summary = f"[Completed] Tutoring: {student_name}"
    elif status_val == MeetingStatus.STUDENT_ABSENT.value:
        summary = f"[Absent] Tutoring: {student_name}"
    elif status_val == MeetingStatus.CANCELLED.value:
        summary = f"[Cancelled] Tutoring: {student_name}"
    else:
        summary = f"Tutoring: {student_name}"

    location_val = ""
    if mtype_val == MeetingType.ONLINE.value and meeting.meeting_url:
        location_val = meeting.meeting_url
    elif meeting.location:
        location_val = meeting.location

    desc_lines = [
        f"Student: {student_name}",
        f"Type: {'Online' if mtype_val == MeetingType.ONLINE.value else 'Offline'}",
        f"Status: {status_val}",
    ]
    if meeting.meeting_url:
        desc_lines.append(f"Meeting Link: {meeting.meeting_url}")
    if meeting.location:
        desc_lines.append(f"Location: {meeting.location}")
    if include_private_notes and meeting.notes:
        desc_lines.append(f"\nNotes:\n{meeting.notes}")
    desc_lines.append(f"\n[Valhalla Tutor ID: {meeting.id}]")

    local_start = to_local(meeting.start_time, tz_name)
    local_end = to_local(meeting.end_time, tz_name)

    payload: Dict[str, Any] = {
        "summary": summary,
        "description": "\n".join(desc_lines),
        "start": {"dateTime": local_start.isoformat(), "timeZone": tz_name},
        "end": {"dateTime": local_end.isoformat(), "timeZone": tz_name},
        "extendedProperties": {
            "private": {
                "valhallaMeetingId": str(meeting.id),
                "valhallaTutorId": str(meeting.tutor_id),
            }
        },
    }
    if location_val:
        payload["location"] = location_val
    if invite_students and meeting.student and meeting.student.email:
        payload["attendees"] = [
            {
                "email": meeting.student.email,
                "displayName": student_name,
            }
        ]
    return payload


def upsert_google_event(
    *,
    access_token: str,
    calendar_id: str,
    meeting: TutorMeeting,
    existing_event_id: Optional[str],
    tz_name: str,
    invite_students: bool = False,
    include_private_notes: bool = False,
    delete_on_cancel: bool = True,
    client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """Create, update, or delete a Google Calendar event for a TutorMeeting."""
    own_client = client is None
    http_client = client or httpx.Client(timeout=HTTP_TIMEOUT_SECONDS)
    encoded_cal_id = quote(calendar_id.strip(), safe="")
    events_url = f"{GOOGLE_CALENDAR_API_BASE}/calendars/{encoded_cal_id}/events"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    status_val = meeting.status.value if hasattr(meeting.status, "value") else str(meeting.status)

    try:
        if status_val == MeetingStatus.CANCELLED.value and delete_on_cancel:
            if not existing_event_id:
                return {"deleted": True}
            encoded_ev_id = quote(existing_event_id.strip(), safe="")
            del_resp = http_client.delete(
                f"{events_url}/{encoded_ev_id}",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if del_resp.status_code not in (200, 204, 404, 410):
                raise GoogleCalendarError(_extract_google_error_message(del_resp))
            return {"deleted": True}

        payload = build_google_event_payload(
            meeting,
            tz_name=tz_name,
            invite_students=invite_students,
            include_private_notes=include_private_notes,
        )

        if existing_event_id:
            encoded_ev_id = quote(existing_event_id.strip(), safe="")
            patch_resp = http_client.patch(
                f"{events_url}/{encoded_ev_id}",
                headers=headers,
                json=payload,
            )
            if patch_resp.status_code == 200:
                data = patch_resp.json()
                return data if isinstance(data, dict) else {}
            if patch_resp.status_code not in (404, 410):
                raise GoogleCalendarError(_extract_google_error_message(patch_resp))
            if status_val == MeetingStatus.CANCELLED.value:
                return {"deleted": True}

        post_resp = http_client.post(
            events_url,
            headers=headers,
            json=payload,
        )
        if post_resp.status_code not in (200, 201):
            raise GoogleCalendarError(_extract_google_error_message(post_resp))
        data = post_resp.json()
        return data if isinstance(data, dict) else {}
    except GoogleCalendarError:
        raise
    except Exception as exc:
        raise GoogleCalendarError(f"Failed to sync event to Google Calendar: {exc}") from exc
    finally:
        if own_client:
            http_client.close()


def parse_google_event_times(
    event_data: Dict[str, Any],
    *,
    tz_name: str,
) -> Optional[Tuple[datetime, datetime, bool]]:
    """Parse Google Calendar start/end dict into (start_utc, end_utc, is_all_day)."""
    start_obj = event_data.get("start") or {}
    end_obj = event_data.get("end") or {}
    tz = get_timezone(tz_name)

    start_dt_str = start_obj.get("dateTime")
    end_dt_str = end_obj.get("dateTime")
    if start_dt_str:
        start_parsed = datetime.fromisoformat(str(start_dt_str).replace("Z", "+00:00"))
        if start_parsed.tzinfo is None:
            start_parsed = start_parsed.replace(tzinfo=tz)
        start_utc = to_utc(start_parsed)
        if end_dt_str:
            end_parsed = datetime.fromisoformat(str(end_dt_str).replace("Z", "+00:00"))
            if end_parsed.tzinfo is None:
                end_parsed = end_parsed.replace(tzinfo=tz)
            end_utc = to_utc(end_parsed)
        else:
            end_utc = start_utc + timedelta(hours=1)
        if end_utc <= start_utc:
            end_utc = start_utc + timedelta(minutes=30)
        return start_utc, end_utc, False

    start_date_str = start_obj.get("date")
    end_date_str = end_obj.get("date")
    if start_date_str:
        s_date = datetime.strptime(str(start_date_str)[:10], "%Y-%m-%d").date()
        e_date = (
            datetime.strptime(str(end_date_str)[:10], "%Y-%m-%d").date()
            if end_date_str
            else s_date + timedelta(days=1)
        )
        if e_date <= s_date:
            e_date = s_date + timedelta(days=1)
        start_utc = to_utc(datetime.combine(s_date, time.min, tzinfo=tz))
        end_utc = to_utc(datetime.combine(e_date, time.min, tzinfo=tz))
        return start_utc, end_utc, True

    return None


def fetch_google_events(
    *,
    access_token: str,
    calendar_id: str,
    time_min: datetime,
    time_max: datetime,
    client: Optional[httpx.Client] = None,
) -> List[Dict[str, Any]]:
    """Fetch expanded Google Calendar events within [time_min, time_max]."""
    own_client = client is None
    http_client = client or httpx.Client(timeout=HTTP_TIMEOUT_SECONDS)
    headers = {"Authorization": f"Bearer {access_token}"}
    events: List[Dict[str, Any]] = []
    page_token: Optional[str] = None

    try:
        for _ in range(10):
            params: Dict[str, Any] = {
                "singleEvents": "true",
                "orderBy": "startTime",
                "timeMin": to_utc(time_min).isoformat(),
                "timeMax": to_utc(time_max).isoformat(),
                "maxResults": 250,
            }
            if page_token:
                params["pageToken"] = page_token

            resp = http_client.get(
                f"{GOOGLE_CALENDAR_API_BASE}/calendars/{quote(calendar_id.strip(), safe='')}/events",
                headers=headers,
                params=params,
            )
            if resp.status_code != 200:
                raise GoogleCalendarError(_extract_google_error_message(resp))
            data = resp.json()
            if not isinstance(data, dict):
                break
            items = data.get("items") or []
            if isinstance(items, list):
                events.extend(item for item in items if isinstance(item, dict))
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        return events
    except GoogleCalendarError:
        raise
    except Exception as exc:
        raise GoogleCalendarError(f"Failed to fetch Google Calendar events: {exc}") from exc
    finally:
        if own_client:
            http_client.close()

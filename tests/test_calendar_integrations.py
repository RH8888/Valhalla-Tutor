import json
import uuid
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.i18n import LOCALE_COOKIE_NAME
from app.core.timezone import now_utc, to_utc
from app.models.calendar_integration import (
    CalendarMeetingSyncLink,
    CalendarProvider,
    ExternalCalendarEvent,
)
from app.models.meeting import MeetingStatus, MeetingType, TutorMeeting
from app.models.user import User, UserRole
from app.services.calendar_integration_service import (
    OAUTH_STATE_COOKIE_NAME,
    get_or_create_calendar_settings,
    run_scheduled_calendar_sync_tick,
    setup_notion_database_columns,
    sync_all_for_tutor,
    sync_google_for_tutor,
    sync_meeting_outbound,
    sync_notion_for_tutor,
    test_notion_connection as verify_notion_connection,
    update_calendar_settings,
)
from app.services.meeting_service import MeetingOverlapError, create_meeting, reschedule_meeting
from app.services.notion_calendar_client import (
    NotionCalendarValidationError,
    normalize_notion_database_id,
)
from app.services.scheduler_service import generate_weekly_proposal
from app.core.security import hash_password
from app.services.telegram_backup_service import decrypt_secret


def test_notion_database_id_normalization():
    raw_hex = "1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d"
    expected = "1a2b3c4d-5e6f-7a8b-9c0d-1e2f3a4b5c6d"
    assert normalize_notion_database_id(raw_hex) == expected
    assert normalize_notion_database_id(expected.upper()) == expected
    url = f"https://www.notion.so/myws/Tutor-Calendar-{raw_hex}?v=99999999999999999999999999999999"
    assert normalize_notion_database_id(url) == expected
    assert normalize_notion_database_id("") is None
    with pytest.raises(NotionCalendarValidationError):
        normalize_notion_database_id("not-a-valid-notion-id")


def test_calendar_settings_auth_csrf_and_secret_masking(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    tutor_session,
    student_session,
):
    assert client.get("/tutor/settings/calendar").status_code == 401

    s_token, _ = student_session
    assert (
        client.get(
            "/tutor/settings/calendar",
            cookies={SESSION_COOKIE_NAME: s_token},
        ).status_code
        == 403
    )

    t_token, t_rec = tutor_session
    assert (
        client.post(
            "/tutor/settings/calendar",
            cookies={SESSION_COOKIE_NAME: t_token},
            data={"google_enabled": "1"},
            follow_redirects=False,
        ).status_code
        == 403
    )

    g_secret = "GOCSPX-super_secret_google_1234"
    g_refresh = "1//0e-refresh-token-secret-5678"
    n_token = "ntn_super_secret_notion_9012"
    db_id_hex = "1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d"

    resp = client.post(
        "/tutor/settings/calendar",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={
            "csrf_token": t_rec.csrf_token,
            "auto_sync_enabled": "1",
            "background_sync_enabled": "1",
            "sync_interval_minutes": "30",
            "respect_external_busy": "1",
            "google_enabled": "1",
            "google_sync_direction": "two_way",
            "google_client_id": "12345.apps.googleusercontent.com",
            "google_client_secret": g_secret,
            "google_refresh_token": g_refresh,
            "google_calendar_id": "primary",
            "google_delete_on_cancel": "1",
            "notion_enabled": "1",
            "notion_sync_direction": "two_way",
            "notion_token": n_token,
            "notion_database_id": f"https://www.notion.so/ws/{db_id_hex}?v=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "msg=" in resp.headers["location"]

    page = client.get(
        "/tutor/settings/calendar",
        cookies={SESSION_COOKIE_NAME: t_token},
    )
    assert page.status_code == 200
    assert g_secret not in page.text
    assert g_refresh not in page.text
    assert n_token not in page.text
    assert "••••1234" in page.text
    assert "••••5678" in page.text
    assert "••••9012" in page.text
    assert "1a2b3c4d-5e6f-7a8b-9c0d-1e2f3a4b5c6d" in page.text

    rec = get_or_create_calendar_settings(db_session, tutor_user.id)
    assert decrypt_secret(rec.google_client_secret_encrypted) == g_secret
    assert decrypt_secret(rec.google_refresh_token_encrypted) == g_refresh
    assert decrypt_secret(rec.notion_token_encrypted) == n_token
    assert rec.background_sync_enabled is True
    assert rec.sync_interval_minutes == 30
    assert rec.next_sync_at is not None

    # Saving again with blank secret fields preserves encrypted secrets
    client.post(
        "/tutor/settings/calendar",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={
            "csrf_token": t_rec.csrf_token,
            "sync_interval_minutes": "15",
            "google_sync_direction": "push",
            "google_client_id": "12345.apps.googleusercontent.com",
            "google_client_secret": "",
            "google_refresh_token": "",
            "notion_sync_direction": "pull",
            "notion_token": "",
            "notion_database_id": db_id_hex,
        },
        follow_redirects=False,
    )
    db_session.refresh(rec)
    assert decrypt_secret(rec.google_client_secret_encrypted) == g_secret
    assert decrypt_secret(rec.notion_token_encrypted) == n_token
    assert rec.google_sync_direction == "push"
    assert rec.notion_sync_direction == "pull"

    # Clearing secrets removes them
    client.post(
        "/tutor/settings/calendar",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={
            "csrf_token": t_rec.csrf_token,
            "sync_interval_minutes": "15",
            "google_sync_direction": "two_way",
            "notion_sync_direction": "two_way",
            "clear_google_client_secret": "1",
            "clear_google_refresh_token": "1",
            "clear_notion_token": "1",
        },
        follow_redirects=False,
    )
    db_session.refresh(rec)
    assert rec.google_client_secret_encrypted is None
    assert rec.google_refresh_token_encrypted is None
    assert rec.notion_token_encrypted is None


def test_google_oauth_connect_and_callback_flow(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    tutor_session,
    monkeypatch,
):
    t_token, _ = tutor_session
    update_calendar_settings(
        db_session,
        tutor_user.id,
        auto_sync_enabled=True,
        background_sync_enabled=False,
        sync_interval_minutes=15,
        respect_external_busy=False,
        include_private_notes=False,
        public_base_url="https://valhalla.example.com",
        google_enabled=False,
        google_sync_direction="two_way",
        google_client_id="client-abc",
        google_client_secret="GOCSPX-secret-abc",
    )

    connect_resp = client.get(
        "/tutor/settings/calendar/google/connect",
        cookies={SESSION_COOKIE_NAME: t_token},
        follow_redirects=False,
    )
    assert connect_resp.status_code == 302
    loc = connect_resp.headers["location"]
    assert loc.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    parsed = urlparse(loc)
    qs = parse_qs(parsed.query)
    assert qs["client_id"] == ["client-abc"]
    assert qs["redirect_uri"] == ["https://valhalla.example.com/tutor/settings/calendar/google/callback"]
    state_val = qs["state"][0]
    assert connect_resp.cookies.get(OAUTH_STATE_COOKIE_NAME) == state_val

    # Invalid state must fail cleanly
    bad_cb = client.get(
        f"/tutor/settings/calendar/google/callback?code=auth123&state=tampered",
        cookies={
            SESSION_COOKIE_NAME: t_token,
            OAUTH_STATE_COOKIE_NAME: state_val,
        },
        follow_redirects=False,
    )
    assert bad_cb.status_code == 303
    assert "err=" in bad_cb.headers["location"]

    # Mock token exchange and primary calendar fetch
    def _mock_exchange(**kwargs):
        assert kwargs["code"] == "auth-code-999"
        assert kwargs["redirect_uri"] == "https://valhalla.example.com/tutor/settings/calendar/google/callback"
        return {
            "access_token": "ya29.mock-access-token",
            "refresh_token": "1//0e-mock-refresh-token",
            "expires_in": 3600,
        }

    monkeypatch.setattr(
        "app.services.calendar_integration_service.exchange_google_auth_code",
        _mock_exchange,
    )
    monkeypatch.setattr(
        "app.services.calendar_integration_service.get_primary_calendar_info",
        lambda **kwargs: {"id": "tutor@gmail.com", "summary": "Tutor Primary"},
    )

    good_cb = client.get(
        f"/tutor/settings/calendar/google/callback?code=auth-code-999&state={state_val}",
        cookies={
            SESSION_COOKIE_NAME: t_token,
            OAUTH_STATE_COOKIE_NAME: state_val,
        },
        follow_redirects=False,
    )
    assert good_cb.status_code == 303
    assert "msg=" in good_cb.headers["location"]

    rec = get_or_create_calendar_settings(db_session, tutor_user.id)
    assert rec.google_enabled is True
    assert rec.google_account_email == "tutor@gmail.com"
    assert decrypt_secret(rec.google_refresh_token_encrypted) == "1//0e-mock-refresh-token"
    assert decrypt_secret(rec.google_access_token_encrypted) == "ya29.mock-access-token"


def test_google_calendar_push_pull_two_way_and_privacy(
    db_session: Session,
    tutor_user: User,
    student_user: User,
):
    rec = update_calendar_settings(
        db_session,
        tutor_user.id,
        auto_sync_enabled=True,
        background_sync_enabled=False,
        sync_interval_minutes=15,
        respect_external_busy=False,
        include_private_notes=False,
        public_base_url=None,
        google_enabled=True,
        google_sync_direction="two_way",
        google_client_id="cid-1",
        google_client_secret="GOCSPX-csec-1",
        google_refresh_token="1//0e-rt-1",
        google_calendar_id="primary",
        google_invite_students=True,
        google_delete_on_cancel=True,
    )
    rec.google_access_token_encrypted = None
    db_session.commit()

    m_date = date.today() + timedelta(days=3)
    meeting = create_meeting(
        db=db_session,
        tutor=tutor_user,
        student_id=student_user.id,
        meeting_date=m_date,
        start_time_obj=time(14, 0),
        duration_minutes=60,
        meeting_type=MeetingType.ONLINE,
        meeting_url="https://meet.valhalla.local/room1",
        notes="TOP_SECRET_PRIVATE_TUTOR_NOTE",
    )

    captured_requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        ct = request.headers.get("content-type", "")
        body = (
            json.loads(request.content.decode("utf-8"))
            if request.content and "application/json" in ct
            else None
        )
        captured_requests.append((request.method, url, body))

        if request.method == "POST" and url == "https://oauth2.googleapis.com/token":
            return httpx.Response(
                200,
                json={"access_token": "ya29.fresh-token", "expires_in": 3600},
            )
        if request.method == "POST" and url.endswith("/calendars/primary/events"):
            return httpx.Response(
                201,
                json={
                    "id": "gcal-ev-101",
                    "htmlLink": "https://calendar.google.com/event?eid=gcal-ev-101",
                    "updated": "2026-12-01T10:00:00Z",
                },
            )
        if request.method == "GET" and "/calendars/primary/events" in url:
            ext_start = (now_utc() + timedelta(days=2)).replace(hour=10, minute=0, second=0, microsecond=0)
            ext_end = ext_start + timedelta(hours=1)
            return httpx.Response(
                200,
                json={
                    "items": [
                        # Valhalla's own event should NOT become an ExternalCalendarEvent
                        {
                            "id": "gcal-ev-101",
                            "summary": "Tutoring: Student One",
                            "start": {"dateTime": to_utc(meeting.start_time).isoformat()},
                            "end": {"dateTime": to_utc(meeting.end_time).isoformat()},
                            "updated": "2026-12-01T10:00:00Z",
                            "extendedProperties": {"private": {"valhallaMeetingId": str(meeting.id)}},
                        },
                        # External timed Google event
                        {
                            "id": "gcal-ext-dentist",
                            "summary": "Dentist Appointment",
                            "location": "Clinic A",
                            "description": "Routine checkup",
                            "status": "confirmed",
                            "htmlLink": "https://calendar.google.com/event?eid=dentist",
                            "start": {"dateTime": ext_start.isoformat()},
                            "end": {"dateTime": ext_end.isoformat()},
                            "updated": "2026-12-01T09:00:00Z",
                        },
                    ]
                },
            )
        if request.method == "DELETE" and url.endswith("/calendars/primary/events/gcal-ev-101"):
            return httpx.Response(204)
        raise AssertionError(f"Unexpected request: {request.method} {url}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as mock_client:
        ok, msg = sync_google_for_tutor(db_session, tutor_user, client=mock_client)
        assert ok is True, msg
        assert "1 pushed, 1 external" in msg

        # Verify privacy: private notes excluded, student email invited
        post_ev_reqs = [r for r in captured_requests if r[0] == "POST" and "/calendars/primary/events" in r[1]]
        assert len(post_ev_reqs) == 1
        sent_payload = post_ev_reqs[0][2]
        assert "TOP_SECRET_PRIVATE_TUTOR_NOTE" not in sent_payload["description"]
        assert sent_payload["attendees"] == [{"email": student_user.email, "displayName": student_user.full_name}]

        # Verify sync link & external event persisted
        link = db_session.query(CalendarMeetingSyncLink).filter_by(meeting_id=meeting.id, provider="google").one()
        assert link.external_id == "gcal-ev-101"
        ext_ev = db_session.query(ExternalCalendarEvent).filter_by(tutor_id=tutor_user.id, provider="google").one()
        assert ext_ev.title == "Dentist Appointment"

        # Now cancel meeting and verify Google Calendar event gets deleted
        meeting.status = MeetingStatus.CANCELLED
        meeting.updated_at = now_utc()
        db_session.commit()
        sync_meeting_outbound(db_session, tutor=tutor_user, meeting=meeting, client=mock_client)
        assert (
            db_session.query(CalendarMeetingSyncLink)
            .filter_by(meeting_id=meeting.id, provider="google")
            .first()
            is None
        )
        assert any(r[0] == "DELETE" and "gcal-ev-101" in r[1] for r in captured_requests)


def test_google_two_way_pull_reschedules_meeting(
    db_session: Session,
    tutor_user: User,
    student_user: User,
):
    update_calendar_settings(
        db_session,
        tutor_user.id,
        auto_sync_enabled=True,
        background_sync_enabled=False,
        sync_interval_minutes=15,
        respect_external_busy=False,
        include_private_notes=False,
        public_base_url=None,
        google_enabled=True,
        google_sync_direction="two_way",
        google_client_id="cid-2",
        google_client_secret="GOCSPX-csec-2",
        google_refresh_token="1//0e-rt-2",
        google_calendar_id="primary",
    )

    m_date = date.today() + timedelta(days=4)
    meeting = create_meeting(
        db=db_session,
        tutor=tutor_user,
        student_id=student_user.id,
        meeting_date=m_date,
        start_time_obj=time(14, 0),
        duration_minutes=60,
        meeting_type=MeetingType.ONLINE,
    )
    # Seed existing link with older synced timestamp
    link = CalendarMeetingSyncLink(
        meeting_id=meeting.id,
        tutor_id=tutor_user.id,
        provider="google",
        external_id="gcal-linked-2way",
        external_container_id="primary",
        external_etag_or_updated="2026-11-30T10:00:00Z",
        last_synced_at=now_utc(),
    )
    db_session.add(link)
    db_session.commit()

    # Remote event moved +2 hours and edited in the future relative to meeting.updated_at
    remote_start = to_utc(meeting.start_time) + timedelta(hours=2)
    remote_end = remote_start + timedelta(minutes=90)
    future_edit = (now_utc() + timedelta(minutes=5)).isoformat()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "POST" and url == "https://oauth2.googleapis.com/token":
            return httpx.Response(200, json={"access_token": "ya29.tok2", "expires_in": 3600})
        if request.method == "GET" and "/calendars/primary/events" in url:
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "gcal-linked-2way",
                            "summary": f"Tutoring: {student_user.full_name}",
                            "start": {"dateTime": remote_start.isoformat()},
                            "end": {"dateTime": remote_end.isoformat()},
                            "updated": future_edit,
                            "extendedProperties": {"private": {"valhallaMeetingId": str(meeting.id)}},
                        }
                    ]
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {url}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as mock_client:
        ok, msg = sync_google_for_tutor(db_session, tutor_user, client=mock_client)
        assert ok is True, msg
        assert "1 updated" in msg

    db_session.refresh(meeting)
    assert to_utc(meeting.start_time) == to_utc(remote_start)
    assert meeting.duration_minutes == 90
    assert len(meeting.reschedule_history) == 1
    assert "Google Calendar" in (meeting.reschedule_history[0].reason or "")


def test_notion_setup_push_pull_and_two_way(
    db_session: Session,
    tutor_user: User,
    student_user: User,
):
    notion_db_id = "1a2b3c4d-5e6f-7a8b-9c0d-1e2f3a4b5c6d"
    update_calendar_settings(
        db_session,
        tutor_user.id,
        auto_sync_enabled=True,
        background_sync_enabled=False,
        sync_interval_minutes=15,
        respect_external_busy=False,
        include_private_notes=False,
        public_base_url=None,
        google_enabled=False,
        google_sync_direction="two_way",
        google_client_id=None,
        google_client_secret=None,
        notion_enabled=True,
        notion_sync_direction="two_way",
        notion_token="ntn_test_token_1234",
        notion_database_id=notion_db_id,
    )

    m_date = date.today() + timedelta(days=5)
    meeting = create_meeting(
        db=db_session,
        tutor=tutor_user,
        student_id=student_user.id,
        meeting_date=m_date,
        start_time_obj=time(16, 0),
        duration_minutes=45,
        meeting_type=MeetingType.OFFLINE,
        location="Room 202",
        notes="SECRET_NOTION_NOTE",
    )

    schema_props = {
        "Name": {"type": "title", "title": {}},
    }
    captured_notion_reqs = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        captured_notion_reqs.append((request.method, url, body))
        assert request.headers.get("Authorization") == "Bearer ntn_test_token_1234"
        assert request.headers.get("Notion-Version") == "2022-06-28"

        if request.method == "GET" and url == "https://api.notion.com/v1/users/me":
            return httpx.Response(200, json={"id": "bot-1", "name": "Valhalla", "bot": {"workspace_name": "Tutor WS"}})
        if request.method == "POST" and url == "https://api.notion.com/v1/search":
            return httpx.Response(200, json={"results": [{"id": notion_db_id, "title": [{"plain_text": "Tutor Calendar"}]}]})
        if request.method == "GET" and url == f"https://api.notion.com/v1/databases/{notion_db_id}":
            return httpx.Response(
                200,
                json={"id": notion_db_id, "title": [{"plain_text": "Tutor Calendar"}], "properties": schema_props},
            )
        if request.method == "PATCH" and url == f"https://api.notion.com/v1/databases/{notion_db_id}":
            for col_name, col_def in (body.get("properties") or {}).items():
                col_type = next(iter(col_def.keys()))
                schema_props[col_name] = {"type": col_type, **col_def}
            return httpx.Response(200, json={"id": notion_db_id, "properties": schema_props})
        if request.method == "POST" and url == "https://api.notion.com/v1/pages":
            return httpx.Response(
                201,
                json={
                    "id": "notion-page-555",
                    "url": "https://www.notion.so/notion-page-555",
                    "last_edited_time": "2026-12-01T11:00:00Z",
                },
            )
        if request.method == "POST" and url == f"https://api.notion.com/v1/databases/{notion_db_id}/query":
            ext_date = (date.today() + timedelta(days=6)).isoformat()
            return httpx.Response(
                200,
                json={
                    "results": [
                        # Linked Valhalla meeting page (should not duplicate into ExternalCalendarEvent)
                        {
                            "id": "notion-page-555",
                            "url": "https://www.notion.so/notion-page-555",
                            "last_edited_time": "2026-12-01T11:00:00Z",
                            "properties": {
                                "Name": {"type": "title", "title": [{"plain_text": f"Tutoring: {student_user.full_name}"}]},
                                "Date": {"type": "date", "date": {"start": to_utc(meeting.start_time).isoformat(), "end": to_utc(meeting.end_time).isoformat()}},
                            },
                        },
                        # External all-day Notion task/event
                        {
                            "id": "notion-ext-exam-prep",
                            "url": "https://www.notion.so/notion-ext-exam-prep",
                            "last_edited_time": "2026-12-01T08:00:00Z",
                            "properties": {
                                "Name": {"type": "title", "title": [{"plain_text": "Curriculum Review Day"}]},
                                "Date": {"type": "date", "date": {"start": ext_date, "end": None}},
                                "Status": {"type": "select", "select": {"name": "Planned"}},
                                "Location": {"type": "rich_text", "rich_text": [{"plain_text": "Home Office"}]},
                            },
                        },
                    ],
                    "has_more": False,
                },
            )
        raise AssertionError(f"Unexpected Notion request: {request.method} {url}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as mock_client:
        ok_setup, setup_msg = setup_notion_database_columns(db_session, tutor_user.id, client=mock_client)
        assert ok_setup is True
        assert "Date" in setup_msg and "Status" in setup_msg

        ok_test, test_msg, dbs = verify_notion_connection(db_session, tutor_user.id, client=mock_client)
        assert ok_test is True
        assert "Tutor WS" in test_msg
        assert len(dbs) == 1

        ok_sync, sync_msg = sync_notion_for_tutor(db_session, tutor_user, client=mock_client)
        assert ok_sync is True
        assert "1 pushed, 1 external" in sync_msg

    # Verify private notes were excluded from Location property
    page_post = next(r[2] for r in captured_notion_reqs if r[0] == "POST" and r[1].endswith("/v1/pages"))
    loc_text = page_post["properties"]["Location"]["rich_text"][0]["text"]["content"]
    assert "Room 202" in loc_text
    assert "SECRET_NOTION_NOTE" not in loc_text

    ext_ev = db_session.query(ExternalCalendarEvent).filter_by(tutor_id=tutor_user.id, provider="notion").one()
    assert ext_ev.title == "Curriculum Review Day"
    assert ext_ev.is_all_day is True
    assert ext_ev.status == "Planned"


def test_external_busy_conflicts_and_scheduler_and_calendar_views(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    student_user: User,
    tutor_session,
    monkeypatch,
):
    t_token, t_rec = tutor_session
    update_calendar_settings(
        db_session,
        tutor_user.id,
        auto_sync_enabled=True,
        background_sync_enabled=False,
        sync_interval_minutes=15,
        respect_external_busy=True,
        include_private_notes=False,
        public_base_url=None,
        google_enabled=True,
        google_sync_direction="two_way",
        google_client_id="cid",
        google_client_secret="GOCSPX-sec",
        google_refresh_token="1//0e-rt",
        notion_enabled=True,
        notion_sync_direction="pull",
        notion_token="ntn_tok",
        notion_database_id="1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d",
    )

    # Pick an upcoming Saturday so scheduler & calendar views align cleanly
    target_sat = date(2026, 12, 12)
    # Seed a timed Google event at 16:00 - 17:00 Asia/Tehran
    from app.services.meeting_service import calculate_utc_datetimes

    g_start, g_end = calculate_utc_datetimes(target_sat, time(16, 0), 60, tutor_user.timezone)
    ext_google = ExternalCalendarEvent(
        tutor_id=tutor_user.id,
        provider=CalendarProvider.GOOGLE.value,
        external_id="gcal-busy-slot",
        title="Doctor Visit",
        start_time=g_start,
        end_time=g_end,
        is_all_day=False,
        status="confirmed",
        external_url="https://calendar.google.com/event?eid=doctor",
    )
    # Seed an all-day Notion event on same day (should show on calendar, must NOT block slots!)
    n_start, n_end = calculate_utc_datetimes(target_sat, time(0, 0), 1440, tutor_user.timezone)
    ext_notion = ExternalCalendarEvent(
        tutor_id=tutor_user.id,
        provider=CalendarProvider.NOTION.value,
        external_id="notion-all-day",
        title="Mock Exam Deadline",
        start_time=n_start,
        end_time=n_end,
        is_all_day=True,
        status="Planned",
        external_url="https://www.notion.so/mock-exam-deadline",
    )
    # Seed a cancelled external timed event at 18:00 (must NOT block slots)
    c_start, c_end = calculate_utc_datetimes(target_sat, time(18, 0), 60, tutor_user.timezone)
    ext_cancelled = ExternalCalendarEvent(
        tutor_id=tutor_user.id,
        provider=CalendarProvider.NOTION.value,
        external_id="notion-cancelled",
        title="Cancelled Workshop",
        start_time=c_start,
        end_time=c_end,
        is_all_day=False,
        status="Cancelled",
    )
    db_session.add_all([ext_google, ext_notion, ext_cancelled])
    db_session.commit()

    # 1. Creating meeting overlapping 16:00 timed Google event must raise MeetingOverlapError
    with pytest.raises(MeetingOverlapError, match="Doctor Visit"):
        create_meeting(
            db=db_session,
            tutor=tutor_user,
            student_id=student_user.id,
            meeting_date=target_sat,
            start_time_obj=time(16, 0),
            duration_minutes=60,
            meeting_type=MeetingType.ONLINE,
        )

    # 2. Creating meeting at 18:00 (cancelled external event) succeeds (and failure in external HTTP does not roll back!)
    monkeypatch.setattr(
        "app.services.calendar_integration_service._push_single_meeting_to_google",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("Simulated temporary Google outage")),
    )
    ok_m = create_meeting(
        db=db_session,
        tutor=tutor_user,
        student_id=student_user.id,
        meeting_date=target_sat,
        start_time_obj=time(18, 0),
        duration_minutes=60,
        meeting_type=MeetingType.ONLINE,
    )
    # Simulate route auto-sync helper under outage -> never raises
    sync_meeting_outbound(db_session, tutor=tutor_user, meeting=ok_m)
    assert db_session.get(TutorMeeting, ok_m.id) is not None

    # 3. Weekly scheduler skips 16:00 (external busy) and assigns adjacent free hour (e.g. 15:00 or 17:00)
    proposal = generate_weekly_proposal(
        db=db_session,
        tutor=tutor_user,
        target_week_start=target_sat,
        student_selections=[
            {
                "student_id": student_user.id,
                "days": ["saturday"],
                "duration_minutes": 60,
                "meeting_type": MeetingType.ONLINE,
            }
        ],
        avail_start_time_str="14:00",
        avail_end_time_str="20:00",
    )
    assert len(proposal.items) == 1
    assert proposal.items[0].start_time_str != "16:00"
    assert proposal.items[0].start_time_str != "18:00"

    # 4. Calendar Month, Week, Day views render external events & modal & Persian locale
    for view_name in ("month", "week", "day"):
        cal_resp = client.get(
            f"/tutor/calendar?view={view_name}&date={target_sat.strftime('%Y-%m-%d')}",
            cookies={SESSION_COOKIE_NAME: t_token, "valhalla_locale": "en"},
        )
        assert cal_resp.status_code == 200
        assert "Doctor Visit" in cal_resp.text
        assert "Mock Exam Deadline" in cal_resp.text
        assert "Sync Now" in cal_resp.text

    # External event detail modal works and blocks other tutors
    ext_modal = client.get(
        f"/tutor/calendar/external-events/{ext_google.id}",
        cookies={SESSION_COOKIE_NAME: t_token, "valhalla_locale": "en"},
    )
    assert ext_modal.status_code == 200
    assert "Doctor Visit" in ext_modal.text
    assert "Open in Google Calendar" in ext_modal.text

    other_tutor = User(
        username="othertutor",
        email="other@valhalla.local",
        hashed_password=hash_password("OtherTutorPassword123!"),
        role=UserRole.TUTOR,
        full_name="Other Tutor",
        timezone="Asia/Tehran",
        is_active=True,
    )
    db_session.add(other_tutor)
    db_session.commit()
    db_session.refresh(other_tutor)
    from app.models.rbac import AccessScopeType, Role, StaffAccessScope, StaffUserRole
    from app.services.rbac_service import ensure_rbac_initialized
    ensure_rbac_initialized(db_session)
    sched_role = db_session.query(Role).filter(Role.slug == "scheduling_manager").first()
    assert sched_role is not None
    db_session.add(StaffUserRole(user_id=other_tutor.id, role_id=sched_role.id))
    db_session.add(StaffAccessScope(user_id=other_tutor.id, scope_type=AccessScopeType.ALL.value))
    db_session.commit()
    from app.services.auth_service import create_session
    other_tok, _ = create_session(db_session, other_tutor)
    assert (
        client.get(
            f"/tutor/calendar/external-events/{ext_google.id}",
            cookies={SESSION_COOKIE_NAME: other_tok},
        ).status_code
        == 404
    )

    # Calendar Sync Now route works
    monkeypatch.setattr(
        "app.routers.tutor_calendar.sync_all_for_tutor",
        lambda db, user: (True, "Google Calendar synced (0 pushed, 1 external, 0 updated)."),
    )
    sync_resp = client.post(
        "/tutor/calendar/sync-now",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={"csrf_token": t_rec.csrf_token, "view": "week", "date": target_sat.strftime("%Y-%m-%d")},
        follow_redirects=False,
    )
    assert sync_resp.status_code == 303
    assert "msg=" in sync_resp.headers["location"]

    # Persian RTL locale renders cleanly
    fa_settings = client.get(
        "/tutor/settings/calendar",
        cookies={SESSION_COOKIE_NAME: t_token, LOCALE_COOKIE_NAME: "fa"},
    )
    assert fa_settings.status_code == 200
    assert "همگام‌سازی تقویم" in fa_settings.text

    fa_cal = client.get(
        f"/tutor/calendar?view=day&date={target_sat.strftime('%Y-%m-%d')}",
        cookies={SESSION_COOKIE_NAME: t_token, LOCALE_COOKIE_NAME: "fa"},
    )
    assert fa_cal.status_code == 200
    assert "Doctor Visit" in fa_cal.text


def test_background_calendar_sync_tick_runs_when_due(
    db_session: Session,
    tutor_user: User,
    monkeypatch,
):
    rec = update_calendar_settings(
        db_session,
        tutor_user.id,
        auto_sync_enabled=True,
        background_sync_enabled=True,
        sync_interval_minutes=15,
        respect_external_busy=False,
        include_private_notes=False,
        public_base_url=None,
        google_enabled=True,
        google_sync_direction="pull",
        google_client_id="cid",
        google_client_secret="GOCSPX-sec",
        google_refresh_token="1//0e-rt",
    )
    # Not due yet -> returns 0
    assert run_scheduled_calendar_sync_tick(db_session) == 0

    # Force due now
    rec.next_sync_at = now_utc() - timedelta(minutes=1)
    db_session.commit()

    calls = []
    monkeypatch.setattr(
        "app.services.calendar_integration_service.sync_all_for_tutor",
        lambda db, user, client=None: (calls.append(user.id) or True, "ok"),
    )
    count = run_scheduled_calendar_sync_tick(db_session)
    assert count == 1
    assert calls == [tutor_user.id]

    db_session.refresh(rec)
    assert to_utc(rec.next_sync_at) > now_utc()


def test_meeting_routes_and_settings_action_routes_invoke_integrations(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    student_user: User,
    tutor_session,
    monkeypatch,
):
    t_token, t_rec = tutor_session
    headers = {"X-CSRF-Token": t_rec.csrf_token}

    update_calendar_settings(
        db_session,
        tutor_user.id,
        auto_sync_enabled=True,
        background_sync_enabled=False,
        sync_interval_minutes=15,
        respect_external_busy=False,
        include_private_notes=False,
        public_base_url=None,
        google_enabled=True,
        google_sync_direction="two_way",
        google_client_id="cid",
        google_client_secret="GOCSPX-sec",
        google_refresh_token="1//0e-rt",
        notion_enabled=True,
        notion_sync_direction="two_way",
        notion_token="ntn_tok",
        notion_database_id="1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d",
    )

    synced_events = []
    monkeypatch.setattr(
        "app.routers.tutor_calendar.sync_meeting_outbound",
        lambda db, *, tutor, meeting, force=False, client=None: synced_events.append((meeting.id, force)),
    )
    monkeypatch.setattr(
        "app.routers.tutor_scheduler.sync_meeting_outbound",
        lambda db, *, tutor, meeting, force=False, client=None: synced_events.append((meeting.id, force)),
    )
    monkeypatch.setattr(
        "app.routers.tutor_scheduler.sync_meetings_batch_outbound",
        lambda db, *, tutor, meetings, force=False, client=None: synced_events.extend((m.id, force) for m in meetings),
    )

    m_date = (date.today() + timedelta(days=10)).strftime("%Y-%m-%d")
    create_resp = client.post(
        "/tutor/meetings",
        cookies={SESSION_COOKIE_NAME: t_token},
        headers=headers,
        data={
            "csrf_token": t_rec.csrf_token,
            "student_id": str(student_user.id),
            "meeting_date": m_date,
            "start_time": "10:00",
            "duration_minutes": "60",
            "meeting_type": "ONLINE",
            "meeting_url": "https://meet.valhalla.local/x",
        },
    )
    assert create_resp.status_code == 200
    assert len(synced_events) == 1
    created_mid = synced_events[0][0]

    # Edit meeting
    edit_resp = client.post(
        f"/tutor/meetings/{created_mid}/edit",
        cookies={SESSION_COOKIE_NAME: t_token},
        headers=headers,
        data={
            "csrf_token": t_rec.csrf_token,
            "meeting_type": "OFFLINE",
            "location": "Room 305",
        },
    )
    assert edit_resp.status_code == 200
    assert len(synced_events) == 2

    # Reschedule meeting
    resched_resp = client.post(
        f"/tutor/meetings/{created_mid}/reschedule",
        cookies={SESSION_COOKIE_NAME: t_token},
        headers=headers,
        data={
            "csrf_token": t_rec.csrf_token,
            "new_date": m_date,
            "new_time": "11:30",
            "new_duration_minutes": "45",
            "reason": "Time shift",
        },
    )
    assert resched_resp.status_code == 200
    assert len(synced_events) == 3

    # Quick move
    move_resp = client.post(
        f"/tutor/meetings/{created_mid}/quick-move",
        cookies={SESSION_COOKIE_NAME: t_token},
        headers={**headers, "HX-Request": "true"},
        data={
            "csrf_token": t_rec.csrf_token,
            "target_date": m_date,
            "target_time": "13:00",
            "notify": "false",
        },
    )
    assert move_resp.status_code == 200
    assert len(synced_events) == 4

    # Single meeting manual sync button inside modal
    manual_sync_resp = client.post(
        f"/tutor/meetings/{created_mid}/sync",
        cookies={SESSION_COOKIE_NAME: t_token},
        headers=headers,
        data={"csrf_token": t_rec.csrf_token},
    )
    assert manual_sync_resp.status_code == 200
    assert synced_events[-1] == (created_mid, True)

    # Status change (CANCELLED)
    status_resp = client.post(
        f"/tutor/meetings/{created_mid}/status",
        cookies={SESSION_COOKIE_NAME: t_token},
        headers=headers,
        data={"csrf_token": t_rec.csrf_token, "new_status": "CANCELLED"},
    )
    assert status_resp.status_code == 200
    assert len(synced_events) == 6

    # HTMX pickers and settings action endpoints
    monkeypatch.setattr(
        "app.routers.tutor_settings.list_google_calendars_for_tutor",
        lambda db, tid: [{"id": "primary", "summary": "Main Cal", "primary": True}],
    )
    monkeypatch.setattr(
        "app.routers.tutor_settings.list_notion_databases_for_tutor",
        lambda db, tid: [{"id": "1a2b3c4d-5e6f-7a8b-9c0d-1e2f3a4b5c6d", "title": "Valhalla DB"}],
    )
    g_pick = client.get("/tutor/settings/calendar/google/calendars", cookies={SESSION_COOKIE_NAME: t_token})
    assert g_pick.status_code == 200
    assert "Main Cal" in g_pick.text

    n_pick = client.get("/tutor/settings/calendar/notion/databases", cookies={SESSION_COOKIE_NAME: t_token})
    assert n_pick.status_code == 200
    assert "Valhalla DB" in n_pick.text

    monkeypatch.setattr(
        "app.routers.tutor_settings.test_google_connection",
        lambda db, tid: (True, "Connected to Google Calendar (tutor@gmail.com). Found 1 calendar(s).", []),
    )
    assert (
        client.post(
            "/tutor/settings/calendar/google/test",
            cookies={SESSION_COOKIE_NAME: t_token},
            data={"csrf_token": t_rec.csrf_token},
            follow_redirects=False,
        ).status_code
        == 303
    )

    monkeypatch.setattr(
        "app.routers.tutor_settings.setup_notion_database_columns",
        lambda db, tid: (True, "Added Notion database columns: Date, Status."),
    )
    assert (
        client.post(
            "/tutor/settings/calendar/notion/setup-database",
            cookies={SESSION_COOKIE_NAME: t_token},
            data={"csrf_token": t_rec.csrf_token},
            follow_redirects=False,
        ).status_code
        == 303
    )

    disc_resp = client.post(
        "/tutor/settings/calendar/google/disconnect",
        cookies={SESSION_COOKIE_NAME: t_token},
        data={"csrf_token": t_rec.csrf_token},
        follow_redirects=False,
    )
    assert disc_resp.status_code == 303
    rec = get_or_create_calendar_settings(db_session, tutor_user.id)
    assert rec.google_enabled is False
    assert rec.google_refresh_token_encrypted is None


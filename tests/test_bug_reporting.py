"""Focused regression, RBAC isolation, privacy, and workflow tests for bug reporting & Developer Center."""
from __future__ import annotations

import io
import json
import re
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import Session

from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.i18n import LOCALE_COOKIE_NAME
from app.core.rate_limit import bug_auto_limiter, bug_manual_limiter
from app.core.timezone import now_utc
from app.main import _capture_worker_error_safe, app
from app.models.bug_report import (
    BugReport,
    BugReportAttachment,
    BugReportComment,
    BugReportStatus,
    ErrorGroup,
    ErrorGroupStatus,
    ErrorOccurrence,
    ErrorSource,
)
from app.models.qa import InAppNotification
from app.models.rbac import Role
from app.models.user import User
from app.services.auth_service import create_session
from app.services.bug_reporting_service import (
    get_or_create_bug_settings,
    record_automatic_error,
)
from app.services.bug_sanitizer import (
    pseudonymize_user_id,
    sanitize_route_path,
    should_ignore_frontend_error,
)
from app.services.rbac_service import (
    resolve_staff_landing_url,
    sync_permissions_and_builtin_roles,
)
from app.services.user_service import create_student
from app.services.vps_approval_service import request_create_staff_approval
from tests.conftest import approve_request_via_vps

# Minimal valid 1x1 PNG bytes
_VALID_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.fixture(autouse=True)
def _reset_bug_limiters():
    orig_manual = bug_manual_limiter.max_requests
    orig_auto = bug_auto_limiter.max_requests
    bug_manual_limiter.reset()
    bug_auto_limiter.reset()
    yield
    bug_manual_limiter.reset()
    bug_auto_limiter.reset()
    bug_manual_limiter.max_requests = orig_manual
    bug_auto_limiter.max_requests = orig_auto


def _auth(db: Session, user: User, locale: str = "en"):
    token, sess = create_session(db, user, ip_address="203.0.113.55")
    return (
        {SESSION_COOKIE_NAME: token, LOCALE_COOKIE_NAME: locale},
        {"X-CSRF-Token": sess.csrf_token},
        sess,
    )


def _create_developer(
    db: Session, owner: User, vps_private_key: str, username: str = "dev_one"
) -> User:
    sync_permissions_and_builtin_roles(db)
    dev_role = db.query(Role).filter(Role.slug == "developer").first()
    assert dev_role is not None
    req = request_create_staff_approval(
        db,
        owner,
        username=username,
        full_name="Developer One",
        password="DevPassword123!",
        email=f"{username}@valhalla.local",
        role_ids=[dev_role.id],
    )
    done = approve_request_via_vps(db, req.id, vps_private_key)
    dev = db.query(User).filter(User.id == done.result_user_id).first()
    assert dev is not None
    return dev


def test_developer_role_provisioning_landing_and_strict_isolation(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    student_user: User,
    vps_private_key: str,
):
    dev = _create_developer(db_session, tutor_user, vps_private_key)
    assert resolve_staff_landing_url(db_session, dev) == "/developer"

    cookies, headers, _ = _auth(db_session, dev, "en")

    # Allowed: Developer Center dashboard & own bug reporting; nav link visible for developer
    dev_dash = client.get("/developer", cookies=cookies)
    assert dev_dash.status_code == 200
    assert 'href="/developer"' in dev_dash.text
    assert client.get("/bugs/report", cookies=cookies).status_code == 200
    dev_my_reports = client.get("/bugs/my-reports", cookies=cookies)
    assert dev_my_reports.status_code == 200
    assert 'href="/developer"' in dev_my_reports.text

    # Owner: nav link HIDDEN on desktop & mobile drawer, but direct link access allowed
    owner_cookies, _, _ = _auth(db_session, tutor_user, "en")
    owner_home = client.get("/tutor/students", cookies=owner_cookies)
    assert owner_home.status_code == 200
    assert 'href="/developer"' not in owner_home.text
    assert client.get("/developer", cookies=owner_cookies).status_code == 200
    assert client.get("/developer/settings", cookies=owner_cookies).status_code == 200

    # General Admin: NO nav link and NO access (403)
    gen_admin_role = db_session.query(Role).filter(Role.slug == "general_admin").first()
    assert gen_admin_role is not None
    gen_req = request_create_staff_approval(
        db_session,
        tutor_user,
        username="gen_admin_nobug",
        full_name="General Admin",
        password="GenAdminPassword123!",
        email="gen_admin_nobug@valhalla.local",
        role_ids=[gen_admin_role.id],
    )
    gen_done = approve_request_via_vps(db_session, gen_req.id, vps_private_key)
    gen_admin = db_session.query(User).filter(User.id == gen_done.result_user_id).first()
    assert gen_admin is not None
    gen_cookies, _, _ = _auth(db_session, gen_admin, "en")
    gen_home = client.get("/tutor/students", cookies=gen_cookies)
    assert gen_home.status_code == 200
    assert 'href="/developer"' not in gen_home.text
    assert client.get("/developer", cookies=gen_cookies).status_code == 403

    # Developer HAS access to all settings pages & cleanup
    for settings_url in (
        "/developer/settings",
        "/tutor/settings/backup",
        "/tutor/settings/captcha",
        "/tutor/settings/calendar",
        "/tutor/settings/database",
        "/tutor/settings/system",
        "/tutor/settings/telegram",
        "/tutor/settings/appearance",
        "/tutor/settings/ai-support",
    ):
        resp = client.get(settings_url, cookies=cookies)
        assert resp.status_code == 200, f"Expected 200 on {settings_url}, got {resp.status_code}"

    assert (
        client.post(
            "/developer/settings/cleanup",
            cookies=cookies,
            headers=headers,
            follow_redirects=False,
        ).status_code
        == 303
    )

    # Strictly denied: student, financial, messaging, exam, analytics & admin routes
    for denied in (
        "/tutor/students",
        f"/tutor/students/{student_user.id}",
        "/tutor/billing",
        "/tutor/messages",
        "/tutor/exams",
        "/tutor/practice-exams",
        "/tutor/calendar",
        "/tutor/analytics",
        "/api/admin/rbac/staff",
    ):
        resp = client.get(denied, cookies=cookies)
        assert resp.status_code == 403, f"Expected 403 on {denied}, got {resp.status_code}"

    # General Admin still denied /developer/settings
    assert client.get("/developer/settings", cookies=gen_cookies).status_code == 403

    # Student cannot access Developer Center
    stu_cookies, _, _ = _auth(db_session, student_user, "en")
    assert client.get("/developer", cookies=stu_cookies).status_code == 403


def test_manual_report_upload_validation_rate_limit_and_correlation(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    student_user: User,
    vps_private_key: str,
):
    dev = _create_developer(db_session, tutor_user, vps_private_key)
    other_student = create_student(
        db_session, "other_stu_bug", "Other Bug Student", "OtherPass123!", grade="11"
    )
    stu_cookies, stu_headers, _ = _auth(db_session, student_user, "en")

    # Record an automatic error for this student on /student/dashboard
    err_ref = record_automatic_error(
        db_session,
        source=ErrorSource.HTTP_5XX.value,
        exception_type="RuntimeError",
        route_template="/student/dashboard",
        http_method="GET",
        http_status=500,
        user=student_user,
        skip_sampling=True,
    )
    assert err_ref is not None and err_ref.startswith("ERR-")

    # 1. Reject disguised SVG upload
    bad_svg = client.post(
        "/bugs/report",
        cookies=stu_cookies,
        headers={**stu_headers, "Accept": "application/json"},
        data={
            "category": "ui",
            "title": "SVG attack attempt",
            "description": "Trying to upload SVG file here",
        },
        files={"screenshots": ("evil.svg", io.BytesIO(b"<svg><script>alert(1)</script></svg>"), "image/svg+xml")},
    )
    assert bad_svg.status_code == 400

    # 2. Valid PNG report with sensitive keys in client_context -> stripped, auto-correlated
    dirty_context = json.dumps(
        {
            "route_template": f"/student/assignments/{uuid.uuid4()}?token=SUPER_SECRET_TOKEN",
            "method": "GET",
            "status_code": 500,
            "locale": "en",
            "theme": "dark",
            "viewport": "1440x900",
            "cookie": "valhalla_session=LEAKED",
            "authorization": "Bearer eyJ1234567890",
            "password": "MyPassword123!",
            "email": "student@secret.com",
        }
    )
    good = client.post(
        "/bugs/report",
        cookies=stu_cookies,
        headers={**stu_headers, "Accept": "application/json"},
        data={
            "category": "crash",
            "title": "Dashboard crashed on load",
            "description": "Clicked dashboard and got error screen",
            "reproduction_steps": "1. Open dashboard\n2. Crash happens",
            "error_reference_id": err_ref,
            "client_context": dirty_context,
        },
        files={"screenshots": ("shot.png", io.BytesIO(_VALID_PNG), "image/png")},
    )
    assert good.status_code == 201
    data = good.json()
    assert data["reference_id"].startswith("BUG-")
    assert data["linked_error_reference_id"] == err_ref
    assert data["reporter_username"] == student_user.username
    assert data["reporter_role"] == "STUDENT"

    # Developer notification includes reporter @username and role
    dev_notif = (
        db_session.query(InAppNotification)
        .filter(InAppNotification.user_id == dev.id, InAppNotification.event_type == "bug_report_new")
        .first()
    )
    assert dev_notif is not None
    assert f"@{student_user.username}" in dev_notif.body
    assert "STUDENT" in dev_notif.body

    report_id = uuid.UUID(data["id"])
    report = db_session.get(BugReport, report_id)
    assert report is not None
    assert report.linked_error_group_id is not None
    # Verify allowlist stripped forbidden fields & tokenized UUID/query
    assert "cookie" not in report.context_json
    assert "authorization" not in report.context_json
    assert "password" not in report.context_json
    assert "email" not in report.context_json
    assert "SUPER_SECRET_TOKEN" not in json.dumps(report.context_json)
    assert report.context_json["route_template"] == "/student/assignments/{id}"

    # Attachment visible to reporter and dev, forbidden to other student
    att = db_session.query(BugReportAttachment).filter(BugReportAttachment.report_id == report.id).first()
    assert att is not None
    assert client.get(f"/bugs/attachments/{att.id}", cookies=stu_cookies).status_code == 200
    dev_cookies, dev_headers, _ = _auth(db_session, dev, "en")
    assert client.get(f"/bugs/attachments/{att.id}", cookies=dev_cookies).status_code == 200

    # Developer Center reports list & detail (including AI debug export) show reporter @username and role
    dev_reports_page = client.get("/developer?tab=reports", cookies=dev_cookies)
    assert dev_reports_page.status_code == 200
    assert f"@{student_user.username}" in dev_reports_page.text
    assert "Student" in dev_reports_page.text
    dev_rep_detail = client.get(f"/developer/reports/{report.id}", cookies=dev_cookies)
    assert dev_rep_detail.status_code == 200
    assert f"@{student_user.username}" in dev_rep_detail.text
    assert f"@{student_user.username} (STUDENT)" in dev_rep_detail.text
    other_cookies, _, _ = _auth(db_session, other_student, "en")
    assert client.get(f"/bugs/attachments/{att.id}", cookies=other_cookies).status_code == 403
    assert client.get(f"/bugs/my-reports/{report.id}", cookies=other_cookies).status_code == 404

    # Developer adds internal note (hidden from reporter) and public reply (visible + notified)
    client.post(
        f"/developer/reports/{report.id}/comment",
        cookies=dev_cookies,
        headers=dev_headers,
        data={"body": "INTERNAL_DEV_ONLY_NOTE", "visibility": "internal"},
        follow_redirects=False,
    )
    client.post(
        f"/developer/reports/{report.id}/comment",
        cookies=dev_cookies,
        headers=dev_headers,
        data={"body": "We found the issue and fixed it!", "visibility": "public"},
        follow_redirects=False,
    )
    my_detail = client.get(f"/bugs/my-reports/{report.id}", cookies=stu_cookies)
    assert my_detail.status_code == 200
    assert "We found the issue and fixed it!" in my_detail.text
    assert "INTERNAL_DEV_ONLY_NOTE" not in my_detail.text
    assert (
        db_session.query(InAppNotification)
        .filter(InAppNotification.user_id == student_user.id, InAppNotification.event_type == "bug_report_reply")
        .count()
        >= 1
    )

    # Developer resolves both linked error group and report; reporter rejects -> reopens & regresses group
    client.post(
        f"/developer/errors/{report.linked_error_group_id}/triage",
        cookies=dev_cookies,
        headers=dev_headers,
        data={"status_val": "resolved"},
        follow_redirects=False,
    )
    client.post(
        f"/developer/reports/{report.id}/triage",
        cookies=dev_cookies,
        headers=dev_headers,
        data={"status_val": "resolved"},
        follow_redirects=False,
    )
    reopen_resp = client.post(
        f"/bugs/my-reports/{report.id}/confirm",
        cookies=stu_cookies,
        headers=stu_headers,
        data={"decision": "reopen"},
        follow_redirects=False,
    )
    assert reopen_resp.status_code == 303
    db_session.refresh(report)
    grp = db_session.get(ErrorGroup, report.linked_error_group_id)
    assert report.status == BugReportStatus.OPEN.value
    assert grp is not None and grp.status == ErrorGroupStatus.REGRESSED.value
    assert grp.regression_count >= 1

    # Developer resolves again; reporter confirms
    client.post(
        f"/developer/reports/{report.id}/triage",
        cookies=dev_cookies,
        headers=dev_headers,
        data={"status_val": "resolved"},
        follow_redirects=False,
    )
    client.post(
        f"/bugs/my-reports/{report.id}/confirm",
        cookies=stu_cookies,
        headers=stu_headers,
        data={"decision": "confirm"},
        follow_redirects=False,
    )
    db_session.refresh(report)
    assert report.status == BugReportStatus.CONFIRMED.value
    assert report.reporter_confirmed_at is not None

    # Rate limit enforced per user (set limit to 1 for test -> next submission returns 429)
    cfg = get_or_create_bug_settings(db_session)
    cfg.manual_rate_limit_per_hour = 1
    db_session.commit()
    limited = client.post(
        "/bugs/report",
        cookies=stu_cookies,
        headers={**stu_headers, "Accept": "application/json"},
        data={
            "category": "other",
            "title": "Rate limit check",
            "description": "Should be blocked by hourly limit",
        },
    )
    assert limited.status_code == 429


def test_automatic_capture_privacy_grouping_regression_merge_and_export(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    student_user: User,
    vps_private_key: str,
    monkeypatch,
):
    dev = _create_developer(db_session, tutor_user, vps_private_key, username="dev_auto")
    other_student = create_student(
        db_session, "stu_auto_2", "Auto Student Two", "AutoPass123!", grade="12"
    )
    dev_cookies, dev_headers, _ = _auth(db_session, dev, "en")

    # 1. Backend exception with sensitive message/locals -> stripped completely
    def _boom_with_secret():
        db_password = "TOP_SECRET_LOCAL_VAR_VALUE"
        raise ValueError(f"SELECT * FROM users WHERE pw='{db_password}' email='alice@secret.org'")

    captured_exc = None
    try:
        _boom_with_secret()
    except ValueError as exc:
        captured_exc = exc

    ref1 = record_automatic_error(
        db_session,
        source=ErrorSource.BACKEND_EXCEPTION.value,
        exception_type="ValueError",
        route_template=f"/tutor/students/{student_user.id}?secret=xyz",
        http_method="GET",
        http_status=500,
        exc=captured_exc,
        user=student_user,
        skip_sampling=True,
    )
    ref2 = record_automatic_error(
        db_session,
        source=ErrorSource.BACKEND_EXCEPTION.value,
        exception_type="ValueError",
        route_template=f"/tutor/students/{other_student.id}?token=abc",
        http_method="GET",
        http_status=500,
        exc=captured_exc,
        user=other_student,
        skip_sampling=True,
    )
    assert ref1 and ref2 and ref1 != ref2

    grp = db_session.query(ErrorGroup).filter(ErrorGroup.exception_type == "ValueError").first()
    assert grp is not None
    assert grp.occurrence_count == 2
    assert grp.affected_users_count == 2
    assert grp.route_template == "/tutor/students/{id}"
    assert pseudonymize_user_id(student_user.id) in grp.affected_user_hashes
    assert str(student_user.id) not in json.dumps(grp.affected_user_hashes)

    # Confirm ZERO leakage in stored occurrences or AI debug report export
    occ = db_session.query(ErrorOccurrence).filter(ErrorOccurrence.reference_id == ref1).first()
    assert occ is not None
    blob = json.dumps({"frames": occ.stack_frames_json, "ctx": occ.context_json})
    assert "TOP_SECRET_LOCAL_VAR_VALUE" not in blob
    assert "alice@secret.org" not in blob
    assert "SELECT *" not in blob

    # Resolve -> new occurrence triggers regression
    client.post(
        f"/developer/errors/{grp.id}/triage",
        cookies=dev_cookies,
        headers=dev_headers,
        data={"status_val": "resolved"},
        follow_redirects=False,
    )
    ref3 = record_automatic_error(
        db_session,
        source=ErrorSource.BACKEND_EXCEPTION.value,
        exception_type="ValueError",
        route_template=f"/tutor/students/{student_user.id}",
        http_method="GET",
        http_status=500,
        exc=captured_exc,
        user=student_user,
        skip_sampling=True,
    )
    assert ref3 is not None
    db_session.refresh(grp)
    assert grp.status == ErrorGroupStatus.REGRESSED.value
    assert grp.regression_count == 1

    # Export AI debug report is sanitized and rendered in Developer Center
    detail_resp = client.get(f"/developer/errors/{grp.id}", cookies=dev_cookies)
    assert detail_resp.status_code == 200
    assert "Valhalla-Tutor Sanitized Debug Report" in detail_resp.text
    assert "TOP_SECRET_LOCAL_VAR_VALUE" not in detail_resp.text
    assert "alice@secret.org" not in detail_resp.text

    # Merge a second error group into the first
    ref_other = record_automatic_error(
        db_session,
        source=ErrorSource.HTTP_5XX.value,
        exception_type="KeyError",
        route_template="/tutor/exams",
        http_method="GET",
        http_status=500,
        user=tutor_user,
        skip_sampling=True,
    )
    grp2 = db_session.query(ErrorGroup).filter(ErrorGroup.latest_reference_id == ref_other).first()
    assert grp2 is not None
    merge_resp = client.post(
        f"/developer/errors/{grp2.id}/merge",
        cookies=dev_cookies,
        headers=dev_headers,
        data={"target_group_id": str(grp.id)},
        follow_redirects=False,
    )
    assert merge_resp.status_code == 303
    db_session.refresh(grp)
    db_session.refresh(grp2)
    assert grp2.merged_into_id == grp.id
    assert grp2.status == ErrorGroupStatus.IGNORED.value
    assert grp.occurrence_count == 4
    assert grp.affected_users_count == 3

    # Background worker failure capture (redirect SessionLocal to test DB)
    import app.core.database as app_db
    from tests.conftest import TestingSessionLocal

    monkeypatch.setattr(app_db, "ensure_current_engine", lambda: None)
    monkeypatch.setattr(app_db, "SessionLocal", TestingSessionLocal)
    _capture_worker_error_safe("test_worker_loop", RuntimeError("secret worker payload"))
    worker_grp = (
        db_session.query(ErrorGroup)
        .filter(ErrorGroup.source == ErrorSource.BACKGROUND_TASK.value)
        .first()
    )
    assert worker_grp is not None
    assert "secret worker payload" not in worker_grp.title


def test_client_error_ingestion_and_noise_filtering(
    client: TestClient,
    db_session: Session,
    student_user: User,
):
    cookies, headers, _ = _auth(db_session, student_user, "en")

    # Noise filters
    assert should_ignore_frontend_error(
        exception_type="Error",
        raw_stack="at foo (chrome-extension://abcdef/script.js:1:1)",
        route_path="/student/dashboard",
    )
    assert should_ignore_frontend_error(
        exception_type="Error",
        raw_stack="ResizeObserver loop limit exceeded",
        route_path="/student/dashboard",
    )
    assert should_ignore_frontend_error(
        exception_type="AbortError",
        raw_stack="",
        route_path="/student/dashboard",
    )
    assert should_ignore_frontend_error(
        exception_type="HttpError",
        raw_stack="",
        route_path="/student/dashboard",
        status_code=404,
        source="htmx_api",
    )
    assert should_ignore_frontend_error(
        exception_type="TypeError",
        raw_stack="",
        route_path="/api/bugs/client-error",
        source="frontend_js",
    )
    assert sanitize_route_path("/api/students/12345?token=abc") == "/api/students/{id}"

    # Ignored request returns 202 with recorded=False
    ign = client.post(
        "/api/bugs/client-error",
        cookies=cookies,
        headers=headers,
        json={
            "source": "htmx_api",
            "exception_type": "HttpError",
            "route": "/student/dashboard",
            "status_code": 422,
        },
    )
    assert ign.status_code == 202
    assert ign.json()["recorded"] is False

    # Valid frontend JS error is recorded and stack scrubbed
    ok = client.post(
        "/api/bugs/client-error",
        cookies=cookies,
        headers=headers,
        json={
            "source": "frontend_js",
            "exception_type": "TypeError",
            "route": "/student/plans/999?foo=bar",
            "stack": "TypeError: secret\n    at renderCard (https://valhalla.local/static/js/app.js?v=123:42:11)",
            "viewport": "1280x720",
            "theme": "dark",
        },
    )
    assert ok.status_code == 202
    assert ok.json()["recorded"] is True
    assert ok.json()["reference_id"].startswith("ERR-")


def test_unhandled_500_exposes_error_ref_and_report_button(db_session: Session, monkeypatch):
    from app.core.database import get_db

    route_path = "/__test_bug_ref_check"

    def _boom():
        raise RuntimeError("never_leak_this_500_message")

    def _override_get_db():
        try:
            yield db_session
        finally:
            pass

    app.dependency_overrides[get_db] = _override_get_db
    app.add_api_route(route_path, _boom, methods=["GET"], include_in_schema=False)
    monkeypatch.setattr(app, "debug", False)
    monkeypatch.setattr(app, "middleware_stack", app.build_middleware_stack())
    try:
        with TestClient(app, raise_server_exceptions=False) as tc:
            tc.cookies.set(LOCALE_COOKIE_NAME, "fa")
            r_html = tc.get(route_path, headers={"Accept": "text/html"})
            assert r_html.status_code == 500
            assert "never_leak_this_500_message" not in r_html.text
            ref = r_html.headers.get("x-error-ref")
            assert ref and ref.startswith("ERR-")
            assert ref in r_html.text
            assert f"/bugs/report?error_ref={ref}" in r_html.text

            r_json = tc.get(route_path)
            assert r_json.status_code == 500
            assert "never_leak_this_500_message" not in r_json.text
            assert r_json.json()["error_ref"].startswith("ERR-")
    finally:
        app.dependency_overrides.clear()
        app.router.routes = [r for r in app.router.routes if getattr(r, "path", None) != route_path]


def test_owner_settings_cleanup_and_fa_rtl_no_external_cdns(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    student_user: User,
):
    owner_cookies, owner_headers, _ = _auth(db_session, tutor_user, "fa")

    # Owner updates settings
    save_resp = client.post(
        "/developer/settings",
        cookies=owner_cookies,
        headers=owner_headers,
        data={
            "enabled": "on",
            "manual_reporting_enabled": "on",
            "auto_backend_enabled": "on",
            "auto_frontend_enabled": "on",
            "auto_htmx_api_enabled": "on",
            "auto_websocket_enabled": "on",
            "auto_background_enabled": "on",
            "retention_days": "14",
            "max_occurrences_per_group": "10",
            "max_total_occurrences": "200",
            "sampling_rate": "0.8",
            "notify_in_app_enabled": "on",
            "notify_min_severity": "medium",
            "notify_occurrence_threshold": "2",
            "notify_cooldown_minutes": "15",
            "manual_rate_limit_per_hour": "5",
            "auto_rate_limit_per_minute": "20",
            "max_attachment_size_mb": "3",
            "max_attachments_per_report": "2",
            "categories_text": "crash|خطای بحرانی|Crash\nui|ظاهری|UI",
        },
        follow_redirects=False,
    )
    assert save_resp.status_code == 303
    cfg = get_or_create_bug_settings(db_session)
    assert cfg.retention_days == 14
    assert cfg.sampling_rate == 0.8
    assert cfg.notify_telegram_enabled is False
    assert len(cfg.categories) == 2

    # Insert an expired occurrence and resolved old group -> cleanup deletes them
    old_ts = now_utc() - timedelta(days=40)
    old_grp = ErrorGroup(
        fingerprint="old-fp-" + uuid.uuid4().hex,
        source="backend_exception",
        exception_type="OldError",
        title="OldError on /old",
        route_template="/old",
        severity="low",
        status="resolved",
        first_seen_at=old_ts,
        last_seen_at=old_ts,
        occurrence_count=1,
        latest_reference_id="ERR-OLD-0001",
    )
    db_session.add(old_grp)
    db_session.flush()
    db_session.add(
        ErrorOccurrence(
            reference_id="ERR-OLD-0001",
            group_id=old_grp.id,
            source="backend_exception",
            exception_type="OldError",
            route_template="/old",
            occurred_at=old_ts,
        )
    )
    old_grp_id = old_grp.id
    db_session.commit()

    clean_resp = client.post(
        "/developer/settings/cleanup",
        cookies=owner_cookies,
        headers=owner_headers,
        follow_redirects=False,
    )
    assert clean_resp.status_code == 303
    assert db_session.get(ErrorGroup, old_grp_id) is None

    # Check Persian localization of Developer built-in role on /tutor/admin/roles
    roles_fa = client.get("/tutor/admin/roles", cookies=owner_cookies)
    assert roles_fa.status_code == 200
    assert "توسعه‌دهنده" in roles_fa.text
    assert "حفظ پایداری سامانه" in roles_fa.text
    assert "Maintains application reliability via sanitized error diagnostics" not in roles_fa.text

    # Persian RTL checks & zero external CDNs across key pages
    stu_cookies_fa, _, _ = _auth(db_session, student_user, "fa")
    for url, ck in (
        ("/bugs/report", stu_cookies_fa),
        ("/bugs/my-reports", stu_cookies_fa),
        ("/developer", owner_cookies),
        ("/developer/settings", owner_cookies),
    ):
        page = client.get(url, cookies=ck)
        assert page.status_code == 200, f"Failed {url}: {page.status_code}"
        assert 'dir="rtl"' in page.text
        assert "cdn." not in page.text
        assert "unpkg.com" not in page.text
        assert "sentry" not in page.text.lower()
        no_script = re.sub(r"<script.*?</script>", "", page.text, flags=re.S)
        no_pw_toggle = re.sub(
            r'<button[^>]*data-password-toggle=.*?</button>', "", no_script, flags=re.S
        )
        assert not re.search(
            r"\b(?:text-left|text-right|right-0|left-0|ml-\d+|mr-\d+|pl-\d+|pr-\d+)\b",
            no_pw_toggle,
        ), f"Physical direction class found on {url}"


def test_bug_reporting_alembic_upgrade_downgrade_cycle(tmp_path: Path):
    db_file = tmp_path / "bug_mig_test.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)

    expected_tables = {
        "bug_reporting_settings",
        "error_groups",
        "error_occurrences",
        "bug_reports",
        "bug_report_attachments",
        "bug_report_comments",
        "bug_audit_logs",
    }

    command.upgrade(cfg, "head")
    eng = create_engine(db_url)
    try:
        with eng.connect() as conn:
            tables = set(inspect(conn).get_table_names())
            assert expected_tables.issubset(tables)

        command.downgrade(cfg, "-1")
        with eng.connect() as conn:
            tables_after_down = set(inspect(conn).get_table_names())
            assert expected_tables.isdisjoint(tables_after_down)

        command.upgrade(cfg, "head")
        with eng.connect() as conn:
            tables_after_up = set(inspect(conn).get_table_names())
            assert expected_tables.issubset(tables_after_up)
    finally:
        eng.dispose()

"""Comprehensive regression tests for multi-administrator RBAC, scoping, and migrations."""
from __future__ import annotations

import uuid
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session, sessionmaker
from starlette.websockets import WebSocketDisconnect

from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.permissions import BUILTIN_ROLE_TEMPLATES_BY_SLUG, OWNER_ONLY_PERMISSIONS, PERMISSION_REGISTRY
from app.core.schema_version import detect_destructive_operations
from app.core.security import hash_password
from app.models.billing import Invoice, InvoiceStatus
from app.models.message import Conversation, Message
from app.models.plan import PlanStatus, StudyPlan
from app.models.practice_exam import PracticeExam
from app.models.rbac import (
    AccessScopeType,
    RbacAuditLog,
    Role,
    StaffAccessScope,
    StaffStudentAssignment,
    StaffUserRole,
)
from app.models.session import UserSession
from app.models.track import AcademicTrack
from app.models.user import User, UserRole
from app.services.auth_service import create_session
from app.services.rbac_service import (
    AmbiguousOwnershipError,
    OwnerProtectionError,
    PrivilegeEscalationError,
    assign_staff_roles,
    create_custom_role,
    delete_staff_user,
    designate_owner,
    get_effective_permissions,
    initialize_rbac_and_ownership,
    set_staff_access_scope,
    set_staff_active_status,
    sync_permissions_and_builtin_roles,
)
from app.services.vps_approval_service import (
    request_assign_staff_roles_approval,
    request_create_staff_approval,
    request_expand_staff_scope_approval,
)
from app.services.tutor_provision import provision_tutor
from app.services.user_service import create_student
from tests.conftest import approve_request_via_vps


def _login_headers_and_cookies(db: Session, user: User):
    token, sess = create_session(db, user)
    return {SESSION_COOKIE_NAME: token}, {"X-CSRF-Token": sess.csrf_token}, sess


def _make_role_map(db: Session):
    sync_permissions_and_builtin_roles(db)
    return {r.slug: r for r in db.query(Role).all()}


def _create_staff_with_role(
    db: Session,
    owner: User,
    vps_private_key: str,
    username: str,
    role_slug: str,
    *,
    scope_type: str | None = None,
    allowed_grades=None,
    allowed_track_ids=None,
    student_ids=None,
) -> User:
    roles = _make_role_map(db)
    req = request_create_staff_approval(
        db,
        owner,
        username=username,
        full_name=username.replace("_", " ").title(),
        password="StaffPassword123!",
        email=f"{username}@valhalla.local",
        role_ids=[roles[role_slug].id],
        scope_type=scope_type,
        allowed_grades=allowed_grades,
        allowed_track_ids=allowed_track_ids,
        student_ids=student_ids,
    )
    done = approve_request_via_vps(db, req.id, vps_private_key)
    user = db.query(User).filter(User.id == done.result_user_id).first()
    assert user is not None
    return user


def test_owner_retains_unrestricted_access(client: TestClient, db_session: Session, tutor_user: User, student_user: User):
    assert tutor_user.is_owner is True
    cookies, headers, _ = _login_headers_and_cookies(db_session, tutor_user)

    assert client.get("/tutor/students", cookies=cookies).status_code == 200
    assert client.get(f"/tutor/students/{student_user.id}", cookies=cookies).status_code == 200
    assert client.get("/tutor/billing", cookies=cookies).status_code == 200
    assert client.get("/tutor/exams", cookies=cookies).status_code == 200
    assert client.get("/tutor/practice-exams", cookies=cookies).status_code == 200
    assert client.get("/tutor/messages", cookies=cookies).status_code == 200
    assert client.get("/tutor/calendar", cookies=cookies).status_code == 200
    assert client.get("/tutor/analytics", cookies=cookies).status_code == 200
    assert client.get("/tutor/books", cookies=cookies).status_code == 200
    assert client.get("/tutor/settings/backup", cookies=cookies).status_code == 200
    assert client.get("/tutor/settings/database", cookies=cookies).status_code == 200
    assert client.get("/api/admin/rbac/permissions", cookies=cookies).status_code == 200
    assert client.get("/api/admin/rbac/roles", cookies=cookies).status_code == 200
    assert client.get("/api/admin/rbac/staff", cookies=cookies).status_code == 200
    assert client.get("/api/admin/rbac/audit-logs", cookies=cookies).status_code == 200
    assert get_effective_permissions(db_session, tutor_user) == frozenset(PERMISSION_REGISTRY.keys())


def test_default_deny_for_unassigned_tutor_account(client: TestClient, db_session: Session, student_user: User):
    bare_tutor = User(
        username="bare_staff",
        email="bare@valhalla.local",
        hashed_password=hash_password("BareStaff123!"),
        role=UserRole.TUTOR,
        full_name="Bare Staff",
        is_active=True,
        is_owner=False,
    )
    db_session.add(bare_tutor)
    db_session.commit()
    cookies, headers, _ = _login_headers_and_cookies(db_session, bare_tutor)

    assert client.get("/tutor/students", cookies=cookies).status_code == 403
    assert client.get(f"/tutor/students/{student_user.id}", cookies=cookies).status_code == 403
    assert client.get("/tutor/billing", cookies=cookies).status_code == 403
    assert client.get("/tutor/exams", cookies=cookies).status_code == 403
    assert client.get("/tutor/messages", cookies=cookies).status_code == 403
    assert client.get("/tutor/calendar", cookies=cookies).status_code == 403
    assert client.get("/tutor/books", cookies=cookies).status_code == 403
    assert client.get("/tutor/settings/backup", cookies=cookies).status_code == 403
    assert client.get("/tutor/settings/database", cookies=cookies).status_code == 403
    assert client.get("/api/admin/rbac/staff", cookies=cookies).status_code == 403
    assert client.get("/api/tutor/analytics/overview", cookies=cookies).status_code == 403

    # Self-service RBAC profile still accessible
    me_resp = client.get("/api/admin/rbac/me", cookies=cookies)
    assert me_resp.status_code == 200
    assert me_resp.json()["effective_permissions"] == []
    assert me_resp.json()["scope"]["scope_type"] == "none"

    # WebSocket rejected with 1008
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(
            "/ws/messages",
            headers={"origin": "http://testserver"},
            cookies=cookies,
        ):
            pass
    assert exc_info.value.code == 1008


def test_finance_only_staff_restricted_to_billing(
    client: TestClient, db_session: Session, tutor_user: User, student_user: User, vps_private_key: str
):
    fin = _create_staff_with_role(db_session, tutor_user, vps_private_key, "finance_lead", "financial_manager")
    cookies, headers, _ = _login_headers_and_cookies(db_session, fin)

    # Permitted billing access
    assert client.get("/tutor/billing", cookies=cookies).status_code == 200
    assert client.get("/api/admin/rbac/audit-logs", cookies=cookies).status_code == 200

    # Denied non-financial routes & owner-only ops
    for denied_path in (
        "/tutor/students",
        f"/tutor/students/{student_user.id}",
        f"/tutor/students/{student_user.id}/plans",
        "/tutor/exams",
        "/tutor/practice-exams",
        "/tutor/historical-exams",
        "/tutor/messages",
        "/tutor/calendar",
        "/tutor/analytics",
        "/api/tutor/analytics/overview",
        "/tutor/books",
        "/tutor/settings/backup",
        "/tutor/settings/database",
        "/api/admin/rbac/staff",
        "/api/admin/rbac/roles",
    ):
        resp = client.get(denied_path, cookies=cookies)
        assert resp.status_code == 403, f"Expected 403 for finance staff on {denied_path}, got {resp.status_code}"

    # DB snapshot download denied
    assert client.post("/tutor/settings/database/snapshot", cookies=cookies, headers=headers).status_code == 403


def test_exam_only_staff_restricted_to_exams(
    client: TestClient, db_session: Session, tutor_user: User, student_user: User, vps_private_key: str
):
    track = AcademicTrack(name="Math RBAC", is_default=False)
    db_session.add(track)
    db_session.flush()
    pexam = PracticeExam(
        title="Mock Sealed Exam",
        grade="12",
        academic_track_id=track.id,
        is_sealed_exam=True,
    )
    db_session.add(pexam)
    db_session.commit()

    exam_mgr = _create_staff_with_role(db_session, tutor_user, vps_private_key, "exam_mgr", "exam_manager")
    cookies, headers, _ = _login_headers_and_cookies(db_session, exam_mgr)

    assert client.get("/tutor/exams", cookies=cookies).status_code == 200
    assert client.get("/tutor/practice-exams", cookies=cookies).status_code == 200
    assert client.get("/tutor/historical-exams", cookies=cookies).status_code == 200
    assert client.get(f"/tutor/practice-exams/{pexam.id}", cookies=cookies).status_code == 200
    assert client.get("/tutor/analytics", cookies=cookies).status_code == 200

    # Denied non-exam domains
    for denied_path in (
        "/tutor/billing",
        "/tutor/students",
        f"/tutor/students/{student_user.id}/plans",
        "/tutor/messages",
        "/tutor/calendar",
        "/tutor/settings/backup",
        "/tutor/settings/database",
        "/api/admin/rbac/staff",
    ):
        resp = client.get(denied_path, cookies=cookies)
        assert resp.status_code == 403, f"Expected 403 for exam staff on {denied_path}, got {resp.status_code}"


def test_assigned_advisor_and_filtered_scope_isolation(
    client: TestClient, db_session: Session, tutor_user: User, vps_private_key: str
):
    track_math = AcademicTrack(name="Math Scope")
    track_bio = AcademicTrack(name="Bio Scope")
    db_session.add_all([track_math, track_bio])
    db_session.commit()

    s_assigned = create_student(db_session, "stu_a", "Assigned Student", "StuPass123!", grade="12")
    s_unassigned = create_student(db_session, "stu_b", "Unassigned Student", "StuPass123!", grade="11")
    s_assigned.academic_track_id = track_math.id
    s_unassigned.academic_track_id = track_bio.id
    db_session.commit()

    plan_a = StudyPlan(
        student_id=s_assigned.id,
        tutor_id=tutor_user.id,
        title="Plan A",
        start_date=date.today(),
        end_date=date.today() + timedelta(days=6),
        status=PlanStatus.PUBLISHED,
    )
    plan_b = StudyPlan(
        student_id=s_unassigned.id,
        tutor_id=tutor_user.id,
        title="Plan B",
        start_date=date.today(),
        end_date=date.today() + timedelta(days=6),
        status=PlanStatus.PUBLISHED,
    )
    conv_a = Conversation(student_id=s_assigned.id, tutor_id=tutor_user.id)
    conv_b = Conversation(student_id=s_unassigned.id, tutor_id=tutor_user.id)
    db_session.add_all([plan_a, plan_b, conv_a, conv_b])
    db_session.flush()
    db_session.add(Message(conversation_id=conv_b.id, sender_id=s_unassigned.id, content="Private msg"))
    db_session.commit()

    advisor = _create_staff_with_role(
        db_session,
        tutor_user,
        vps_private_key,
        "advisor_one",
        "academic_advisor",
        scope_type=AccessScopeType.ASSIGNED.value,
        student_ids=[s_assigned.id],
    )
    cookies, headers, _ = _login_headers_and_cookies(db_session, advisor)

    # Assigned student allowed across directory, detail, plans, export, analytics, chat
    list_resp = client.get("/tutor/students", cookies=cookies)
    assert list_resp.status_code == 200
    assert "Assigned Student" in list_resp.text
    assert "Unassigned Student" not in list_resp.text

    assert client.get(f"/tutor/students/{s_assigned.id}", cookies=cookies).status_code == 200
    assert client.get(f"/tutor/plans/{plan_a.id}", cookies=cookies).status_code == 200
    assert client.get(f"/tutor/plans/{plan_a.id}/export", cookies=cookies).status_code == 200
    assert client.get(f"/api/tutor/analytics/students/{s_assigned.id}", cookies=cookies).status_code == 200
    assert client.get(f"/tutor/messages/student/{s_assigned.id}", cookies=cookies).status_code == 200

    # Unassigned student denied everywhere (direct HTTP, export, HTMX, API, chat)
    assert client.get(f"/tutor/students/{s_unassigned.id}", cookies=cookies).status_code == 403
    assert client.get(f"/tutor/students/{s_unassigned.id}/plans", cookies=cookies).status_code == 403
    assert client.get(f"/tutor/plans/{plan_b.id}", cookies=cookies).status_code == 403
    assert client.get(f"/tutor/plans/{plan_b.id}/export", cookies=cookies).status_code == 403
    assert client.get(f"/api/tutor/analytics/students/{s_unassigned.id}", cookies=cookies).status_code == 403
    assert client.get(f"/tutor/analytics?student_id={s_unassigned.id}", cookies=cookies).status_code == 403
    assert client.get(f"/tutor/messages/student/{s_unassigned.id}", cookies=cookies).status_code == 403
    assert client.post(
        f"/tutor/messages/{conv_b.id}/send",
        cookies=cookies,
        headers=headers,
        data={"content": "Unauthorized"},
    ).status_code == 403

    # Cohort overview only includes assigned student
    overview = client.get("/api/tutor/analytics/overview?refresh=true", cookies=cookies).json()
    overview_ids = {row["student_id"] for row in overview["students_overview"]}
    assert str(s_assigned.id) in overview_ids
    assert str(s_unassigned.id) not in overview_ids

    # Filtered scope by grade="11" switches access cleanly (non-comparable -> VPS approval)
    sc_req = request_expand_staff_scope_approval(
        db_session, tutor_user, advisor.id, scope_type=AccessScopeType.FILTERED.value, allowed_grades=["11"]
    )
    approve_request_via_vps(db_session, sc_req.id, vps_private_key)
    assert client.get(f"/tutor/students/{s_unassigned.id}", cookies=cookies).status_code == 200
    assert client.get(f"/tutor/students/{s_assigned.id}", cookies=cookies).status_code == 403


def test_custom_role_mixed_permissions_via_api(
    client: TestClient, db_session: Session, tutor_user: User, student_user: User, vps_private_key: str
):
    owner_cookies, owner_headers, _ = _login_headers_and_cookies(db_session, tutor_user)

    role_resp = client.post(
        "/api/admin/rbac/roles",
        cookies=owner_cookies,
        headers=owner_headers,
        json={
            "name": "Billing & Exam Viewer",
            "slug": "billing_exam_viewer",
            "description": "Custom mixed read-only role",
            "default_scope_type": "all",
            "permission_keys": ["billing.view", "exams.view"],
        },
    )
    assert role_resp.status_code == 201
    role_id = role_resp.json()["id"]

    staff_resp = client.post(
        "/api/admin/rbac/staff",
        cookies=owner_cookies,
        headers=owner_headers,
        json={
            "username": "mixed_viewer",
            "full_name": "Mixed Viewer",
            "password": "MixedPassword123!",
            "role_ids": [role_id],
            "scope_type": "all",
        },
    )
    assert staff_resp.status_code == 202
    assert staff_resp.json()["approval_required"] is True
    assert db_session.query(User).filter(User.username == "mixed_viewer").first() is None
    approve_request_via_vps(db_session, staff_resp.json()["request"]["id"], vps_private_key)

    mixed = db_session.query(User).filter(User.username == "mixed_viewer").first()
    assert mixed is not None
    cookies, headers, _ = _login_headers_and_cookies(db_session, mixed)

    # Granted views succeed
    assert client.get("/tutor/billing", cookies=cookies).status_code == 200
    assert client.get("/tutor/exams", cookies=cookies).status_code == 200
    assert client.get("/tutor/practice-exams", cookies=cookies).status_code == 200

    # Ungranted mutations and sensitive actions fail
    assert client.post(
        "/tutor/billing/settings",
        cookies=cookies,
        headers=headers,
        data={"default_tuition_amount": "1000000", "default_due_days": "10"},
    ).status_code == 403
    assert client.post(
        "/tutor/billing/invoices/issue-single",
        cookies=cookies,
        headers=headers,
        data={"student_id": str(student_user.id)},
    ).status_code == 403
    assert client.get("/tutor/exams/create", cookies=cookies).status_code == 403
    assert client.get(f"/tutor/practice-exams/{uuid.uuid4()}/solution-pdf", cookies=cookies).status_code == 403
    assert client.get("/tutor/students", cookies=cookies).status_code == 403


def test_immediate_permission_revocation_and_suspension(
    client: TestClient, db_session: Session, tutor_user: User, vps_private_key: str
):
    staff = _create_staff_with_role(db_session, tutor_user, vps_private_key, "revocable_fin", "financial_manager")
    cookies, headers, sess = _login_headers_and_cookies(db_session, staff)

    assert client.get("/tutor/billing", cookies=cookies).status_code == 200

    # Revoke all roles (immediate reduction) -> active session immediately loses access
    assign_staff_roles(db_session, tutor_user, staff.id, role_ids=[])
    assert client.get("/tutor/billing", cookies=cookies).status_code == 403

    # Re-grant (requires VPS approval), confirm access, then suspend (immediate) -> 401 & revoked in DB
    roles = _make_role_map(db_session)
    regrant_req = request_assign_staff_roles_approval(
        db_session, tutor_user, staff.id, role_ids=[roles["financial_manager"].id]
    )
    approve_request_via_vps(db_session, regrant_req.id, vps_private_key)
    assert client.get("/tutor/billing", cookies=cookies).status_code == 200

    set_staff_active_status(db_session, tutor_user, staff.id, is_active=False)
    assert client.get("/tutor/billing", cookies=cookies).status_code == 401
    db_session.refresh(sess)
    assert sess.is_revoked is True


def test_privilege_escalation_and_owner_protection(
    client: TestClient, db_session: Session, tutor_user: User, vps_private_key: str
):
    roles = _make_role_map(db_session)
    gen_admin = _create_staff_with_role(db_session, tutor_user, vps_private_key, "gen_admin", "general_admin")
    low_staff = _create_staff_with_role(db_session, tutor_user, vps_private_key, "low_staff", "support_agent")

    admin_cookies, admin_headers, _ = _login_headers_and_cookies(db_session, gen_admin)

    # General admin cannot access Owner-only system operations
    assert client.get("/tutor/settings/backup", cookies=admin_cookies).status_code == 403
    assert client.get("/tutor/settings/database", cookies=admin_cookies).status_code == 403
    assert client.post("/tutor/settings/database/snapshot", cookies=admin_cookies, headers=admin_headers).status_code == 403

    # Cannot create custom role containing owner-only permission
    esc_role = client.post(
        "/api/admin/rbac/roles",
        cookies=admin_cookies,
        headers=admin_headers,
        json={
            "name": "Sneaky Role",
            "slug": "sneaky_role",
            "permission_keys": ["system.database"],
        },
    )
    assert esc_role.status_code == 403

    # Cannot assign Owner role
    esc_owner = client.patch(
        f"/api/admin/rbac/staff/{low_staff.id}/roles",
        cookies=admin_cookies,
        headers=admin_headers,
        json={"role_ids": [str(roles["owner"].id)]},
    )
    assert esc_owner.status_code == 403

    # Cannot modify self
    self_mod = client.patch(
        f"/api/admin/rbac/staff/{gen_admin.id}/roles",
        cookies=admin_cookies,
        headers=admin_headers,
        json={"role_ids": []},
    )
    assert self_mod.status_code == 403

    # Cannot suspend or demote Owner
    assert client.post(
        f"/api/admin/rbac/staff/{tutor_user.id}/suspend",
        cookies=admin_cookies,
        headers=admin_headers,
    ).status_code == 403

    with pytest.raises(OwnerProtectionError):
        delete_staff_user(db_session, gen_admin, tutor_user.id)
    with pytest.raises(OwnerProtectionError):
        set_staff_access_scope(db_session, gen_admin, tutor_user.id, scope_type="none")

    # Cannot grant permission they lack (billing.configure)
    with pytest.raises(PrivilegeEscalationError):
        create_custom_role(
            db_session,
            gen_admin,
            name="Billing Config Role",
            slug="billing_cfg_role",
            permission_keys=["billing.configure"],
        )

    # Blocked attempts were recorded in RBAC audit log
    blocked_logs = (
        db_session.query(RbacAuditLog)
        .filter(RbacAuditLog.action == "PRIVILEGE_ESCALATION_BLOCKED")
        .all()
    )
    assert len(blocked_logs) >= 4

    # Ownership transfer requires Owner + valid password
    owner_cookies, owner_headers, _ = _login_headers_and_cookies(db_session, tutor_user)
    bad_pw = client.post(
        "/api/admin/rbac/ownership/transfer",
        cookies=owner_cookies,
        headers=owner_headers,
        json={"new_owner_id": str(gen_admin.id), "current_password": "WrongPassword!"},
    )
    assert bad_pw.status_code == 400

    non_owner_transfer = client.post(
        "/api/admin/rbac/ownership/transfer",
        cookies=admin_cookies,
        headers=admin_headers,
        json={"new_owner_id": str(low_staff.id), "current_password": "StaffPassword123!"},
    )
    assert non_owner_transfer.status_code == 403

    good_transfer = client.post(
        "/api/admin/rbac/ownership/transfer",
        cookies=owner_cookies,
        headers=owner_headers,
        json={"new_owner_id": str(gen_admin.id), "current_password": "TutorSecretPassword123!"},
    )
    assert good_transfer.status_code == 202
    assert good_transfer.json()["approval_required"] is True
    db_session.refresh(tutor_user)
    assert tutor_user.is_owner is True  # Still Owner until VPS approves!
    approve_request_via_vps(db_session, good_transfer.json()["request"]["id"], vps_private_key)
    db_session.refresh(tutor_user)
    db_session.refresh(gen_admin)
    assert gen_admin.is_owner is True
    assert tutor_user.is_owner is False
    # Former owner is safely demoted to general_admin (still operational, not Owner)
    assert "system.database" not in get_effective_permissions(db_session, tutor_user)
    assert "students.view" in get_effective_permissions(db_session, tutor_user)


def test_migration_script_non_destructive():
    mig_path = Path("alembic/versions/y7a8b9c0d1e2_add_rbac_and_multi_admin.py")
    assert detect_destructive_operations(mig_path) == []


def test_migration_single_tutor_promoted_and_data_preserved(tmp_path: Path):
    db_file = tmp_path / "single_tutor.db"
    db_url = f"sqlite:///{db_file.as_posix()}"

    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "x6f7a8b9c0d1")

    eng = create_engine(db_url)
    with eng.begin() as conn:
        tutor_id = uuid.uuid4().hex
        student_id = uuid.uuid4().hex
        inv_id = uuid.uuid4().hex
        conn.execute(
            text(
                "INSERT INTO users (id, username, hashed_password, role, full_name, timezone, is_active, "
                "is_subjects_customized, totp_enabled, billing_mode, tg_notify_billing, tg_notify_academic, "
                "tg_notify_messages, created_at, updated_at) "
                "VALUES (:id, 'sole_tutor', 'hash', 'TUTOR', 'Sole Tutor', 'Asia/Tehran', 1, 0, 0, 'default', 1, 1, 1, "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"id": tutor_id},
        )
        conn.execute(
            text(
                "INSERT INTO users (id, username, hashed_password, role, full_name, timezone, is_active, "
                "is_subjects_customized, totp_enabled, billing_mode, tg_notify_billing, tg_notify_academic, "
                "tg_notify_messages, created_at, updated_at) "
                "VALUES (:id, 'stu_keep', 'hash', 'STUDENT', 'Preserved Student', 'Asia/Tehran', 1, 0, 0, 'default', 1, 1, 1, "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"id": student_id},
        )
        conn.execute(
            text(
                "INSERT INTO invoices (id, student_id, title, base_amount, unique_offset, payable_amount, "
                "start_date, due_date, status, created_at, updated_at) "
                "VALUES (:id, :sid, 'Existing Invoice', 500000, 101, 5000101, '2026-12-01', '2026-12-30', 'pending', "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"id": inv_id, "sid": student_id},
        )

    command.upgrade(cfg, "head")

    with eng.connect() as conn:
        assert inspect(conn).has_table("roles")
        assert inspect(conn).has_table("permissions")
        assert inspect(conn).has_table("staff_access_scopes")
        tutor_row = conn.execute(text("SELECT is_owner, role FROM users WHERE username='sole_tutor'")).fetchone()
        assert bool(tutor_row[0]) is True
        assert tutor_row[1] == "TUTOR"
        student_row = conn.execute(text("SELECT is_owner, full_name FROM users WHERE username='stu_keep'")).fetchone()
        assert bool(student_row[0]) is False
        assert student_row[1] == "Preserved Student"
        inv_cnt = conn.execute(text("SELECT COUNT(*) FROM invoices WHERE title='Existing Invoice'")).scalar()
        assert inv_cnt == 1
        role_cnt = conn.execute(text("SELECT COUNT(*) FROM roles")).scalar()
        assert role_cnt == len(BUILTIN_ROLE_TEMPLATES_BY_SLUG)
    eng.dispose()


def test_migration_ambiguous_tutors_not_auto_promoted(tmp_path: Path):
    db_file = tmp_path / "multi_tutor.db"
    db_url = f"sqlite:///{db_file.as_posix()}"

    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "x6f7a8b9c0d1")

    eng = create_engine(db_url)
    with eng.begin() as conn:
        for uname in ("tutor_alpha", "tutor_beta"):
            conn.execute(
                text(
                    "INSERT INTO users (id, username, hashed_password, role, full_name, timezone, is_active, "
                    "is_subjects_customized, totp_enabled, billing_mode, tg_notify_billing, tg_notify_academic, "
                    "tg_notify_messages, created_at, updated_at) "
                    "VALUES (:id, :u, 'hash', 'TUTOR', :u, 'Asia/Tehran', 1, 0, 0, 'default', 1, 1, 1, "
                    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                ),
                {"id": uuid.uuid4().hex, "u": uname},
            )

    command.upgrade(cfg, "head")

    SessionLocalTmp = sessionmaker(bind=eng)
    with SessionLocalTmp() as session:
        owners = session.query(User).filter(User.is_owner.is_(True)).all()
        assert owners == []

        with pytest.raises(AmbiguousOwnershipError):
            initialize_rbac_and_ownership(session, strict=True)

        chosen = designate_owner(session, username="tutor_beta")
        assert chosen.is_owner is True
        owners_after = session.query(User).filter(User.is_owner.is_(True)).all()
        assert [u.username for u in owners_after] == ["tutor_beta"]
    eng.dispose()


def test_fresh_install_provision_creates_owner(db_session: Session):
    owner = provision_tutor(db_session, "fresh_owner", "FreshOwnerPass123!", full_name="Fresh Owner")
    assert owner.is_owner is True
    assert get_effective_permissions(db_session, owner) == frozenset(PERMISSION_REGISTRY.keys())

    # Subsequent provision for a second username must NOT overwrite or promote it to Owner
    second = provision_tutor(db_session, "second_staff", "SecondStaffPass123!", full_name="Second Staff")
    assert second.id != owner.id
    assert second.is_owner is False
    assert get_effective_permissions(db_session, second) == frozenset()

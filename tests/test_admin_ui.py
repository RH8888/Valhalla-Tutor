"""Regression tests for ADMIN-02 Multi-Admin Management UI, Role Builder, and permission-aware navigation."""
from __future__ import annotations

import uuid

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.i18n import LOCALE_COOKIE_NAME
from app.core.permissions import PERMISSION_REGISTRY
from app.models.rbac import AccessScopeType, RbacAuditLog, Role, StaffStudentAssignment
from app.models.session import UserSession
from app.models.track import AcademicTrack
from app.models.user import User
from app.services.auth_service import create_session
from app.services.rbac_service import (
    get_effective_permissions,
    get_staff_access_scope,
    sync_permissions_and_builtin_roles,
)
from app.services.vps_approval_service import request_create_staff_approval
from app.services.user_service import create_student
from tests.conftest import approve_request_via_vps


def _auth(db: Session, user: User):
    token, sess = create_session(db, user)
    return {SESSION_COOKIE_NAME: token}, sess.csrf_token, sess


def _role_map(db: Session) -> dict[str, Role]:
    sync_permissions_and_builtin_roles(db)
    return {r.slug: r for r in db.query(Role).all()}


def _make_staff(
    db: Session,
    owner: User,
    username: str,
    role_slug: str,
    vps_private_key: str,
    scope_type: str | None = None,
) -> User:
    roles = _role_map(db)
    req = request_create_staff_approval(
        db,
        owner,
        username=username,
        full_name=username.replace("_", " ").title(),
        password="StrongPassword123!",
        email=f"{username}@valhalla.local",
        role_ids=[roles[role_slug].id],
        scope_type=scope_type,
    )
    done = approve_request_via_vps(db, req.id, vps_private_key)
    user = db.query(User).filter(User.id == done.result_user_id).first()
    assert user is not None
    return user


def test_owner_admin_ui_pages_render_fa_and_en(client: TestClient, db_session: Session, tutor_user: User):
    sync_permissions_and_builtin_roles(db_session)
    cookies, _, _ = _auth(db_session, tutor_user)

    for path in (
        "/tutor/admin/staff",
        "/tutor/admin/staff/create",
        "/tutor/admin/roles",
        "/tutor/admin/roles/create",
        "/tutor/admin/audit",
    ):
        r_en = client.get(path, cookies={**cookies, LOCALE_COOKIE_NAME: "en"})
        assert r_en.status_code == 200, f"EN failed for {path}: {r_en.status_code}"
        assert 'lang="en" dir="ltr"' in r_en.text

        r_fa = client.get(path, cookies={**cookies, LOCALE_COOKIE_NAME: "fa"})
        assert r_fa.status_code == 200, f"FA failed for {path}: {r_fa.status_code}"
        assert 'lang="fa" dir="rtl"' in r_fa.text

    staff_html = client.get("/tutor/admin/staff", cookies={**cookies, LOCALE_COOKIE_NAME: "fa"}).text
    assert "/tutor/admin/staff" in staff_html
    assert "/tutor/admin/roles" in staff_html
    assert "/tutor/admin/audit" in staff_html
    assert "مدیران" in staff_html

    # Permission matrix must render real registered permissions
    role_form_html = client.get("/tutor/admin/roles/create", cookies={**cookies, LOCALE_COOKIE_NAME: "en"}).text
    for key in ("students.view", "exams.answer_keys", "billing.settle", "system.backups"):
        assert f'value="{key}"' in role_form_html


def test_owner_full_staff_lifecycle_via_ui(
    client: TestClient, db_session: Session, tutor_user: User, vps_private_key: str
):
    roles = _role_map(db_session)
    s1 = create_student(db_session, username="st_ui_1", full_name="Student One", password="StudentPassword1!", grade="11")
    s2 = create_student(db_session, username="st_ui_2", full_name="Student Two", password="StudentPassword1!", grade="12")
    track = AcademicTrack(name="Math UI Track")
    db_session.add(track)
    db_session.commit()
    db_session.refresh(track)

    cookies, csrf, _ = _auth(db_session, tutor_user)

    # 1. Submit staff creation -> redirects to pending VPS approval (no User created yet!)
    create_resp = client.post(
        "/tutor/admin/staff/create",
        cookies=cookies,
        data={
            "csrf_token": csrf,
            "full_name": "Sara Advisor",
            "username": "sara_advisor",
            "email": "sara@valhalla.local",
            "password": "InitPassword123!",
            "confirm_password": "InitPassword123!",
            "timezone": "Asia/Tehran",
            "role_ids": [str(roles["academic_advisor"].id)],
            "scope_type": "assigned",
        },
        follow_redirects=False,
    )
    assert create_resp.status_code == 303
    assert create_resp.headers["location"].startswith("/tutor/admin/approvals/")
    assert db_session.query(User).filter(User.username == "sara_advisor").first() is None
    req_id = create_resp.headers["location"].split("/tutor/admin/approvals/")[1].split("?")[0]
    approve_request_via_vps(db_session, req_id, vps_private_key)

    staff = db_session.query(User).filter(User.username == "sara_advisor").first()
    assert staff is not None

    # Search & filter on staff list
    list_resp = client.get("/tutor/admin/staff?q=sara_advisor", cookies=cookies)
    assert list_resp.status_code == 200
    assert "Sara Advisor" in list_resp.text

    # 2. Edit profile (immediate non-privilege change)
    prof_resp = client.post(
        f"/tutor/admin/staff/{staff.id}/profile",
        cookies=cookies,
        data={
            "csrf_token": csrf,
            "full_name": "Sara Updated",
            "email": "sara.updated@valhalla.local",
            "timezone": "UTC",
        },
        follow_redirects=False,
    )
    assert prof_resp.status_code == 303
    db_session.refresh(staff)
    assert staff.full_name == "Sara Updated"
    assert staff.email == "sara.updated@valhalla.local"

    # 3. Assign role change (adds financial_manager -> requires VPS approval)
    role_resp = client.post(
        f"/tutor/admin/staff/{staff.id}/roles",
        cookies=cookies,
        data={"csrf_token": csrf, "role_ids": [str(roles["financial_manager"].id)]},
        follow_redirects=False,
    )
    assert role_resp.status_code == 303
    assert role_resp.headers["location"].startswith("/tutor/admin/approvals/")
    role_req_id = role_resp.headers["location"].split("/tutor/admin/approvals/")[1].split("?")[0]
    approve_request_via_vps(db_session, role_req_id, vps_private_key)
    eff = get_effective_permissions(db_session, staff)
    assert "billing.view" in eff
    assert "exams.answer_keys" not in eff

    # 4. Change scope to filtered grades/tracks (assigned -> filtered requires VPS approval)
    scope_resp = client.post(
        f"/tutor/admin/staff/{staff.id}/scope",
        cookies=cookies,
        data={
            "csrf_token": csrf,
            "scope_type": "filtered",
            "allowed_grades": ["11"],
            "allowed_track_ids": [str(track.id)],
        },
        follow_redirects=False,
    )
    assert scope_resp.status_code == 303
    assert scope_resp.headers["location"].startswith("/tutor/admin/approvals/")
    scope_req_id = scope_resp.headers["location"].split("/tutor/admin/approvals/")[1].split("?")[0]
    approve_request_via_vps(db_session, scope_req_id, vps_private_key)
    scope = get_staff_access_scope(db_session, staff)
    assert scope.scope_type == AccessScopeType.FILTERED.value
    assert set(scope.allowed_grades or []) == {"11"}
    assert str(track.id) in set(scope.allowed_track_ids or [])

    # 5. Bulk assign students (expansion requires VPS approval) & remove one (immediate!)
    assign_resp = client.post(
        f"/tutor/admin/staff/{staff.id}/students",
        cookies=cookies,
        data={"csrf_token": csrf, "student_ids": [str(s1.id), str(s2.id)]},
        follow_redirects=False,
    )
    assert assign_resp.status_code == 303
    assert assign_resp.headers["location"].startswith("/tutor/admin/approvals/")
    st_req_id = assign_resp.headers["location"].split("/tutor/admin/approvals/")[1].split("?")[0]
    approve_request_via_vps(db_session, st_req_id, vps_private_key)
    assigned = db_session.query(StaffStudentAssignment).filter(StaffStudentAssignment.staff_user_id == staff.id).all()
    assert {a.student_id for a in assigned} == {s1.id, s2.id}

    assign_resp2 = client.post(
        f"/tutor/admin/staff/{staff.id}/students",
        cookies=cookies,
        data={"csrf_token": csrf, "student_ids": [str(s1.id)]},
        follow_redirects=False,
    )
    assert assign_resp2.status_code == 303
    assert assign_resp2.headers["location"].startswith(f"/tutor/admin/staff/{staff.id}")
    assigned2 = db_session.query(StaffStudentAssignment).filter(StaffStudentAssignment.staff_user_id == staff.id).all()
    assert {a.student_id for a in assigned2} == {s1.id}

    # 6. Active session revocation (immediate!)
    staff_cookies, _, staff_sess = _auth(db_session, staff)
    rev_resp = client.post(
        f"/tutor/admin/staff/{staff.id}/sessions/revoke-all",
        cookies=cookies,
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert rev_resp.status_code == 303
    db_session.refresh(staff_sess)
    assert staff_sess.is_revoked is True

    # 7. Password reset requires VPS approval, revokes sessions on approval, never leaks password
    _, _, staff_sess2 = _auth(db_session, staff)
    new_pw = "NewUltraSecret99!"
    pw_resp = client.post(
        f"/tutor/admin/staff/{staff.id}/reset-password",
        cookies=cookies,
        data={"csrf_token": csrf, "new_password": new_pw, "confirm_password": new_pw},
        follow_redirects=False,
    )
    assert pw_resp.status_code == 303
    assert pw_resp.headers["location"].startswith("/tutor/admin/approvals/")
    pw_req_id = pw_resp.headers["location"].split("/tutor/admin/approvals/")[1].split("?")[0]
    approve_request_via_vps(db_session, pw_req_id, vps_private_key)
    db_session.refresh(staff_sess2)
    assert staff_sess2.is_revoked is True
    detail_html = client.get(f"/tutor/admin/staff/{staff.id}", cookies=cookies).text
    assert new_pw not in detail_html
    assert "InitPassword123!" not in detail_html
    assert "Sara Updated" in detail_html

    # 8. Suspend (immediate!) and reactivate (requires VPS approval!)
    sus_resp = client.post(
        f"/tutor/admin/staff/{staff.id}/toggle-status",
        cookies=cookies,
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert sus_resp.status_code == 303
    db_session.refresh(staff)
    assert staff.is_active is False

    act_resp = client.post(
        f"/tutor/admin/staff/{staff.id}/toggle-status",
        cookies=cookies,
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert act_resp.status_code == 303
    assert act_resp.headers["location"].startswith("/tutor/admin/approvals/")
    db_session.refresh(staff)
    assert staff.is_active is False  # Still suspended until VPS approves!
    act_req_id = act_resp.headers["location"].split("/tutor/admin/approvals/")[1].split("?")[0]
    approve_request_via_vps(db_session, act_req_id, vps_private_key)
    db_session.refresh(staff)
    assert staff.is_active is True

    # Activity history rendered on detail page & audit log
    audit_page = client.get("/tutor/admin/audit", cookies=cookies)
    assert audit_page.status_code == 200
    assert "sara_advisor" in audit_page.text


def test_role_builder_create_duplicate_edit_safe_delete(
    client: TestClient, db_session: Session, tutor_user: User, vps_private_key: str
):
    roles = _role_map(db_session)
    cookies, csrf, _ = _auth(db_session, tutor_user)

    # Create custom role from scratch
    cr = client.post(
        "/tutor/admin/roles/create",
        cookies=cookies,
        data={
            "csrf_token": csrf,
            "name": "QA Viewer",
            "slug": "qa_viewer",
            "description": "Custom read-only QA role",
            "default_scope_type": "assigned",
            "permissions": ["students.view", "exams.view"],
        },
        follow_redirects=False,
    )
    assert cr.status_code == 303
    custom = db_session.query(Role).filter(Role.slug == "qa_viewer").first()
    assert custom is not None and not custom.is_system

    # Edit custom role
    ed = client.post(
        f"/tutor/admin/roles/{custom.id}/edit",
        cookies=cookies,
        data={
            "csrf_token": csrf,
            "name": "QA Viewer Plus",
            "description": "Updated QA role",
            "default_scope_type": "all",
            "permissions": ["students.view", "exams.view", "analytics.view"],
        },
        follow_redirects=False,
    )
    assert ed.status_code == 303
    db_session.refresh(custom)
    assert custom.name == "QA Viewer Plus"

    # Assign custom role to a staff user via VPS approval -> cannot delete while in use
    qa_req = request_create_staff_approval(
        db_session,
        tutor_user,
        username="qa_staff",
        full_name="QA Staff",
        password="QaPassword123!",
        email="qa@valhalla.local",
        role_ids=[custom.id],
    )
    qa_done = approve_request_via_vps(db_session, qa_req.id, vps_private_key)
    qa_user = db_session.query(User).filter(User.id == qa_done.result_user_id).first()
    assert qa_user is not None
    blocked_del = client.post(
        f"/tutor/admin/roles/{custom.id}/delete",
        cookies=cookies,
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert blocked_del.status_code == 303
    assert "err=" in blocked_del.headers["location"]
    assert db_session.query(Role).filter(Role.id == custom.id).first() is not None

    # Duplicate built-in role
    dup = client.post(
        f"/tutor/admin/roles/{roles['exam_manager'].id}/duplicate",
        cookies=cookies,
        data={"csrf_token": csrf, "name": "Exam Manager Copy", "slug": "exam_manager_copy"},
        follow_redirects=False,
    )
    assert dup.status_code == 303
    assert "/tutor/admin/roles/" in dup.headers["location"]
    dup_id = uuid.UUID(dup.headers["location"].split("/tutor/admin/roles/")[1].split("?")[0])
    dup_role = db_session.query(Role).filter(Role.id == dup_id).first()
    assert dup_role is not None and not dup_role.is_system

    # Delete unused duplicated custom role cleanly
    ok_del = client.post(
        f"/tutor/admin/roles/{dup_role.id}/delete",
        cookies=cookies,
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert ok_del.status_code == 303
    assert "msg=" in ok_del.headers["location"]
    assert db_session.query(Role).filter(Role.id == dup_role.id).first() is None
    assert qa_user.id is not None


def test_security_csrf_and_anti_escalation_on_admin_ui(
    client: TestClient, db_session: Session, tutor_user: User, vps_private_key: str
):
    roles = _role_map(db_session)
    gen_admin = _make_staff(db_session, tutor_user, "gen_admin_ui", "general_admin", vps_private_key, scope_type="all")
    ga_cookies, ga_csrf, _ = _auth(db_session, gen_admin)

    # Missing CSRF token rejected
    no_csrf = client.post(
        f"/tutor/admin/staff/{tutor_user.id}/toggle-status",
        cookies=ga_cookies,
        data={},
        follow_redirects=False,
    )
    assert no_csrf.status_code in (400, 403)

    # General Admin cannot suspend, delete, or edit Owner
    r_sus = client.post(
        f"/tutor/admin/staff/{tutor_user.id}/toggle-status",
        cookies=ga_cookies,
        data={"csrf_token": ga_csrf},
        follow_redirects=False,
    )
    assert r_sus.status_code == 303 and "err=" in r_sus.headers["location"]
    db_session.refresh(tutor_user)
    assert tutor_user.is_active is True

    # General Admin cannot elevate themselves via role assignment
    r_self = client.post(
        f"/tutor/admin/staff/{gen_admin.id}/roles",
        cookies=ga_cookies,
        data={"csrf_token": ga_csrf, "role_ids": [str(roles["owner"].id)]},
        follow_redirects=False,
    )
    assert r_self.status_code == 303 and "err=" in r_self.headers["location"]
    assert "system.ownership" not in get_effective_permissions(db_session, gen_admin)

    # Audit log recorded blocked attempts
    blocked = (
        db_session.query(RbacAuditLog)
        .filter(RbacAuditLog.action == "PRIVILEGE_ESCALATION_BLOCKED")
        .count()
    )
    assert blocked >= 1


def test_permission_aware_navigation_and_settings_tabs(
    client: TestClient, db_session: Session, tutor_user: User, vps_private_key: str
):
    fin = _make_staff(db_session, tutor_user, "fin_ui_staff", "financial_manager", vps_private_key, scope_type="all")
    exam = _make_staff(db_session, tutor_user, "exam_ui_staff", "exam_manager", vps_private_key, scope_type="all")

    fin_cookies, _, _ = _auth(db_session, fin)
    fin_html = client.get("/tutor/billing", cookies={**fin_cookies, LOCALE_COOKIE_NAME: "en"}).text
    assert 'href="/tutor/billing"' in fin_html
    assert 'href="/tutor/students"' not in fin_html
    assert 'href="/tutor/exams"' not in fin_html
    assert 'href="/tutor/admin/staff"' not in fin_html
    assert 'href="/tutor/settings/backup"' not in fin_html
    assert 'href="/tutor/settings/database"' not in fin_html

    fin_settings = client.get("/tutor/settings/appearance", cookies={**fin_cookies, LOCALE_COOKIE_NAME: "en"}).text
    assert 'href="/tutor/settings/appearance"' in fin_settings
    assert 'href="/tutor/settings/backup"' not in fin_settings
    assert 'href="/tutor/settings/database"' not in fin_settings

    # Finance staff denied direct access to staff/roles management; audit.view is granted by template
    assert client.get("/tutor/admin/staff", cookies=fin_cookies).status_code == 403
    assert client.get("/tutor/admin/roles", cookies=fin_cookies).status_code == 403
    assert client.get("/tutor/admin/audit", cookies=fin_cookies).status_code == 200

    # Role without audit.view is denied access to audit logs
    assistant = _make_staff(db_session, tutor_user, "asst_ui_staff", "assistant_advisor", vps_private_key, scope_type="assigned")
    asst_cookies, _, _ = _auth(db_session, assistant)
    assert client.get("/tutor/admin/audit", cookies=asst_cookies).status_code == 403

    exam_cookies, _, _ = _auth(db_session, exam)
    exam_html = client.get("/tutor/exams", cookies={**exam_cookies, LOCALE_COOKIE_NAME: "en"}).text
    assert 'href="/tutor/exams"' in exam_html
    assert 'href="/tutor/billing"' not in exam_html
    assert 'href="/tutor/admin/staff"' not in exam_html
    assert 'href="/tutor/settings/backup"' not in exam_html
    assert len(PERMISSION_REGISTRY) > 0


def test_rbac_persian_i18n_roles_and_permissions(client: TestClient, db_session: Session, tutor_user: User):
    sync_permissions_and_builtin_roles(db_session)
    cookies, csrf, _ = _auth(db_session, tutor_user)

    # Create a custom role whose name should stay verbatim in FA mode
    cr = client.post(
        "/tutor/admin/roles/create",
        cookies=cookies,
        data={
            "csrf_token": csrf,
            "name": "Custom Ops Alpha",
            "slug": "custom_ops_alpha",
            "description": "Custom team role",
            "default_scope_type": "assigned",
            "permissions": ["students.view"],
        },
        follow_redirects=False,
    )
    assert cr.status_code == 303

    # /tutor/admin/staff/create in Persian must show Persian built-in role names & no raw English leaks
    create_fa = client.get("/tutor/admin/staff/create", cookies={**cookies, LOCALE_COOKIE_NAME: "fa"}).text
    assert "مدیر کل" in create_fa
    assert "مشاور تحصیلی" in create_fa
    assert "مدیر مالی" in create_fa
    assert "Custom Ops Alpha" in create_fa
    assert "General Administrator" not in create_fa
    assert "Academic Advisor" not in create_fa

    # /tutor/admin/roles in Persian
    roles_fa = client.get("/tutor/admin/roles", cookies={**cookies, LOCALE_COOKIE_NAME: "fa"}).text
    assert "مدیر آزمون‌ها" in roles_fa
    assert "تحلیل‌گر (فقط خواندنی)" in roles_fa
    assert "Custom Ops Alpha" in roles_fa

    # /tutor/admin/roles/create in Persian must show corrected domain labels & Persian permission labels
    matrix_fa = client.get("/tutor/admin/roles/create", cookies={**cookies, LOCALE_COOKIE_NAME: "fa"}).text
    assert "مدیریت نقش‌ها" in matrix_fa
    assert "سیستم و نگهداری" in matrix_fa
    assert "صفحه اصلی و افتخارات" in matrix_fa
    assert "مشاهده دانش‌آموزان" in matrix_fa
    assert "مدیریت کلیدهای پاسخ محرمانه" in matrix_fa

    # English mode must retain English role & permission labels
    create_en = client.get("/tutor/admin/staff/create", cookies={**cookies, LOCALE_COOKIE_NAME: "en"}).text
    assert 'lang="en" dir="ltr"' in create_en
    assert "General Administrator" in create_en
    assert "Academic Advisor" in create_en
    matrix_en = client.get("/tutor/admin/roles/create", cookies={**cookies, LOCALE_COOKIE_NAME: "en"}).text
    assert "View students" in matrix_en
    assert "Role Management" in matrix_en
    assert "System & Maintenance" in matrix_en


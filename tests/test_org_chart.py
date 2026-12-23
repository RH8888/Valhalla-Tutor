"""Focused regression, security, concurrency, RBAC, and migration tests for the Visual Org Chart."""
from __future__ import annotations

import uuid
from datetime import timedelta
from pathlib import Path

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import Session

from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.i18n import LOCALE_COOKIE_NAME
from app.core.timezone import now_utc
from app.models.org_chart import OrgDelegation, OrgDepartment, OrgSettings
from app.models.rbac import AccessScopeType, Role, StaffApprovalRequest, StaffStudentAssignment
from app.models.user import User
from app.services.auth_service import create_session
from app.services.rbac_service import (
    can_access_student,
    create_custom_role,
    get_effective_permissions,
    sync_permissions_and_builtin_roles,
)
from app.services.user_service import create_student
from app.services.vps_approval_service import request_create_staff_approval
from tests.conftest import approve_request_via_vps


def _auth(db: Session, user: User, locale: str = "en"):
    token, sess = create_session(db, user, ip_address="203.0.113.77")
    return {SESSION_COOKIE_NAME: token, LOCALE_COOKIE_NAME: locale}, {"X-CSRF-Token": sess.csrf_token}


def _create_staff(
    db: Session,
    owner: User,
    vps_private_key: str,
    username: str,
    perm_keys: list[str],
    scope_type: str = AccessScopeType.ASSIGNED.value,
    student_ids: list[uuid.UUID] | None = None,
) -> tuple[User, Role]:
    sync_permissions_and_builtin_roles(db)
    role = create_custom_role(
        db,
        actor=owner,
        name=f"Org Role {username}",
        slug=f"org_role_{username}",
        description="Org chart test role",
        permission_keys=perm_keys,
        default_scope_type=scope_type,
    )
    req = request_create_staff_approval(
        db,
        owner,
        username=username,
        full_name=username.replace("_", " ").title(),
        password="StaffPassword123!",
        email=f"{username}@valhalla.local",
        role_ids=[role.id],
        scope_type=scope_type,
        student_ids=student_ids or [],
    )
    done = approve_request_via_vps(db, req.id, vps_private_key)
    u = db.query(User).filter(User.id == done.result_user_id).first()
    assert u is not None
    return u, role


def test_org_chart_security_rbac_independence_owner_protection_and_cycles(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    vps_private_key: str,
):
    s_hidden = create_student(db_session, "org_stu_hidden", "Hidden Student", "Pass12345!", grade="12")
    s_free = create_student(db_session, "org_stu_free", "Free Student", "Pass12345!", grade="11")

    manager, _ = _create_staff(
        db_session,
        tutor_user,
        vps_private_key,
        "org_mgr",
        ["org.view", "org.manage", "students.view"],
        scope_type=AccessScopeType.ASSIGNED.value,
        student_ids=[],
    )
    subordinate, _ = _create_staff(
        db_session,
        tutor_user,
        vps_private_key,
        "org_sub",
        ["org.view", "students.view", "roles.view"],
        scope_type=AccessScopeType.ASSIGNED.value,
        student_ids=[s_hidden.id],
    )
    no_org_user, _ = _create_staff(
        db_session,
        tutor_user,
        vps_private_key,
        "org_nope",
        ["students.view"],
        scope_type=AccessScopeType.NONE.value,
    )

    owner_ck, owner_hdr = _auth(db_session, tutor_user, "en")
    mgr_ck, mgr_hdr = _auth(db_session, manager, "en")
    nope_ck, _ = _auth(db_session, no_org_user, "en")

    # 1. Unauthorized user blocked (403)
    assert client.get("/tutor/admin/org-chart", cookies=nope_ck).status_code == 403
    assert client.get("/api/admin/org/chart", cookies=nope_ck).status_code == 403

    # 2. Make subordinate report to manager
    chart_res = client.get("/api/admin/org/chart", cookies=owner_ck)
    assert chart_res.status_code == 200
    ver = chart_res.json()["structure_version"]

    mv = client.post(
        f"/api/admin/org/staff/{subordinate.id}/move",
        cookies=owner_ck,
        headers=owner_hdr,
        json={"new_manager_id": str(manager.id), "expected_structure_version": ver},
    )
    assert mv.status_code == 200

    # 3. Stale optimistic lock version rejected (409)
    stale = client.post(
        f"/api/admin/org/staff/{subordinate.id}/move",
        cookies=owner_ck,
        headers=owner_hdr,
        json={"new_manager_id": None, "expected_structure_version": ver},
    )
    assert stale.status_code == 409

    # 4. Circular manager line blocked (400)
    cyc = client.post(
        f"/api/admin/org/staff/{manager.id}/move",
        cookies=owner_ck,
        headers=owner_hdr,
        json={"new_manager_id": str(subordinate.id)},
    )
    assert cyc.status_code == 400

    # 5. Owner protected from being moved under someone or edited by non-owner (403)
    assert client.post(
        f"/api/admin/org/staff/{tutor_user.id}/move",
        cookies=owner_ck,
        headers=owner_hdr,
        json={"new_manager_id": str(manager.id)},
    ).status_code == 403
    assert client.patch(
        f"/api/admin/org/staff/{tutor_user.id}",
        cookies=mgr_ck,
        headers=mgr_hdr,
        json={"job_title": "Hijacked"},
    ).status_code == 403

    # 6. CRITICAL RBAC INDEPENDENCE: being subordinate's manager + delegation NEVER grants student or role access
    assert can_access_student(db_session, manager, s_hidden.id) is False
    dlg_res = client.post(
        "/api/admin/org/delegations",
        cookies=owner_ck,
        headers=owner_hdr,
        json={
            "delegator_user_id": str(subordinate.id),
            "delegate_user_id": str(manager.id),
            "title": "Vacation cover",
            "expires_at": (now_utc() + timedelta(days=3)).isoformat(),
        },
    )
    assert dlg_res.status_code == 201
    assert can_access_student(db_session, manager, s_hidden.id) is False
    assert "roles.view" not in get_effective_permissions(db_session, manager)

    # Server-side redaction: manager lacks roles.view & cannot see subordinate's hidden student or free unassigned student
    mgr_chart = client.get("/api/admin/org/chart", cookies=mgr_ck).json()
    sub_card = next(x for x in mgr_chart["staff"] if x["id"] == str(subordinate.id))
    assert sub_card["permissions_redacted"] is True
    assert sub_card["effective_permissions"] == []
    assert all(st["id"] != str(s_hidden.id) for st in sub_card["students"])
    assert all(st["id"] != str(s_free.id) for st in mgr_chart["intelligence"]["unassigned_students"])

    # Owner DOES see effective permissions and unassigned students
    own_chart = client.get("/api/admin/org/chart", cookies=owner_ck).json()
    own_sub = next(x for x in own_chart["staff"] if x["id"] == str(subordinate.id))
    assert own_sub["permissions_redacted"] is False
    assert "students.view" in own_sub["effective_permissions"]
    assert any(st["id"] == str(s_free.id) for st in own_chart["intelligence"]["unassigned_students"])


def test_org_chart_departments_positions_delegations_settings_vps_transfer_and_i18n(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    vps_private_key: str,
):
    s_move = create_student(db_session, "org_stu_move", "Move Student", "Pass12345!", grade="12")
    staff_a, _ = _create_staff(
        db_session,
        tutor_user,
        vps_private_key,
        "org_staff_a",
        ["org.view", "students.view"],
        scope_type=AccessScopeType.ASSIGNED.value,
        student_ids=[s_move.id],
    )
    staff_b, _ = _create_staff(
        db_session,
        tutor_user,
        vps_private_key,
        "org_staff_b",
        ["org.view", "students.view"],
        scope_type=AccessScopeType.ASSIGNED.value,
        student_ids=[],
    )

    owner_ck, owner_hdr = _auth(db_session, tutor_user, "fa")

    # 1. Nested departments, cycle prevention, reorder & archive with migration
    d1 = client.post(
        "/api/admin/org/departments",
        cookies=owner_ck,
        headers=owner_hdr,
        json={"name": "آموزش", "name_en": "Education", "color": "#4f46e5"},
    ).json()
    d2 = client.post(
        "/api/admin/org/departments",
        cookies=owner_ck,
        headers=owner_hdr,
        json={"name": "ریاضی", "name_en": "Math", "parent_department_id": d1["id"]},
    ).json()
    assert client.patch(
        f"/api/admin/org/departments/{d1['id']}",
        cookies=owner_ck,
        headers=owner_hdr,
        json={"parent_department_id": d2["id"]},
    ).status_code == 400
    assert client.post(
        f"/api/admin/org/departments/{d1['id']}/archive",
        cookies=owner_ck, headers=owner_hdr,
        json={"migrate_to_department_id": d2["id"]},
    ).status_code == 400
    assert client.post(
        "/api/admin/org/departments/reorder",
        cookies=owner_ck,
        headers=owner_hdr,
        json={"ordered_ids": [d2["id"], d1["id"]]},
    ).status_code == 200

    # 2. Management position & vacancy detection + multi-membership >100% allocation alert
    pos = client.post(
        "/api/admin/org/positions",
        cookies=owner_ck,
        headers=owner_hdr,
        json={"title": "سرپرست آموزش", "department_id": d1["id"], "is_management": True, "target_headcount": 1},
    ).json()
    assert client.patch(
        f"/api/admin/org/staff/{staff_a.id}",
        cookies=owner_ck,
        headers=owner_hdr,
        json={
            "memberships": [
                {"department_id": d1["id"], "position_id": None, "allocation_pct": 70, "is_primary": True},
                {"department_id": d2["id"], "position_id": None, "allocation_pct": 50, "is_primary": False},
            ]
        },
    ).status_code == 200

    # 3. Auto-expire stale delegation
    stale_dlg = OrgDelegation(
        delegator_user_id=staff_a.id,
        delegate_user_id=staff_b.id,
        title="Expired cover",
        starts_at=now_utc() - timedelta(days=5),
        expires_at=now_utc() - timedelta(hours=1),
        status="active",
    )
    db_session.add(stale_dlg)
    db_session.commit()

    chart = client.get("/api/admin/org/chart", cookies=owner_ck).json()
    db_session.refresh(stale_dlg)
    assert stale_dlg.status == "expired"
    assert any(v["id"] == pos["id"] for v in chart["intelligence"]["vacant_positions"])
    assert any(i["code"] == "over_allocated" and i["user_id"] == str(staff_a.id) for i in chart["intelligence"]["inconsistencies"])

    # 4. Impact preview & bulk student reassignment PRESERVING mandatory VPS approval
    prev = client.post(
        "/api/admin/org/impact-preview",
        cookies=owner_ck,
        headers=owner_hdr,
        json={"operation": "bulk_reassign_students", "to_user_id": str(staff_b.id), "student_ids": [str(s_move.id)]},
    ).json()
    assert prev["vps_approval_required"] is True

    xfer = client.post(
        "/api/admin/org/bulk-reassign-students",
        cookies=owner_ck,
        headers=owner_hdr,
        json={"to_user_id": str(staff_b.id), "from_user_id": str(staff_a.id), "student_ids": [str(s_move.id)]},
    )
    assert xfer.status_code == 200
    xj = xfer.json()
    assert xj["vps_approval_required"] is True
    # Zero premature access before VPS signature!
    assert can_access_student(db_session, staff_b, s_move.id) is False
    assert db_session.query(StaffApprovalRequest).filter(StaffApprovalRequest.id == uuid.UUID(xj["approval_request_id"])).first() is not None

    # After VPS approval, access takes effect
    approve_request_via_vps(db_session, uuid.UUID(xj["approval_request_id"]), vps_private_key)
    assert can_access_student(db_session, staff_b, s_move.id) is True

    # 5. Archive department with migration & settings update & history
    assert client.post(
        f"/api/admin/org/departments/{d2['id']}/archive",
        cookies=owner_ck,
        headers=owner_hdr,
        json={"migrate_to_department_id": d1["id"]},
    ).status_code == 200
    cfg_res = client.patch(
        "/api/admin/org/settings",
        cookies=owner_ck,
        headers=owner_hdr,
        json={"advisor_student_warn_threshold": 15, "advisor_student_overload_threshold": 25, "compact_cards": True},
    )
    assert cfg_res.status_code == 200
    assert cfg_res.json()["advisor_student_overload_threshold"] == 25

    hist = client.get("/api/admin/org/history", cookies=owner_ck).json()["items"]
    assert len(hist) >= 5

    # 6. Bilingual SSR page (FA RTL & EN LTR)
    fa_page = client.get("/tutor/admin/org-chart", cookies=owner_ck)
    assert fa_page.status_code == 200
    assert "چارت سازمانی" in fa_page.text
    assert 'dir="rtl"' in fa_page.text

    en_ck, _ = _auth(db_session, tutor_user, "en")
    en_page = client.get("/tutor/admin/org-chart", cookies=en_ck)
    assert en_page.status_code == 200
    assert "Organization Chart" in en_page.text
    assert 'dir="ltr"' in en_page.text


def test_org_chart_alembic_migration_roundtrip(tmp_path: Path):
    db_file = tmp_path / "org_mig.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")

    command.upgrade(cfg, "head")
    eng = create_engine(f"sqlite:///{db_file}")
    tables = set(inspect(eng).get_table_names())
    expected = {
        "org_settings",
        "org_departments",
        "org_positions",
        "org_staff_profiles",
        "org_memberships",
        "org_delegations",
        "org_audit_logs",
    }
    assert expected.issubset(tables)
    eng.dispose()

    command.downgrade(cfg, "e5a6b7c8d9e0")
    eng2 = create_engine(f"sqlite:///{db_file}")
    tables_after = set(inspect(eng2).get_table_names())
    assert expected.isdisjoint(tables_after)
    eng2.dispose()

    command.upgrade(cfg, "head")
    eng3 = create_engine(f"sqlite:///{db_file}")
    assert expected.issubset(set(inspect(eng3).get_table_names()))
    eng3.dispose()

"""Focused security, isolation, dynamic scope, transfer, VPS & migration tests for relationship-driven Org Chart."""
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
from app.core.timezone import now_utc, today_local
from app.models.billing import Invoice, InvoiceStatus
from app.models.org_chart import OrgRelationship, OrgStudentTeamHistory, OrgTeam
from app.models.rbac import AccessScopeType, StaffApprovalRequest, StaffStudentAssignment
from app.models.user import User
from app.services.auth_service import create_session
from app.services.rbac_service import (
    can_access_student,
    can_perform_on_student,
    create_custom_role,
    get_accessible_student_ids,
    get_effective_permissions,
    set_staff_student_assignments,
    sync_permissions_and_builtin_roles,
)
from app.services.user_service import create_student
from app.services.vps_approval_service import request_create_staff_approval
from tests.conftest import approve_request_via_vps


def _auth(db: Session, user: User, locale: str = "en"):
    token, sess = create_session(db, user, ip_address="203.0.113.88")
    return {SESSION_COOKIE_NAME: token, LOCALE_COOKIE_NAME: locale}, {"X-CSRF-Token": sess.csrf_token}


def _create_staff(
    db: Session,
    owner: User,
    vps_private_key: str,
    username: str,
    perm_keys: list[str],
    scope_type: str = AccessScopeType.NONE.value,
    student_ids: list[uuid.UUID] | None = None,
) -> User:
    sync_permissions_and_builtin_roles(db)
    role = create_custom_role(
        db,
        actor=owner,
        name=f"Rel Role {username}",
        slug=f"rel_role_{username}",
        description="Relationship test role",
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
    return u


def test_cross_team_permission_isolation_dynamic_scopes_and_revocation(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    vps_private_key: str,
):
    sa1 = create_student(db_session, "rel_sa1", "TeamA Student 1", "Pass12345!", grade="12")
    sa2 = create_student(db_session, "rel_sa2", "TeamA Student 2", "Pass12345!", grade="12")
    sa3 = create_student(db_session, "rel_sa3", "TeamA Future Student", "Pass12345!", grade="12")
    sb1 = create_student(db_session, "rel_sb1", "TeamB Student 1", "Pass12345!", grade="11")
    sb2 = create_student(db_session, "rel_sb2", "TeamB Student 2", "Pass12345!", grade="11")

    adv_a = _create_staff(
        db_session, tutor_user, vps_private_key, "rel_adv_a",
        ["students.view", "plans.view", "org.view"],
        scope_type=AccessScopeType.ASSIGNED.value,
        student_ids=[sa1.id, sa2.id],
    )
    adv_b = _create_staff(
        db_session, tutor_user, vps_private_key, "rel_adv_b",
        ["students.view", "plans.view", "org.view"],
        scope_type=AccessScopeType.ASSIGNED.value,
        student_ids=[sb1.id, sb2.id],
    )
    # Shared employee starts with ZERO base roles/scopes!
    shared_ali = _create_staff(
        db_session, tutor_user, vps_private_key, "rel_shared_ali",
        [], scope_type=AccessScopeType.NONE.value, student_ids=[],
    )

    owner_ck, owner_hdr = _auth(db_session, tutor_user, "en")
    adv_a_ck, adv_a_hdr = _auth(db_session, adv_a, "en")
    ali_ck, _ = _auth(db_session, shared_ali, "en")

    # Non-owner advisor cannot create operational relationships (Owner-only by default!)
    assert client.post(
        "/api/admin/org/relationships",
        cookies=adv_a_ck, headers=adv_a_hdr,
        json={"source_user_id": str(adv_a.id), "target_user_id": str(shared_ali.id), "relationship_type": "advisor_finance", "permission_keys": ["billing.view"]},
    ).status_code == 403

    # Connect Advisor A -> Ali (Finance: billing.view + billing.issue on Team A)
    r_fin = client.post(
        "/api/admin/org/relationships",
        cookies=owner_ck, headers=owner_hdr,
        json={
            "source_user_id": str(adv_a.id),
            "target_user_id": str(shared_ali.id),
            "relationship_type": "advisor_finance",
            "label": "Team A Finance",
            "permission_keys": ["students.view", "billing.view", "billing.issue"],
            "student_scope_mode": "team_all",
            "auto_include_future_students": True,
        },
    ).json()
    assert r_fin["vps_approval_required"] is True
    # Pending VPS connection MUST grant ZERO operational access!
    assert "billing.view" not in get_effective_permissions(db_session, shared_ali)
    assert can_perform_on_student(db_session, shared_ali, "billing.view", sa1.id) is False

    # Connect Advisor B -> Ali (Assistant: students.view, plans.view, plans.edit on Team B)
    r_ast = client.post(
        "/api/admin/org/relationships",
        cookies=owner_ck, headers=owner_hdr,
        json={
            "source_user_id": str(adv_b.id),
            "target_user_id": str(shared_ali.id),
            "relationship_type": "advisor_assistant",
            "label": "Team B Assistant",
            "permission_keys": ["students.view", "plans.view", "plans.edit"],
            "student_scope_mode": "team_all",
            "auto_include_future_students": True,
        },
    ).json()
    assert r_ast["vps_approval_required"] is True

    # Approve BOTH via independent VPS signature
    approve_request_via_vps(db_session, uuid.UUID(r_fin["approval_request_id"]), vps_private_key)
    approve_request_via_vps(db_session, uuid.UUID(r_ast["approval_request_id"]), vps_private_key)

    # CRITICAL CROSS-TEAM ISOLATION ASSERTIONS:
    # Ali holds billing.* ONLY on Team A (never Team B!)
    assert can_perform_on_student(db_session, shared_ali, "billing.view", sa1.id) is True
    assert can_perform_on_student(db_session, shared_ali, "billing.issue", sa2.id) is True
    assert can_perform_on_student(db_session, shared_ali, "billing.view", sb1.id) is False
    assert can_perform_on_student(db_session, shared_ali, "billing.issue", sb2.id) is False
    assert get_accessible_student_ids(db_session, shared_ali, permission_key="billing.view") == {sa1.id, sa2.id}

    # Ali holds plans.edit ONLY on Team B (never Team A!)
    assert can_perform_on_student(db_session, shared_ali, "plans.edit", sb1.id) is True
    assert can_perform_on_student(db_session, shared_ali, "plans.edit", sa1.id) is False
    assert get_accessible_student_ids(db_session, shared_ali, permission_key="plans.edit") == {sb1.id, sb2.id}

    # Verify HTTP /tutor/billing page hides Team B students and shows Team A students
    bill_page = client.get("/tutor/billing", cookies=ali_ck)
    assert bill_page.status_code == 200
    assert "TeamA Student 1" in bill_page.text
    assert "TeamB Student 1" not in bill_page.text

    # Dynamic scope: adding sa3 to Advisor A automatically includes sa3 for Ali!
    from app.services.vps_approval_service import request_expand_staff_students_approval
    exp_req = request_expand_staff_students_approval(
        db_session, tutor_user, adv_a.id, student_ids=[sa1.id, sa2.id, sa3.id]
    )
    approve_request_via_vps(db_session, exp_req.id, vps_private_key)
    assert can_perform_on_student(db_session, shared_ali, "billing.view", sa3.id) is True

    # Team settings kill-switch immediately disables billing ops on Team A without affecting Team B
    team_a = db_session.query(OrgTeam).filter(OrgTeam.advisor_user_id == adv_a.id).first()
    assert team_a is not None
    assert client.patch(
        f"/api/admin/org/teams/{team_a.id}",
        cookies=owner_ck, headers=owner_hdr,
        json={"allow_team_billing_ops": False},
    ).status_code == 200
    assert can_perform_on_student(db_session, shared_ali, "billing.view", sa1.id) is False
    assert can_perform_on_student(db_session, shared_ali, "plans.edit", sb1.id) is True

    # Re-enable billing, then suspend Team A relationship -> revokes Team A, preserves Team B!
    client.patch(
        f"/api/admin/org/teams/{team_a.id}",
        cookies=owner_ck, headers=owner_hdr,
        json={"allow_team_billing_ops": True},
    )
    assert can_perform_on_student(db_session, shared_ali, "billing.view", sa1.id) is True
    assert client.post(
        f"/api/admin/org/relationships/{r_fin['relationship']['id']}/suspend",
        cookies=owner_ck, headers=owner_hdr,
    ).status_code == 200
    assert can_perform_on_student(db_session, shared_ali, "billing.view", sa1.id) is False
    assert can_perform_on_student(db_session, shared_ali, "plans.edit", sb1.id) is True

    # Access Inspector returns accurate provenance & what-if-removed
    client.post(
        f"/api/admin/org/relationships/{r_fin['relationship']['id']}/resume",
        cookies=owner_ck, headers=owner_hdr,
    )
    insp_staff = client.get(f"/api/admin/org/inspect/staff/{shared_ali.id}", cookies=owner_ck).json()
    assert len(insp_staff["relationships"]) == 2
    insp_stu = client.get(f"/api/admin/org/inspect/student/{sa1.id}", cookies=owner_ck).json()
    assert any(e["user_id"] == str(shared_ali.id) for e in insp_stu["access_list"])


def test_student_transfer_historical_access_cycles_and_non_transitivity(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    vps_private_key: str,
):
    st = create_student(db_session, "rel_tx_stu", "Transfer Student", "Pass12345!", grade="12")
    today = today_local()
    inv = Invoice(
        student_id=st.id,
        title="Original Invoice",
        base_amount=100000,
        unique_offset=0,
        payable_amount=100000,
        start_date=today,
        due_date=today + timedelta(days=7),
        status=InvoiceStatus.PENDING.value,
    )
    db_session.add(inv)
    db_session.commit()

    adv_a = _create_staff(
        db_session, tutor_user, vps_private_key, "rel_tx_a",
        ["students.view"], scope_type=AccessScopeType.ASSIGNED.value, student_ids=[st.id],
    )
    adv_b = _create_staff(
        db_session, tutor_user, vps_private_key, "rel_tx_b",
        ["students.view"], scope_type=AccessScopeType.ASSIGNED.value, student_ids=[],
    )
    fin_a = _create_staff(
        db_session, tutor_user, vps_private_key, "rel_tx_fina",
        [], scope_type=AccessScopeType.NONE.value, student_ids=[],
    )
    sup_top = _create_staff(
        db_session, tutor_user, vps_private_key, "rel_tx_top",
        [], scope_type=AccessScopeType.NONE.value, student_ids=[],
    )

    owner_ck, owner_hdr = _auth(db_session, tutor_user, "en")

    # Give fin_a read_only historical access on Team A
    rel_fin = client.post(
        "/api/admin/org/relationships",
        cookies=owner_ck, headers=owner_hdr,
        json={
            "source_user_id": str(adv_a.id),
            "target_user_id": str(fin_a.id),
            "relationship_type": "advisor_finance",
            "permission_keys": ["students.view", "billing.view", "billing.issue"],
            "historical_access_mode": "read_only",
        },
    ).json()
    approve_request_via_vps(db_session, uuid.UUID(rel_fin["approval_request_id"]), vps_private_key)
    assert can_perform_on_student(db_session, fin_a, "billing.issue", st.id) is True

    # Transfer student from Advisor A -> Advisor B via VPS approval
    tx = client.post(
        "/api/admin/org/student-transfer",
        cookies=owner_ck, headers=owner_hdr,
        json={"from_advisor_id": str(adv_a.id), "to_advisor_id": str(adv_b.id), "student_ids": [str(st.id)]},
    ).json()
    assert tx["vps_approval_required"] is True
    # Before approval: zero premature transfer!
    assert can_access_student(db_session, adv_b, st.id) is False
    assert can_access_student(db_session, adv_a, st.id) is True

    approve_request_via_vps(db_session, uuid.UUID(tx["approval_request_id"]), vps_private_key)
    # After approval: moved to B, removed from A, invoice untouched, fin_a retains ONLY read-only historical view!
    assert can_access_student(db_session, adv_b, st.id) is True
    assert can_access_student(db_session, adv_a, st.id) is False
    assert can_perform_on_student(db_session, fin_a, "billing.issue", st.id) is False
    assert can_perform_on_student(db_session, fin_a, "billing.view", st.id) is True
    db_session.refresh(inv)
    assert inv.student_id == st.id
    hist_row = db_session.query(OrgStudentTeamHistory).filter(
        OrgStudentTeamHistory.advisor_user_id == adv_a.id,
        OrgStudentTeamHistory.student_id == st.id,
    ).first()
    assert hist_row is not None and hist_row.removed_at is not None and hist_row.transferred_to_advisor_id == adv_b.id

    # Cycle detection on senior_advisor_supervision
    s1 = client.post(
        "/api/admin/org/relationships",
        cookies=owner_ck, headers=owner_hdr,
        json={"source_user_id": str(sup_top.id), "target_user_id": str(adv_b.id), "relationship_type": "senior_advisor_supervision", "permission_keys": ["students.view"]},
    ).json()
    assert s1["vps_approval_required"] is True
    # Closing cycle adv_b -> sup_top blocked (400)
    cyc = client.post(
        "/api/admin/org/relationships",
        cookies=owner_ck, headers=owner_hdr,
        json={"source_user_id": str(adv_b.id), "target_user_id": str(sup_top.id), "relationship_type": "senior_advisor_supervision", "permission_keys": ["students.view"]},
    )
    assert cyc.status_code == 400


def test_org_relationships_alembic_roundtrip(tmp_path: Path):
    db_file = tmp_path / "org_rel_mig.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")
    expected = {
        "org_teams",
        "org_relationship_templates",
        "org_relationships",
        "org_node_positions",
        "org_student_team_history",
    }

    command.upgrade(cfg, "head")
    eng = create_engine(f"sqlite:///{db_file}")
    assert expected.issubset(set(inspect(eng).get_table_names()))
    eng.dispose()

    command.downgrade(cfg, "f6b7c8d9e0f1")
    eng2 = create_engine(f"sqlite:///{db_file}")
    assert expected.isdisjoint(set(inspect(eng2).get_table_names()))
    eng2.dispose()

    command.upgrade(cfg, "head")
    eng3 = create_engine(f"sqlite:///{db_file}")
    assert expected.issubset(set(inspect(eng3).get_table_names()))
    eng3.dispose()

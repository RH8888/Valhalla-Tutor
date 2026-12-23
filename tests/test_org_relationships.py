"""Focused security, isolation, dynamic scope, transfer, VPS & migration tests for relationship-driven Org Chart."""
from __future__ import annotations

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
from app.core.timezone import now_utc, today_local
from app.models.billing import Invoice, InvoiceStatus
from app.models.org_chart import OrgRelationship, OrgStudentTeamHistory, OrgTeam
from app.models.rbac import AccessScopeType, StaffApprovalRequest, StaffStudentAssignment
from app.models.user import User
from app.services.org_chart_service import OrgConflictError
from app.services.org_relationship_service import (
    create_relationship, remove_relationship, suspend_or_resume_relationship, update_relationship,
)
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

    assert client.get(f"/tutor/messages/student/{sa1.id}", cookies=ali_ck).status_code == 403
    assert client.get(f"/tutor/students/{sb1.id}/360/tab/finance", cookies=ali_ck).status_code == 403
    assert client.get(f"/api/admin/org/inspect/staff/{shared_ali.id}", cookies=adv_a_ck).status_code == 403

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
    redacted = client.get("/api/admin/org/chart", cookies=adv_a_ck).json()
    assert all("permission_keys" not in r and "selected_student_ids" not in r for r in redacted["relationships"])
    assert "billing.view" in next(s["effective_permissions"] for s in
        client.get("/api/admin/org/chart", cookies=owner_ck).json()["staff"] if s["id"] == str(shared_ali.id))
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

def test_relationship_approvals_bind_requested_scope_and_cannot_revive_links(db_session, tutor_user, vps_private_key):
    db = db_session
    target = _create_staff(db, tutor_user, vps_private_key, "rel_pending", [])
    data = dict(source_user_id=str(tutor_user.id), target_user_id=str(target.id),
                relationship_type="advisor_teacher", permission_keys=["qa.answer"],
                student_scope_mode="team_filtered", allowed_grades=["12"],
                expires_at=(now_utc() + timedelta(days=1)).isoformat())
    pending = create_relationship(db, tutor_user, data)
    rid = uuid.UUID(pending["relationship"]["id"])
    with pytest.raises(OrgConflictError):
        update_relationship(db, tutor_user, rid, {"allowed_grades": []})
    with pytest.raises(OrgConflictError):
        create_relationship(db, tutor_user, data)
    approve_request_via_vps(db, uuid.UUID(pending["approval_request_id"]), vps_private_key)
    patch = update_relationship(db, tutor_user, rid, {"allowed_grades": [], "expires_at": None})
    assert patch["vps_approval_required"]
    assert patch["relationship"]["allowed_grades"] == ["12"]
    remove_relationship(db, tutor_user, rid)
    with pytest.raises(OrgConflictError):
        approve_request_via_vps(db, uuid.UUID(patch["approval_request_id"]), vps_private_key)
    assert db.get(OrgRelationship, rid).status == "revoked"


def test_student_link_lifecycle_and_drawer_transfer(client, db_session, tutor_user, student_user, vps_private_key):
    db = db_session
    a, b = [_create_staff(db, tutor_user, vps_private_key, "rel_move_" + name, ["students.view"],
                          AccessScopeType.ASSIGNED.value) for name in ("a", "b")]
    sid = student_user.id
    link = create_relationship(db, tutor_user, dict(source_user_id=str(a.id), target_user_id=str(sid),
                                                   relationship_type="advisor_student"))
    rid = uuid.UUID(link["relationship"]["id"])
    approve_request_via_vps(db, uuid.UUID(link["approval_request_id"]), vps_private_key)
    assert can_access_student(db, a, sid)
    suspend_or_resume_relationship(db, tutor_user, rid, suspend=True)
    assert not can_access_student(db, a, sid)
    suspend_or_resume_relationship(db, tutor_user, rid, suspend=False)
    assert can_access_student(db, a, sid)
    cookies, headers = _auth(db, tutor_user)
    transfer = dict(from_advisor_id=str(b.id), to_advisor_id=str(a.id), student_ids=[str(sid)])
    assert client.post("/api/admin/org/student-transfer", cookies=cookies, headers=headers,
                       json=transfer).status_code == 400
    result = client.post("/api/admin/org/transfer", cookies=cookies, headers=headers,
                         json=dict(from_user_id=str(a.id), to_user_id=str(b.id), transfer_students=True)).json()
    assert can_access_student(db, a, sid) and not can_access_student(db, b, sid)
    approve_request_via_vps(db, uuid.UUID(result["student_transfer"]["approval_request_id"]), vps_private_key)
    assert not can_access_student(db, a, sid) and can_access_student(db, b, sid)
    assert db.get(OrgRelationship, rid).status == "revoked"


def test_selected_history_and_fixed_roster(db_session, tutor_user, student_user, vps_private_key):
    db = db_session
    other = create_student(db, "rel_other", "Other", "Pass12345!", grade="11")
    advisor = _create_staff(db, tutor_user, vps_private_key, "rel_scope", [], AccessScopeType.ASSIGNED.value,
                            [student_user.id, other.id])
    shared = _create_staff(db, tutor_user, vps_private_key, "rel_shared", [])
    for params in [
        dict(relationship_type="advisor_finance", permission_keys=["billing.view"],
             student_scope_mode="selected", selected_student_ids=[str(student_user.id)],
             historical_access_mode="read_only"),
        dict(relationship_type="advisor_assistant", permission_keys=["plans.view"],
             auto_include_future_students=False),
    ]:
        result = create_relationship(db, tutor_user, dict(source_user_id=str(advisor.id),
                                                          target_user_id=str(shared.id), **params))
        approve_request_via_vps(db, uuid.UUID(result["approval_request_id"]), vps_private_key)
    assert can_perform_on_student(db, shared, "plans.view", other.id)
    set_staff_student_assignments(db, tutor_user, advisor.id, student_ids=[])
    assert can_perform_on_student(db, shared, "billing.view", student_user.id)
    assert not can_perform_on_student(db, shared, "billing.view", other.id)
    assert not can_perform_on_student(db, shared, "plans.view", other.id)

def test_teacher_subject_scope_expiration_and_independent_grants(db_session, tutor_user, student_user, vps_private_key):
    from types import SimpleNamespace
    from app.services.qa_service import QaPermissionError, assert_can_access_question
    from app.services.org_relationship_service import expire_stale_relationships

    db = db_session
    advisor = _create_staff(db, tutor_user, vps_private_key, "rel_teacher_a", ["students.view"],
                            AccessScopeType.ASSIGNED.value, [student_user.id])
    teacher = _create_staff(db, tutor_user, vps_private_key, "rel_teacher_t", [])
    subject = uuid.uuid4()
    links = []
    for kind, keys in [("advisor_teacher", ["qa.answer", "qa.view_assigned", "students.view"]),
                       ("advisor_assistant", ["students.view"])]:
        result = create_relationship(db, tutor_user, dict(
            source_user_id=str(advisor.id), target_user_id=str(teacher.id), relationship_type=kind,
            permission_keys=keys, allowed_subject_ids=[str(subject)] if kind == "advisor_teacher" else [],
        ))
        approve_request_via_vps(db, result["approval_request_id"], vps_private_key)
        links.append(uuid.UUID(result["relationship"]["id"]))
    question = SimpleNamespace(assigned_teacher_id=teacher.id, subject_id=subject, student_id=student_user.id)
    assert assert_can_access_question(db, teacher, question, require_write=True) == "teacher"
    question.subject_id = uuid.uuid4()
    with pytest.raises(QaPermissionError):
        assert_can_access_question(db, teacher, question, require_write=True)
    remove_relationship(db, tutor_user, links[1])
    assert can_perform_on_student(db, teacher, "students.view", student_user.id)
    db.get(OrgRelationship, links[0]).expires_at = now_utc() - timedelta(seconds=1)
    db.commit()
    assert not can_perform_on_student(db, teacher, "students.view", student_user.id)
    assert expire_stale_relationships(db, commit=True) == 1
    assert db.get(OrgRelationship, links[0]).status == "expired"


def test_invalid_position_batch_and_global_permissions(client, db_session, tutor_user, vps_private_key):
    target = _create_staff(db_session, tutor_user, vps_private_key, "rel_position", [])
    cookies, headers = _auth(db_session, tutor_user)
    key = f"staff:{target.id}"
    url = "/api/admin/org/node-positions"
    positions = [{"node_key": key, "x": 12, "y": -3}, {"node_key": key, "x": 45, "y": 2}]
    assert client.post(url, cookies=cookies, headers=headers, json={"positions": positions}).json()["saved"] == 1
    assert client.post(url, cookies=cookies, headers=headers, json={"positions": [
        positions[0], {"node_key": key, "x": "nan", "y": 0}
    ]}).status_code == 400
    assert client.get("/api/admin/org/chart", cookies=cookies).json()["node_positions"][key]["x"] == 45
    assert client.delete(url, cookies=cookies, headers=headers).status_code == 200
    assert client.get("/api/admin/org/chart", cookies=cookies).json()["node_positions"] == {}
    for perm, status in [("roles.manage", 400), ("system.ownership", 403)]:
        response = client.post("/api/admin/org/relationships", cookies=cookies, headers=headers,
                               json=dict(source_user_id=str(tutor_user.id), target_user_id=str(target.id),
                                         relationship_type="custom", permission_keys=[perm]))
        assert response.status_code == status


def test_advisor_scheduling_and_teacher_team_isolation(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    vps_private_key: str,
):
    from app.models.qa import TeacherProfile, TeacherStudentScopeMode, TeacherSubjectAssignment
    from app.models.subject import Subject
    from app.services.org_relationship_service import ensure_default_relationship_templates
    from app.services.teacher_service import find_eligible_teachers

    ensure_default_relationship_templates(db_session)
    owner_ck, owner_hdr = _auth(db_session, tutor_user, "en")

    # 1. Template advisor_scheduling is seeded and team-scoped
    tpls = client.get("/api/admin/org/templates", cookies=owner_ck).json()["items"]
    sched_tpl = next((t for t in tpls if t["slug"] == "advisor_scheduling"), None)
    assert sched_tpl is not None
    assert "meetings.create" in sched_tpl["default_permission_keys"]
    assert "meetings.approve" in sched_tpl["default_permission_keys"]

    sa = create_student(db_session, "iso_sa", "AdvA Student", "Pass12345!", grade="12")
    sb = create_student(db_session, "iso_sb", "AdvB Student", "Pass12345!", grade="12")
    so = create_student(db_session, "iso_so", "Owner Student", "Pass12345!", grade="12")
    db_session.add(StaffStudentAssignment(
        staff_user_id=tutor_user.id, student_id=so.id, relationship_type="advisor", assigned_by_id=tutor_user.id
    ))
    db_session.commit()

    adv_a = _create_staff(
        db_session, tutor_user, vps_private_key, "iso_adv_a",
        ["students.view", "meetings.view"],
        scope_type=AccessScopeType.ASSIGNED.value,
        student_ids=[sa.id],
    )
    adv_b = _create_staff(
        db_session, tutor_user, vps_private_key, "iso_adv_b",
        ["students.view", "meetings.view"],
        scope_type=AccessScopeType.ASSIGNED.value,
        student_ids=[sb.id],
    )
    sched_a = _create_staff(
        db_session, tutor_user, vps_private_key, "iso_sched_a",
        [], scope_type=AccessScopeType.NONE.value, student_ids=[],
    )

    r_sch = client.post(
        "/api/admin/org/relationships",
        cookies=owner_ck, headers=owner_hdr,
        json={
            "source_user_id": str(adv_a.id),
            "target_user_id": str(sched_a.id),
            "relationship_type": "advisor_scheduling",
            "permission_keys": sched_tpl["default_permission_keys"],
            "student_scope_mode": "team_all",
            "auto_include_future_students": True,
        },
    ).json()
    approve_request_via_vps(db_session, uuid.UUID(r_sch["approval_request_id"]), vps_private_key)
    db_session.refresh(sched_a)
    assert can_perform_on_student(db_session, sched_a, "meetings.create", sa.id) is True
    assert can_perform_on_student(db_session, sched_a, "meetings.create", sb.id) is False
    assert can_perform_on_student(db_session, sched_a, "meetings.create", so.id) is False

    # 2. Teacher isolation across teams and subjects
    subj = Subject(name="Math Isolation Test")
    subj_other = Subject(name="Physics Isolation Test")
    db_session.add_all([subj, subj_other])
    db_session.flush()

    def _make_teacher(uname: str, scope_mode: str) -> User:
        t = _create_staff(
            db_session, tutor_user, vps_private_key, uname,
            ["qa.view_assigned", "qa.answer"],
            scope_type=AccessScopeType.NONE.value,
        )
        db_session.add(TeacherProfile(user_id=t.id, student_scope_mode=scope_mode, is_available=True))
        db_session.add(TeacherSubjectAssignment(teacher_user_id=t.id, subject_id=subj.id, is_active=True))
        db_session.add(TeacherSubjectAssignment(teacher_user_id=t.id, subject_id=subj_other.id, is_active=True))
        db_session.commit()
        return t

    # Teacher exclusively linked to Advisor A (even though profile is all_eligible!)
    t_adv_a = _make_teacher("iso_t_adv_a", TeacherStudentScopeMode.ALL_ELIGIBLE.value)
    # Shared/Owner teacher linked to Owner + Advisor A (only subj), NOT Advisor B
    t_shared = _make_teacher("iso_t_shared", TeacherStudentScopeMode.ASSIGNED_ONLY.value)
    # Global unlinked Owner teacher (all_eligible, no advisor_teacher links)
    t_global = _make_teacher("iso_t_global", TeacherStudentScopeMode.ALL_ELIGIBLE.value)

    for src, tgt, allowed_subjs in (
        (adv_a, t_adv_a, None),
        (tutor_user, t_shared, [str(subj.id)]),
        (adv_a, t_shared, [str(subj.id)]),
    ):
        payload = {
            "source_user_id": str(src.id),
            "target_user_id": str(tgt.id),
            "relationship_type": "advisor_teacher",
            "permission_keys": ["qa.view_assigned", "qa.answer"],
            "student_scope_mode": "team_all",
            "auto_include_future_students": True,
        }
        if allowed_subjs is not None:
            payload["allowed_subject_ids"] = allowed_subjs
        resp = client.post("/api/admin/org/relationships", cookies=owner_ck, headers=owner_hdr, json=payload).json()
        approve_request_via_vps(db_session, uuid.UUID(resp["approval_request_id"]), vps_private_key)

    elig_a = {e["user"].id for e in find_eligible_teachers(db_session, student=sa, subject_id=subj.id)}
    elig_b = {e["user"].id for e in find_eligible_teachers(db_session, student=sb, subject_id=subj.id)}
    elig_o = {e["user"].id for e in find_eligible_teachers(db_session, student=so, subject_id=subj.id)}
    elig_a_other = {e["user"].id for e in find_eligible_teachers(db_session, student=sa, subject_id=subj_other.id)}

    assert t_adv_a.id in elig_a
    assert t_adv_a.id not in elig_b
    assert t_adv_a.id not in elig_o

    assert t_shared.id in elig_a
    assert t_shared.id in elig_o
    assert t_shared.id not in elig_b
    assert t_shared.id not in elig_a_other

    assert t_global.id in elig_a
    assert t_global.id in elig_b
    assert t_global.id in elig_o

    # 3. Teacher detail UI advisor-sharing panel & POST endpoint
    page = client.get(f"/tutor/admin/teachers/{t_shared.id}", cookies=owner_ck)
    assert page.status_code == 200
    assert "Advisor Team Sharing" in page.text

    adv_a_ck, adv_a_hdr = _auth(db_session, adv_a, "en")
    # Non-owner cannot modify advisor sharing
    assert client.post(
        f"/tutor/admin/teachers/{t_shared.id}/advisors",
        cookies=adv_a_ck, headers=adv_a_hdr,
        data={"advisor_ids": [str(adv_a.id)]},
        follow_redirects=False,
    ).status_code == 403

    # Owner swaps t_shared from adv_a to adv_b (keeping Owner)
    post_res = client.post(
        f"/tutor/admin/teachers/{t_shared.id}/advisors",
        cookies=owner_ck, headers=owner_hdr,
        data={"advisor_ids": [str(tutor_user.id), str(adv_b.id)]},
        follow_redirects=False,
    )
    assert post_res.status_code == 303
    assert t_shared.id not in {e["user"].id for e in find_eligible_teachers(db_session, student=sa, subject_id=subj.id)}
    # adv_b is still pending VPS, so t_shared is NOT eligible for sb yet!
    assert t_shared.id not in {e["user"].id for e in find_eligible_teachers(db_session, student=sb, subject_id=subj.id)}

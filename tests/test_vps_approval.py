"""Comprehensive regression tests for Mandatory VPS Approval for Staff Administration."""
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
from app.core.schema_version import detect_destructive_operations
from app.core.timezone import now_utc
from app.core.vps_crypto import (
    build_approval_signing_message,
    derive_ed25519_public_key,
    generate_ed25519_keypair,
    sign_ed25519,
    verify_ed25519,
)
from app.models.rbac import (
    AccessScopeType,
    ApprovalOperationType,
    ApprovalRequestStatus,
    RbacAuditLog,
    Role,
    StaffApprovalRequest,
)
from app.models.user import User, UserRole
from app.services.auth_service import create_session
from app.services.rbac_service import (
    assign_staff_roles,
    create_custom_role,
    create_staff_user,
    get_effective_permissions,
    get_staff_access_scope,
    promote_student_to_staff,
    reset_staff_password,
    reset_staff_two_factor,
    set_staff_access_scope,
    set_staff_active_status,
    set_staff_student_assignments,
    sync_permissions_and_builtin_roles,
    transfer_ownership,
    update_custom_role,
)
from app.services.tutor_provision import provision_tutor
from app.services.user_service import create_student
from app.services.vps_approval_service import (
    VpsApprovalExpiredError,
    VpsApprovalKeyNotConfiguredError,
    VpsApprovalRequiredError,
    VpsApprovalVerificationError,
    cancel_approval_request,
    execute_vps_approval_decision,
    inspect_approval_request_for_vps,
    request_assign_staff_roles_approval,
    request_create_staff_approval,
    request_expand_staff_scope_approval,
    request_expand_staff_students_approval,
    request_promote_student_approval,
    request_reactivate_staff_approval,
    request_reset_staff_2fa_approval,
    request_reset_staff_password_approval,
    request_transfer_ownership_approval,
    request_update_role_permissions_approval,
)
from tests.conftest import approve_request_via_vps


def _auth(db: Session, user: User):
    token, sess = create_session(db, user)
    return {SESSION_COOKIE_NAME: token}, sess.csrf_token, sess


def _roles(db: Session) -> dict[str, Role]:
    sync_permissions_and_builtin_roles(db)
    return {r.slug: r for r in db.query(Role).all()}


def _approved_staff(db: Session, owner: User, vps_priv: str, username: str, role_slug: str, scope: str = "assigned") -> User:
    roles = _roles(db)
    req = request_create_staff_approval(
        db,
        owner,
        username=username,
        full_name=username.replace("_", " ").title(),
        password="StaffPassword123!",
        email=f"{username}@valhalla.local",
        role_ids=[roles[role_slug].id],
        scope_type=scope,
    )
    done = approve_request_via_vps(db, req.id, vps_priv)
    user = db.query(User).filter(User.id == done.result_user_id).first()
    assert user is not None
    return user


def test_ed25519_rfc8032_vectors_and_tamper_rejection():
    # RFC 8032 Section 7.1 TEST 1 (empty message)
    seed1 = "ed25519:9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
    pub1 = "ed25519:d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
    sig1 = (
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
    )
    assert derive_ed25519_public_key(seed1) == pub1
    assert sign_ed25519(seed1, b"") == sig1
    assert verify_ed25519(pub1, b"", sig1) is True
    assert verify_ed25519(pub1, b"x", sig1) is False

    # RFC 8032 Section 7.1 TEST 2 (single byte 0x72)
    seed2 = "ed25519:4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb"
    pub2 = "ed25519:3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c"
    sig2 = (
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
        "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"
    )
    assert derive_ed25519_public_key(seed2) == pub2
    assert sign_ed25519(seed2, b"\x72") == sig2
    assert verify_ed25519(pub2, b"\x72", sig2) is True
    assert verify_ed25519(pub1, b"\x72", sig2) is False
    assert verify_ed25519(pub2, b"\x72", sig2[:-2] + "ff") is False


def test_pending_readonly_staff_cannot_login_until_vps_approval(
    client: TestClient, db_session: Session, tutor_user: User, vps_private_key: str
):
    roles = _roles(db_session)
    cookies, csrf, _ = _auth(db_session, tutor_user)

    # Even read_only_analyst requires VPS approval
    resp = client.post(
        "/tutor/admin/staff/create",
        cookies=cookies,
        data={
            "csrf_token": csrf,
            "full_name": "Readonly Candidate",
            "username": "readonly_cand",
            "email": "ro@valhalla.local",
            "password": "ReadOnlyPass123!",
            "confirm_password": "ReadOnlyPass123!",
            "role_ids": [str(roles["read_only_analyst"].id)],
            "scope_type": "all",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/tutor/admin/approvals/")
    req_id = resp.headers["location"].split("/tutor/admin/approvals/")[1].split("?")[0]

    # Pending account does NOT exist and cannot log in
    assert db_session.query(User).filter(User.username == "readonly_cand").first() is None
    login_page = client.get("/auth/login")
    login_fail = client.post(
        "/auth/login",
        data={"identifier": "readonly_cand", "password": "ReadOnlyPass123!"},
        follow_redirects=False,
    )
    assert login_fail.status_code in (400, 401, 403) or "login" in login_fail.text.lower()

    # Check inspection endpoint never exposes password or hash
    insp = inspect_approval_request_for_vps(db_session, req_id)
    assert insp["integrity_ok"] is True
    assert "ReadOnlyPass123!" not in str(insp)
    assert "hashed_password" not in str(insp)

    # HTMX status endpoint shows pending before approval
    st_before = client.get(f"/tutor/admin/approvals/{req_id}/status", cookies={**cookies, LOCALE_COOKIE_NAME: "fa"})
    assert st_before.status_code == 200
    assert "درخواست‌های در انتظار تأیید" in st_before.text
    assert "hx-trigger" in st_before.text

    # Approve via host-only Ed25519 key
    done = approve_request_via_vps(db_session, req_id, vps_private_key, decision="approve")
    assert done.status == ApprovalRequestStatus.APPROVED.value
    # Hash scrubbed from executed payload
    assert "hashed_password" not in done.payload_json

    created = db_session.query(User).filter(User.username == "readonly_cand").first()
    assert created is not None and created.is_active is True and created.role == UserRole.TUTOR

    # HTMX status endpoint now shows approved and stops polling
    st_after = client.get(f"/tutor/admin/approvals/{req_id}/status", cookies={**cookies, LOCALE_COOKIE_NAME: "fa"})
    assert st_after.status_code == 200
    assert "تأیید شده" in st_after.text
    assert "hx-trigger" not in st_after.text

    # Replay of same approval request is rejected
    with pytest.raises(VpsApprovalVerificationError):
        approve_request_via_vps(db_session, req_id, vps_private_key, decision="approve")

    # Approved account can now authenticate
    login_ok = client.post(
        "/auth/login",
        data={"identifier": "readonly_cand", "password": "ReadOnlyPass123!"},
        follow_redirects=False,
    )
    assert login_ok.status_code == 303
    assert login_page.status_code == 200


def test_reject_cancel_expire_tamper_and_missing_key_fail_closed(
    db_session: Session, tutor_user: User, vps_private_key: str, monkeypatch
):
    roles = _roles(db_session)

    # 1. Reject
    r_rej = request_create_staff_approval(
        db_session, tutor_user, username="rej_user", full_name="Rej User",
        password="ValidPassword123!", role_ids=[roles["read_only_analyst"].id],
    )
    done_rej = approve_request_via_vps(db_session, r_rej.id, vps_private_key, decision="reject", reason="Not approved")
    assert done_rej.status == ApprovalRequestStatus.REJECTED.value
    assert db_session.query(User).filter(User.username == "rej_user").first() is None

    # 2. Cancel prevents subsequent VPS approval
    r_can = request_create_staff_approval(
        db_session, tutor_user, username="can_user", full_name="Can User",
        password="ValidPassword123!", role_ids=[roles["read_only_analyst"].id],
    )
    cancelled = cancel_approval_request(db_session, tutor_user, r_can.id, reason="Mistake")
    assert cancelled.status == ApprovalRequestStatus.CANCELLED.value
    with pytest.raises(VpsApprovalVerificationError):
        approve_request_via_vps(db_session, r_can.id, vps_private_key)
    assert db_session.query(User).filter(User.username == "can_user").first() is None

    # 3. Expiration rejects approval even with valid signature
    r_exp = request_create_staff_approval(
        db_session, tutor_user, username="exp_user", full_name="Exp User",
        password="ValidPassword123!", role_ids=[roles["read_only_analyst"].id],
    )
    info = inspect_approval_request_for_vps(db_session, str(r_exp.id))
    sig = sign_ed25519(
        vps_private_key,
        build_approval_signing_message(
            request_id=info["id"],
            operation_type=info["operation_type"],
            payload_sha256=info["payload_sha256"],
            nonce=info["nonce"],
            expires_at_epoch=int(info["expires_at_epoch"]),
            decision="approve",
        ),
    )
    r_exp.expires_at = now_utc() - timedelta(minutes=2)
    db_session.commit()
    with pytest.raises(VpsApprovalExpiredError):
        execute_vps_approval_decision(db_session, code_or_id=r_exp.request_code, decision="approve", signature_hex=sig)
    db_session.refresh(r_exp)
    assert r_exp.status == ApprovalRequestStatus.EXPIRED.value

    # 4. Payload tampering rejects approval
    r_tamper = request_create_staff_approval(
        db_session, tutor_user, username="tamp_user", full_name="Tamp User",
        password="ValidPassword123!", role_ids=[roles["read_only_analyst"].id],
    )
    t_info = inspect_approval_request_for_vps(db_session, str(r_tamper.id))
    t_sig = sign_ed25519(
        vps_private_key,
        build_approval_signing_message(
            request_id=t_info["id"],
            operation_type=t_info["operation_type"],
            payload_sha256=t_info["payload_sha256"],
            nonce=t_info["nonce"],
            expires_at_epoch=int(t_info["expires_at_epoch"]),
            decision="approve",
        ),
    )
    # Tamper payload to elevate role after request creation
    mutated = dict(r_tamper.payload_json)
    mutated["role_ids"] = [str(roles["general_admin"].id)]
    r_tamper.payload_json = mutated
    db_session.commit()
    with pytest.raises(VpsApprovalVerificationError):
        execute_vps_approval_decision(
            db_session, code_or_id=r_tamper.request_code, decision="approve", signature_hex=t_sig
        )

    # 5. Wrong signing key rejected
    wrong_priv, _ = generate_ed25519_keypair()
    r_bad = request_create_staff_approval(
        db_session, tutor_user, username="bad_sig_user", full_name="Bad Sig",
        password="ValidPassword123!", role_ids=[roles["read_only_analyst"].id],
    )
    with pytest.raises(VpsApprovalVerificationError):
        approve_request_via_vps(db_session, r_bad.id, wrong_priv)

    # 6. Missing public key fails closed
    monkeypatch.setattr("app.core.config.settings.VPS_APPROVAL_PUBLIC_KEY", None)
    with pytest.raises(VpsApprovalKeyNotConfiguredError):
        request_create_staff_approval(
            db_session, tutor_user, username="nokey_user", full_name="No Key",
            password="ValidPassword123!", role_ids=[roles["read_only_analyst"].id],
        )


def test_all_gated_operations_block_direct_calls_and_execute_on_approval(
    db_session: Session, tutor_user: User, student_user: User, vps_private_key: str
):
    roles = _roles(db_session)
    staff = _approved_staff(db_session, tutor_user, vps_private_key, "gated_staff", "support_agent", scope="assigned")
    s2 = create_student(db_session, username="st_gate_2", full_name="Student Gate Two", password="StudentPassword1!")

    # Direct service calls MUST fail closed
    with pytest.raises(VpsApprovalRequiredError):
        create_staff_user(db_session, tutor_user, username="direct_bypass", full_name="Bypass", password="BypassPassword1!")
    with pytest.raises(VpsApprovalRequiredError):
        promote_student_to_staff(db_session, tutor_user, student_user.id, role_ids=[roles["support_agent"].id])
    with pytest.raises(VpsApprovalRequiredError):
        assign_staff_roles(db_session, tutor_user, staff.id, role_ids=[roles["general_admin"].id])
    with pytest.raises(VpsApprovalRequiredError):
        set_staff_access_scope(db_session, tutor_user, staff.id, scope_type="all")
    with pytest.raises(VpsApprovalRequiredError):
        set_staff_student_assignments(db_session, tutor_user, staff.id, student_ids=[student_user.id])
    with pytest.raises(VpsApprovalRequiredError):
        reset_staff_password(db_session, tutor_user, staff.id, new_password="NewBypassPassword1!")
    with pytest.raises(VpsApprovalRequiredError):
        reset_staff_two_factor(db_session, tutor_user, staff.id)
    with pytest.raises(VpsApprovalRequiredError):
        transfer_ownership(db_session, tutor_user, staff.id, require_password=False)

    # Suspension is IMMEDIATE; reactivation requires VPS approval
    set_staff_active_status(db_session, tutor_user, staff.id, is_active=False)
    db_session.refresh(staff)
    assert staff.is_active is False
    with pytest.raises(VpsApprovalRequiredError):
        set_staff_active_status(db_session, tutor_user, staff.id, is_active=True)

    r_act = request_reactivate_staff_approval(db_session, tutor_user, staff.id)
    approve_request_via_vps(db_session, r_act.id, vps_private_key)
    db_session.refresh(staff)
    assert staff.is_active is True

    # Promote student -> VPS approval required & executed
    r_prom = request_promote_student_approval(
        db_session, tutor_user, s2.id, role_ids=[roles["read_only_analyst"].id], scope_type="none"
    )
    approve_request_via_vps(db_session, r_prom.id, vps_private_key)
    db_session.refresh(s2)
    assert s2.role == UserRole.TUTOR

    # Shared in-use role expansion requires VPS approval; unused role edit is immediate
    custom = create_custom_role(
        db_session, tutor_user, name="Shared VPS Role", slug="shared_vps_role",
        permission_keys=["students.view"], default_scope_type="none",
    )
    # Unused: immediate
    update_custom_role(db_session, tutor_user, custom.id, permission_keys=["students.view", "exams.view"])
    # Assign to staff -> now expanding requires VPS approval!
    r_ar = request_assign_staff_roles_approval(db_session, tutor_user, staff.id, role_ids=[custom.id])
    approve_request_via_vps(db_session, r_ar.id, vps_private_key)
    with pytest.raises(VpsApprovalRequiredError):
        update_custom_role(
            db_session, tutor_user, custom.id, permission_keys=["students.view", "exams.view", "billing.view"]
        )
    r_role_up = request_update_role_permissions_approval(
        db_session, tutor_user, custom.id, permission_keys=["students.view", "exams.view", "billing.view"]
    )
    approve_request_via_vps(db_session, r_role_up.id, vps_private_key)
    assert "billing.view" in get_effective_permissions(db_session, staff)

    # Immediate narrowing exceptions work without VPS approval
    set_staff_access_scope(db_session, tutor_user, staff.id, scope_type="none")
    assert get_staff_access_scope(db_session, staff).scope_type == AccessScopeType.NONE.value
    update_custom_role(db_session, tutor_user, custom.id, permission_keys=["students.view"])
    assert "billing.view" not in get_effective_permissions(db_session, staff)

    # Reset 2FA via VPS approval
    staff.totp_enabled = True
    db_session.commit()
    r_2fa = request_reset_staff_2fa_approval(db_session, tutor_user, staff.id)
    approve_request_via_vps(db_session, r_2fa.id, vps_private_key)
    db_session.refresh(staff)
    assert staff.totp_enabled is False

    # Initial Owner bootstrap remains possible
    fresh = provision_tutor(db_session, "bootstrap_owner", "BootstrapPass123!")
    assert fresh.role == UserRole.TUTOR

    # Audit trail contains VPS approval events
    actions = {row[0] for row in db_session.query(RbacAuditLog.action).all()}
    assert "VPS_APPROVAL_REQUESTED" in actions
    assert "VPS_APPROVAL_APPROVED" in actions
    assert "STUDENT_PROMOTED_TO_STAFF" in actions
    assert "STAFF_2FA_RESET" in actions


def test_approval_center_ui_fa_and_en_and_no_web_approve_endpoint(
    client: TestClient, db_session: Session, tutor_user: User
):
    roles = _roles(db_session)
    cookies, csrf, _ = _auth(db_session, tutor_user)
    req = request_create_staff_approval(
        db_session, tutor_user, username="ui_center_cand", full_name="Center Candidate",
        password="CenterPassword123!", role_ids=[roles["financial_manager"].id],
    )

    # Persian Approval Center contains all 5 required labels
    page_fa = client.get("/tutor/admin/approvals", cookies={**cookies, LOCALE_COOKIE_NAME: "fa"})
    assert page_fa.status_code == 200
    for required in (
        "درخواست‌های در انتظار تأیید",
        "تأیید شده",
        "رد شده",
        "منقضی شده",
        "لغو درخواست",
        req.request_code,
    ):
        assert required in page_fa.text, f"Missing Persian label: {required}"
    assert "CenterPassword123!" not in page_fa.text
    assert "hashed_password" not in page_fa.text

    # Detail page renders copyable SSH command + countdown + EN mode
    det_en = client.get(f"/tutor/admin/approvals/{req.id}", cookies={**cookies, LOCALE_COOKIE_NAME: "en"})
    assert det_en.status_code == 200
    assert f"vps-approve {req.request_code}" in det_en.text
    assert "data-expires-at=" in det_en.text
    assert "data-copy-cmd=" in det_en.text

    # Verify NO web/API approve endpoint exists
    assert client.post(f"/tutor/admin/approvals/{req.id}/approve", cookies=cookies, data={"csrf_token": csrf}).status_code in (404, 405)
    assert client.post(f"/api/admin/rbac/approvals/{req.id}/approve", cookies=cookies, headers={"X-CSRF-Token": csrf}).status_code in (404, 405)


def test_vps_approval_migration_non_destructive(tmp_path: Path):
    mig_path = Path("alembic/versions/z8b9c0d1e2f3_add_vps_approval_requests.py")
    assert detect_destructive_operations(mig_path) == []

    db_file = tmp_path / "vps_mig.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "y7a8b9c0d1e2")
    command.upgrade(cfg, "z8b9c0d1e2f3")

    eng = create_engine(db_url)
    with eng.connect() as conn:
        assert inspect(conn).has_table("staff_approval_requests")
    eng.dispose()

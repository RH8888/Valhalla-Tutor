"""Focused security, isolation, side-effect, RBAC, and fuzzy-search tests for View as Student & Command Palette."""
from __future__ import annotations

import re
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
from app.core.security import hash_password
from app.core.timezone import now_utc, today_local
from app.models.billing import Invoice, InvoiceStatus
from app.models.exam import Exam
from app.models.message import Conversation, Message
from app.models.plan import PlanAssignment, TaskType
from app.models.practice_exam import (
    PracticeExam,
    PracticeExamBooklet,
    PracticeExamQuestion,
    StudentPracticeAttempt,
)
from app.models.qa import QaQuestion, QaQuestionStatus
from app.models.rbac import (
    AccessScopeType,
    Role,
    StaffAccessScope,
    StaffStudentAssignment,
    StaffUserRole,
)
from app.models.session import UserSession
from app.models.subject import Subject
from app.models.track import AcademicTrack
from app.models.user import User, UserRole
from app.models.workspace_ux import CommandPaletteItem, StudentPreviewAuditLog, StudentPreviewSession
from app.services.auth_service import create_session
from app.services.plan_service import create_assignment, create_study_plan, publish_study_plan
from app.services.rbac_service import (
    assign_staff_roles,
    create_custom_role,
    sync_permissions_and_builtin_roles,
)
from app.services.user_service import create_student
from app.services.vps_approval_service import (
    request_assign_staff_roles_approval,
    request_create_staff_approval,
)
from tests.conftest import approve_request_via_vps


def _auth(db: Session, user: User, locale: str = "en"):
    token, sess = create_session(db, user, ip_address="203.0.113.90")
    return {SESSION_COOKIE_NAME: token, LOCALE_COOKIE_NAME: locale}, {"X-CSRF-Token": sess.csrf_token}, sess


def _extract_pv_token(location: str) -> str:
    m = re.search(r"[?&]_pv=([^&]+)", location)
    assert m, f"Missing _pv token in redirect location: {location}"
    return m.group(1)


def _create_staff_role_via_vps(
    db: Session,
    owner: User,
    vps_private_key: str,
    username: str,
    perm_keys: list[str],
    scope_type: str = AccessScopeType.ASSIGNED.value,
    assigned_students: list[User] | None = None,
) -> tuple[User, Role]:
    sync_permissions_and_builtin_roles(db)
    role = create_custom_role(
        db,
        actor=owner,
        name=f"Role {username}",
        slug=f"role_{username}",
        description="Preview test role",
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
        student_ids=[s.id for s in (assigned_students or [])],
    )
    done = approve_request_via_vps(db, req.id, vps_private_key)
    user = db.query(User).filter(User.id == done.result_user_id).first()
    assert user is not None
    return user, role


def test_view_as_student_rbac_per_tab_isolation_readonly_and_lifecycle(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    student_user: User,
    vps_private_key: str,
):
    other_student = create_student(db_session, "pv_other", "Other Student", "OtherPass123!", grade="12")
    today = today_local(student_user.timezone)
    math = Subject(name="PreviewMath")
    db_session.add(math)
    db_session.flush()
    plan = create_study_plan(db_session, student_user.id, tutor_user.id, today, title="Preview Plan")
    task = create_assignment(db_session, plan.id, today, math.id, TaskType.CUSTOM, 45, title="Read-only task")
    publish_study_plan(db_session, plan.id)

    # Create unread chat message, unread Q&A, pending invoice, and unviewed practice result
    conv = Conversation(student_id=student_user.id, tutor_id=tutor_user.id, last_message_at=now_utc())
    db_session.add(conv)
    db_session.flush()
    msg = Message(conversation_id=conv.id, sender_id=tutor_user.id, content="Tutor secret chat msg", is_read=False)
    db_session.add(msg)

    qa = QaQuestion(
        student_id=student_user.id,
        subject_id=math.id,
        title="Unread QA Thread",
        status=QaQuestionStatus.ANSWERED.value,
        student_unread_count=2,
    )
    db_session.add(qa)
    inv = Invoice(
        student_id=student_user.id,
        title="SECRET_DUE_INVOICE",
        base_amount=500000,
        unique_offset=0,
        payable_amount=500000,
        start_date=today - timedelta(days=5),
        due_date=today,
        status=InvoiceStatus.PENDING.value,
    )
    db_session.add(inv)
    tr = AcademicTrack(name="PreviewTrack")
    db_session.add(tr)
    db_session.flush()
    pexam = PracticeExam(title="Preview Practice", grade="12", academic_track_id=tr.id)
    db_session.add(pexam)
    db_session.flush()
    att = StudentPracticeAttempt(
        student_id=student_user.id,
        practice_exam_id=pexam.id,
        status="COMPLETED",
        completed_at=now_utc(),
        result_viewed_at=None,
        overall_percentage=75.0,
    )
    db_session.add(att)
    db_session.commit()

    # 1. Owner-only by default: student & general_admin & non-owner cannot start preview
    stu_ck, stu_hdr, _ = _auth(db_session, student_user, "en")
    assert client.post(
        "/tutor/preview/start", cookies=stu_ck, headers=stu_hdr,
        data={"student_id": str(student_user.id)}, follow_redirects=False,
    ).status_code == 403

    gen_user, _ = _create_staff_role_via_vps(
        db_session, tutor_user, vps_private_key, "pv_gen",
        ["students.view", "analytics.view"], scope_type=AccessScopeType.ALL.value,
    )
    gen_ck, gen_hdr, _ = _auth(db_session, gen_user, "en")
    assert client.post(
        "/tutor/preview/start", cookies=gen_ck, headers=gen_hdr,
        data={"student_id": str(student_user.id)}, follow_redirects=False,
    ).status_code == 403
    # Non-owner cannot create custom role containing students.view_as
    esc = client.post(
        "/api/admin/rbac/roles", cookies=gen_ck, headers=gen_hdr,
        json={"name": "Bad Role", "slug": "bad_pv_role", "permission_keys": ["students.view_as"]},
    )
    assert esc.status_code == 403

    # 2. Owner starts preview -> redirects with _pv token; zero student UserSession created
    sessions_before = db_session.query(UserSession).filter(UserSession.user_id == student_user.id).count()
    owner_ck, owner_hdr, owner_sess = _auth(db_session, tutor_user, "en")
    start_resp = client.post(
        "/tutor/preview/start",
        cookies=owner_ck,
        headers=owner_hdr,
        data={"student_id": str(student_user.id), "return_url": f"/tutor/students/{student_user.id}"},
        follow_redirects=False,
    )
    assert start_resp.status_code == 303
    pv_token = _extract_pv_token(start_resp.headers["location"])
    assert db_session.query(UserSession).filter(UserSession.user_id == student_user.id).count() == sessions_before

    # 3. Preview works on student pages & preserves staff identity on tabs WITHOUT _pv
    dash = client.get(f"/student/dashboard?_pv={pv_token}", cookies=owner_ck)
    assert dash.status_code == 200
    assert "Read-Only Preview" in dash.text
    assert student_user.full_name in dash.text
    assert "data-preview-token" in dash.text

    # Normal tab without _pv stays in staff mode (zero cross-tab leakage!)
    staff_tab = client.get(f"/tutor/students/{student_user.id}", cookies=owner_ck)
    assert staff_tab.status_code == 200
    assert "Student 360°" in staff_tab.text
    assert "data-preview-token" not in staff_tab.text

    # Token cannot be reused with a different session cookie
    assert client.get(f"/student/dashboard?_pv={pv_token}", cookies=gen_ck).status_code == 403

    # Navigate permitted student pages & tablet/mobile viewport wrapper
    assert client.get(f"/student/plan?_pv={pv_token}", cookies=owner_ck).status_code == 200
    assert client.get(f"/student/curriculum?_pv={pv_token}", cookies=owner_ck).status_code == 200
    vp_page = client.get(f"/tutor/preview/viewport?_pv={pv_token}&vp=mobile&path=/student/dashboard", cookies=owner_ck)
    assert vp_page.status_code == 200
    assert "vp-frame-mobile" in vp_page.text
    assert "_pv_embed=1" in vp_page.text

    # 4. Strict read-only: mutations blocked (403) & audited without mutating DB
    mut = client.post(
        f"/student/assignments/{task.id}/complete?_pv={pv_token}",
        cookies=owner_ck, headers=owner_hdr,
        follow_redirects=False,
    )
    assert mut.status_code == 403
    db_session.refresh(task)
    assert task.is_completed is False
    assert (
        db_session.query(StudentPreviewAuditLog)
        .filter(StudentPreviewAuditLog.action == "BLOCKED_MUTATION")
        .count()
        >= 1
    )

    # 5. Sensitive / credentials pages always blocked
    assert client.get(f"/student/sessions?_pv={pv_token}", cookies=owner_ck).status_code == 403

    # 6. Zero passive side effects (chat read receipt, Q&A read, practice result_viewed_at)
    chat_pv = client.get(f"/student/chat?_pv={pv_token}", cookies=owner_ck)
    assert chat_pv.status_code == 200
    db_session.refresh(msg)
    assert msg.is_read is False

    qa_pv = client.get(f"/student/qa/{qa.id}?_pv={pv_token}", cookies=owner_ck)
    assert qa_pv.status_code == 200
    db_session.refresh(qa)
    assert qa.student_unread_count == 2

    client.get(f"/student/practice-exams/attempts/{att.id}/results?_pv={pv_token}", cookies=owner_ck)
    db_session.refresh(att)
    assert att.result_viewed_at is None

    # 7. Switch student & exit restores return_url and invalidates token
    sw = client.post(
        "/tutor/preview/switch",
        cookies=owner_ck, headers=owner_hdr,
        data={"pv_token": pv_token, "new_student_id": str(other_student.id), "current_path": "/student/dashboard"},
        follow_redirects=False,
    )
    assert sw.status_code == 303
    pv_token_2 = _extract_pv_token(sw.headers["location"])
    assert pv_token_2 != pv_token
    assert client.get(f"/student/dashboard?_pv={pv_token}", cookies=owner_ck).status_code == 403
    assert client.get(f"/student/dashboard?_pv={pv_token_2}", cookies=owner_ck).status_code == 200

    ex = client.post(
        "/tutor/preview/exit",
        cookies=owner_ck, headers=owner_hdr,
        data={"pv_token": pv_token_2},
        follow_redirects=False,
    )
    assert ex.status_code == 303
    assert ex.headers["location"] == f"/tutor/students/{student_user.id}"
    assert client.get(f"/student/dashboard?_pv={pv_token_2}", cookies=owner_ck).status_code == 403

    # 8. VPS-approved staff with students.view_as ONLY (no chat.view / billing.view / unassigned)
    adv_user, _ = _create_staff_role_via_vps(
        db_session, tutor_user, vps_private_key, "pv_adv",
        ["students.view", "students.view_as"],
        scope_type=AccessScopeType.ASSIGNED.value,
        assigned_students=[student_user],
    )
    adv_ck, adv_hdr, _ = _auth(db_session, adv_user, "en")
    # Unassigned student denied
    assert client.post(
        "/tutor/preview/start", cookies=adv_ck, headers=adv_hdr,
        data={"student_id": str(other_student.id)}, follow_redirects=False,
    ).status_code == 403
    # Assigned student allowed, private chat/billing/qa blocked & due invoice banner hidden!
    adv_start = client.post(
        "/tutor/preview/start", cookies=adv_ck, headers=adv_hdr,
        data={"student_id": str(student_user.id)}, follow_redirects=False,
    )
    assert adv_start.status_code == 303
    adv_pv = _extract_pv_token(adv_start.headers["location"])
    adv_dash = client.get(f"/student/dashboard?_pv={adv_pv}", cookies=adv_ck)
    assert adv_dash.status_code == 200
    assert "SECRET_DUE_INVOICE" not in adv_dash.text
    assert client.get(f"/student/chat?_pv={adv_pv}", cookies=adv_ck).status_code == 403
    assert client.get(f"/student/billing?_pv={adv_pv}", cookies=adv_ck).status_code == 403
    assert client.get(f"/student/qa?_pv={adv_pv}", cookies=adv_ck).status_code == 403

    # Immediate permission revocation kills active preview immediately!
    assign_staff_roles(db_session, tutor_user, adv_user.id, role_ids=[])
    assert client.get(f"/student/dashboard?_pv={adv_pv}", cookies=adv_ck).status_code == 403

    # Expiration enforcement
    fresh_start = client.post(
        "/tutor/preview/start", cookies=owner_ck, headers=owner_hdr,
        data={"student_id": str(student_user.id)}, follow_redirects=False,
    )
    exp_pv = _extract_pv_token(fresh_start.headers["location"])
    pv_rec = db_session.query(StudentPreviewSession).order_by(StudentPreviewSession.created_at.desc()).first()
    pv_rec.expires_at = now_utc() - timedelta(minutes=1)
    db_session.commit()
    assert client.get(f"/student/dashboard?_pv={exp_pv}", cookies=owner_ck).status_code == 403


def test_command_palette_fuzzy_search_roles_multistep_and_settings(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    student_user: User,
    vps_private_key: str,
):
    other_student = create_student(db_session, "cp_hidden", "Secret Hidden Student", "Pass12345!", grade="12")
    exam = Exam(title="Konkur Mock Alpha", is_active=True)
    db_session.add(exam)
    db_session.commit()

    owner_ck, owner_hdr, _ = _auth(db_session, tutor_user, "fa")

    # 1. Typo tolerance + Persian/Arabic normalization + > command-only prefix
    r_typo = client.get("/api/command-palette/search?q=studnt", cookies=owner_ck)
    assert r_typo.status_code == 200
    groups_typo = {g["id"]: g["items"] for g in r_typo.json()["groups"]}
    assert "navigation" in groups_typo or "commands" in groups_typo

    r_cmd = client.get("/api/command-palette/search?q=>view", cookies=owner_ck)
    assert r_cmd.status_code == 200
    cmd_data = r_cmd.json()
    assert cmd_data["command_only"] is True
    assert all(g["id"] == "commands" for g in cmd_data["groups"])
    assert any(it.get("step_action") == "view_as_student" for it in cmd_data["groups"][0]["items"])

    # 2. Multi-step View as Student student picker
    step_owner = client.get(
        f"/api/command-palette/step-students?action=view_as_student&q={student_user.username}",
        cookies=owner_ck,
    )
    assert step_owner.status_code == 200
    assert any(s["id"] == str(student_user.id) for s in step_owner.json()["students"])

    # 3. Contextual suggestions on Student 360° page
    ctx = client.get(
        f"/api/command-palette/search?q=&context_path=/tutor/students/{student_user.id}",
        cookies=owner_ck,
    )
    assert ctx.status_code == 200
    ctx_groups = {g["id"]: g["items"] for g in ctx.json()["groups"]}
    assert "contextual" in ctx_groups
    assert any(it["type"] == "post_preview" for it in ctx_groups["contextual"])

    # 4. Track usage & favorite; verify re-check hides revoked student
    adv_user, _ = _create_staff_role_via_vps(
        db_session, tutor_user, vps_private_key, "cp_adv",
        ["students.view", "analytics.view"],
        scope_type=AccessScopeType.ASSIGNED.value,
        assigned_students=[student_user],
    )
    adv_ck, adv_hdr, _ = _auth(db_session, adv_user, "en")
    client.post(
        "/api/command-palette/favorite",
        cookies=adv_ck, headers=adv_hdr,
        json={
            "key": f"student:{other_student.id}",
            "item_type": "student",
            "title": other_student.full_name,
            "subtitle": f"@{other_student.username}",
            "url": f"/tutor/students/{other_student.id}",
            "icon": "🎓",
        },
    )
    adv_search = client.get("/api/command-palette/search?q=", cookies=adv_ck)
    assert "Secret Hidden Student" not in adv_search.text
    # Step picker denies view_as_student without students.view_as
    assert client.get(
        "/api/command-palette/step-students?action=view_as_student", cookies=adv_ck
    ).json()["students"] == []

    # 5. Student isolation: never sees tutor commands or other students
    stu_ck, _, _ = _auth(db_session, student_user, "en")
    stu_search = client.get(f"/api/command-palette/search?q={other_student.full_name}", cookies=stu_ck)
    assert stu_search.status_code == 200
    assert stu_search.json()["groups"] == []
    stu_cmds = client.get("/api/command-palette/search?q=>", cookies=stu_ck).json()
    all_stu_keys = [it["key"] for g in stu_cmds["groups"] for it in g["items"]]
    assert "cmd:view_as_student" not in all_stu_keys
    assert "cmd:create_student" not in all_stu_keys

    # 6. Financial manager never sees students or academic commands
    fin_user, _ = _create_staff_role_via_vps(
        db_session, tutor_user, vps_private_key, "cp_fin",
        ["billing.view"], scope_type=AccessScopeType.ALL.value,
    )
    fin_ck, _, _ = _auth(db_session, fin_user, "en")
    fin_res = client.get(f"/api/command-palette/search?q={student_user.full_name}", cookies=fin_ck)
    assert fin_res.status_code == 200
    assert fin_res.json()["groups"] == []

    # 7. Settings endpoint updates TTL & max results
    upd = client.post(
        "/tutor/settings/system/workspace-ux",
        cookies=owner_ck, headers=owner_hdr,
        data={"student_preview_ttl_minutes": "15", "command_palette_max_results": "4"},
        follow_redirects=False,
    )
    assert upd.status_code == 303
    sys_page = client.get("/tutor/settings/system", cookies=owner_ck)
    assert sys_page.status_code == 200
    assert 'value="15"' in sys_page.text
    assert 'value="4"' in sys_page.text
    assert 'dir="rtl"' in sys_page.text
    assert "cdn." not in sys_page.text


def test_workspace_ux_alembic_upgrade_downgrade(tmp_path: Path):
    db_file = tmp_path / "ux_mig.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    expected = {
        "student_preview_sessions",
        "student_preview_audit_logs",
        "command_palette_items",
    }

    command.upgrade(cfg, "head")
    eng = create_engine(db_url)
    try:
        with eng.connect() as conn:
            insp = inspect(conn)
            assert expected.issubset(set(insp.get_table_names()))
            cols = {c["name"] for c in insp.get_columns("system_settings")}
            assert "student_preview_ttl_minutes" in cols
            assert "command_palette_max_results" in cols
        command.downgrade(cfg, "d4f5a6b7c8d9")
        with eng.connect() as conn:
            assert expected.isdisjoint(set(inspect(conn).get_table_names()))
        command.upgrade(cfg, "head")
        with eng.connect() as conn:
            assert expected.issubset(set(inspect(conn).get_table_names()))
    finally:
        eng.dispose()


def test_student_progress_filter_preserves_preview_context(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    student_user: User,
):
    from datetime import date
    from app.models.exam import HistoricalExamResult, HistoricalExamSubjectResult

    hr1 = HistoricalExamResult(
        student_id=student_user.id,
        exam_name="Mock Phys 1",
        exam_date=date(2026, 1, 10),
    )
    hr2 = HistoricalExamResult(
        student_id=student_user.id,
        exam_name="Mock Phys 2",
        exam_date=date(2026, 1, 24),
    )
    db_session.add_all([hr1, hr2])
    db_session.flush()
    db_session.add_all([
        HistoricalExamSubjectResult(historical_exam_result_id=hr1.id, subject_name="Physics", percentage=55.0),
        HistoricalExamSubjectResult(historical_exam_result_id=hr1.id, subject_name="Math", percentage=70.0),
        HistoricalExamSubjectResult(historical_exam_result_id=hr2.id, subject_name="Physics", percentage=68.0),
    ])
    db_session.commit()

    owner_ck, owner_hdr, _ = _auth(db_session, tutor_user, "en")
    start_resp = client.post(
        "/tutor/preview/start",
        cookies=owner_ck,
        headers=owner_hdr,
        data={"student_id": str(student_user.id)},
        follow_redirects=False,
    )
    assert start_resp.status_code == 303
    pv_token = _extract_pv_token(start_resp.headers["location"])

    # Without preview token, tutor has no student analytics
    r_no_pv = client.get("/api/analytics/my-progress?subject=Physics", cookies=owner_ck)
    assert r_no_pv.status_code == 200
    assert r_no_pv.json()["available_subjects"] == []
    assert r_no_pv.json()["timeline"] == []

    # With X-Student-Preview-Token header, previewed student's filtered analytics & subject pills return
    r_hdr = client.get(
        "/api/analytics/my-progress?subject=Physics",
        cookies=owner_ck,
        headers={"X-Student-Preview-Token": pv_token},
    )
    assert r_hdr.status_code == 200
    data_hdr = r_hdr.json()
    assert sorted(data_hdr["available_subjects"]) == ["Math", "Physics"]
    assert len(data_hdr["timeline"]) == 2
    assert data_hdr["selected_subject"] == "Physics"

    # With _pv query param, same result
    r_qs = client.get(f"/api/analytics/my-progress?subject=Physics&_pv={pv_token}", cookies=owner_ck)
    assert r_qs.status_code == 200
    assert len(r_qs.json()["timeline"]) == 2

    # Widget template forwards X-Student-Preview-Token and preserves knownSubjects
    widget_html = Path("app/templates/partials/progress_analytics_widget.html").read_text(encoding="utf-8")
    assert "X-Student-Preview-Token" in widget_html
    assert "knownSubjects" in widget_html
    preview_js = Path("app/static/js/student-preview.js").read_text(encoding="utf-8")
    assert "window.fetch" in preview_js
    assert "/api/analytics/my-progress" in preview_js

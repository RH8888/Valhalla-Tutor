"""Focused regression, analytics, lazy-tab, and RBAC/scope tests for Student 360° dashboard."""
from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.i18n import LOCALE_COOKIE_NAME
from app.core.security import hash_password
from app.core.timezone import now_utc, today_local
from app.models.billing import Invoice, InvoiceStatus
from app.models.exam import (
    Exam,
    ExamSession,
    StudentExamResult,
    StudentExamSubjectResult,
)
from app.models.meeting import MeetingStatus, MeetingType, TutorMeeting
from app.models.message import Conversation, Message
from app.models.plan import PlanAssignment, PlanStatus, StudyPlan, TaskType
from app.models.qa import (
    QaQuestion,
    QaQuestionStatus,
    TeacherProfile,
    TeacherStudentAssignment,
    TeacherStudentScopeMode,
    TeacherSubjectAssignment,
)
from app.models.radar import RadarAlert, RadarAlertStatus, RadarFollowup, RadarRuleConfig
from app.models.rbac import (
    AccessScopeType,
    Role,
    StaffAccessScope,
    StaffStudentAssignment,
    StaffUserRole,
)
from app.models.subject import Subject
from app.models.user import User, UserRole
from app.services.analytics_service import update_analytics_thresholds
from app.services.auth_service import create_session
from app.services.plan_service import complete_assignment, create_assignment, create_study_plan, publish_study_plan
from app.services.rbac_service import create_custom_role, sync_permissions_and_builtin_roles
from app.services.user_service import create_student


def _auth(db: Session, user: User, locale: str = "en"):
    token, sess = create_session(db, user, ip_address="203.0.113.10")
    return {SESSION_COOKIE_NAME: token, LOCALE_COOKIE_NAME: locale}, {"X-CSRF-Token": sess.csrf_token}, sess


def _make_subject(db: Session, name: str) -> Subject:
    s = db.query(Subject).filter(Subject.name == name).first()
    if s is None:
        s = Subject(name=name)
        db.add(s)
        db.commit()
        db.refresh(s)
    return s


def _make_staff_with_custom_role(
    db: Session,
    owner: User,
    username: str,
    permissions: list[str],
    scope_type: str = AccessScopeType.ALL.value,
    assigned_students: list[User] | None = None,
) -> User:
    sync_permissions_and_builtin_roles(db)
    staff = User(
        username=username,
        email=f"{username}@valhalla.local",
        hashed_password=hash_password("StaffPassword123!"),
        role=UserRole.TUTOR,
        full_name=username.replace("_", " ").title(),
        is_active=True,
        is_owner=False,
    )
    db.add(staff)
    db.flush()

    role = create_custom_role(
        db,
        actor=owner,
        name=f"Role {username}",
        slug=f"role_{username}",
        description="Test role",
        permission_keys=permissions,
        default_scope_type=scope_type,
    )
    db.add(StaffUserRole(user_id=staff.id, role_id=role.id, assigned_by_id=owner.id))
    db.add(StaffAccessScope(user_id=staff.id, scope_type=scope_type, updated_by_id=owner.id))
    for st in assigned_students or []:
        db.add(StaffStudentAssignment(staff_user_id=staff.id, student_id=st.id, assigned_by_id=owner.id))
    db.commit()
    db.refresh(staff)
    return staff


def _seed_rich_student(db: Session, tutor: User, student: User):
    today = today_local(student.timezone)
    math = _make_subject(db, "Math360")
    phys = _make_subject(db, "Physics360")

    plan_start = today - timedelta(days=9)
    plan = create_study_plan(db, student.id, tutor.id, plan_start, title="Rich 360 Plan")
    t_math_today = create_assignment(
        db, plan.id, today, math.id, TaskType.CUSTOM, 60, title="Math Today Task"
    )
    t_phys_today = create_assignment(
        db, plan.id, today, phys.id, TaskType.CUSTOM, 45, title="Physics Today Task"
    )
    t_math_prev = create_assignment(
        db, plan.id, today - timedelta(days=2), math.id, TaskType.CUSTOM, 90, title="Math Prev Done"
    )
    t_phys_missed = create_assignment(
        db, plan.id, today - timedelta(days=1), phys.id, TaskType.CUSTOM, 30, title="Physics Missed Task"
    )
    t_math_last_week = create_assignment(
        db, plan.id, today - timedelta(days=8), math.id, TaskType.CUSTOM, 60, title="Math Last Week"
    )
    publish_study_plan(db, plan.id)
    complete_assignment(db, t_math_today.id, student.id, actual_duration_minutes=60)
    complete_assignment(db, t_math_prev.id, student.id, actual_duration_minutes=120)
    complete_assignment(db, t_math_last_week.id, student.id, actual_duration_minutes=60)

    # Exams
    exam = Exam(title="Mock360 Series", is_active=True)
    db.add(exam)
    db.flush()
    sess1 = ExamSession(exam_id=exam.id, date=today - timedelta(days=12), title="Mock 1", status="SCHEDULED")
    sess2 = ExamSession(exam_id=exam.id, date=today - timedelta(days=2), title="Mock 2", status="SCHEDULED")
    db.add_all([sess1, sess2])
    db.flush()

    r1 = StudentExamResult(student_id=student.id, exam_session_id=sess1.id, taraz=6100)
    r2 = StudentExamResult(student_id=student.id, exam_session_id=sess2.id, taraz=6500)
    db.add_all([r1, r2])
    db.flush()
    db.add_all([
        StudentExamSubjectResult(student_exam_result_id=r1.id, subject_id=math.id, correct_answers=7, incorrect_answers=1, percentage=70.0),
        StudentExamSubjectResult(student_exam_result_id=r1.id, subject_id=phys.id, correct_answers=4, incorrect_answers=4, percentage=40.0),
        StudentExamSubjectResult(student_exam_result_id=r2.id, subject_id=math.id, correct_answers=9, incorrect_answers=0, percentage=90.0),
        StudentExamSubjectResult(student_exam_result_id=r2.id, subject_id=phys.id, correct_answers=5, incorrect_answers=3, percentage=50.0),
    ])

    # Radar rule & alerts (warning + positive)
    rule = db.get(RadarRuleConfig, "missed_tasks_360")
    if rule is None:
        rule = RadarRuleConfig(
            rule_key="missed_tasks_360",
            category="warning",
            is_enabled=True,
            threshold_value=1.0,
            threshold_unit="count",
            evaluation_period_days=7,
            priority="high",
            min_observations=1,
        )
        db.add(rule)
        db.flush()
    db.add_all([
        RadarAlert(
            student_id=student.id,
            rule_key=rule.rule_key,
            dedup_key=f"warn-{student.id}",
            subject_id=phys.id,
            category="warning",
            priority="high",
            status=RadarAlertStatus.OPEN.value,
            observed_value=2.0,
            observed_display="2 missed",
            threshold_value=1.0,
            threshold_unit="count",
            reason_fa="تکلیف عقب‌افتاده فیزیک",
            reason_en="Overdue Physics task",
        ),
        RadarAlert(
            student_id=student.id,
            rule_key=rule.rule_key,
            dedup_key=f"pos-{student.id}",
            subject_id=math.id,
            category="positive",
            priority="positive",
            status=RadarAlertStatus.OPEN.value,
            observed_value=90.0,
            observed_display="90%",
            threshold_value=80.0,
            threshold_unit="percent",
            reason_fa="جهش عالی در ریاضی",
            reason_en="Strong Math momentum",
        ),
    ])

    # Chat & Meeting
    conv = Conversation(student_id=student.id, tutor_id=tutor.id, last_message_at=now_utc())
    db.add(conv)
    db.flush()
    db.add(Message(conversation_id=conv.id, sender_id=student.id, content="Hello tutor question", is_read=False))

    db.add(
        TutorMeeting(
            tutor_id=tutor.id,
            student_id=student.id,
            start_time=now_utc() + timedelta(days=2),
            end_time=now_utc() + timedelta(days=2, hours=1),
            duration_minutes=60,
            meeting_type=MeetingType.ONLINE,
            status=MeetingStatus.SCHEDULED,
        )
    )

    # Invoices (1 paid, 1 overdue)
    db.add_all([
        Invoice(
            student_id=student.id,
            title="Paid Tuition 360",
            base_amount=400000,
            unique_offset=0,
            payable_amount=400000,
            start_date=today - timedelta(days=40),
            due_date=today - timedelta(days=25),
            status=InvoiceStatus.PAID.value,
            paid_at=now_utc() - timedelta(days=26),
        ),
        Invoice(
            student_id=student.id,
            title="Overdue Tuition 360",
            base_amount=550000,
            unique_offset=0,
            payable_amount=550000,
            start_date=today - timedelta(days=20),
            due_date=today - timedelta(days=3),
            status=InvoiceStatus.OVERDUE.value,
        ),
    ])

    # Private Staff Note
    db.add(
        RadarFollowup(
            alert_id=None,
            student_id=student.id,
            author_id=tutor.id,
            action_type="note",
            note="CONFIDENTIAL_STAFF_NOTE_XYZ",
            reminder_at=now_utc() + timedelta(days=1),
            is_reminder_done=False,
        )
    )

    db.commit()
    return {"math": math, "phys": phys, "plan": plan, "missed": t_phys_missed}


def test_owner_student_360_en_and_fa_full_render(
    client: TestClient, db_session: Session, tutor_user: User, student_user: User
):
    _seed_rich_student(db_session, tutor_user, student_user)
    cookies_en, _, _ = _auth(db_session, tutor_user, "en")

    resp = client.get(f"/tutor/students/{student_user.id}", cookies=cookies_en)
    assert resp.status_code == 200
    assert "Student 360°" in resp.text
    assert "student-360.css" in resp.text
    assert "student-360.js" in resp.text
    assert "chart.umd.min.js" in resp.text
    # All 7 tabs visible for Owner
    for tab in ("overview", "analytics", "study", "communication", "finance", "timeline", "management"):
        assert f'id="tab-{tab}"' in resp.text
    # Real KPI values present (no placeholder)
    assert "Overdue Physics task" in resp.text
    assert "Strong Math momentum" in resp.text
    assert "Mock 2" in resp.text
    assert "cdn." not in resp.text
    assert "unpkg.com" not in resp.text

    # Persian RTL render with zero physical CSS direction classes
    cookies_fa, _, _ = _auth(db_session, tutor_user, "fa")
    resp_fa = client.get(f"/tutor/students/{student_user.id}", cookies=cookies_fa)
    assert resp_fa.status_code == 200
    assert 'dir="rtl"' in resp_fa.text
    assert "پرونده جامع دانش‌آموز" in resp_fa.text
    no_script = re.sub(r"<script.*?</script>", "", resp_fa.text, flags=re.S)
    # Exclude pre-existing password_toggle_btn.html inside dir="ltr" container
    no_pw_toggle = re.sub(r'<button[^>]*data-password-toggle=.*?</button>', "", no_script, flags=re.S)
    assert not re.search(
        r"\b(?:text-left|text-right|right-0|left-0|ml-\d+|mr-\d+|pl-\d+|pr-\d+)\b",
        no_pw_toggle,
    )


def test_empty_student_has_no_fabricated_metrics(
    client: TestClient, db_session: Session, tutor_user: User
):
    empty_student = create_student(
        db_session, username="empty360", full_name="Empty Student", password="StrongPassword123!", grade="11"
    )
    cookies, _, _ = _auth(db_session, tutor_user, "en")
    resp = client.get(f"/tutor/students/{empty_student.id}", cookies=cookies)
    assert resp.status_code == 200
    assert "All clear" in resp.text
    assert "No exams recorded yet." in resp.text

    an_resp = client.get(f"/tutor/students/{empty_student.id}/360/analytics?range=30d", cookies=cookies)
    assert an_resp.status_code == 200
    payload = an_resp.json()
    assert payload["study"]["has_data"] is False
    assert payload["study"]["kpis"]["actual_hours"] == 0.0
    assert payload["exams"]["has_data"] is False
    assert payload["exams"]["kpis"]["avg_percent"] is None


def test_analytics_ranges_comparisons_and_thresholds(
    client: TestClient, db_session: Session, tutor_user: User, student_user: User
):
    seeded = _seed_rich_student(db_session, tutor_user, student_user)
    update_analytics_thresholds(
        db_session, weak_threshold=60.0, mastered_threshold=80.0, drop_threshold=10.0, cache_ttl_seconds=60
    )
    cookies, _, _ = _auth(db_session, tutor_user, "en")

    # 7d window compares against prior 7d window
    r7 = client.get(f"/tutor/students/{student_user.id}/360/analytics?range=7d", cookies=cookies)
    assert r7.status_code == 200
    d7 = r7.json()
    assert d7["study"]["kpis"]["actual_hours"] == 3.0  # 60 + 120 min
    assert d7["study"]["kpis"]["prev_actual_hours"] == 1.0  # 60 min from 8 days ago
    assert d7["study"]["kpis"]["hours_delta"] == 2.0
    assert len(d7["study"]["consistency_calendar"]) == 84

    # Strengths & Weaknesses respect configured thresholds (Math avg 80 -> mastered, Phys avg 45 -> needs_focus)
    strength_names = [s["subject_name"] for s in d7["exams"]["strengths"]]
    weak_names = [w["subject_name"] for w in d7["exams"]["weaknesses"]]
    assert "Math360" in strength_names
    assert "Physics360" in weak_names

    # Filter by Math360 only
    rm = client.get(
        f"/tutor/students/{student_user.id}/360/analytics?range=30d&subject_id={seeded['math'].id}",
        cookies=cookies,
    )
    assert rm.status_code == 200
    dm = rm.json()
    assert [s["subject_name"] for s in dm["study"]["subject_distribution"]] == ["Math360"]
    assert all("Physics360" not in pt["subjects"] for pt in dm["exams"]["timeline"])

    # Invalid custom range rejected cleanly
    rc = client.get(
        f"/tutor/students/{student_user.id}/360/analytics?range=custom&start_date=2026-05-10&end_date=2026-05-01",
        cookies=cookies,
    )
    assert rc.status_code == 400


def test_lazy_tabs_notes_finance_and_timeline(
    client: TestClient, db_session: Session, tutor_user: User, student_user: User
):
    _seed_rich_student(db_session, tutor_user, student_user)
    cookies, headers, _ = _auth(db_session, tutor_user, "en")

    # Communication tab loads chat + meeting + private staff note
    comm = client.get(f"/tutor/students/{student_user.id}/360/tab/communication", cookies=cookies)
    assert comm.status_code == 200
    assert "Hello tutor question" in comm.text
    assert "CONFIDENTIAL_STAFF_NOTE_XYZ" in comm.text

    # Add a new private staff note with reminder via HTMX
    add_note = client.post(
        f"/tutor/students/{student_user.id}/360/notes",
        cookies=cookies,
        headers={**headers, "HX-Request": "true"},
        data={"note": "Follow up on calculus homework", "action_type": "call", "reminder_at": "2026-12-25T10:00"},
    )
    assert add_note.status_code == 200
    assert "Follow up on calculus homework" in add_note.text

    created_fu = (
        db_session.query(RadarFollowup)
        .filter(RadarFollowup.note == "Follow up on calculus homework")
        .first()
    )
    assert created_fu is not None
    assert created_fu.is_reminder_done is False

    # Mark reminder complete
    done_resp = client.post(
        f"/tutor/students/{student_user.id}/360/notes/{created_fu.id}/complete",
        cookies=cookies,
        headers={**headers, "HX-Request": "true"},
    )
    assert done_resp.status_code == 200
    db_session.refresh(created_fu)
    assert created_fu.is_reminder_done is True

    # Finance tab loads KPIs & invoices
    fin = client.get(f"/tutor/students/{student_user.id}/360/tab/finance", cookies=cookies)
    assert fin.status_code == 200
    assert "Paid Tuition 360" in fin.text
    assert "Overdue Tuition 360" in fin.text

    # Issue new invoice inline & mark paid
    iss = client.post(
        f"/tutor/students/{student_user.id}/360/finance/issue",
        cookies=cookies,
        headers={**headers, "HX-Request": "true"},
        data={"title": "Winter Tuition 360", "base_amount": "600000"},
    )
    assert iss.status_code == 200
    assert "Winter Tuition 360" in iss.text

    winter_inv = db_session.query(Invoice).filter(Invoice.title == "Winter Tuition 360").first()
    assert winter_inv is not None
    paid = client.post(
        f"/tutor/students/{student_user.id}/360/finance/{winter_inv.id}/mark-paid",
        cookies=cookies,
        headers={**headers, "HX-Request": "true"},
    )
    assert paid.status_code == 200
    db_session.refresh(winter_inv)
    assert winter_inv.status == InvoiceStatus.PAID.value

    # Timeline tab & category filtering
    tl_all = client.get(f"/tutor/students/{student_user.id}/360/tab/timeline?category=all", cookies=cookies)
    assert tl_all.status_code == 200
    assert "Math Today Task" in tl_all.text
    assert "Winter Tuition 360" in tl_all.text

    tl_fin = client.get(f"/tutor/students/{student_user.id}/360/tab/timeline?category=finance", cookies=cookies)
    assert tl_fin.status_code == 200
    assert "Winter Tuition 360" in tl_fin.text
    assert "Math Today Task" not in tl_fin.text


def test_student_denied_all_student_360_endpoints(
    client: TestClient, db_session: Session, student_user: User
):
    cookies, headers, _ = _auth(db_session, student_user, "en")
    for path in (
        f"/tutor/students/{student_user.id}",
        f"/tutor/students/{student_user.id}/360/analytics",
        f"/tutor/students/{student_user.id}/360/tab/communication",
        f"/tutor/students/{student_user.id}/360/tab/finance",
        f"/tutor/students/{student_user.id}/360/tab/timeline",
    ):
        assert client.get(path, cookies=cookies).status_code == 403
    assert client.post(
        f"/tutor/students/{student_user.id}/360/notes",
        cookies=cookies,
        headers=headers,
        data={"note": "Hack"},
    ).status_code == 403


def test_advisor_scope_hides_finance_and_sensitive_security_panels(
    client: TestClient, db_session: Session, tutor_user: User, student_user: User
):
    _seed_rich_student(db_session, tutor_user, student_user)
    other_student = create_student(
        db_session, username="unassigned360", full_name="Other Student", password="StrongPassword123!", grade="12"
    )
    # Create an active session for student with a distinct IP
    create_session(db_session, student_user, ip_address="198.51.100.77")

    advisor = _make_staff_with_custom_role(
        db_session,
        tutor_user,
        "advisor360",
        ["students.view", "plans.view", "exams.view", "analytics.view", "chat.view", "meetings.view"],
        scope_type=AccessScopeType.ASSIGNED.value,
        assigned_students=[student_user],
    )
    cookies, headers, _ = _auth(db_session, advisor, "en")

    # Assigned student allowed, unassigned student denied
    assert client.get(f"/tutor/students/{other_student.id}", cookies=cookies).status_code == 403
    ok_resp = client.get(f"/tutor/students/{student_user.id}", cookies=cookies)
    assert ok_resp.status_code == 200
    # Finance tab & sensitive session/password data must NOT appear in HTML
    assert 'id="tab-finance"' not in ok_resp.text
    assert "198.51.100.77" not in ok_resp.text
    assert "Revoke all student sessions" not in ok_resp.text
    assert "Reset Password" not in ok_resp.text

    # Direct finance & notes requests strictly rejected (403)
    assert client.get(f"/tutor/students/{student_user.id}/360/tab/finance", cookies=cookies).status_code == 403
    assert client.post(
        f"/tutor/students/{student_user.id}/360/notes",
        cookies=cookies,
        headers=headers,
        data={"note": "Not allowed"},
    ).status_code == 403

    # Timeline must NOT contain financial events or private staff notes
    tl = client.get(f"/tutor/students/{student_user.id}/360/tab/timeline?category=all", cookies=cookies)
    assert tl.status_code == 200
    assert "Overdue Tuition 360" not in tl.text
    assert "CONFIDENTIAL_STAFF_NOTE_XYZ" not in tl.text


def test_subject_scoped_teacher_isolation(
    client: TestClient, db_session: Session, tutor_user: User, student_user: User
):
    seeded = _seed_rich_student(db_session, tutor_user, student_user)
    other_student = create_student(
        db_session, username="other_t_360", full_name="Other Teacher Student", password="StrongPassword123!", grade="12"
    )
    teacher = _make_staff_with_custom_role(
        db_session,
        tutor_user,
        "teacher360_math",
        ["students.view", "plans.view", "exams.view", "analytics.view", "qa.view_assigned"],
        scope_type=AccessScopeType.ALL.value,
    )
    db_session.add(
        TeacherProfile(
            user_id=teacher.id,
            student_scope_mode=TeacherStudentScopeMode.ASSIGNED_ONLY.value,
            is_available=True,
        )
    )
    db_session.add(
        TeacherSubjectAssignment(
            teacher_user_id=teacher.id,
            subject_id=seeded["math"].id,
            is_active=True,
        )
    )
    db_session.add(
        TeacherStudentAssignment(
            teacher_user_id=teacher.id,
            student_id=student_user.id,
            assigned_by_id=tutor_user.id,
        )
    )
    # Q&A: one Math (assigned to this teacher), one Physics (other teacher)
    db_session.add_all([
        QaQuestion(
            student_id=student_user.id,
            subject_id=seeded["math"].id,
            assigned_teacher_id=teacher.id,
            title="Allowed Math Q",
            status=QaQuestionStatus.NEW.value,
        ),
        QaQuestion(
            student_id=student_user.id,
            subject_id=seeded["phys"].id,
            assigned_teacher_id=tutor_user.id,
            title="Secret Physics Q",
            status=QaQuestionStatus.NEW.value,
        ),
    ])
    db_session.commit()

    cookies, _, _ = _auth(db_session, teacher, "en")

    # Unassigned student blocked by TeacherProfile(assigned_only)
    assert client.get(f"/tutor/students/{other_student.id}", cookies=cookies).status_code == 403

    # Detail page hides Physics alerts/tasks/finance/notes
    page = client.get(f"/tutor/students/{student_user.id}", cookies=cookies)
    assert page.status_code == 200
    assert "Scoped to your assigned subjects" in page.text
    assert 'id="tab-finance"' not in page.text
    assert "Physics Missed Task" not in page.text
    assert "Overdue Physics task" not in page.text
    assert "Overdue Tuition 360" not in page.text

    # Analytics payload strictly contains Math360 and excludes Physics360
    an = client.get(f"/tutor/students/{student_user.id}/360/analytics?range=30d", cookies=cookies)
    assert an.status_code == 200
    data = an.json()
    assert [s["subject_name"] for s in data["study"]["subject_distribution"]] == ["Math360"]
    assert all(m["subject_name"] == "Math360" for m in data["exams"]["subjects_mastery"])

    # Directly querying Physics subject_id returns 403
    phys_an = client.get(
        f"/tutor/students/{student_user.id}/360/analytics?range=30d&subject_id={seeded['phys'].id}",
        cookies=cookies,
    )
    assert phys_an.status_code == 403

    # Communication tab shows Math Q&A, hides Physics Q&A and private notes/chat
    comm = client.get(f"/tutor/students/{student_user.id}/360/tab/communication", cookies=cookies)
    assert comm.status_code == 200
    assert "Allowed Math Q" in comm.text
    assert "Secret Physics Q" not in comm.text
    assert "CONFIDENTIAL_STAFF_NOTE_XYZ" not in comm.text
    assert "Hello tutor question" not in comm.text

    # Finance blocked (403)
    assert client.get(f"/tutor/students/{student_user.id}/360/tab/finance", cookies=cookies).status_code == 403

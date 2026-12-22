"""Comprehensive regression tests for Teacher Management & Academic Q&A System."""
from __future__ import annotations

import io
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import Session

from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.schema_version import detect_destructive_operations
from app.core.timezone import now_utc
from app.models.book import Book, BookChapter
from app.models.plan import PlanAssignment, PlanStatus, StudyPlan, TaskType
from app.models.practice_exam import (
    PracticeExam,
    PracticeExamQuestion,
    StudentPracticeAttempt,
)
from app.models.qa import (
    InAppNotification,
    QaAnswerTemplate,
    QaAttachment,
    QaAuditLog,
    QaBookmark,
    QaMessage,
    QaQuestion,
    QaQuestionStatus,
    QaSettings,
    TeacherProfile,
    TeacherStudentAssignment,
    TeacherSubjectAssignment,
)
from app.models.rbac import Role, StaffUserRole
from app.models.user import User
from app.services.academic_service import create_subject, create_track
from app.services.auth_service import create_session
from app.services.qa_service import (
    QaConflictError,
    QaLimitError,
    QaPermissionError,
    QaValidationError,
    add_question_message,
    create_student_question,
    create_teacher_template,
    delete_teacher_template,
    get_or_create_qa_settings,
    get_question_for_user,
    get_student_accessible_references,
    moderate_message,
    rate_question,
    reassign_question,
    run_qa_overdue_check_tick,
    toggle_bookmark,
    update_qa_settings,
    update_question_status,
)
from app.services.rbac_service import (
    assign_staff_roles,
    designate_owner,
    set_staff_active_status,
    sync_permissions_and_builtin_roles,
)
from app.services.teacher_service import (
    find_eligible_teachers,
    pick_auto_assigned_teacher,
    update_teacher_availability,
    update_teacher_student_scope,
    update_teacher_subjects,
)
from app.services.user_service import create_student
from app.services.vps_approval_service import (
    VpsApprovalRequiredError,
    request_create_staff_approval,
    request_reactivate_staff_approval,
)
from tests.conftest import approve_request_via_vps


def _bootstrap_owner(db: Session, tutor_user: User) -> User:
    sync_permissions_and_builtin_roles(db)
    return designate_owner(db, username=tutor_user.username)


def _create_approved_teacher(
    db: Session,
    owner: User,
    vps_private_key: str,
    *,
    username: str,
    full_name: str,
    subjects: list[dict],
    student_scope_mode: str = "all_eligible",
    assigned_student_ids: list[str] | None = None,
    is_available: bool = True,
    daily_capacity: int | None = None,
    bio: str = "Test teacher bio",
) -> User:
    teacher_role = db.query(Role).filter(Role.slug == "teacher").first()
    assert teacher_role is not None
    req = request_create_staff_approval(
        db,
        owner,
        username=username,
        full_name=full_name,
        password="TeacherPassword123!",
        role_ids=[teacher_role.id],
        scope_type="none",
        teacher_config={
            "bio": bio,
            "student_scope_mode": student_scope_mode,
            "is_available": is_available,
            "daily_capacity": daily_capacity,
            "subjects": subjects,
            "assigned_student_ids": assigned_student_ids or [],
        },
    )
    executed = approve_request_via_vps(db, req.request_code, vps_private_key)
    assert executed.status == "approved"
    teacher = db.get(User, executed.result_user_id)
    assert teacher is not None
    return teacher


def _setup_academic(db: Session):
    track_math = create_track(db, name="ریاضی", description="Math track")
    track_bio = create_track(db, name="تجربی", description="Bio track")
    math_subj = create_subject(db, name="حسابان", grades=["11", "12", "Konkur"])
    phys_subj = create_subject(db, name="فیزیک", grades=["10", "11", "12", "Konkur"])
    track_math.subjects.extend([math_subj, phys_subj])
    track_bio.subjects.append(phys_subj)
    db.commit()
    return track_math, track_bio, math_subj, phys_subj


def _make_student(db: Session, username: str, grade: str, track, custom_subjects=None) -> User:
    stu = create_student(
        db=db,
        username=username,
        full_name=f"Student {username}",
        password="StudentPassword123!",
        grade=grade,
    )
    stu.academic_track_id = track.id
    if custom_subjects is not None:
        stu.is_subjects_customized = True
        stu.custom_subjects = list(custom_subjects)
    db.commit()
    db.refresh(stu)
    return stu


def _login_client(client: TestClient, db: Session, user: User) -> str:
    token, sess = create_session(db, user)
    client.cookies.set(SESSION_COOKIE_NAME, token)
    return sess.csrf_token


def test_teacher_creation_requires_vps_approval_and_isolates_privileges(
    client: TestClient, db_session: Session, tutor_user: User, vps_private_key: str
):
    owner = _bootstrap_owner(db_session, tutor_user)
    track_math, _, math_subj, phys_subj = _setup_academic(db_session)
    teacher_role = db_session.query(Role).filter(Role.slug == "teacher").first()

    # Request creation -> user does not exist yet
    req = request_create_staff_approval(
        db_session,
        owner,
        username="mr_newton",
        full_name="Mr. Newton",
        password="TeacherPassword123!",
        role_ids=[teacher_role.id],
        scope_type="none",
        teacher_config={
            "bio": "Physics & Calculus",
            "student_scope_mode": "all_eligible",
            "is_available": True,
            "daily_capacity": 5,
            "subjects": [
                {"subject_id": str(math_subj.id), "allowed_grades": ["12"], "allowed_track_ids": [str(track_math.id)]},
                {"subject_id": str(phys_subj.id), "allowed_grades": [], "allowed_track_ids": []},
            ],
            "assigned_student_ids": [],
        },
    )
    assert db_session.query(User).filter(User.username == "mr_newton").first() is None

    # Approve via Ed25519 VPS signature
    done = approve_request_via_vps(db_session, req.request_code, vps_private_key)
    assert done.status == "approved"
    teacher = db_session.get(User, done.result_user_id)
    assert teacher is not None and teacher.is_active is True

    profile = db_session.get(TeacherProfile, teacher.id)
    assert profile is not None and profile.daily_capacity == 5 and profile.is_available is True
    assert db_session.query(TeacherSubjectAssignment).filter_by(teacher_user_id=teacher.id).count() == 2

    # Teacher lands on /teacher/dashboard and is blocked from unrelated admin routes
    _login_client(client, db_session, teacher)
    assert client.get("/teacher/dashboard").status_code == 200
    for forbidden in (
        "/tutor/students",
        "/tutor/billing",
        "/tutor/messages",
        "/tutor/exams",
        "/tutor/admin/staff",
        "/tutor/admin/teachers",
        "/tutor/settings/system",
    ):
        assert client.get(forbidden).status_code == 403, f"Teacher must not access {forbidden}"

    # Expanding teacher roles to general_admin requires VPS approval
    ga_role = db_session.query(Role).filter(Role.slug == "general_admin").first()
    with pytest.raises(VpsApprovalRequiredError):
        assign_staff_roles(db_session, owner, teacher.id, role_ids=[teacher_role.id, ga_role.id])


def test_eligibility_auto_assignment_capacity_and_pending_queue(
    db_session: Session, tutor_user: User, vps_private_key: str
):
    owner = _bootstrap_owner(db_session, tutor_user)
    track_math, track_bio, math_subj, phys_subj = _setup_academic(db_session)
    stu_12m = _make_student(db_session, "s12m", "12", track_math)
    stu_11m = _make_student(db_session, "s11m", "11", track_math)
    stu_12b = _make_student(db_session, "s12b", "12", track_bio)

    # T1: math grade 12 math-track only, capacity 1
    t1 = _create_approved_teacher(
        db_session, owner, vps_private_key, username="t1", full_name="Teacher 1",
        subjects=[{"subject_id": str(math_subj.id), "allowed_grades": ["12"], "allowed_track_ids": [str(track_math.id)]}],
        daily_capacity=1,
    )
    # T2: math grade 12 all tracks, assigned_only -> stu_12b
    t2 = _create_approved_teacher(
        db_session, owner, vps_private_key, username="t2", full_name="Teacher 2",
        subjects=[{"subject_id": str(math_subj.id), "allowed_grades": ["12"], "allowed_track_ids": []}],
        student_scope_mode="assigned_only",
        assigned_student_ids=[str(stu_12b.id)],
    )
    # T3: math grade 12 math-track, initially unavailable
    t3 = _create_approved_teacher(
        db_session, owner, vps_private_key, username="t3", full_name="Teacher 3",
        subjects=[{"subject_id": str(math_subj.id), "allowed_grades": ["12"], "allowed_track_ids": [str(track_math.id)]}],
        is_available=False,
    )

    eligible_12m = [e["user"].id for e in find_eligible_teachers(db_session, student=stu_12m, subject_id=math_subj.id)]
    assert eligible_12m == [t1.id]

    # Auto-assign first question from stu_12m -> T1
    q1 = create_student_question(
        db_session, stu_12m, subject_id=math_subj.id, title="Limit 1", content="How to solve?"
    )
    assert q1.assigned_teacher_id == t1.id
    assert q1.status == QaQuestionStatus.NEW.value

    # T1 is now at daily_capacity=1, T3 is unavailable -> second question enters pending_assignment & notifies admin
    q2 = create_student_question(
        db_session, stu_12m, subject_id=math_subj.id, title="Limit 2", content="Another limit"
    )
    assert q2.assigned_teacher_id is None
    assert q2.status == QaQuestionStatus.PENDING_ASSIGNMENT.value
    assert (
        db_session.query(InAppNotification)
        .filter_by(user_id=owner.id, event_type="qa_pending_assignment")
        .count()
        == 1
    )

    # Make T3 available -> grade 12 math picks T3 now, grade 11 has none
    update_teacher_availability(db_session, owner, t3.id, is_available=True)
    assert pick_auto_assigned_teacher(db_session, student=stu_12m, subject_id=math_subj.id).id == t3.id
    assert pick_auto_assigned_teacher(db_session, student=stu_11m, subject_id=math_subj.id) is None

    # Assigned-only check: stu_12m cannot pick T2, stu_12b can (if math subject is in curriculum)
    assert t2.id not in [e["user"].id for e in find_eligible_teachers(db_session, student=stu_12m, subject_id=math_subj.id)]
    assert t2.id in [e["user"].id for e in find_eligible_teachers(db_session, student=stu_12b, subject_id=math_subj.id)]

    # Physics has no assigned teachers -> returns empty
    assert find_eligible_teachers(db_session, student=stu_12m, subject_id=phys_subj.id) == []


def test_question_lifecycle_privacy_reassignment_concurrency_and_suspension(
    client: TestClient, db_session: Session, tutor_user: User, vps_private_key: str
):
    owner = _bootstrap_owner(db_session, tutor_user)
    track_math, _, math_subj, _ = _setup_academic(db_session)
    stu_a = _make_student(db_session, "stua", "12", track_math)
    stu_b = _make_student(db_session, "stub", "12", track_math)
    t_a = _create_approved_teacher(
        db_session, owner, vps_private_key, username="ta", full_name="Teacher A",
        subjects=[{"subject_id": str(math_subj.id), "allowed_grades": ["12"], "allowed_track_ids": []}],
    )
    t_b = _create_approved_teacher(
        db_session, owner, vps_private_key, username="tb", full_name="Teacher B",
        subjects=[{"subject_id": str(math_subj.id), "allowed_grades": ["12"], "allowed_track_ids": []}],
    )

    q = create_student_question(
        db_session, stu_a, subject_id=math_subj.id, title="Chain Rule", content="Help with $f(g(x))$"
    )
    orig_teacher_id = q.assigned_teacher_id
    other_teacher = t_b if orig_teacher_id == t_a.id else t_a
    orig_teacher = t_a if orig_teacher_id == t_a.id else t_b

    # Privacy: other student & unassigned teacher are blocked (403)
    with pytest.raises(QaPermissionError):
        get_question_for_user(db_session, stu_b, q.id)
    with pytest.raises(QaPermissionError):
        get_question_for_user(db_session, other_teacher, q.id)

    # Teacher requests clarification -> waiting_student
    add_question_message(
        db_session, orig_teacher, q.id, content="Which step is unclear?", is_clarification_request=True
    )
    db_session.refresh(q)
    assert q.status == QaQuestionStatus.WAITING_STUDENT.value
    assert q.first_response_at is not None
    assert q.student_unread_count == 1

    # Student follows up -> in_progress
    add_question_message(db_session, stu_a, q.id, content="The derivative of inner function.")
    db_session.refresh(q)
    assert q.status == QaQuestionStatus.IN_PROGRESS.value
    assert q.teacher_unread_count == 1

    # Reassign to other_teacher with version check; stale version raises QaConflictError
    cur_ver = q.version
    reassign_question(db_session, owner, q.id, new_teacher_id=other_teacher.id, expected_version=cur_ver, reason="Load balance")
    with pytest.raises(QaConflictError):
        reassign_question(db_session, owner, q.id, new_teacher_id=orig_teacher.id, expected_version=cur_ver)

    # Old teacher immediately loses access; new teacher inherits full history
    with pytest.raises(QaPermissionError):
        get_question_for_user(db_session, orig_teacher, q.id)
    reloaded, role = get_question_for_user(db_session, other_teacher, q.id)
    assert role == "teacher" and len(reloaded.messages) >= 4

    # New teacher answers, student bookmarks, resolves, rates, and reopens
    add_question_message(db_session, other_teacher, q.id, content="Use $(f(g(x)))' = f'(g(x)) g'(x)$")
    assert toggle_bookmark(db_session, stu_a, q.id) is True
    assert toggle_bookmark(db_session, other_teacher, q.id) is True
    update_question_status(db_session, stu_a, q.id, QaQuestionStatus.RESOLVED.value)
    rate_question(db_session, stu_a, q.id, rating=5, comment="Very clear!")
    db_session.refresh(q)
    assert q.status == QaQuestionStatus.RESOLVED.value and q.rating == 5

    update_question_status(db_session, stu_a, q.id, QaQuestionStatus.IN_PROGRESS.value)
    db_session.refresh(q)
    assert q.status == QaQuestionStatus.IN_PROGRESS.value and q.reopened_count == 1

    # Moderation hides message from student view (flag set & audited)
    msg_id = q.messages[0].id
    moderate_message(db_session, owner, q.id, msg_id, hide=True, reason="Test hide")
    assert db_session.query(QaAuditLog).filter_by(question_id=q.id, action="MESSAGE_HIDDEN").count() == 1

    # Suspension blocks teacher immediately
    set_staff_active_status(db_session, owner, other_teacher.id, is_active=False)
    with pytest.raises(QaPermissionError):
        get_question_for_user(db_session, other_teacher, q.id)

    # Reactivation requires VPS approval
    with pytest.raises(VpsApprovalRequiredError):
        set_staff_active_status(db_session, owner, other_teacher.id, is_active=True)
    react_req = request_reactivate_staff_approval(db_session, owner, other_teacher.id)
    approve_request_via_vps(db_session, react_req.request_code, vps_private_key)
    db_session.refresh(other_teacher)
    assert other_teacher.is_active is True


def test_academic_references_limits_templates_attachments_and_notifications(
    client: TestClient, db_session: Session, tutor_user: User, vps_private_key: str
):
    owner = _bootstrap_owner(db_session, tutor_user)
    track_math, _, math_subj, phys_subj = _setup_academic(db_session)
    stu_a = _make_student(db_session, "refa", "12", track_math)
    stu_b = _make_student(db_session, "refb", "12", track_math)
    t = _create_approved_teacher(
        db_session, owner, vps_private_key, username="tref", full_name="Teacher Ref",
        subjects=[{"subject_id": str(math_subj.id), "allowed_grades": ["12"], "allowed_track_ids": []}],
    )

    # Draft plan assignment vs published plan assignment
    draft_plan = StudyPlan(student_id=stu_a.id, tutor_id=owner.id, start_date=now_utc().date(), end_date=now_utc().date(), status=PlanStatus.DRAFT)
    pub_plan = StudyPlan(student_id=stu_a.id, tutor_id=owner.id, start_date=now_utc().date(), end_date=now_utc().date(), status=PlanStatus.PUBLISHED)
    other_pub = StudyPlan(student_id=stu_b.id, tutor_id=owner.id, start_date=now_utc().date(), end_date=now_utc().date(), status=PlanStatus.PUBLISHED)
    db_session.add_all([draft_plan, pub_plan, other_pub])
    db_session.flush()
    a_draft = PlanAssignment(study_plan_id=draft_plan.id, student_id=stu_a.id, subject_id=math_subj.id, task_type=TaskType.CUSTOM, scheduled_date=now_utc().date(), title="Secret Draft")
    a_pub = PlanAssignment(study_plan_id=pub_plan.id, student_id=stu_a.id, subject_id=math_subj.id, task_type=TaskType.CUSTOM, scheduled_date=now_utc().date(), title="Published HW")
    a_other = PlanAssignment(study_plan_id=other_pub.id, student_id=stu_b.id, subject_id=math_subj.id, task_type=TaskType.CUSTOM, scheduled_date=now_utc().date(), title="Other Student HW")
    db_session.add_all([a_draft, a_pub, a_other])

    # Unreleased sealed exam vs released completed exam
    sealed_exam = PracticeExam(title="Sealed Future", grade="12", academic_track_id=track_math.id, is_sealed_exam=True, results_processed_at=None, sealed_answer_key="SECRET")
    released_exam = PracticeExam(title="Released Quiz", grade="12", academic_track_id=track_math.id, is_sealed_exam=True, results_processed_at=now_utc(), sealed_answer_key="SECRET")
    db_session.add_all([sealed_exam, released_exam])
    db_session.flush()
    db_session.add(PracticeExamQuestion(practice_exam_id=released_exam.id, subject_id=math_subj.id, question_number=3, correct_choice=2))
    db_session.add(StudentPracticeAttempt(practice_exam_id=released_exam.id, student_id=stu_a.id, status="SUBMITTED"))
    db_session.add(StudentPracticeAttempt(practice_exam_id=sealed_exam.id, student_id=stu_a.id, status="SUBMITTED"))
    db_session.commit()

    refs = get_student_accessible_references(db_session, stu_a, math_subj.id)
    assert [a["id"] for a in refs["assignments"]] == [str(a_pub.id)]
    assert [e["id"] for e in refs["practice_exams"]] == [str(released_exam.id)]

    # Draft assignment and other student's assignment are rejected
    with pytest.raises(QaPermissionError):
        create_student_question(db_session, stu_a, subject_id=math_subj.id, title="Bad ref", content="x", ref_type="assignment", ref_assignment_id=a_draft.id)
    with pytest.raises(QaPermissionError):
        create_student_question(db_session, stu_a, subject_id=math_subj.id, title="Other ref", content="x", ref_type="assignment", ref_assignment_id=a_other.id)
    with pytest.raises(QaPermissionError):
        create_student_question(db_session, stu_a, subject_id=math_subj.id, title="Sealed ref", content="x", ref_type="exam_question", ref_practice_exam_id=sealed_exam.id)

    # Valid released exam reference works
    q_ok = create_student_question(
        db_session, stu_a, subject_id=math_subj.id, title="Quiz Q3", content="Secret body text 999",
        ref_type="exam_question", ref_practice_exam_id=released_exam.id, ref_question_number=3,
    )
    assert q_ok.reference_question_number == 3

    # Settings: daily limit & disabled subject & ratings toggle
    update_qa_settings(
        db_session, owner,
        qa_enabled=True,
        daily_question_limit_per_student=1,
        max_open_questions_per_student=5,
        max_attachment_size_mb=5,
        allowed_attachment_types=["image", "pdf"],
        auto_assignment_enabled=True,
        expected_response_hours=1,
        allow_student_reopen=False,
        reopen_window_days=3,
        ratings_enabled=False,
        disabled_subject_ids=[str(phys_subj.id)],
    )
    with pytest.raises(QaLimitError):
        create_student_question(db_session, stu_a, subject_id=math_subj.id, title="Over limit", content="x")
    with pytest.raises(QaPermissionError):
        create_student_question(db_session, stu_a, subject_id=phys_subj.id, title="Disabled subj", content="x")
    with pytest.raises(QaValidationError):
        rate_question(db_session, stu_a, q_ok.id, rating=5)

    # Overdue check tick notifies teacher & owner idempotently, and Telegram stays neutral (no question body!)
    q_ok.created_at = now_utc() - timedelta(hours=3)
    db_session.commit()
    t.telegram_chat_id = 111222333
    db_session.commit()
    sent_texts = []
    with patch("app.services.telegram_service.send_idempotent_telegram_notification") as mock_tg:
        mock_tg.side_effect = lambda db, **kw: (sent_texts.append(kw.get("text", "")), "sent")[1]
        assert run_qa_overdue_check_tick(db_session) == 1
        assert run_qa_overdue_check_tick(db_session) == 0  # idempotent
    for txt in sent_texts:
        assert "Secret body text 999" not in txt

    # Template privacy: another teacher cannot delete t's template
    tpl = create_teacher_template(db_session, t, title="Intro", content="Hi $x$", subject_id=math_subj.id)
    with pytest.raises(QaPermissionError):
        delete_teacher_template(db_session, owner, tpl.id)

    # Attachment upload & unauthorized download restriction (HTTP)
    csrf = _login_client(client, db_session, stu_a)
    pdf_bytes = b"%PDF-1.4\n1 0 obj<<>>endobj\n%%EOF"
    resp = client.post(
        f"/student/qa/{q_ok.id}/messages",
        data={"csrf_token": csrf, "content": "See PDF"},
        files=[("attachments", ("sample.pdf", io.BytesIO(pdf_bytes), "application/pdf"))],
        follow_redirects=False,
    )
    assert resp.status_code == 303
    att = db_session.query(QaAttachment).filter_by(question_id=q_ok.id).first()
    assert att is not None

    # Disallowed SVG rejected
    bad_resp = client.post(
        f"/student/qa/{q_ok.id}/messages",
        data={"csrf_token": csrf, "content": "Bad"},
        files=[("attachments", ("xss.svg", io.BytesIO(b"<svg></svg>"), "image/svg+xml"))],
        follow_redirects=False,
    )
    assert "err=" in bad_resp.headers.get("location", "")

    # Other student cannot download attachment
    _login_client(client, db_session, stu_b)
    assert client.get(f"/student/qa/attachments/{att.id}").status_code == 403

    # Assigned teacher CAN download attachment
    _login_client(client, db_session, t)
    dl = client.get(f"/teacher/attachments/{att.id}")
    assert dl.status_code == 200 and dl.headers.get("x-content-type-options") == "nosniff"


def test_alembic_migration_roundtrip_and_non_destructive(tmp_path):
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    mig_path = Path("alembic/versions/a1c2d3e4f5a6_add_teachers_and_academic_qa.py")
    assert detect_destructive_operations(mig_path) == []

    db_file = tmp_path / "qa_mig_test.sqlite"
    url = f"sqlite:///{db_file.as_posix()}"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url)

    command.upgrade(cfg, "head")
    eng = create_engine(url)
    tables = set(inspect(eng).get_table_names())
    for expected in (
        "teacher_profiles",
        "teacher_subject_assignments",
        "teacher_student_assignments",
        "qa_settings",
        "qa_questions",
        "qa_messages",
        "qa_attachments",
        "qa_bookmarks",
        "qa_answer_templates",
        "qa_audit_logs",
        "in_app_notifications",
    ):
        assert expected in tables, f"Missing table {expected}"
    eng.dispose()

    command.downgrade(cfg, "z8b9c0d1e2f3")
    command.upgrade(cfg, "head")

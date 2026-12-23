"""Focused tests for Student Comparison dashboard, subject equivalence, RBAC, and migrations."""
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
from app.models.comparison import SavedComparisonGroup, SubjectEquivalenceFamily
from app.models.exam import Exam, ExamSession, StudentExamResult, StudentExamSubjectResult
from app.models.meeting import MeetingStatus, MeetingType, TutorMeeting
from app.models.plan import TaskType
from app.models.practice_exam import (
    PracticeExam,
    PracticeExamBooklet,
    PracticeExamQuestion,
    StudentPracticeAnswer,
    StudentPracticeAttempt,
    StudentPracticeBookletAttempt,
)
from app.models.qa import (
    TeacherProfile,
    TeacherStudentAssignment,
    TeacherStudentScopeMode,
    TeacherSubjectAssignment,
)
from app.models.rbac import (
    AccessScopeType,
    Role,
    StaffAccessScope,
    StaffStudentAssignment,
    StaffUserRole,
)
from app.models.subject import Subject
from app.models.track import AcademicTrack
from app.models.user import User, UserRole
from app.services.auth_service import create_session
from app.services.plan_service import complete_assignment, create_assignment, create_study_plan, publish_study_plan
from app.services.rbac_service import create_custom_role, sync_permissions_and_builtin_roles
from app.services.subject_matching_service import SubjectMatcher, normalize_subject_name
from app.services.user_service import create_student


def _auth(db: Session, user: User, locale: str = "en"):
    token, sess = create_session(db, user, ip_address="203.0.113.88")
    return {SESSION_COOKIE_NAME: token, LOCALE_COOKIE_NAME: locale}, {"X-CSRF-Token": sess.csrf_token}, sess


def _subject(db: Session, name: str) -> Subject:
    s = db.query(Subject).filter(Subject.name == name).first()
    if s is None:
        s = Subject(name=name)
        db.add(s)
        db.commit()
        db.refresh(s)
    return s


def _track(db: Session, name: str) -> AcademicTrack:
    t = db.query(AcademicTrack).filter(AcademicTrack.name == name).first()
    if t is None:
        t = AcademicTrack(name=name)
        db.add(t)
        db.commit()
        db.refresh(t)
    return t


def _staff_with_perms(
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
        hashed_password=hash_password("StaffPass123!"),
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
        description="Comparison test role",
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


def test_persian_subject_normalization_and_equivalence(db_session: Session):
    assert normalize_subject_name("فیزیک دوازدهم تجربی") == "فیزیک"
    assert normalize_subject_name("فیزیک ۱ دهم ریاضی") == "فیزیک"
    assert normalize_subject_name("حسابان ۲ دوازدهم") == "حسابان"
    assert normalize_subject_name("ریاضی ۱ دهم") == "ریاضی"
    assert normalize_subject_name("ریاضیات گسسته دوازدهم") == "ریاضیات گسسته"
    assert normalize_subject_name("زيست‌شناسي ٣") == "زیست شناسی"

    matcher = SubjectMatcher.from_db(db_session)
    # حسابان and ریاضی must resolve to the same math family
    r_hesaban = matcher.resolve(None, "حسابان ۲ دوازدهم ریاضی")
    r_riazi = matcher.resolve(None, "ریاضی دوازدهم تجربی")
    assert r_hesaban.slug == "math"
    assert r_riazi.slug == "math"
    assert r_hesaban.key == r_riazi.key

    # Physics across grades & tracks remains comparable
    assert matcher.resolve(None, "فیزیک یازدهم ریاضی").slug == "physics"
    assert matcher.resolve(None, "فیزیک دوازدهم تجربی").slug == "physics"

    # Specific alias wins before generic "ریاضی"
    assert matcher.resolve(None, "ریاضیات گسسته").slug == "discrete_stats"
    assert matcher.resolve(None, "آمار و احتمال یازدهم").slug == "discrete_stats"

    # Unknown subject keeps raw key rather than merging wrongly
    raw_res = matcher.resolve(None, "منطق و فلسفه")
    assert raw_res.key.startswith("raw:")


def test_mixed_grade_track_comparison_no_double_count_missing_not_zero(
    client: TestClient, db_session: Session, tutor_user: User
):
    today = today_local("Asia/Tehran")
    t_math = _track(db_session, "ریاضی فیزیک")
    t_exp = _track(db_session, "تجربی")

    s_hesaban = _subject(db_session, "حسابان ۲")
    s_math1 = _subject(db_session, "ریاضی ۱")
    s_math_exp = _subject(db_session, "ریاضی دوازدهم تجربی")
    s_phys_math = _subject(db_session, "فیزیک یازدهم ریاضی")
    s_phys_exp = _subject(db_session, "فیزیک دوازدهم تجربی")
    s_bio = _subject(db_session, "زیست‌شناسی ۳")

    stu_a = create_student(db_session, "cmp_a", "Sara Math", "Pass12345!", grade="11")
    stu_a.academic_track_id = t_math.id
    stu_b = create_student(db_session, "cmp_b", "Reza Exp", "Pass12345!", grade="12")
    stu_b.academic_track_id = t_exp.id
    db_session.commit()

    # Study plans & tasks (unique tasks -> no double-counting)
    plan_a = create_study_plan(db_session, stu_a.id, tutor_user.id, today - timedelta(days=6), title="Plan A")
    ta1 = create_assignment(db_session, plan_a.id, today - timedelta(days=2), s_hesaban.id, TaskType.CUSTOM, 90, title="Hesaban Task")
    ta2 = create_assignment(db_session, plan_a.id, today - timedelta(days=1), s_phys_math.id, TaskType.CUSTOM, 60, title="Phys A Task")
    publish_study_plan(db_session, plan_a.id)
    complete_assignment(db_session, ta1.id, stu_a.id, actual_duration_minutes=90)
    complete_assignment(db_session, ta2.id, stu_a.id, actual_duration_minutes=60)

    plan_b = create_study_plan(db_session, stu_b.id, tutor_user.id, today - timedelta(days=6), title="Plan B")
    tb1 = create_assignment(db_session, plan_b.id, today - timedelta(days=2), s_math_exp.id, TaskType.CUSTOM, 120, title="Math Exp Task")
    tb2 = create_assignment(db_session, plan_b.id, today - timedelta(days=1), s_bio.id, TaskType.CUSTOM, 60, title="Bio Task")
    publish_study_plan(db_session, plan_b.id)
    complete_assignment(db_session, tb1.id, stu_b.id, actual_duration_minutes=120)

    # Shared external exam: stu_a has BOTH حسابان ۲ (80%) and ریاضی ۱ (60%) -> collapsed to ONE math obs (70%)!
    exam = Exam(title="Shared Mock Series", is_active=True)
    db_session.add(exam)
    db_session.flush()
    sess_shared = ExamSession(exam_id=exam.id, date=today - timedelta(days=2), title="Shared Mock 1", status="SCHEDULED")
    sess_prev = ExamSession(exam_id=exam.id, date=today - timedelta(days=40), title="Prev Mock", status="SCHEDULED")
    db_session.add_all([sess_shared, sess_prev])
    db_session.flush()

    ra = StudentExamResult(student_id=stu_a.id, exam_session_id=sess_shared.id, taraz=6400)
    rb = StudentExamResult(student_id=stu_b.id, exam_session_id=sess_shared.id, taraz=6700)
    ra_prev = StudentExamResult(student_id=stu_a.id, exam_session_id=sess_prev.id, taraz=5900)
    db_session.add_all([ra, rb, ra_prev])
    db_session.flush()
    db_session.add_all([
        StudentExamSubjectResult(student_exam_result_id=ra.id, subject_id=s_hesaban.id, correct_answers=8, incorrect_answers=0, percentage=80.0),
        StudentExamSubjectResult(student_exam_result_id=ra.id, subject_id=s_math1.id, correct_answers=6, incorrect_answers=0, percentage=60.0),
        StudentExamSubjectResult(student_exam_result_id=ra.id, subject_id=s_phys_math.id, correct_answers=5, incorrect_answers=0, percentage=50.0),
        StudentExamSubjectResult(student_exam_result_id=rb.id, subject_id=s_math_exp.id, correct_answers=9, incorrect_answers=0, percentage=90.0),
        StudentExamSubjectResult(student_exam_result_id=rb.id, subject_id=s_phys_exp.id, correct_answers=7, incorrect_answers=0, percentage=70.0),
        StudentExamSubjectResult(student_exam_result_id=rb.id, subject_id=s_bio.id, correct_answers=8, incorrect_answers=0, percentage=80.0),
        StudentExamSubjectResult(student_exam_result_id=ra_prev.id, subject_id=s_hesaban.id, correct_answers=5, incorrect_answers=0, percentage=50.0),
    ])

    # Shared practice exam with answers (C/I/U)
    pexam = PracticeExam(title="Shared Practice Quiz", grade="12", academic_track_id=t_exp.id)
    db_session.add(pexam)
    db_session.flush()
    bk = PracticeExamBooklet(
        practice_exam_id=pexam.id, order_index=1, title="Booklet 1",
        pdf_file_path="practice_booklets/test.pdf", pdf_file_name="test.pdf",
        question_start=1, question_end=2,
    )
    pq1 = PracticeExamQuestion(practice_exam_id=pexam.id, question_number=1, correct_choice=1, subject_id=s_phys_exp.id)
    pq2 = PracticeExamQuestion(practice_exam_id=pexam.id, question_number=2, correct_choice=2, subject_id=s_phys_exp.id)
    db_session.add_all([bk, pq1, pq2])
    db_session.flush()
    att_b = StudentPracticeAttempt(
        student_id=stu_b.id, practice_exam_id=pexam.id, status="COMPLETED", completed_at=now_utc() - timedelta(days=1),
        total_correct=1, total_incorrect=1, total_unanswered=0, overall_percentage=33.3,
    )
    db_session.add(att_b)
    db_session.flush()
    bka = StudentPracticeBookletAttempt(attempt_id=att_b.id, booklet_id=bk.id)
    db_session.add(bka)
    db_session.flush()
    db_session.add_all([
        StudentPracticeAnswer(attempt_id=att_b.id, booklet_attempt_id=bka.id, question_number=1, selected_choice=1, is_correct=True),
        StudentPracticeAnswer(attempt_id=att_b.id, booklet_attempt_id=bka.id, question_number=2, selected_choice=3, is_correct=False),
    ])
    # Meeting for attendance
    db_session.add(
        TutorMeeting(
            tutor_id=tutor_user.id, student_id=stu_a.id,
            start_time=now_utc() - timedelta(days=3), end_time=now_utc() - timedelta(days=3) + timedelta(hours=1),
            duration_minutes=60, meeting_type=MeetingType.ONLINE, status=MeetingStatus.COMPLETED,
        )
    )
    # Financial invoice (must NEVER appear anywhere in comparison payload!)
    db_session.add(
        Invoice(
            student_id=stu_a.id, title="SECRET_INVOICE_CMP_999", base_amount=900000, unique_offset=0,
            payable_amount=900000, start_date=today - timedelta(days=10), due_date=today, status=InvoiceStatus.PENDING.value,
        )
    )
    db_session.commit()

    cookies, _, _ = _auth(db_session, tutor_user, "en")
    resp = client.get(
        f"/api/tutor/compare/data?students={stu_a.id}&students={stu_b.id}&range_key=30d",
        cookies=cookies,
    )
    assert resp.status_code == 200
    data = resp.json()

    # Never expose financial data
    assert "SECRET_INVOICE_CMP_999" not in resp.text

    # Fairness guardrails
    assert data["fairness"]["mixed_grades"] is True
    assert data["fairness"]["mixed_tracks"] is True
    assert data["fairness"]["ranking_suppressed"] is True

    # Shared families include math & physics; biology is student-specific only!
    shared_keys = {f["key"]: f for f in data["shared_families"]}
    specific_keys = {f["key"]: f for f in data["student_specific_families"]}
    assert "math" in shared_keys
    assert "physics" in shared_keys
    assert "biology" not in shared_keys
    assert "biology" in specific_keys

    # Zero double-counting: stu_a math has exam_count == 1 and avg == 70.0 ((80+60)/2)
    cell_a_math = shared_keys["math"]["cells"][str(stu_a.id)]
    assert cell_a_math["exam_count"] == 1
    assert cell_a_math["exam_avg_pct"] == 70.0
    assert set(cell_a_math["original_subjects"]) == {"حسابان ۲", "ریاضی ۱"}

    # Missing biology for stu_a is None (never 0!)
    cell_a_bio = specific_keys["biology"]["cells"][str(stu_a.id)]
    assert cell_a_bio["is_missing"] is True
    assert cell_a_bio["exam_avg_pct"] is None

    # Original subject names remain intact in DB
    assert db_session.get(Subject, s_hesaban.id).name == "حسابان ۲"
    assert db_session.get(Subject, s_math_exp.id).name == "ریاضی دوازدهم تجربی"

    # Same-exam comparison detects Shared Mock 1
    assert len(data["same_exams"]) == 1
    assert data["same_exams"][0]["title"] == "Shared Mock 1"

    # Personal improvement delta for stu_a (60.0 current vs 50.0 prev -> +10.0)
    sa_map = {s["id"]: s for s in data["students"]}
    assert sa_map[str(stu_a.id)]["metrics"]["exam_improvement_delta"] == 10.0
    assert sa_map[str(stu_a.id)]["metrics"]["total_study_hours"] == 2.5
    assert sa_map[str(stu_a.id)]["metrics"]["attendance_rate_pct"] == 100.0
    assert sa_map[str(stu_b.id)]["metrics"]["attendance_rate_pct"] is None


def test_settings_custom_family_override_and_saved_groups(
    client: TestClient, db_session: Session, tutor_user: User
):
    cookies, headers, _ = _auth(db_session, tutor_user, "en")
    s1 = create_student(db_session, "grp_s1", "Group One", "Pass12345!", grade="11")
    s2 = create_student(db_session, "grp_s2", "Group Two", "Pass12345!", grade="11")
    custom_subj = _subject(db_session, "مبانی الگوریتم")

    # 1. Update comparison settings
    sr = client.post(
        "/tutor/compare/settings",
        cookies=cookies,
        headers=headers,
        data={
            "default_range_key": "14d",
            "default_mode": "shared_subjects",
            "min_exam_samples": "3",
            "min_study_days": "4",
            "min_questions_for_efficiency": "15",
            "meaningful_diff_score_pct": "6.5",
            "meaningful_diff_hours": "1.5",
            "meaningful_diff_completion_pct": "10.0",
            "weak_subject_threshold": "55.0",
            "strong_subject_threshold": "85.0",
            "enable_composite_score": "1",
            "weight_exam_score": "0.5",
            "weight_improvement": "0.2",
            "weight_completion": "0.15",
            "weight_consistency": "0.15",
        },
        follow_redirects=False,
    )
    assert sr.status_code == 303

    # 2. Create custom family & manual subject override
    fr = client.post(
        "/tutor/compare/families",
        cookies=cookies,
        headers=headers,
        data={
            "slug": "cs_foundations",
            "name_fa": "علوم کامپیوتر",
            "name_en": "Computer Science",
            "aliases": "کامپیوتر, الگوریتم",
        },
        follow_redirects=False,
    )
    assert fr.status_code == 303
    fam = db_session.query(SubjectEquivalenceFamily).filter_by(slug="cs_foundations").first()
    assert fam is not None

    ovr = client.post(
        "/tutor/compare/overrides",
        cookies=cookies,
        headers=headers,
        data={"family_id": str(fam.id), "subject_id": str(custom_subj.id)},
        follow_redirects=False,
    )
    assert ovr.status_code == 303
    assert SubjectMatcher.from_db(db_session).resolve(custom_subj.id, custom_subj.name).slug == "cs_foundations"

    # 3. Save & delete comparison group
    gr = client.post(
        "/tutor/compare/groups",
        cookies=cookies,
        headers=headers,
        data={
            "title": "Top 11th Pair",
            "student_ids": f"{s1.id},{s2.id}",
            "default_range_key": "14d",
            "default_mode": "overall",
        },
        follow_redirects=False,
    )
    assert gr.status_code == 303
    grp = db_session.query(SavedComparisonGroup).filter_by(title="Top 11th Pair").first()
    assert grp is not None

    page = client.get(f"/tutor/compare?group_id={grp.id}", cookies=cookies)
    assert page.status_code == 200
    assert "Group One" in page.text and "Group Two" in page.text

    dr = client.post(
        f"/tutor/compare/groups/{grp.id}/delete",
        cookies=cookies,
        headers=headers,
        follow_redirects=False,
    )
    assert dr.status_code == 303
    assert db_session.get(SavedComparisonGroup, grp.id) is None


def test_comparison_rbac_teacher_subject_scope_and_rtl_assets(
    client: TestClient, db_session: Session, tutor_user: User, student_user: User
):
    today = today_local("Asia/Tehran")
    s_math = _subject(db_session, "حسابان ۱")
    s_phys = _subject(db_session, "فیزیک ۱")
    s2 = create_student(db_session, "cmp_s2", "Second Student", "Pass12345!", grade="11")
    s3_unassigned = create_student(db_session, "cmp_s3", "Hidden Student", "Pass12345!", grade="11")

    plan1 = create_study_plan(db_session, student_user.id, tutor_user.id, today - timedelta(days=5), title="P1")
    t_m1 = create_assignment(db_session, plan1.id, today - timedelta(days=1), s_math.id, TaskType.CUSTOM, 60, title="M1")
    t_p1 = create_assignment(db_session, plan1.id, today - timedelta(days=1), s_phys.id, TaskType.CUSTOM, 60, title="P1Phys")
    publish_study_plan(db_session, plan1.id)
    complete_assignment(db_session, t_m1.id, student_user.id, actual_duration_minutes=60)
    complete_assignment(db_session, t_p1.id, student_user.id, actual_duration_minutes=60)

    plan2 = create_study_plan(db_session, s2.id, tutor_user.id, today - timedelta(days=5), title="P2")
    t_m2 = create_assignment(db_session, plan2.id, today - timedelta(days=1), s_math.id, TaskType.CUSTOM, 90, title="M2")
    publish_study_plan(db_session, plan2.id)
    complete_assignment(db_session, t_m2.id, s2.id, actual_duration_minutes=90)

    # 1. Student denied
    stu_ck, _, _ = _auth(db_session, student_user, "en")
    assert client.get("/tutor/compare", cookies=stu_ck).status_code == 403

    # 2. Financial manager (no analytics.view) denied
    fin = _staff_with_perms(db_session, tutor_user, "cmp_fin", ["billing.view"])
    fin_ck, _, _ = _auth(db_session, fin, "en")
    assert client.get("/tutor/compare", cookies=fin_ck).status_code == 403

    # 3. Assigned advisor allowed for assigned pair, denied for unassigned & settings
    adv = _staff_with_perms(
        db_session, tutor_user, "cmp_adv", ["analytics.view"],
        scope_type=AccessScopeType.ASSIGNED.value,
        assigned_students=[student_user, s2],
    )
    adv_ck, _, _ = _auth(db_session, adv, "en")
    assert client.get(
        f"/api/tutor/compare/data?students={student_user.id}&students={s2.id}", cookies=adv_ck
    ).status_code == 200
    assert client.get(
        f"/api/tutor/compare/data?students={student_user.id}&students={s3_unassigned.id}", cookies=adv_ck
    ).status_code == 403
    assert client.get("/tutor/compare/settings", cookies=adv_ck).status_code == 403

    # 4. Subject-scoped teacher (Math only, assigned_only)
    teacher = _staff_with_perms(db_session, tutor_user, "cmp_teacher", ["qa.view_assigned"])
    db_session.add(
        TeacherProfile(user_id=teacher.id, student_scope_mode=TeacherStudentScopeMode.ASSIGNED_ONLY.value, is_available=True)
    )
    db_session.add(TeacherSubjectAssignment(teacher_user_id=teacher.id, subject_id=s_math.id, is_active=True))
    db_session.add_all([
        TeacherStudentAssignment(teacher_user_id=teacher.id, student_id=student_user.id, assigned_by_id=tutor_user.id),
        TeacherStudentAssignment(teacher_user_id=teacher.id, student_id=s2.id, assigned_by_id=tutor_user.id),
    ])
    db_session.commit()
    t_ck, _, _ = _auth(db_session, teacher, "en")
    t_res = client.get(
        f"/api/tutor/compare/data?students={student_user.id}&students={s2.id}", cookies=t_ck
    )
    assert t_res.status_code == 200
    t_data = t_res.json()
    all_fam_slugs = {f["key"] for f in (t_data["shared_families"] + t_data["student_specific_families"])}
    assert "math" in all_fam_slugs
    assert "physics" not in all_fam_slugs
    # Unassigned student blocked
    assert client.get(
        f"/api/tutor/compare/data?students={student_user.id}&students={s3_unassigned.id}", cookies=t_ck
    ).status_code == 403

    # 5. Persian RTL render & zero external CDNs / physical direction classes
    owner_fa, _, _ = _auth(db_session, tutor_user, "fa")
    for url in (
        f"/tutor/compare?students={student_user.id}&students={s2.id}",
        "/tutor/compare/settings",
    ):
        r = client.get(url, cookies=owner_fa)
        assert r.status_code == 200
        assert 'dir="rtl"' in r.text
        assert "cdn." not in r.text
        assert "unpkg.com" not in r.text
        no_script = re.sub(r"<script.*?</script>", "", r.text, flags=re.S)
        no_pw = re.sub(r'<button[^>]*data-password-toggle=.*?</button>', "", no_script, flags=re.S)
        assert not re.search(
            r"\b(?:text-left|text-right|right-0|left-0|ml-\d+|mr-\d+|pl-\d+|pr-\d+)\b",
            no_pw,
        ), f"Physical direction class found on {url}"


def test_student_comparison_alembic_upgrade_downgrade(tmp_path: Path):
    db_file = tmp_path / "cmp_mig.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", db_url)
    expected = {
        "comparison_settings",
        "subject_equivalence_families",
        "subject_equivalence_overrides",
        "saved_comparison_groups",
    }

    command.upgrade(cfg, "head")
    eng = create_engine(db_url)
    try:
        with eng.connect() as conn:
            assert expected.issubset(set(inspect(conn).get_table_names()))
        # Later chart migrations also follow comparison in the revision chain.
        command.downgrade(cfg, "c3e4f5a6b7c8")
        with eng.connect() as conn:
            assert expected.isdisjoint(set(inspect(conn).get_table_names()))
        command.upgrade(cfg, "head")
        with eng.connect() as conn:
            assert expected.issubset(set(inspect(conn).get_table_names()))
    finally:
        eng.dispose()

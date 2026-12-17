from datetime import date, datetime, timedelta, timezone
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.dependencies import SESSION_COOKIE_NAME
from app.models.exam import (
    Exam,
    ExamSession,
    HistoricalExamResult,
    HistoricalExamSubjectResult,
    StudentExamResult,
    StudentExamSubjectResult,
)
from app.models.practice_exam import (
    PracticeExam,
    PracticeExamBooklet,
    PracticeExamQuestion,
    PracticeExamReportingGroup,
    StudentPracticeAnswer,
    StudentPracticeAttempt,
    StudentPracticeBookletAttempt,
)
from app.models.subject import Subject
from app.models.track import AcademicTrack
from app.models.user import User
from app.services.analytics_service import (
    get_student_progress_analytics,
    get_student_progress_timeline,
    get_student_topic_breakdown,
    get_tutor_cohort_analytics,
    invalidate_analytics_cache,
)
import pytest


@pytest.fixture(autouse=True)
def _clear_analytics_cache():
    invalidate_analytics_cache()
    yield
    invalidate_analytics_cache()
from app.services.auth_service import create_session
from app.services.user_service import create_student


def _auth(client: TestClient, token: str) -> TestClient:
    client.cookies.set(SESSION_COOKIE_NAME, token)
    client.base_url = "https://testserver"
    return client


def _seed_rich_student_assessments(db: Session, student: User, peer: User):
    track = AcademicTrack(name="Riazi")
    subj_phys = Subject(name="Physics")
    subj_math = Subject(name="Calculus")
    db.add_all([track, subj_phys, subj_math])
    db.flush()

    student.academic_track_id = track.id
    peer.academic_track_id = track.id
    student.grade = "12"
    peer.grade = "12"

    # 1. Two dated External Exams (chronological baseline + peer scores for class avg)
    exam = Exam(title="Mock Series")
    db.add(exam)
    db.flush()

    s1 = ExamSession(exam_id=exam.id, date=date(2026, 3, 1), title="Step 1")
    s2 = ExamSession(exam_id=exam.id, date=date(2026, 3, 15), title="Step 2")
    db.add_all([s1, s2])
    db.flush()

    r1 = StudentExamResult(student_id=student.id, exam_session_id=s1.id)
    r2 = StudentExamResult(student_id=student.id, exam_session_id=s2.id)
    r1_peer = StudentExamResult(student_id=peer.id, exam_session_id=s1.id)
    r2_peer = StudentExamResult(student_id=peer.id, exam_session_id=s2.id)
    db.add_all([r1, r2, r1_peer, r2_peer])
    db.flush()

    db.add_all([
        StudentExamSubjectResult(
            student_exam_result_id=r1.id,
            subject_id=subj_phys.id,
            correct_answers=10,
            incorrect_answers=10,
            percentage=50.0,
        ),
        StudentExamSubjectResult(
            student_exam_result_id=r1.id,
            subject_id=subj_math.id,
            correct_answers=18,
            incorrect_answers=2,
            percentage=90.0,
        ),
        StudentExamSubjectResult(
            student_exam_result_id=r2.id,
            subject_id=subj_phys.id,
            correct_answers=16,
            incorrect_answers=4,
            percentage=80.0,
        ),
        # Peer got 40% on Step 1 -> session 1 class avg = (70 + 40)/2 = 55.0
        StudentExamSubjectResult(
            student_exam_result_id=r1_peer.id,
            subject_id=subj_phys.id,
            correct_answers=8,
            incorrect_answers=12,
            percentage=40.0,
        ),
        # Peer got 60% on Step 2 -> session 2 class avg = (80 + 60)/2 = 70.0
        StudentExamSubjectResult(
            student_exam_result_id=r2_peer.id,
            subject_id=subj_phys.id,
            correct_answers=12,
            incorrect_answers=8,
            percentage=60.0,
        ),
    ])

    # 2. Historical exam on 2026-03-08 (between Step 1 and Step 2)
    hr = HistoricalExamResult(
        student_id=student.id,
        exam_name="Midterm Report Card",
        exam_date=date(2026, 3, 8),
        grade="12",
    )
    db.add(hr)
    db.flush()
    db.add(
        HistoricalExamSubjectResult(
            historical_exam_result_id=hr.id,
            subject_name="Calculus",
            percentage=85.0,
        )
    )

    # 3. Practice exam with explicit topic (reporting group) + fallback question without group
    pe = PracticeExam(
        title="Topic Practice 1",
        grade="12",
        academic_track_id=track.id,
    )
    db.add(pe)
    db.flush()

    booklet = PracticeExamBooklet(
        practice_exam_id=pe.id,
        order_index=1,
        title="Booklet 1",
        pdf_file_path="practice_booklets/test.pdf",
        pdf_file_name="test.pdf",
        question_start=1,
        question_end=6,
    )
    grp_kinematics = PracticeExamReportingGroup(practice_exam_id=pe.id, title="Kinematics")
    db.add_all([booklet, grp_kinematics])
    db.flush()

    # Questions 1-4: Kinematics (Physics), Questions 5-6: fallback to subject Calculus
    questions = [
        PracticeExamQuestion(
            practice_exam_id=pe.id,
            question_number=1,
            correct_choice=1,
            subject_id=subj_phys.id,
            reporting_group_id=grp_kinematics.id,
        ),
        PracticeExamQuestion(
            practice_exam_id=pe.id,
            question_number=2,
            correct_choice=2,
            subject_id=subj_phys.id,
            reporting_group_id=grp_kinematics.id,
        ),
        PracticeExamQuestion(
            practice_exam_id=pe.id,
            question_number=3,
            correct_choice=3,
            subject_id=subj_phys.id,
            reporting_group_id=grp_kinematics.id,
        ),
        PracticeExamQuestion(
            practice_exam_id=pe.id,
            question_number=4,
            correct_choice=4,
            subject_id=subj_phys.id,
            reporting_group_id=grp_kinematics.id,
        ),
        PracticeExamQuestion(
            practice_exam_id=pe.id,
            question_number=5,
            correct_choice=1,
            subject_id=subj_math.id,
            reporting_group_id=None,
        ),
        PracticeExamQuestion(
            practice_exam_id=pe.id,
            question_number=6,
            correct_choice=2,
            subject_id=subj_math.id,
            reporting_group_id=None,
        ),
    ]
    db.add_all(questions)
    db.flush()

    att = StudentPracticeAttempt(
        student_id=student.id,
        practice_exam_id=pe.id,
        status="COMPLETED",
        started_at=datetime(2026, 3, 25, 10, 0, tzinfo=timezone.utc),
        completed_at=datetime(2026, 3, 25, 11, 0, tzinfo=timezone.utc),
        overall_percentage=66.7,
        total_correct=3,
        total_incorrect=3,
    )
    db.add(att)
    db.flush()

    ba = StudentPracticeBookletAttempt(attempt_id=att.id, booklet_id=booklet.id, is_locked=True)
    db.add(ba)
    db.flush()

    # Kinematics: 1 correct / 4 total = 25.0% (needs_focus!)
    # Calculus: 2 correct / 2 total = 100.0% (mastered!)
    db.add_all([
        StudentPracticeAnswer(attempt_id=att.id, booklet_attempt_id=ba.id, question_number=1, selected_choice=1, is_correct=True),
        StudentPracticeAnswer(attempt_id=att.id, booklet_attempt_id=ba.id, question_number=2, selected_choice=1, is_correct=False),
        StudentPracticeAnswer(attempt_id=att.id, booklet_attempt_id=ba.id, question_number=3, selected_choice=1, is_correct=False),
        StudentPracticeAnswer(attempt_id=att.id, booklet_attempt_id=ba.id, question_number=4, selected_choice=None, is_correct=None),
        StudentPracticeAnswer(attempt_id=att.id, booklet_attempt_id=ba.id, question_number=5, selected_choice=1, is_correct=True),
        StudentPracticeAnswer(attempt_id=att.id, booklet_attempt_id=ba.id, question_number=6, selected_choice=2, is_correct=True),
    ])
    db.commit()
    return subj_phys, subj_math, track


def test_progress_analytics_calculations_rolling_avg_and_topic_mastery(
    db_session: Session,
    student_user: User,
):
    peer = create_student(
        db_session,
        username="peer_student",
        full_name="Peer Student",
        password="Password123!",
    )
    _seed_rich_student_assessments(db_session, student_user, peer)

    # Full timeline sorted chronologically:
    # 2026-03-01 Step 1: avg(50, 90) = 70.0 (class_avg = 55.0)
    # 2026-03-08 Midterm Report Card: 85.0
    # 2026-03-15 Step 2: 80.0 (class_avg = 70.0)
    # 2026-03-25 Topic Practice 1: 66.7
    full = get_student_progress_analytics(db_session, student_user.id, locale="en")
    assert full["has_data"] is True
    assert full["available_subjects"] == ["Calculus", "Physics"]

    tl = full["timeline"]
    assert [p["date"] for p in tl] == [
        "2026-03-01",
        "2026-03-08",
        "2026-03-15",
        "2026-03-25",
    ]
    assert [p["score_percent"] for p in tl] == [70.0, 85.0, 80.0, 66.7]
    assert tl[0]["class_avg_percent"] == 55.0
    assert tl[2]["class_avg_percent"] == 70.0

    # 3-point moving averages:
    # [70] -> 70.0
    # [70, 85] -> 77.5
    # [70, 85, 80] -> 78.3
    # [85, 80, 66.7] -> 77.2
    assert [p["rolling_avg_percent"] for p in tl] == [70.0, 77.5, 78.3, 77.2]

    kpis = full["kpis"]
    assert kpis["attempts_count"] == 4
    assert kpis["current_avg_percent"] == 75.4
    assert kpis["best_percent"] == 85.0
    assert kpis["latest_percent"] == 66.7
    assert kpis["delta_percent"] == -13.3  # 66.7 - 80.0
    assert kpis["trend_status"] == "declining"

    # Topic mastery breakdown sorted weakest-first
    topics = {t["topic_name"]: t for t in full["topics"]}
    assert full["topics"][0]["topic_name"] == "Kinematics"  # weakest surfaced first
    assert topics["Kinematics"]["subject"] == "Physics"
    assert topics["Kinematics"]["correct_count"] == 1
    assert topics["Kinematics"]["total_count"] == 4
    assert topics["Kinematics"]["accuracy_percent"] == 25.0
    assert topics["Kinematics"]["status"] == "needs_focus"

    assert topics["Calculus"]["status"] == "mastered"
    assert topics["Calculus"]["accuracy_percent"] >= 80.0

    assert topics["Physics"]["subject"] == "Physics"
    assert topics["Physics"]["correct_count"] == 26
    assert topics["Physics"]["total_count"] == 40
    assert topics["Physics"]["accuracy_percent"] == 65.0
    assert topics["Physics"]["status"] == "developing"

    # Subject-filtered query returns only Physics scores
    phys_only = get_student_progress_timeline(db_session, student_user.id, subject="Physics", locale="en")
    assert [p["title"] for p in phys_only["timeline"]] == ["Step 1", "Step 2", "Topic Practice 1"]
    assert [p["score_percent"] for p in phys_only["timeline"]] == [50.0, 80.0, 25.0]
    assert phys_only["kpis"]["delta_percent"] == -55.0

    # Persian timeline labels include formatted Jalali dates
    fa_tl = get_student_progress_timeline(db_session, student_user.id, locale="fa")
    assert len(fa_tl["timeline"][0]["date_label"]) > 0
    assert fa_tl["timeline"][0]["date_label"] != "2026-03-01"


def test_analytics_authorization_isolation_and_endpoints(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    student_user: User,
    tutor_session,
    student_session,
):
    peer = create_student(
        db_session,
        username="isolated_peer",
        full_name="Isolated Peer",
        password="Password123!",
    )
    _seed_rich_student_assessments(db_session, peer, student_user)

    st_token, _ = student_session
    tut_token, _ = tutor_session

    # Unauthenticated requests rejected
    assert client.get("/api/analytics/my-progress").status_code in (401, 403)
    assert client.get("/api/tutor/analytics/overview").status_code in (401, 403)

    # Student sees ONLY their own assessment records, NEVER peer's Kinematics / Calculus
    _auth(client, st_token)
    my_resp = client.get("/api/analytics/my-progress")
    assert my_resp.status_code == 200
    my_data = my_resp.json()
    assert my_data["kpis"]["attempts_count"] == 2  # only Step 1 & Step 2 as peer in helper
    topic_names = {t["topic_name"] for t in my_data["topics"]}
    assert "Kinematics" not in topic_names

    # Student HTML page renders with theme CSS variables and Persian support
    client.cookies.set("valhalla_locale", "fa")
    st_html = client.get("/student/progress")
    assert st_html.status_code == 200
    assert "نمودار روند پیشرفت" in st_html.text
    assert "var(--accent" in st_html.text

    # Student receives 403 on all tutor analytics endpoints and other student endpoints
    assert client.get("/api/tutor/analytics/overview").status_code == 403
    assert client.get(f"/api/tutor/analytics/students/{peer.id}").status_code == 403
    assert client.get("/tutor/analytics").status_code == 403

    # Tutor accesses cohort overview & specific student drill-down cleanly
    _auth(client, tut_token)
    client.cookies.set("valhalla_locale", "en")
    overview_resp = client.get("/api/tutor/analytics/overview")
    assert overview_resp.status_code == 200
    overview = overview_resp.json()
    assert overview["summary"]["students_evaluated"] == 2
    assert overview["summary"]["at_risk_count"] >= 1
    at_risk_ids = {row["student_id"] for row in overview["at_risk_students"]}
    # Both `peer` (dropped from prior avg 78.3 to 66.7 => -11.6% drop) and `student_user` (latest 60? wait 40,60 -> latest 60)
    assert str(peer.id) in at_risk_ids

    # Weakest topic across cohort puts Kinematics (25%) first
    assert overview["weakest_topics"][0]["topic_name"] == "Kinematics"
    assert overview["weakest_topics"][0]["status"] == "needs_focus"

    drill_resp = client.get(f"/api/tutor/analytics/students/{peer.id}?subject=Physics")
    assert drill_resp.status_code == 200
    drill = drill_resp.json()
    assert drill["student"]["username"] == "isolated_peer"
    assert drill["selected_subject"] == "Physics"
    assert drill["kpis"]["attempts_count"] == 3

    tutor_html = client.get(f"/tutor/analytics?student_id={peer.id}")
    assert tutor_html.status_code == 200
    assert "Isolated Peer" in tutor_html.text
    assert "Kinematics" in tutor_html.text


def test_analytics_edge_cases_zero_and_single_attempt(
    client: TestClient,
    db_session: Session,
    student_user: User,
    student_session,
):
    token, _ = student_session
    _auth(client, token)
    client.cookies.set("valhalla_locale", "en")

    # 1. Zero-attempt student: no division by zero, clean empty state
    empty_resp = client.get("/api/analytics/my-progress")
    assert empty_resp.status_code == 200
    empty_data = empty_resp.json()
    assert empty_data["has_data"] is False
    assert empty_data["timeline"] == []
    assert empty_data["topics"] == []
    assert empty_data["kpis"]["attempts_count"] == 0
    assert empty_data["kpis"]["current_avg_percent"] is None
    assert empty_data["kpis"]["delta_percent"] is None
    assert empty_data["kpis"]["trend_status"] == "insufficient_data"

    empty_page = client.get("/student/progress")
    assert empty_page.status_code == 200
    assert "Not enough graded exams for a trend curve yet" in empty_page.text

    # 2. Single-attempt student: baseline KPI present, delta=None, empty trend curve guard shown
    subj = Subject(name="Geometry")
    exam = Exam(title="Single Test Series")
    db_session.add_all([subj, exam])
    db_session.flush()
    sess = ExamSession(exam_id=exam.id, date=date(2026, 4, 1), title="Quiz 1")
    db_session.add(sess)
    db_session.flush()
    res = StudentExamResult(student_id=student_user.id, exam_session_id=sess.id)
    db_session.add(res)
    db_session.flush()
    db_session.add(
        StudentExamSubjectResult(
            student_exam_result_id=res.id,
            subject_id=subj.id,
            correct_answers=9,
            incorrect_answers=1,
            percentage=90.0,
        )
    )
    db_session.commit()

    single_resp = client.get("/api/analytics/my-progress")
    assert single_resp.status_code == 200
    single_data = single_resp.json()
    assert single_data["has_data"] is True
    assert single_data["kpis"]["attempts_count"] == 1
    assert single_data["kpis"]["current_avg_percent"] == 90.0
    assert single_data["kpis"]["delta_percent"] is None
    assert single_data["kpis"]["trend_status"] == "insufficient_data"
    assert single_data["topics"][0]["topic_name"] == "Geometry"
    assert single_data["topics"][0]["status"] == "mastered"

    # Cohort summary with empty student cohort doesn't crash when filtering by unknown subject
    cohort_filtered = get_tutor_cohort_analytics(db_session, subject="NonExistentSubject")
    assert cohort_filtered["summary"]["students_evaluated"] == 0
    assert cohort_filtered["summary"]["cohort_avg_percent"] is None


def test_analytics_configurable_thresholds_cache_and_student_search_ui(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    student_user: User,
    tutor_session,
):
    tut_token, tut_sess = tutor_session
    peer = create_student(
        db_session,
        username="search_target_st",
        full_name="Zara Searchable",
        password="Password123!",
    )
    _seed_rich_student_assessments(db_session, student_user, peer)

    _auth(client, tut_token)

    # Update thresholds via Tutor System Settings (weak=70, mastered=90, drop=20, ttl=120)
    save_resp = client.post(
        "/tutor/settings/system/analytics",
        data={
            "csrf_token": tut_sess.csrf_token,
            "weak_threshold": "70",
            "mastered_threshold": "90",
            "drop_threshold": "20",
            "cache_ttl_seconds": "120",
        },
        follow_redirects=False,
    )
    assert save_resp.status_code == 303

    # First overview call populates cache (cached=False); second call uses cache (cached=True)
    ov1 = client.get("/api/tutor/analytics/overview")
    assert ov1.status_code == 200
    d1 = ov1.json()
    assert d1["cached"] is False
    assert d1["thresholds"]["weak_threshold"] == 70.0
    assert d1["thresholds"]["mastered_threshold"] == 90.0
    assert d1["thresholds"]["drop_threshold"] == 20.0

    # Physics was 65% -> under weak_threshold=70, it is now flagged 'needs_focus'
    topics_map = {t["topic_name"]: t for t in d1["weakest_topics"]}
    assert topics_map["Physics"]["status"] == "needs_focus"

    ov2 = client.get("/api/tutor/analytics/overview")
    assert ov2.status_code == 200
    assert ov2.json()["cached"] is True

    # refresh=1 bypasses cache
    ov_refresh = client.get("/api/tutor/analytics/overview?refresh=1")
    assert ov_refresh.status_code == 200
    assert ov_refresh.json()["cached"] is False

    # Page includes searchable student input instead of giant button wall
    page = client.get("/tutor/analytics")
    assert page.status_code == 200
    assert 'id="vt-student-search"' in page.text
    assert 'id="vt-student-selector-pills"' not in page.text


import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.storage import get_upload_base_path
from app.core.timezone import now_utc
from app.services.auth_service import create_session

from app.models.practice_exam import (
    PracticeExam,
    PracticeExamBooklet,
    StudentPracticeAttempt,
    StudentPracticeBookletAttempt,
)
from app.services.academic_service import (
    assign_student_track,
    create_subject,
    create_track,
    set_track_subjects,
)
from app.services.practice_exam_service import (
    PracticeExamLockedError,
    PracticeExamNotFoundError,
    PracticeExamValidationError,
    add_practice_exam_booklet,
    assign_practice_exam_to_students,
    calculate_practice_exam_results,
    configure_practice_exam_questions,
    create_practice_exam,
    create_practice_reporting_group,
    get_practice_exam_by_id,
    get_practice_exam_detailed_results,
    get_student_available_practice_exams,
    get_student_booklet_state,
    start_practice_attempt,
    submit_booklet_answers,
)
from app.services.user_service import create_student


@pytest.fixture
def practice_setup(db_session: Session):
    # Subjects
    sub_geom = create_subject(db_session, name="هندسه", grades=["11", "12"])
    sub_calc = create_subject(db_session, name="حسابان", grades=["11", "12"])
    sub_stat = create_subject(db_session, name="آمار و احتمال", grades=["11", "12"])
    sub_phys = create_subject(db_session, name="فیزیک ریاضی", grades=["11", "12"])

    # Track: Riazi
    track_riazi = create_track(db_session, name="ریاضی فیزیک")
    set_track_subjects(db_session, track_riazi.id, [sub_geom.id, sub_calc.id, sub_stat.id, sub_phys.id])

    # Track: Tajrobi
    sub_bio = create_subject(db_session, name="زیست‌شناسی", grades=["11", "12"])
    track_tajrobi = create_track(db_session, name="علوم تجربی")
    set_track_subjects(db_session, track_tajrobi.id, [sub_bio.id])

    # Eligible Student: Grade 11, Track Riazi
    st_riazi_11 = create_student(
        db_session, username="riazi11", full_name="Riazi Student 11", password="ValidPassword123!", grade="11"
    )
    assign_student_track(db_session, st_riazi_11.id, track_riazi.id)

    # Ineligible Student: Grade 12, Track Riazi
    st_riazi_12 = create_student(
        db_session, username="riazi12", full_name="Riazi Student 12", password="ValidPassword123!", grade="12"
    )
    assign_student_track(db_session, st_riazi_12.id, track_riazi.id)

    # Ineligible Student: Grade 11, Track Tajrobi
    st_tajrobi_11 = create_student(
        db_session, username="taj11", full_name="Tajrobi Student 11", password="ValidPassword123!", grade="11"
    )
    assign_student_track(db_session, st_tajrobi_11.id, track_tajrobi.id)

    return {
        "track_riazi": track_riazi,
        "track_tajrobi": track_tajrobi,
        "sub_geom": sub_geom,
        "sub_calc": sub_calc,
        "sub_stat": sub_stat,
        "sub_phys": sub_phys,
        "st_riazi_11": st_riazi_11,
        "st_riazi_12": st_riazi_12,
        "st_tajrobi_11": st_tajrobi_11,
    }
def test_practice_exam_creation_and_booklets(db_session: Session, practice_setup):
    setup = practice_setup
    exam = create_practice_exam(
        db_session,
        title="آزمون ریاضی جامع یازدهم",
        grade="11",
        academic_track_id=setup["track_riazi"].id,
        description="شامل دو دفترچه عمومی و اختصاصی",
        is_timed=True,
    )
    assert exam.id is not None
    assert exam.is_timed is True
    assert exam.grade == "11"

    # Add Booklet 1: Q1 to Q20, 30 mins
    b1 = add_practice_exam_booklet(
        db_session,
        practice_exam_id=exam.id,
        title="دفترچه اول - ریاضیات پایه",
        pdf_file_path="practice_booklets/mock_b1.pdf",
        pdf_file_name="b1.pdf",
        question_start=1,
        question_end=20,
        duration_minutes=30,
    )
    assert b1.order_index == 1
    assert b1.question_start == 1
    assert b1.question_end == 20

    # Add Booklet 2: Q21 to Q40, 25 mins
    b2 = add_practice_exam_booklet(
        db_session,
        practice_exam_id=exam.id,
        title="دفترچه دوم - فیزیک",
        pdf_file_path="practice_booklets/mock_b2.pdf",
        pdf_file_name="b2.pdf",
        question_start=21,
        question_end=40,
        duration_minutes=25,
    )
    assert b2.order_index == 2
    assert b2.question_start == 21
    assert b2.question_end == 40


def test_question_configuration_and_choice_validation(db_session: Session, practice_setup):
    setup = practice_setup
    exam = create_practice_exam(
        db_session,
        title="آزمون تست سوالات",
        grade="11",
        academic_track_id=setup["track_riazi"].id,
    )
    b1 = add_practice_exam_booklet(
        db_session,
        practice_exam_id=exam.id,
        title="دفترچه ۱",
        pdf_file_path="practice_booklets/test.pdf",
        pdf_file_name="test.pdf",
        question_start=1,
        question_end=5,
    )

    # Valid config: 5 questions with choices in 1..4
    q_defs = [
        {"question_number": 1, "correct_choice": 1, "subject_id": setup["sub_geom"].id},
        {"question_number": 2, "correct_choice": 2, "subject_id": setup["sub_calc"].id},
        {"question_number": 3, "correct_choice": 3, "subject_id": setup["sub_stat"].id},
        {"question_number": 4, "correct_choice": 4, "subject_id": setup["sub_phys"].id},
        {"question_number": 5, "correct_choice": 1, "subject_id": setup["sub_geom"].id},
    ]
    configured = configure_practice_exam_questions(db_session, exam.id, q_defs)
    assert len(configured) == 5

    # Invalid choice (choice 5 is invalid for 4-choice exam)
    invalid_defs = [
        {"question_number": 1, "correct_choice": 5, "subject_id": setup["sub_geom"].id},
    ]
    with pytest.raises(PracticeExamValidationError) as exc:
        configure_practice_exam_questions(db_session, exam.id, invalid_defs)
    assert "must be 1, 2, 3, or 4" in str(exc.value)
def test_flexible_reporting_groups_and_scoring(db_session: Session, practice_setup):
    setup = practice_setup
    exam = create_practice_exam(
        db_session,
        title="آزمون ترکیبی هندسه و حسابان",
        grade="11",
        academic_track_id=setup["track_riazi"].id,
    )
    b1 = add_practice_exam_booklet(
        db_session,
        practice_exam_id=exam.id,
        title="دفترچه ۱",
        pdf_file_path="practice_booklets/t1.pdf",
        pdf_file_name="t1.pdf",
        question_start=1,
        question_end=6,
    )

    # Tutor creates a combined reporting group "ریاضیات"
    group_math = create_practice_reporting_group(db_session, exam.id, "ریاضیات")

    # Q1-Q2: Geometry in group_math
    # Q3-Q4: Calculus in group_math
    # Q5-Q6: Physics WITHOUT group (individual subject score)
    q_defs = [
        {"question_number": 1, "correct_choice": 1, "subject_id": setup["sub_geom"].id, "reporting_group_id": group_math.id},
        {"question_number": 2, "correct_choice": 2, "subject_id": setup["sub_geom"].id, "reporting_group_id": group_math.id},
        {"question_number": 3, "correct_choice": 3, "subject_id": setup["sub_calc"].id, "reporting_group_id": group_math.id},
        {"question_number": 4, "correct_choice": 4, "subject_id": setup["sub_calc"].id, "reporting_group_id": group_math.id},
        {"question_number": 5, "correct_choice": 1, "subject_id": setup["sub_phys"].id, "reporting_group_id": None},
        {"question_number": 6, "correct_choice": 2, "subject_id": setup["sub_phys"].id, "reporting_group_id": None},
    ]
    configure_practice_exam_questions(db_session, exam.id, q_defs)

    # Student takes exam
    student = setup["st_riazi_11"]
    attempt = start_practice_attempt(db_session, student, exam.id)

    # Student answers:
    # Q1: 1 (correct), Q2: 3 (incorrect), Q3: 3 (correct), Q4: None (unanswered) -> Math: 4 questions, 2C, 1I, 1U
    # Math percentage = ((3*2 - 1) / (3*4)) * 100 = (5 / 12) * 100 = 41.67%
    # Q5: 1 (correct), Q6: 2 (correct) -> Physics: 2 questions, 2C, 0I, 0U -> 100%
    answers = {1: 1, 2: 3, 3: 3, 4: None, 5: 1, 6: 2}
    res = submit_booklet_answers(db_session, student, attempt.id, b1.id, answers, advance_to_next=True)
    assert res["completed"] is True

    # Inspect detailed results
    details = get_practice_exam_detailed_results(db_session, attempt.id)
    assert details["total_questions"] == 6
    assert details["total_correct"] == 4
    assert details["total_incorrect"] == 1
    assert details["total_unanswered"] == 1

    # Verify combined group "ریاضیات"
    math_group = next(g for g in details["reporting_groups"] if g["name"] == "ریاضیات")
    assert math_group["total"] == 4
    assert math_group["correct"] == 2
    assert math_group["incorrect"] == 1
    assert math_group["unanswered"] == 1
    assert math_group["percentage"] == 41.67

    # Verify individual physics subject
    phys_sub = next(s for s in details["individual_subjects"] if s["name"] == "فیزیک ریاضی")
    assert phys_sub["total"] == 2
    assert phys_sub["correct"] == 2
    assert phys_sub["percentage"] == 100.0
def test_booklet_progression_and_answer_locking(db_session: Session, practice_setup):
    setup = practice_setup
    exam = create_practice_exam(
        db_session,
        title="آزمون دو مرحله‌ای",
        grade="11",
        academic_track_id=setup["track_riazi"].id,
        is_timed=True,
    )
    b1 = add_practice_exam_booklet(
        db_session,
        practice_exam_id=exam.id,
        title="دفترچه ۱",
        pdf_file_path="practice_booklets/b1.pdf",
        pdf_file_name="b1.pdf",
        question_start=1,
        question_end=2,
        duration_minutes=15,
    )
    b2 = add_practice_exam_booklet(
        db_session,
        practice_exam_id=exam.id,
        title="دفترچه ۲",
        pdf_file_path="practice_booklets/b2.pdf",
        pdf_file_name="b2.pdf",
        question_start=3,
        question_end=4,
        duration_minutes=15,
    )
    q_defs = [
        {"question_number": 1, "correct_choice": 1, "subject_id": setup["sub_calc"].id},
        {"question_number": 2, "correct_choice": 2, "subject_id": setup["sub_calc"].id},
        {"question_number": 3, "correct_choice": 3, "subject_id": setup["sub_phys"].id},
        {"question_number": 4, "correct_choice": 4, "subject_id": setup["sub_phys"].id},
    ]
    configure_practice_exam_questions(db_session, exam.id, q_defs)

    student = setup["st_riazi_11"]
    attempt = start_practice_attempt(db_session, student, exam.id)

    # 1. Save answers in Booklet 1 (does not advance or lock)
    submit_booklet_answers(db_session, student, attempt.id, b1.id, {1: 1, 2: 2}, advance_to_next=False)
    state_b1 = get_student_booklet_state(db_session, attempt.id, b1.id)
    assert state_b1["is_locked"] is False

    # 2. Advance to Booklet 2
    adv_res = submit_booklet_answers(db_session, student, attempt.id, b1.id, {1: 1, 2: 2}, advance_to_next=True)
    assert adv_res["advanced"] is True
    assert adv_res["completed"] is False
    assert adv_res["next_booklet_id"] == str(b2.id)

    # 3. Verify Booklet 1 is now locked
    state_b1_after = get_student_booklet_state(db_session, attempt.id, b1.id)
    assert state_b1_after["is_locked"] is True

    # 4. Attempting to submit or modify answers on locked Booklet 1 MUST be rejected by server
    with pytest.raises(PracticeExamLockedError) as exc:
        submit_booklet_answers(db_session, student, attempt.id, b1.id, {1: 4, 2: 4}, advance_to_next=False)
    assert "locked" in str(exc.value)

    # 5. Booklet 2 is active and unlocked
    state_b2 = get_student_booklet_state(db_session, attempt.id, b2.id)
    assert state_b2["is_locked"] is False

    # 6. Complete Booklet 2
    fin_res = submit_booklet_answers(db_session, student, attempt.id, b2.id, {3: 3, 4: 4}, advance_to_next=True)
    assert fin_res["completed"] is True

    # Check attempt completion status and 100% score
    db_session.refresh(attempt)
    assert attempt.status == "COMPLETED"
    assert attempt.overall_percentage == 100.0


def test_server_timer_expiration_enforcement(db_session: Session, practice_setup):
    setup = practice_setup
    exam = create_practice_exam(
        db_session,
        title="آزمون انقضای زمان",
        grade="11",
        academic_track_id=setup["track_riazi"].id,
        is_timed=True,
    )
    b1 = add_practice_exam_booklet(
        db_session,
        practice_exam_id=exam.id,
        title="دفترچه با زمان کوتاه",
        pdf_file_path="practice_booklets/exp.pdf",
        pdf_file_name="exp.pdf",
        question_start=1,
        question_end=2,
        duration_minutes=5,
    )
    configure_practice_exam_questions(db_session, exam.id, [
        {"question_number": 1, "correct_choice": 1, "subject_id": setup["sub_calc"].id},
        {"question_number": 2, "correct_choice": 2, "subject_id": setup["sub_calc"].id},
    ])

    student = setup["st_riazi_11"]
    attempt = start_practice_attempt(db_session, student, exam.id)

    # Artificially expire the timer on the server
    b_attempt = attempt.booklet_attempts[0]
    b_attempt.expires_at = datetime.now(timezone.utc) - timedelta(minutes=10)
    db_session.commit()

    # get_student_booklet_state must detect timer expiration and lock the booklet
    state = get_student_booklet_state(db_session, attempt.id, b1.id)
    assert state["is_locked"] is True
    assert state["remaining_seconds"] == 0

    # Submitting answers to expired booklet must fail
    with pytest.raises(PracticeExamLockedError):
        submit_booklet_answers(db_session, student, attempt.id, b1.id, {1: 1, 2: 2}, advance_to_next=False)
def test_grade_and_track_restrictions_and_direct_assignment(db_session: Session, practice_setup):
    setup = practice_setup
    exam = create_practice_exam(
        db_session,
        title="آزمون اختصاصی یازدهم ریاضی",
        grade="11",
        academic_track_id=setup["track_riazi"].id,
    )
    b1 = add_practice_exam_booklet(
        db_session,
        practice_exam_id=exam.id,
        title="دفترچه ۱",
        pdf_file_path="practice_booklets/r.pdf",
        pdf_file_name="r.pdf",
        question_start=1,
        question_end=2,
    )

    # 1. Eligible student (Grade 11 Riazi) sees it
    eligible_st = setup["st_riazi_11"]
    avail = get_student_available_practice_exams(db_session, eligible_st)
    assert any(e.id == exam.id for e in avail)

    # 2. Ineligible student (Grade 12 Riazi) does NOT see it
    ineligible_grade = setup["st_riazi_12"]
    avail_g12 = get_student_available_practice_exams(db_session, ineligible_grade)
    assert not any(e.id == exam.id for e in avail_g12)

    # 3. Ineligible student (Grade 11 Tajrobi) cannot start it
    ineligible_track = setup["st_tajrobi_11"]
    with pytest.raises(PracticeExamValidationError) as exc:
        start_practice_attempt(db_session, ineligible_track, exam.id)
    assert "not eligible" in str(exc.value)

    # 4. Direct assignment overrides restriction
    assign_practice_exam_to_students(db_session, exam.id, [ineligible_track.id])
    avail_after_assign = get_student_available_practice_exams(db_session, ineligible_track)
    assert any(e.id == exam.id for e in avail_after_assign)

    # Saving another team's roster must not revoke this student's assignment.
    assign_practice_exam_to_students(db_session, exam.id, [], scope_ids={eligible_st.id})
    assert any(e.id == exam.id for e in get_student_available_practice_exams(db_session, ineligible_track))

    # Now the assigned student can start and take the exam
    att = start_practice_attempt(db_session, ineligible_track, exam.id)
    assert att.id is not None


def test_student_can_retake_completed_practice_exam(
    db_session: Session,
    practice_setup: dict,
):
    setup = practice_setup
    student = setup["st_riazi_11"]

    # Exam 1: allow_retake=False (default)
    exam_no_retake = create_practice_exam(
        db_session,
        title="No Retake Exam",
        grade="11",
        academic_track_id=setup["track_riazi"].id,
        is_timed=False,
        allow_retake=False,
    )
    add_practice_exam_booklet(
        db_session,
        practice_exam_id=exam_no_retake.id,
        title="Booklet 1",
        pdf_file_path="mock1.pdf",
        pdf_file_name="mock1.pdf",
        question_start=1,
        question_end=5,
    )

    # Start and complete attempt 1
    att1 = start_practice_attempt(db_session, student, exam_no_retake.id)
    att1.status = "COMPLETED"
    att1.completed_at = now_utc()
    db_session.commit()

    # Retake attempt on exam_no_retake is forbidden
    with pytest.raises(PracticeExamValidationError) as exc:
        start_practice_attempt(db_session, student, exam_no_retake.id)
    assert "Retakes are not permitted" in str(exc.value)

    # Exam 2: allow_retake=True (permitted by tutor)
    exam_retake = create_practice_exam(
        db_session,
        title="Retake Allowed Exam",
        grade="11",
        academic_track_id=setup["track_riazi"].id,
        is_timed=False,
        allow_retake=True,
    )
    add_practice_exam_booklet(
        db_session,
        practice_exam_id=exam_retake.id,
        title="Booklet 1",
        pdf_file_path="mock2.pdf",
        pdf_file_name="mock2.pdf",
        question_start=1,
        question_end=5,
    )

    att2_1 = start_practice_attempt(db_session, student, exam_retake.id)
    att2_1.status = "COMPLETED"
    att2_1.completed_at = now_utc()
    db_session.commit()

    # Retake succeeds when allow_retake is True
    att2_2 = start_practice_attempt(db_session, student, exam_retake.id)
    assert att2_2.id != att2_1.id
    assert att2_2.status == "IN_PROGRESS"


def test_practice_exam_booklet_download_authorization(
    client: TestClient, db_session: Session, practice_setup
):
    setup = practice_setup
    st_eligible = setup["st_riazi_11"]
    st_ineligible = setup["st_tajrobi_11"]

    # Create dummy pdf files on disk
    upload_dir = get_upload_base_path() / "practice_booklets"
    upload_dir.mkdir(parents=True, exist_ok=True)
    pdf_file_1 = upload_dir / "dl_test_b1.pdf"
    pdf_file_2 = upload_dir / "dl_test_b2.pdf"
    pdf_file_1.write_bytes(b"%PDF-1.4 Mock Booklet 1")
    pdf_file_2.write_bytes(b"%PDF-1.4 Mock Booklet 2")

    exam = create_practice_exam(
        db_session,
        title="آزمون سنجش دسترسی دفترچه‌ها",
        grade="11",
        academic_track_id=setup["track_riazi"].id,
        is_timed=False,
    )
    b1 = add_practice_exam_booklet(
        db_session,
        practice_exam_id=exam.id,
        title="دفترچه ۱",
        pdf_file_path="practice_booklets/dl_test_b1.pdf",
        pdf_file_name="dl_test_b1.pdf",
        question_start=1,
        question_end=2,
    )
    b2 = add_practice_exam_booklet(
        db_session,
        practice_exam_id=exam.id,
        title="دفترچه ۲",
        pdf_file_path="practice_booklets/dl_test_b2.pdf",
        pdf_file_name="dl_test_b2.pdf",
        question_start=3,
        question_end=4,
    )

    token_ineligible, _ = create_session(db_session, st_ineligible)
    token_eligible, _ = create_session(db_session, st_eligible)

    # 1. Ineligible / unassigned student receives 403 Forbidden
    client.cookies.set(SESSION_COOKIE_NAME, token_ineligible)
    res = client.get(f"/student/practice-exams/booklets/{b1.id}/download")
    assert res.status_code == 403

    # 2. Eligible student without an active attempt receives 403 Forbidden
    client.cookies.set(SESSION_COOKIE_NAME, token_eligible)
    res = client.get(f"/student/practice-exams/booklets/{b1.id}/download")
    assert res.status_code == 403

    # 3. Start attempt -> Booklet 1 is unlocked and downloadable
    attempt = start_practice_attempt(db_session, st_eligible, exam.id)
    res1 = client.get(f"/student/practice-exams/booklets/{b1.id}/download")
    assert res1.status_code == 200
    assert res1.content == b"%PDF-1.4 Mock Booklet 1"

    # Also works with explicit attempt_id in query and path
    res1_query = client.get(f"/student/practice-exams/booklets/{b1.id}/download?attempt_id={attempt.id}")
    assert res1_query.status_code == 200
    res1_path = client.get(f"/student/practice-exams/attempts/{attempt.id}/booklets/{b1.id}/download")
    assert res1_path.status_code == 200

    # 4. Booklet 2 is not yet unlocked -> 403 Forbidden
    res2 = client.get(f"/student/practice-exams/booklets/{b2.id}/download")
    assert res2.status_code == 403

    # 5. Another student cannot access another student's attempt
    st_other = create_student(
        db_session, username="riazi11_other", full_name="Other Student", password="ValidPassword123!", grade="11"
    )
    assign_student_track(db_session, st_other.id, setup["track_riazi"].id)
    token_other, _ = create_session(db_session, st_other)
    client.cookies.set(SESSION_COOKIE_NAME, token_other)
    res_spoof = client.get(f"/student/practice-exams/booklets/{b1.id}/download?attempt_id={attempt.id}")
    assert res_spoof.status_code == 403

    # 6. Once booklet 1 is completed/advanced, booklet 1 locks and booklet 2 becomes downloadable
    client.cookies.set(SESSION_COOKIE_NAME, token_eligible)
    submit_booklet_answers(db_session, st_eligible, attempt.id, b1.id, {}, advance_to_next=True)
    res1_locked = client.get(f"/student/practice-exams/booklets/{b1.id}/download")
    assert res1_locked.status_code == 403
    res2_unlocked = client.get(f"/student/practice-exams/booklets/{b2.id}/download")
    assert res2_unlocked.status_code == 200
    assert res2_unlocked.content == b"%PDF-1.4 Mock Booklet 2"


def test_clear_saved_answer_persists_unanswered_and_scores_as_blank(
    db_session: Session, practice_setup
):
    import json
    from starlette.requests import Request
    from app.routers.student_practice_exams import get_booklet_runner, post_save_single_answer
    from app.services.practice_exam_service import save_student_answer

    setup = practice_setup
    student = setup["st_riazi_11"]
    other_student = setup["st_tajrobi_11"]
    sub_geom = setup["sub_geom"]

    exam = create_practice_exam(
        db_session,
        title="آزمون پاک کردن گزینه",
        grade="11",
        academic_track_id=setup["track_riazi"].id,
        is_timed=False,
    )
    booklet = add_practice_exam_booklet(
        db_session,
        practice_exam_id=exam.id,
        title="دفترچه ۱",
        pdf_file_path="mock_clear.pdf",
        pdf_file_name="mock_clear.pdf",
        question_start=1,
        question_end=3,
    )
    configure_practice_exam_questions(
        db_session,
        exam.id,
        [
            {"question_number": 1, "correct_choice": 1, "subject_id": sub_geom.id},
            {"question_number": 2, "correct_choice": 2, "subject_id": sub_geom.id},
            {"question_number": 3, "correct_choice": 3, "subject_id": sub_geom.id},
        ],
    )

    attempt = start_practice_attempt(db_session, student, exam.id)
    _, sess_rec = create_session(db_session, student)

    def _dummy_request(path: str = "/") -> Request:
        return Request(
            {
                "type": "http",
                "method": "GET",
                "path": path,
                "raw_path": path.encode("ascii"),
                "query_string": b"",
                "headers": [],
                "scheme": "http",
                "server": ("testserver", 80),
            }
        )

    # 1. Select Q1=1 (correct) and Q2=4 (wrong)
    save_student_answer(db_session, student, attempt.id, booklet.id, 1, 1)
    save_student_answer(db_session, student, attempt.id, booklet.id, 2, 4)
    state_before = get_student_booklet_state(db_session, attempt.id, booklet.id, student_id=student.id)
    assert state_before["answers_map"][1] == 1
    assert state_before["answers_map"][2] == 4

    # 2. Clear Q2 via JSON endpoint with null, then test re-select + clear via empty string ""
    res_clear_null = post_save_single_answer(
        request=_dummy_request(),
        attempt_id=attempt.id,
        booklet_id=booklet.id,
        payload=({"question_number": 2, "selected_choice": None}, None, None),
        db=db_session,
        current_user=student,
        current_session=sess_rec,
    )
    assert res_clear_null.status_code == 200
    assert json.loads(res_clear_null.body)["selected_choice"] is None

    save_student_answer(db_session, student, attempt.id, booklet.id, 2, 3)
    res_clear_empty = post_save_single_answer(
        request=_dummy_request(),
        attempt_id=attempt.id,
        booklet_id=booklet.id,
        payload=({"question_number": 2, "selected_choice": ""}, None, None),
        db=db_session,
        current_user=student,
        current_session=sess_rec,
    )
    assert res_clear_empty.status_code == 200
    assert json.loads(res_clear_empty.body)["selected_choice"] is None

    # 3. Reloading booklet state & runner HTML shows Q1 checked, Q2 unselected
    state_after = get_student_booklet_state(db_session, attempt.id, booklet.id, student_id=student.id)
    assert state_after["answers_map"].get(1) == 1
    assert state_after["answers_map"].get(2) is None

    runner_resp = get_booklet_runner(
        request=_dummy_request(f"/student/practice-exams/attempts/{attempt.id}/booklets/{booklet.id}"),
        attempt_id=attempt.id,
        booklet_id=booklet.id,
        db=db_session,
        current_user=student,
        current_session=sess_rec,
    )
    assert runner_resp.status_code == 200
    html = runner_resp.body.decode("utf-8")
    assert 'name="q_1" value="1" checked' in html
    assert 'name="q_2" value="1" checked' not in html
    assert 'name="q_2" value="2" checked' not in html
    assert 'name="q_2" value="3" checked' not in html
    assert 'name="q_2" value="4" checked' not in html
    assert 'id="question_navigator"' not in html
    assert 'id="answered_counter"' not in html

    # 4. Ownership guard when clearing another student's attempt
    res_other = post_save_single_answer(
        request=_dummy_request(),
        attempt_id=attempt.id,
        booklet_id=booklet.id,
        payload=({"question_number": 1, "selected_choice": None}, None, None),
        db=db_session,
        current_user=other_student,
        current_session=sess_rec,
    )
    assert res_other.status_code == 400

    # 5. Finalize submission with Q2 cleared (None) and Q3 never answered -> both unanswered (0 penalty)
    res_submit = submit_booklet_answers(
        db_session,
        student,
        attempt.id,
        booklet.id,
        answers={1: 1, 2: None, 3: None},
        advance_to_next=True,
    )
    assert res_submit["completed"] is True

    # Completed attempt rejects subsequent clear attempts
    res_completed = post_save_single_answer(
        request=_dummy_request(),
        attempt_id=attempt.id,
        booklet_id=booklet.id,
        payload=({"question_number": 1, "selected_choice": None}, None, None),
        db=db_session,
        current_user=student,
        current_session=sess_rec,
    )
    assert res_completed.status_code == 400

    # Verify scoring & detailed breakdown treat cleared Q2 identically to never-answered Q3
    detailed = get_practice_exam_detailed_results(db_session, attempt.id)
    assert detailed["total_correct"] == 1
    assert detailed["total_incorrect"] == 0
    assert detailed["total_unanswered"] == 2
    assert detailed["overall_percentage"] == 33.33
    assert detailed["individual_subjects"][0]["unanswered"] == 2
    assert detailed["individual_subjects"][0]["incorrect"] == 0

    # Verify runner template includes deselect-on-reclick & safe DOM counter/navigator hooks
    assert "selectedChoices" in html
    assert "r.checked = false;" in html
    assert "queueAnswerSave(qNum, null);" in html


def test_no_resume_by_default_tutor_toggle_and_strict_start_time_budget(
    db_session: Session, practice_setup, tutor_user
):
    from starlette.requests import Request
    from app.routers.student_practice_exams import get_student_practice_exams
    from app.routers.tutor_practice_exams import post_toggle_practice_exam_resume
    from app.services.practice_exam_service import toggle_practice_exam_resume

    setup = practice_setup
    student = setup["st_riazi_11"]
    sub_calc = setup["sub_calc"]
    sub_phys = setup["sub_phys"]

    exam = create_practice_exam(
        db_session,
        title="آزمون بدون ادامه پیش‌فرض",
        grade="11",
        academic_track_id=setup["track_riazi"].id,
        is_timed=True,
    )
    assert exam.allow_resume is False

    b1 = add_practice_exam_booklet(
        db_session,
        practice_exam_id=exam.id,
        title="دفترچه ۱",
        pdf_file_path="b1_strict.pdf",
        pdf_file_name="b1_strict.pdf",
        question_start=1,
        question_end=1,
        duration_minutes=10,
    )
    b2 = add_practice_exam_booklet(
        db_session,
        practice_exam_id=exam.id,
        title="دفترچه ۲",
        pdf_file_path="b2_strict.pdf",
        pdf_file_name="b2_strict.pdf",
        question_start=2,
        question_end=2,
        duration_minutes=10,
    )
    configure_practice_exam_questions(
        db_session,
        exam.id,
        [
            {"question_number": 1, "correct_choice": 1, "subject_id": sub_calc.id},
            {"question_number": 2, "correct_choice": 2, "subject_id": sub_phys.id},
        ],
    )

    # 1. Start attempt; while time remains, student CAN resume even with allow_resume=False (no timer pause)
    attempt = start_practice_attempt(db_session, student, exam.id)
    resumed_within_time = start_practice_attempt(db_session, student, exam.id)
    assert resumed_within_time.id == attempt.id

    _, st_sess = create_session(db_session, student)
    req = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/student/practice-exams",
            "raw_path": b"/student/practice-exams",
            "query_string": b"",
            "headers": [],
            "scheme": "http",
            "server": ("testserver", 80),
        }
    )
    list_html = get_student_practice_exams(
        request=req, db=db_session, current_user=student, current_session=st_sess
    ).body.decode("utf-8")
    assert f'/student/practice-exams/{exam.id}/start' in list_html

    # If the student leaves and comes back after the total exam time (20m) has elapsed, it auto-submits and blocks resuming
    attempt.started_at = now_utc() - timedelta(minutes=25)
    db_session.commit()
    with pytest.raises(PracticeExamValidationError, match="Time has expired"):
        start_practice_attempt(db_session, student, exam.id)
    db_session.refresh(attempt)
    assert attempt.status == "COMPLETED"

    # Restore IN_PROGRESS state for subsequent multi-booklet checks
    attempt.status = "IN_PROGRESS"
    attempt.completed_at = None
    attempt.started_at = now_utc()
    ba1_restore = attempt.booklet_attempts[0]
    ba1_restore.is_locked = False
    ba1_restore.locked_at = None
    db_session.commit()

    # 2. Tutor toggles resume ON -> toggle works cleanly
    toggle_resp = post_toggle_practice_exam_resume(exam_id=exam.id, db=db_session, current_user=tutor_user)
    assert toggle_resp.status_code == 303
    db_session.refresh(exam)
    assert exam.allow_resume is True

    resumed = start_practice_attempt(db_session, student, exam.id)
    assert resumed.id == attempt.id

    # 3. Anti-bypass: if Booklet 1 expired 5 minutes ago (started 15m ago), Booklet 2 gets ONLY 5 min left (until T0+20m), NOT a fresh 10 min
    t0 = now_utc() - timedelta(minutes=15)
    attempt.started_at = t0
    ba1 = attempt.booklet_attempts[0]
    ba1.started_at = t0
    ba1.expires_at = t0 + timedelta(minutes=10)
    db_session.commit()

    state1 = get_student_booklet_state(db_session, attempt.id, b1.id, student_id=student.id)
    assert state1["is_locked"] is True

    adv = submit_booklet_answers(db_session, student, attempt.id, b1.id, {}, advance_to_next=True)
    assert adv["advanced"] is True
    assert adv["completed"] is False

    state2 = get_student_booklet_state(db_session, attempt.id, b2.id, student_id=student.id)
    assert state2["is_locked"] is False
    assert 240 <= state2["remaining_seconds"] <= 305

    # 4. Anti-bypass: if total exam window from T0 (20 min) has elapsed, advancing locks remaining booklets and completes attempt
    t0_expired = now_utc() - timedelta(minutes=25)
    attempt.started_at = t0_expired
    ba2 = state2["booklet_attempt"]
    ba2.started_at = t0_expired + timedelta(minutes=10)
    ba2.expires_at = t0_expired + timedelta(minutes=20)
    db_session.commit()

    fin = submit_booklet_answers(db_session, student, attempt.id, b2.id, {}, advance_to_next=True)
    assert fin["completed"] is True
    db_session.refresh(attempt)
    assert attempt.status == "COMPLETED"

    # Toggle back OFF works cleanly
    toggle_practice_exam_resume(db_session, exam.id)
    db_session.refresh(exam)
    assert exam.allow_resume is False


def test_exam_deadline_caps_duration_and_auto_submits_expired_attempts(db_session):
    """Hard exam deadline caps remaining time even if started late, and expired unsubmitted attempts auto-submit as COMPLETED."""
    from starlette.requests import Request
    from app.services.auth_service import create_session
    from app.routers.student_practice_exams import get_student_practice_exams
    from app.services.practice_exam_service import (
        get_student_available_practice_exams,
        save_student_answer,
        update_practice_exam_deadline,
    )

    track = create_track(db_session, "ریاضی مهلت")
    sub_math = create_subject(db_session, "حسابان مهلت", grades=["12"])
    set_track_subjects(db_session, track.id, [sub_math.id])
    student_started = create_student(
        db_session, username="st_dl_started", full_name="Student Started", password="ValidPassword123!", grade="12"
    )
    assign_student_track(db_session, student_started.id, track.id)
    student_late = create_student(
        db_session, username="st_dl_late", full_name="Student Late", password="ValidPassword123!", grade="12"
    )
    assign_student_track(db_session, student_late.id, track.id)

    # 1. 2-hour (120m) exam with a hard deadline 60 minutes from now -> starting now gives only ~60 min
    deadline_1h = now_utc() + timedelta(minutes=60)
    exam = create_practice_exam(
        db_session,
        title="آزمون با مهلت مشخص",
        grade="12",
        academic_track_id=track.id,
        is_timed=True,
        deadline_at=deadline_1h,
    )
    b1 = add_practice_exam_booklet(
        db_session,
        practice_exam_id=exam.id,
        title="دفترچه ۱",
        pdf_file_path="dl_b1.pdf",
        pdf_file_name="dl_b1.pdf",
        question_start=1,
        question_end=2,
        duration_minutes=120,
    )
    configure_practice_exam_questions(
        db_session,
        exam.id,
        [
            {"question_number": 1, "correct_choice": 1, "subject_id": sub_math.id},
            {"question_number": 2, "correct_choice": 2, "subject_id": sub_math.id},
        ],
    )

    attempt = start_practice_attempt(db_session, student_started, exam.id)
    state = get_student_booklet_state(db_session, attempt.id, b1.id, student_id=student_started.id)
    assert state["is_locked"] is False
    # Remaining time must be capped by ~60m deadline, NOT 120m duration
    assert 3500 <= state["remaining_seconds"] <= 3605

    # Student saves Q1 correctly, then never clicks Submit
    save_student_answer(db_session, student_started, attempt.id, b1.id, 1, 1)

    # 2. Simulate deadline passing (e.g., exam from yesterday):
    past_deadline = now_utc() - timedelta(hours=12)
    update_practice_exam_deadline(db_session, exam.id, past_deadline)

    # Viewing available exams auto-submits the unsubmitted attempt as COMPLETED (not IN_PROGRESS)
    available = get_student_available_practice_exams(db_session, student_started)
    assert len(available) == 1
    assert available[0].latest_attempt is not None
    assert available[0].latest_attempt.status == "COMPLETED"
    assert available[0].latest_attempt.total_correct == 1
    assert available[0].latest_attempt.total_unanswered == 1

    _, st_sess = create_session(db_session, student_started)
    req = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/student/practice-exams",
            "raw_path": b"/student/practice-exams",
            "query_string": b"",
            "headers": [],
            "scheme": "http",
            "server": ("testserver", 80),
        }
    )
    list_html = get_student_practice_exams(
        request=req, db=db_session, current_user=student_started, current_session=st_sess
    ).body.decode("utf-8")
    assert "IN_PROGRESS" not in list_html
    assert "Completed Score" in list_html or "نمره کسب‌شده" in list_html

    # 3. Student who never started cannot start after deadline_at
    with pytest.raises(PracticeExamValidationError, match="deadline"):
        start_practice_attempt(db_session, student_late, exam.id)

    _, late_sess = create_session(db_session, student_late)
    late_html = get_student_practice_exams(
        request=req, db=db_session, current_user=student_late, current_session=late_sess
    ).body.decode("utf-8")
    assert "Deadline Passed" in late_html or "مهلت گذشته است" in late_html
    assert f'/student/practice-exams/{exam.id}/start' not in late_html


def test_sealed_real_exam_lifecycle_security_solutions_and_answer_sheet(db_session, tmp_path, monkeypatch, tutor_user):
    """Verify scheduled real exams: start window, encrypted passkey-sealed answer keys, deadline+30m lock, gated solution PDF, and runner-style color answer review."""
    import uuid
    from fastapi import HTTPException
    from starlette.requests import Request
    from app.core.config import settings
    from app.core.exam_seal import ExamSealError, unseal_answer_keys
    from app.routers.student_practice_exams import (
        download_student_solution_pdf,
        get_practice_results_page,
        get_student_practice_exams,
    )
    from app.services.auth_service import create_session
    from app.services.practice_exam_service import (
        process_sealed_practice_exam,
        save_student_answer,
        update_practice_exam_deadline,
    )

    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))

    track = create_track(db_session, "تجربی اصلی")
    sub_bio = create_subject(db_session, "زیست اصلی", grades=["12"])
    set_track_subjects(db_session, track.id, [sub_bio.id])
    student = create_student(
        db_session, username="st_real_1", full_name="Real Exam Student", password="ValidPassword123!", grade="12"
    )
    assign_student_track(db_session, student.id, track.id)
    other_student = create_student(
        db_session, username="st_real_other", full_name="Other Student", password="ValidPassword123!", grade="12"
    )
    assign_student_track(db_session, other_student.id, track.id)

    # Scheduled start in the future (now + 30m) and deadline (now + 90m)
    future_start = now_utc() + timedelta(minutes=30)
    future_deadline = now_utc() + timedelta(minutes=90)
    exam = create_practice_exam(
        db_session,
        title="آزمون جامع شبیه‌ساز",
        grade="12",
        academic_track_id=track.id,
        is_timed=True,
        is_sealed_exam=True,
        starts_at=future_start,
        deadline_at=future_deadline,
    )
    b1 = add_practice_exam_booklet(
        db_session,
        practice_exam_id=exam.id,
        title="دفترچه اختصاصی",
        pdf_file_path="practice_booklets/real_b1.pdf",
        pdf_file_name="real_b1.pdf",
        question_start=1,
        question_end=3,
        duration_minutes=60,
    )

    # Configure and encrypt keys with tutor passkey -> plaintext correct_choice must be NULL in DB
    passkey = "UltraSecretKey#2026"
    configure_practice_exam_questions(
        db_session,
        exam.id,
        [
            {"question_number": 1, "correct_choice": 1, "subject_id": sub_bio.id},
            {"question_number": 2, "correct_choice": 2, "subject_id": sub_bio.id},
            {"question_number": 3, "correct_choice": 3, "subject_id": sub_bio.id},
        ],
        seal_passkey=passkey,
    )
    db_session.refresh(exam)
    assert exam.sealed_answer_key is not None
    assert all(q.correct_choice is None for q in exam.questions)

    # Wrong passkey and cross-exam AAD tampering fail
    with pytest.raises(ExamSealError):
        unseal_answer_keys(exam.id, exam.sealed_answer_key, "WrongPasskey123")
    with pytest.raises(ExamSealError):
        unseal_answer_keys(uuid.uuid4(), exam.sealed_answer_key, passkey)

    # Once sealed with a passkey: re-sealing/re-adding passkey is blocked & hidden from tutor detail UI
    with pytest.raises(PracticeExamValidationError, match="already encrypted and sealed"):
        configure_practice_exam_questions(
            db_session,
            exam.id,
            [{"question_number": 1, "correct_choice": 2, "subject_id": sub_bio.id}],
            seal_passkey="AnotherPasskey99",
        )

    from app.routers.tutor_practice_exams import get_practice_exam_detail
    _, tut_sess = create_session(db_session, tutor_user)
    tut_req = Request(
        {
            "type": "http",
            "method": "GET",
            "path": f"/tutor/practice-exams/{exam.id}",
            "raw_path": f"/tutor/practice-exams/{exam.id}".encode(),
            "query_string": b"",
            "headers": [],
            "scheme": "http",
            "server": ("testserver", 80),
        }
    )
    tutor_detail_html = get_practice_exam_detail(
        request=tut_req, exam_id=exam.id, db=db_session, current_user=tutor_user, current_session=tut_sess
    ).body.decode("utf-8")
    assert 'name="seal_passkey"' not in tutor_detail_html
    assert 'name="seal_passkey_confirm"' not in tutor_detail_html
    assert f'/tutor/practice-exams/{exam.id}/process' in tutor_detail_html

    # 1. Before starts_at: student cannot start and list UI shows Not Started Yet
    with pytest.raises(PracticeExamValidationError, match="not started yet"):
        start_practice_attempt(db_session, student, exam.id)

    _, st_sess = create_session(db_session, student)
    req = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/student/practice-exams",
            "raw_path": b"/student/practice-exams",
            "query_string": b"",
            "headers": [],
            "scheme": "http",
            "server": ("testserver", 80),
        }
    )
    upcoming_html = get_student_practice_exams(
        request=req, db=db_session, current_user=student, current_session=st_sess
    ).body.decode("utf-8")
    assert "Not Started Yet" in upcoming_html or "هنوز شروع نشده" in upcoming_html
    assert f'/student/practice-exams/{exam.id}/start' not in upcoming_html

    # 2. Move start into active window (now - 10m), deadline now + 50m -> student takes exam
    update_practice_exam_deadline(
        db_session,
        exam.id,
        deadline_at=now_utc() + timedelta(minutes=50),
        starts_at=now_utc() - timedelta(minutes=10),
    )
    attempt = start_practice_attempt(db_session, student, exam.id)

    # Student answers Q1 correctly (1), Q2 wrongly (4, correct is 2), leaves Q3 unanswered (correct is 3)
    save_student_answer(db_session, student, attempt.id, b1.id, 1, 1)
    save_student_answer(db_session, student, attempt.id, b1.id, 2, 4)
    submit_res = submit_booklet_answers(db_session, student, attempt.id, b1.id, {}, advance_to_next=True)
    assert submit_res["completed"] is True
    assert submit_res["results_pending"] is True

    # Before deadline + 30m unlock: results cannot be accessed by student, list hides score, and processing is blocked
    pending_html = get_student_practice_exams(
        request=req, db=db_session, current_user=student, current_session=st_sess
    ).body.decode("utf-8")
    assert "Awaiting Tutor Processing" in pending_html or "در انتظار پردازش مدرس" in pending_html
    assert f"/student/practice-exams/attempts/{attempt.id}/results" not in pending_html

    with pytest.raises(PracticeExamValidationError, match="sealed"):
        get_practice_exam_detailed_results(db_session, attempt.id)

    # 3. Tutor can process anytime (even before deadline + 30m): wrong passkey fails and increments counter; valid passkey unlocks & grades immediately
    with pytest.raises(PracticeExamValidationError, match="Invalid passkey"):
        process_sealed_practice_exam(db_session, exam.id, "BadPasskey!!")
    db_session.refresh(exam)
    assert exam.failed_unlock_attempts == 1

    sol_dir = tmp_path / "practice_solutions"
    sol_dir.mkdir(parents=True, exist_ok=True)
    (sol_dir / "key_exp.pdf").write_bytes(b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF")

    processed_exam, _ = process_sealed_practice_exam(
        db_session,
        exam.id,
        passkey,
        solution_pdf_path="practice_solutions/key_exp.pdf",
        solution_pdf_name="پاسخ_تشریحی.pdf",
    )
    assert processed_exam.results_processed_at is not None
    assert processed_exam.sealed_answer_key is None
    assert processed_exam.failed_unlock_attempts == 0

    db_session.refresh(attempt)
    assert attempt.total_correct == 1
    assert attempt.total_incorrect == 1
    assert attempt.total_unanswered == 1
    assert attempt.result_viewed_at is None

    # 4. Student cannot download Solutions PDF until AFTER viewing the report page
    with pytest.raises(HTTPException) as exc_before:
        download_student_solution_pdf(attempt_id=attempt.id, db=db_session, current_user=student)
    assert exc_before.value.status_code == 403

    # Opening the report records result_viewed_at, shows Solutions PDF link, and renders runner-style green/red/border-green bubbles
    results_html = get_practice_results_page(
        request=req, attempt_id=attempt.id, db=db_session, current_user=student, current_session=st_sess
    ).body.decode("utf-8")
    db_session.refresh(attempt)
    assert attempt.result_viewed_at is not None
    assert f"/student/practice-exams/attempts/{attempt.id}/solution-pdf" in results_html
    assert "bg-emerald-600 text-white border-emerald-600" in results_html
    assert "bg-red-600 text-white border-red-600" in results_html
    assert "border-2 border-emerald-500 text-emerald-700 bg-white" in results_html

    # Now authorized student can download Solutions PDF, while another student is forbidden
    pdf_resp = download_student_solution_pdf(attempt_id=attempt.id, db=db_session, current_user=student)
    assert pdf_resp.media_type == "application/pdf"
    with pytest.raises(HTTPException) as exc_other:
        download_student_solution_pdf(attempt_id=attempt.id, db=db_session, current_user=other_student)
    assert exc_other.value.status_code == 403


def test_single_device_session_lock_blocks_second_device_and_tracks_attempts(
    db_session, tmp_path, monkeypatch, tutor_user
):
    from fastapi import HTTPException
    from starlette.requests import Request
    from app.core.config import settings
    from app.models.practice_exam import StudentPracticeAttempt
    from app.routers.student_practice_exams import (
        download_student_practice_booklet,
        get_booklet_runner,
        get_student_practice_exams,
        post_save_single_answer,
        post_start_practice_exam,
        post_submit_booklet_and_advance,
    )
    from app.routers.tutor_practice_exams import (
        get_practice_exam_detail,
        post_reset_attempt_device_lock,
    )
    from app.services.auth_service import create_session
    from app.services.practice_exam_service import PracticeExamDeviceLockError

    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))

    track = create_track(db_session, "ریاضی قفل")
    sub_calc = create_subject(db_session, "حسابان قفل", grades=["12"])
    set_track_subjects(db_session, track.id, [sub_calc.id])
    student = create_student(
        db_session, username="st_devlock", full_name="Device Lock Student", password="ValidPassword123!", grade="12"
    )
    assign_student_track(db_session, student.id, track.id)

    exam = create_practice_exam(
        db_session,
        title="آزمون تک‌دستگاه",
        grade="12",
        academic_track_id=track.id,
        is_timed=True,
    )
    b1 = add_practice_exam_booklet(
        db_session,
        practice_exam_id=exam.id,
        title="دفترچه ۱",
        pdf_file_path="practice_booklets/devlock_b1.pdf",
        pdf_file_name="devlock_b1.pdf",
        question_start=1,
        question_end=1,
        duration_minutes=30,
    )
    (tmp_path / "practice_booklets").mkdir(parents=True, exist_ok=True)
    (tmp_path / "practice_booklets" / "devlock_b1.pdf").write_bytes(b"%PDF-1.4\n%%EOF")

    configure_practice_exam_questions(
        db_session,
        exam.id,
        [{"question_number": 1, "correct_choice": 2, "subject_id": sub_calc.id}],
    )

    _, sess_a = create_session(db_session, student)
    _, sess_b = create_session(db_session, student)
    _, tut_sess = create_session(db_session, tutor_user)

    def _req(path: str, headers=None):
        return Request(
            {
                "type": "http",
                "method": "POST",
                "path": path,
                "raw_path": path.encode("ascii"),
                "query_string": b"",
                "headers": headers or [],
                "scheme": "http",
                "server": ("testserver", 80),
            }
        )

    # 1. Device A starts and uses the exam
    start_resp = post_start_practice_exam(
        exam_id=exam.id, db=db_session, current_user=student, current_session=sess_a
    )
    assert start_resp.status_code == 303
    attempt = db_session.query(StudentPracticeAttempt).filter(
        StudentPracticeAttempt.student_id == student.id,
        StudentPracticeAttempt.practice_exam_id == exam.id,
    ).first()
    assert attempt is not None
    assert attempt.active_session_id == sess_a.id

    runner_a = get_booklet_runner(
        request=_req(f"/student/practice-exams/attempts/{attempt.id}/booklets/{b1.id}"),
        attempt_id=attempt.id,
        booklet_id=b1.id,
        db=db_session,
        current_user=student,
        current_session=sess_a,
    )
    assert runner_a.status_code == 200

    dl_a = download_student_practice_booklet(
        booklet_id=b1.id, attempt_id=attempt.id, db=db_session, current_user=student, current_session=sess_a
    )
    assert dl_a.media_type == "application/pdf"

    save_a = post_save_single_answer(
        request=_req(f"/student/practice-exams/attempts/{attempt.id}/booklets/{b1.id}/answers"),
        attempt_id=attempt.id,
        booklet_id=b1.id,
        payload=({"question_number": 1, "selected_choice": 2}, None, False),
        db=db_session,
        current_user=student,
        current_session=sess_a,
    )
    assert save_a.status_code == 200

    # 2. Device B (second session on same student account) is detected & blocked everywhere
    list_b = get_student_practice_exams(
        request=_req("/student/practice-exams"), db=db_session, current_user=student, current_session=sess_b
    ).body.decode("utf-8")
    assert "Active on Another Device" in list_b or "فعال روی دستگاه دیگر" in list_b
    assert f"/student/practice-exams/{exam.id}/start" not in list_b

    with pytest.raises(PracticeExamDeviceLockError):
        start_practice_attempt(db_session, student, exam.id, session_id=sess_b.id)

    runner_b = get_booklet_runner(
        request=_req(f"/student/practice-exams/attempts/{attempt.id}/booklets/{b1.id}"),
        attempt_id=attempt.id,
        booklet_id=b1.id,
        db=db_session,
        current_user=student,
        current_session=sess_b,
    )
    assert runner_b.status_code == 303
    assert "err=" in runner_b.headers["location"]

    with pytest.raises(HTTPException) as dl_b_exc:
        download_student_practice_booklet(
            booklet_id=b1.id, attempt_id=attempt.id, db=db_session, current_user=student, current_session=sess_b
        )
    assert dl_b_exc.value.status_code == 403

    save_b = post_save_single_answer(
        request=_req(f"/student/practice-exams/attempts/{attempt.id}/booklets/{b1.id}/answers"),
        attempt_id=attempt.id,
        booklet_id=b1.id,
        payload=({"question_number": 1, "selected_choice": 1}, None, False),
        db=db_session,
        current_user=student,
        current_session=sess_b,
    )
    assert save_b.status_code == 403

    sub_b = post_submit_booklet_and_advance(
        request=_req(
            f"/student/practice-exams/attempts/{attempt.id}/booklets/{b1.id}/submit",
            headers=[(b"content-type", b"application/json")],
        ),
        attempt_id=attempt.id,
        booklet_id=b1.id,
        payload=({"answers": {"1": 1}}, None, False),
        db=db_session,
        current_user=student,
        current_session=sess_b,
    )
    assert sub_b.status_code == 403

    db_session.refresh(attempt)
    assert attempt.multi_device_attempts >= 5
    assert attempt.last_multi_device_at is not None

    # 3. Tutor sees multi-device alert & Reset Device Lock button, and can clear lock
    tut_html = get_practice_exam_detail(
        request=_req(f"/tutor/practice-exams/{exam.id}"),
        exam_id=exam.id,
        db=db_session,
        current_user=tutor_user,
        current_session=tut_sess,
    ).body.decode("utf-8")
    assert f"/tutor/practice-exams/attempts/{attempt.id}/reset-device-lock" in tut_html

    reset_resp = post_reset_attempt_device_lock(attempt_id=attempt.id, db=db_session, current_user=tutor_user)
    assert reset_resp.status_code == 303
    db_session.refresh(attempt)
    assert attempt.active_session_id is None

    # Now Device B can reclaim and finish
    resumed_b = start_practice_attempt(db_session, student, exam.id, session_id=sess_b.id)
    assert resumed_b.active_session_id == sess_b.id


def test_question_difficulty_analytics_and_chart_rendering(db_session, tutor_user):
    from starlette.requests import Request
    from app.routers.tutor_practice_exams import get_practice_exam_detail
    from app.services.auth_service import create_session
    from app.services.practice_exam_service import (
        get_practice_exam_question_analytics,
        save_student_answer,
    )

    track = create_track(db_session, "تجربی تحلیل")
    sub_bio = create_subject(db_session, "زیست تحلیل", grades=["12"])
    set_track_subjects(db_session, track.id, [sub_bio.id])
    s1 = create_student(db_session, username="st_qchart_1", full_name="Student One", password="ValidPassword123!", grade="12")
    s2 = create_student(db_session, username="st_qchart_2", full_name="Student Two", password="ValidPassword123!", grade="12")
    assign_student_track(db_session, s1.id, track.id)
    assign_student_track(db_session, s2.id, track.id)

    exam = create_practice_exam(
        db_session,
        title="آزمون تحلیل سوال",
        grade="12",
        academic_track_id=track.id,
        is_timed=False,
    )
    b1 = add_practice_exam_booklet(
        db_session,
        practice_exam_id=exam.id,
        title="دفترچه ۱",
        pdf_file_path="qchart.pdf",
        pdf_file_name="qchart.pdf",
        question_start=1,
        question_end=3,
        duration_minutes=None,
    )
    configure_practice_exam_questions(
        db_session,
        exam.id,
        [
            {"question_number": 1, "correct_choice": 1, "subject_id": sub_bio.id},
            {"question_number": 2, "correct_choice": 2, "subject_id": sub_bio.id},
            {"question_number": 3, "correct_choice": 3, "subject_id": sub_bio.id},
        ],
    )

    # S1: Q1 correct (1), Q2 wrong (4), Q3 blank
    a1 = start_practice_attempt(db_session, s1, exam.id)
    save_student_answer(db_session, s1, a1.id, b1.id, 1, 1)
    save_student_answer(db_session, s1, a1.id, b1.id, 2, 4)
    submit_booklet_answers(db_session, s1, a1.id, b1.id, {}, advance_to_next=True)

    # S2: Q1 correct (1), Q2 wrong (3), Q3 wrong (1)
    a2 = start_practice_attempt(db_session, s2, exam.id)
    save_student_answer(db_session, s2, a2.id, b1.id, 1, 1)
    save_student_answer(db_session, s2, a2.id, b1.id, 2, 3)
    save_student_answer(db_session, s2, a2.id, b1.id, 3, 1)
    submit_booklet_answers(db_session, s2, a2.id, b1.id, {}, advance_to_next=True)

    exam_refreshed = get_practice_exam_by_id(db_session, exam.id)
    qa = get_practice_exam_question_analytics(db_session, exam_refreshed)
    assert qa is not None
    assert qa["total_attempts"] == 2
    assert qa["most_incorrect"]["question_number"] == 2
    assert qa["most_incorrect"]["incorrect"] == 2
    assert qa["most_unanswered"]["question_number"] == 3
    assert qa["most_unanswered"]["unanswered"] == 1
    assert qa["most_missed"]["question_number"] == 2
    assert qa["most_missed"]["missed"] == 2

    _, tut_sess = create_session(db_session, tutor_user)
    req = Request(
        {
            "type": "http",
            "method": "GET",
            "path": f"/tutor/practice-exams/{exam.id}",
            "raw_path": f"/tutor/practice-exams/{exam.id}".encode(),
            "query_string": b"",
            "headers": [],
            "scheme": "http",
            "server": ("testserver", 80),
        }
    )
    html = get_practice_exam_detail(
        request=req, exam_id=exam.id, db=db_session, current_user=tutor_user, current_session=tut_sess
    ).body.decode("utf-8")
    assert "questionDifficultyChart" in html
    assert "renderQuestionChart" in html

    # Sealed unprocessed exam hides question analytics
    exam_sealed = create_practice_exam(
        db_session,
        title="آزمون مهروموم",
        grade="12",
        academic_track_id=track.id,
        is_timed=True,
        is_sealed_exam=True,
        starts_at=now_utc() - timedelta(minutes=10),
        deadline_at=now_utc() + timedelta(minutes=50),
    )
    assert get_practice_exam_question_analytics(db_session, exam_sealed) is None

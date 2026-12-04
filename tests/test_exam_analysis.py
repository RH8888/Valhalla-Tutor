import json
import re
import uuid
from datetime import date, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect as sa_inspect
from sqlalchemy.orm import Session

from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.i18n import LOCALE_COOKIE_NAME
from app.core.timezone import now_utc
from app.models.exam import (
    Exam,
    ExamSession,
    HistoricalExamResult,
    HistoricalExamSubjectResult,
    StudentExamResult,
    StudentExamSubjectResult,
)
from app.models.exam_analysis import ExamQuestionAnalysis
from app.services.academic_service import assign_student_track, create_subject, create_track
from app.services.auth_service import create_session
from app.services.practice_exam_service import (
    add_practice_exam_booklet,
    configure_practice_exam_questions,
    create_practice_exam,
    create_practice_reporting_group,
    start_practice_attempt,
    submit_booklet_answers,
)
from app.services.user_service import create_student


def _extract_embedded_workspace(html_text: str) -> dict:
    match = re.search(
        r'<script[^>]*id="exam-analysis-data"[^>]*>(.*?)</script>',
        html_text,
        re.DOTALL,
    )
    assert match is not None, "Expected embedded exam-analysis-data JSON script"
    return json.loads(match.group(1))


def _create_completed_practice_attempt(db: Session):
    sub_math = create_subject(db, name=f"ریاضی_{uuid.uuid4().hex[:4]}", grades=["12"])
    sub_phys = create_subject(db, name=f"فیزیک_{uuid.uuid4().hex[:4]}", grades=["12"])
    track = create_track(db, name=f"Track_{uuid.uuid4().hex[:6]}", subject_ids=[sub_math.id, sub_phys.id])

    student_a = create_student(
        db,
        username=f"ea_a_{uuid.uuid4().hex[:6]}",
        full_name="Student A",
        password="Password123!",
        grade="12",
    )
    student_a = assign_student_track(db, student_a.id, track.id)

    student_b = create_student(
        db,
        username=f"ea_b_{uuid.uuid4().hex[:6]}",
        full_name="Student B",
        password="Password123!",
        grade="12",
    )
    student_b = assign_student_track(db, student_b.id, track.id)

    exam = create_practice_exam(
        db,
        title="آزمون جامع تمرینی",
        grade="12",
        academic_track_id=track.id,
        is_timed=False,
    )
    grp = create_practice_reporting_group(db, exam.id, "اختصاصی")
    booklet = add_practice_exam_booklet(
        db,
        practice_exam_id=exam.id,
        title="دفترچه اول",
        pdf_file_path="practice_booklets/dummy.pdf",
        pdf_file_name="dummy.pdf",
        question_start=1,
        question_end=3,
    )
    configure_practice_exam_questions(
        db,
        exam.id,
        [
            {"question_number": 1, "correct_choice": 2, "subject_id": sub_math.id, "reporting_group_id": grp.id},
            {"question_number": 2, "correct_choice": 4, "subject_id": sub_math.id, "reporting_group_id": grp.id},
            {"question_number": 3, "correct_choice": 1, "subject_id": sub_phys.id, "reporting_group_id": grp.id},
        ],
    )

    attempt = start_practice_attempt(db, student_a, exam.id)
    # Q1: correct (2), Q2: wrong (selected 1 != 4), Q3: unanswered (None)
    submit_booklet_answers(
        db,
        student=student_a,
        attempt_id=attempt.id,
        booklet_id=booklet.id,
        answers={1: 2, 2: 1, 3: None},
        advance_to_next=True,
    )
    return sub_math, sub_phys, student_a, student_b, exam, attempt


def test_alembic_upgrade_creates_exam_question_analyses_table(tmp_path: Path):
    db_file = tmp_path / "alembic_exam_analysis.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")
    command.upgrade(cfg, "head")

    eng = create_engine(f"sqlite:///{db_file}")
    try:
        insp = sa_inspect(eng)
        assert insp.has_table("exam_question_analyses")
        cols = {c["name"] for c in insp.get_columns("exam_question_analyses")}
        assert {
            "id",
            "student_id",
            "practice_attempt_id",
            "exam_result_id",
            "historical_exam_result_id",
            "question_number",
            "subject_id",
            "subject_name",
            "question_status",
            "mistake_tags",
            "note",
            "is_mastered",
            "elapsed_seconds",
        }.issubset(cols)
    finally:
        eng.dispose()


def test_practice_exam_analysis_flow_and_persistence(client: TestClient, db_session: Session):
    _, _, student_a, student_b, _, attempt = _create_completed_practice_attempt(db_session)
    token_a, sess_a = create_session(db_session, student_a)
    client.cookies.set(SESSION_COOKIE_NAME, token_a)

    # Workshop loads Q2 (wrong) and Q3 (unanswered), excluding Q1 (correct)
    resp = client.get(f"/student/exam-analysis/practice_attempt/{attempt.id}")
    assert resp.status_code == 200
    assert ".innerHTML" not in resp.text
    assert "| safe" not in resp.text

    workspace = _extract_embedded_workspace(resp.text)
    assert workspace["mode"] == "practice_exam"
    assert workspace["is_manual_question_entry"] is False
    qnums = [it["question_number"] for it in workspace["items"]]
    assert qnums == [2, 3]
    assert workspace["items"][0]["status"] == "wrong"
    assert workspace["items"][0]["selected_choice"] == 1
    assert workspace["items"][0]["correct_choice"] == 4
    assert workspace["items"][1]["status"] == "unanswered"
    assert workspace["items"][1]["selected_choice"] is None
    assert workspace["items"][1]["correct_choice"] == 1

    # Missing CSRF token rejected
    no_csrf = client.post(
        f"/student/exam-analysis/practice_attempt/{attempt.id}/questions/save",
        json={"question_number": 2, "mistake_tags": ["careless"], "note": "تست", "is_mastered": True},
    )
    assert no_csrf.status_code == 403

    # Save mistake categorization & note (invalid tag IDs filtered cleanly)
    save_resp = client.post(
        f"/student/exam-analysis/practice_attempt/{attempt.id}/questions/save",
        headers={"X-CSRF-Token": sess_a.csrf_token},
        json={
            "question_number": 2,
            "mistake_tags": ["careless", "trap_choice", "injected_unknown_tag"],
            "note": "در علامت منفی انتگرال بی‌دقتی کردم",
            "is_mastered": True,
            "elapsed_seconds": 75,
        },
    )
    assert save_resp.status_code == 200
    saved_item = save_resp.json()["item"]
    assert saved_item["question_number"] == 2
    assert saved_item["mistake_tags"] == ["careless", "trap_choice"]
    assert saved_item["note"] == "در علامت منفی انتگرال بی‌دقتی کردم"
    assert saved_item["is_mastered"] is True
    assert saved_item["elapsed_seconds"] == 75

    # Reload workshop and confirm DB persistence
    resp2 = client.get(f"/student/exam-analysis/practice_attempt/{attempt.id}")
    assert resp2.status_code == 200
    ws2 = _extract_embedded_workspace(resp2.text)
    q2 = next(it for it in ws2["items"] if it["question_number"] == 2)
    assert q2["mistake_tags"] == ["careless", "trap_choice"]
    assert q2["note"] == "در علامت منفی انتگرال بی‌دقتی کردم"
    assert q2["is_mastered"] is True
    assert q2["elapsed_seconds"] == 75

    # Cannot analyze a correct question (Q1) or add/delete manually on practice_attempt
    bad_correct = client.post(
        f"/student/exam-analysis/practice_attempt/{attempt.id}/questions/save",
        headers={"X-CSRF-Token": sess_a.csrf_token},
        json={"question_number": 1, "mistake_tags": ["careless"]},
    )
    assert bad_correct.status_code == 400

    bad_add = client.post(
        f"/student/exam-analysis/practice_attempt/{attempt.id}/questions/add",
        headers={"X-CSRF-Token": sess_a.csrf_token},
        json={"question_numbers": "10", "question_status": "wrong"},
    )
    assert bad_add.status_code == 400

    # Cross-student ownership check (IDOR -> 403)
    token_b, sess_b = create_session(db_session, student_b)
    client.cookies.set(SESSION_COOKIE_NAME, token_b)
    assert client.get(f"/student/exam-analysis/practice_attempt/{attempt.id}").status_code == 403
    assert (
        client.post(
            f"/student/exam-analysis/practice_attempt/{attempt.id}/questions/save",
            headers={"X-CSRF-Token": sess_b.csrf_token},
            json={"question_number": 2, "mistake_tags": ["careless"]},
        ).status_code
        == 403
    )


def test_external_exam_manual_question_analysis_flow(client: TestClient, db_session: Session):
    sub_math = create_subject(db_session, name="حسابان", grades=["12"])
    sub_chem = create_subject(db_session, name="شیمی", grades=["12"])
    track = create_track(db_session, name="ریاضی", subject_ids=[sub_math.id, sub_chem.id])

    student_a = create_student(
        db_session,
        username=f"ext_a_{uuid.uuid4().hex[:6]}",
        full_name="Ext A",
        password="Password123!",
        grade="12",
    )
    student_a = assign_student_track(db_session, student_a.id, track.id)

    student_b = create_student(
        db_session,
        username=f"ext_b_{uuid.uuid4().hex[:6]}",
        full_name="Ext B",
        password="Password123!",
        grade="12",
    )
    student_b = assign_student_track(db_session, student_b.id, track.id)

    exam = Exam(title="قلم‌چی مرحله ۴", description="آزمون آزمایشی")
    db_session.add(exam)
    db_session.flush()

    session_obj = ExamSession(
        exam_id=exam.id,
        title="۱۴ آذر",
        date=date(2026, 12, 4),
        submission_deadline=now_utc() + timedelta(days=2),
    )
    db_session.add(session_obj)
    db_session.flush()

    result = StudentExamResult(
        student_id=student_a.id,
        exam_session_id=session_obj.id,
        overall_rank=120,
        notes="سوالات شیمی وقت‌گیر بود",
    )
    db_session.add(result)
    db_session.flush()

    db_session.add(
        StudentExamSubjectResult(
            student_exam_result_id=result.id,
            subject_id=sub_math.id,
            correct_answers=18,
            incorrect_answers=5,
            percentage=54.4,
        )
    )
    db_session.commit()

    token_a, sess_a = create_session(db_session, student_a)
    client.cookies.set(SESSION_COOKIE_NAME, token_a)

    # Load external exam workshop
    resp = client.get(f"/student/exam-analysis/exam_result/{result.id}")
    assert resp.status_code == 200
    ws = _extract_embedded_workspace(resp.text)
    assert ws["mode"] == "external_exam"
    assert ws["is_manual_question_entry"] is True
    assert len(ws["exam_meta"]["subject_summary"]) == 1
    assert ws["items"] == []

    # Add Persian + ASCII comma-separated missed questions
    add_resp = client.post(
        f"/student/exam-analysis/exam_result/{result.id}/questions/add",
        headers={"X-CSRF-Token": sess_a.csrf_token},
        json={
            "subject_id": str(sub_math.id),
            "question_status": "wrong",
            "question_numbers": "۱۴، 19, 42, 14",
        },
    )
    assert add_resp.status_code == 200
    add_data = add_resp.json()
    assert add_data["created"] == 3
    assert [it["question_number"] for it in add_data["items"]] == [14, 19, 42]

    # Adding same numbers for different subject (شیمی) succeeds independently
    add_chem = client.post(
        f"/student/exam-analysis/exam_result/{result.id}/questions/add",
        headers={"X-CSRF-Token": sess_a.csrf_token},
        json={
            "subject_id": str(sub_chem.id),
            "question_status": "unanswered",
            "question_numbers": "۱۴",
        },
    )
    assert add_chem.status_code == 200
    assert add_chem.json()["created"] == 1

    q14_math = next(
        it for it in add_chem.json()["items"] if it["question_number"] == 14 and it["raw_subject_name"] == "حسابان"
    )
    q14_chem = next(
        it for it in add_chem.json()["items"] if it["question_number"] == 14 and it["raw_subject_name"] == "شیمی"
    )

    # Update mistake reason, note, and switch status
    upd_resp = client.post(
        f"/student/exam-analysis/exam_result/{result.id}/questions/save",
        headers={"X-CSRF-Token": sess_a.csrf_token},
        json={
            "analysis_id": q14_math["id"],
            "question_number": 14,
            "question_status": "unanswered",
            "mistake_tags": ["time_shortage", "forgot_formula"],
            "note": "فرمول مشتق تابع معکوس فراموش شد",
            "is_mastered": True,
        },
    )
    assert upd_resp.status_code == 200
    upd_item = upd_resp.json()["item"]
    assert upd_item["status"] == "unanswered"
    assert upd_item["mistake_tags"] == ["time_shortage", "forgot_formula"]
    assert upd_item["is_mastered"] is True

    # Cross-student cannot view, add, update, or delete
    token_b, sess_b = create_session(db_session, student_b)
    client.cookies.set(SESSION_COOKIE_NAME, token_b)
    assert client.get(f"/student/exam-analysis/exam_result/{result.id}").status_code == 403
    assert (
        client.post(
            f"/student/exam-analysis/exam_result/{result.id}/questions/{q14_chem['id']}/delete",
            headers={"X-CSRF-Token": sess_b.csrf_token},
        ).status_code
        == 403
    )

    # Owner deletes q14_chem
    client.cookies.set(SESSION_COOKIE_NAME, token_a)
    del_resp = client.post(
        f"/student/exam-analysis/exam_result/{result.id}/questions/{q14_chem['id']}/delete",
        headers={"X-CSRF-Token": sess_a.csrf_token},
    )
    assert del_resp.status_code == 200
    remaining = db_session.query(ExamQuestionAnalysis).filter(ExamQuestionAnalysis.exam_result_id == result.id).all()
    assert len(remaining) == 3


def test_historical_exam_analysis_and_security_hygiene(client: TestClient, db_session: Session):
    student = create_student(
        db_session,
        username=f"hist_a_{uuid.uuid4().hex[:6]}",
        full_name="Hist Student",
        password="Password123!",
        grade="11",
    )
    other_student = create_student(
        db_session,
        username=f"hist_b_{uuid.uuid4().hex[:6]}",
        full_name="Hist Other",
        password="Password123!",
        grade="11",
    )

    hist = HistoricalExamResult(
        student_id=student.id,
        exam_name="سنجش جامع سال قبل",
        exam_date=date(2026, 6, 15),
        grade="11",
        overall_rank=450,
    )
    db_session.add(hist)
    db_session.flush()
    db_session.add(
        HistoricalExamSubjectResult(
            historical_exam_result_id=hist.id,
            subject_name="زیست‌شناسی",
            percentage=68.5,
        )
    )
    db_session.commit()

    token_a, sess_a = create_session(db_session, student)
    client.cookies.set(SESSION_COOKIE_NAME, token_a)

    resp = client.get(f"/student/exam-analysis/historical_exam_result/{hist.id}")
    assert resp.status_code == 200
    ws = _extract_embedded_workspace(resp.text)
    assert ws["mode"] == "historical_exam"
    assert ws["exam_meta"]["title"] == "سنجش جامع سال قبل"

    add_resp = client.post(
        f"/student/exam-analysis/historical_exam_result/{hist.id}/questions/add",
        headers={"X-CSRF-Token": sess_a.csrf_token},
        json={
            "subject_name": "زیست‌شناسی",
            "question_status": "wrong",
            "question_numbers": "88",
            "mistake_tags": ["relearn_needed"],
            "note": "قیدهای فصل قلب را دوباره بخوانم",
        },
    )
    assert add_resp.status_code == 200
    items = add_resp.json()["items"]
    assert len(items) == 1
    assert items[0]["question_number"] == 88
    assert items[0]["mistake_tags"] == ["relearn_needed"]

    # Cross-student blocked
    token_b, _ = create_session(db_session, other_student)
    client.cookies.set(SESSION_COOKIE_NAME, token_b)
    assert client.get(f"/student/exam-analysis/historical_exam_result/{hist.id}").status_code == 403

    # Verify static JS and HTML contain no unsafe innerHTML or | safe
    js_src = Path("app/static/js/exam_analysis.js").read_text(encoding="utf-8")
    tpl_src = Path("app/templates/student/exam_analysis/workshop.html").read_text(encoding="utf-8")
    assert ".innerHTML" not in js_src
    assert ".innerHTML" not in tpl_src
    assert "| safe" not in tpl_src and "|safe" not in tpl_src


def test_entry_links_render_on_student_exam_pages(client: TestClient, db_session: Session):
    _, _, student_a, _, _, attempt = _create_completed_practice_attempt(db_session)

    hist = HistoricalExamResult(
        student_id=student_a.id,
        exam_name="سنجش دی",
        exam_date=date(2026, 1, 10),
        grade="12",
    )
    db_session.add(hist)
    db_session.commit()

    token_a, _ = create_session(db_session, student_a)
    client.cookies.set(SESSION_COOKIE_NAME, token_a)

    practice_list = client.get("/student/practice-exams")
    assert practice_list.status_code == 200
    assert f"/student/exam-analysis/practice_attempt/{attempt.id}" in practice_list.text

    practice_results = client.get(f"/student/practice-exams/attempts/{attempt.id}/results")
    assert practice_results.status_code == 200
    assert f"/student/exam-analysis/practice_attempt/{attempt.id}" in practice_results.text

    exams_list = client.get("/student/exams")
    assert exams_list.status_code == 200
    assert f"/student/exam-analysis/practice_attempt/{attempt.id}" in exams_list.text

    hist_list = client.get("/student/historical-exams")
    assert hist_list.status_code == 200
    assert f"/student/exam-analysis/historical_exam_result/{hist.id}" in hist_list.text


def test_exam_analysis_switches_cleanly_between_english_and_persian(client: TestClient, db_session: Session):
    en_catalog = json.loads(Path("app/locales/en.json").read_text(encoding="utf-8"))
    fa_catalog = json.loads(Path("app/locales/fa.json").read_text(encoding="utf-8"))
    assert set(en_catalog.keys()) == set(fa_catalog.keys())

    tpl_text = Path("app/templates/student/exam_analysis/workshop.html").read_text(encoding="utf-8")
    for m in re.finditer(r"_\(\s*(['\"])(.*?)\1", tpl_text):
        key = m.group(2)
        assert key in en_catalog, f"Missing EN key: {key}"
        assert key in fa_catalog, f"Missing FA key: {key}"

    student = create_student(
        db_session,
        username=f"i18n_stu_{uuid.uuid4().hex[:6]}",
        full_name="Bilingual Student",
        password="Password123!",
        grade="12",
    )
    hist = HistoricalExamResult(
        student_id=student.id,
        exam_name="Mock Exam 1",
        exam_date=date(2026, 5, 10),
        grade="12",
    )
    db_session.add(hist)
    db_session.flush()
    db_session.add(
        HistoricalExamSubjectResult(
            historical_exam_result_id=hist.id,
            subject_name="Physics",
            percentage=72.0,
        )
    )
    db_session.commit()

    token, sess = create_session(db_session, student)
    client.cookies.set(SESSION_COOKIE_NAME, token)

    # 1. English mode
    client.cookies.set(LOCALE_COOKIE_NAME, "en")
    resp_en = client.get(f"/student/exam-analysis/historical_exam_result/{hist.id}")
    assert resp_en.status_code == 200
    assert 'lang="en" dir="ltr"' in resp_en.text
    assert "Log Wrong or Unanswered Question Numbers" in resp_en.text
    assert "My Analysis Report" in resp_en.text
    assert "Save Analysis" in resp_en.text
    # Ensure NO Persian characters leaked in Exam Analysis workshop root, summary modal, workspace JSON, or js_ea_* client keys
    ea_root_match = re.search(r'(<div id="exam-analysis-root".*?)<footer', resp_en.text, re.DOTALL)
    assert ea_root_match is not None
    assert re.search(r"[\u0600-\u06FF]", ea_root_match.group(1)) is None

    client_i18n_match = re.search(
        r'<script[^>]*id="valhalla-i18n-data"[^>]*>(.*?)</script>',
        resp_en.text,
        re.DOTALL,
    )
    assert client_i18n_match is not None
    client_i18n = json.loads(client_i18n_match.group(1))
    assert client_i18n["js_ea_filter_wrong"] == "Wrong"
    assert client_i18n["js_ea_mark_mastered"] == "Mark Mastered ✓"
    for k, v in client_i18n.items():
        if k.startswith(("js_ea_", "ea_")):
            assert re.search(r"[\u0600-\u06FF]", v) is None, f"Persian char in EN client key {k}: {v}"

    ws_en = _extract_embedded_workspace(resp_en.text)
    assert ws_en["locale"] == "en"
    assert ws_en["mistake_tags"][0]["label"] == "Calculation Mistake"
    assert ws_en["exam_meta"]["back_label"] == "Back to Historical Exams"

    # Validation errors must also return in English when locale is en
    bad_add_en = client.post(
        f"/student/exam-analysis/historical_exam_result/{hist.id}/questions/add",
        headers={"X-CSRF-Token": sess.csrf_token},
        json={"question_numbers": "", "question_status": "wrong"},
    )
    assert bad_add_en.status_code == 400
    assert bad_add_en.json()["detail"] == "Please enter at least one valid question number."

    # 2. Persian mode
    client.cookies.set(LOCALE_COOKIE_NAME, "fa")
    resp_fa = client.get(f"/student/exam-analysis/historical_exam_result/{hist.id}")
    assert resp_fa.status_code == 200
    assert 'lang="fa" dir="rtl"' in resp_fa.text
    assert "ثبت شماره سؤالات غلط یا نزده" in resp_fa.text
    assert "کارنامه تحلیل من" in resp_fa.text

    ws_fa = _extract_embedded_workspace(resp_fa.text)
    assert ws_fa["locale"] == "fa"
    assert ws_fa["mistake_tags"][0]["label"] == "بی‌دقتی محاسباتی"
    assert ws_fa["exam_meta"]["back_label"] == "بازگشت به سوابق آزمون"



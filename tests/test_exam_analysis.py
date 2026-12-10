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
    assert "selected_choice" not in workspace["items"][0]
    assert "correct_choice" not in workspace["items"][0]
    assert workspace["items"][1]["status"] == "unanswered"
    assert "selected_choice" not in workspace["items"][1]
    assert "correct_choice" not in workspace["items"][1]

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
        taraz=120,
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
        taraz=450,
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


def _build_synthetic_rtl_answer_sheet_png() -> bytes:
    """
    Create a crisp 2-column RTL answer-sheet PNG image (BGR):
      Column 1 (right side): Q1 (filled OK), Q2 (red X = wrong), Q3 (hollow circle + blank = unanswered), Q4 (filled OK)
      Column 2 (left side):  Q5 (red circle = wrong), Q6 (filled OK), Q7 (unanswered empty bubbles), Q8 (filled OK)
    """
    import cv2
    import numpy as np

    canvas = np.full((520, 960, 3), 255, dtype=np.uint8)
    # Two RTL columns: Col 1 on right (x around 620..880), Col 2 on left (x around 120..380)
    cols_config = [
        # Right column: Q1..Q4
        {"opts_right_x": 800, "rows": ["ok_2", "wrong_red_x", "unans_circle", "ok_4"]},
        # Left column: Q5..Q8
        {"opts_right_x": 320, "rows": ["wrong_red_circle", "ok_3", "unans_blank", "ok_1"]},
    ]
    y_positions = [90, 190, 290, 390]
    bubble_w, bubble_h = 34, 24
    bubble_step = 54

    for col in cols_config:
        opts_right_x = col["opts_right_x"]
        num_x = opts_right_x + 48
        for row_idx, mode in enumerate(col["rows"]):
            y = y_positions[row_idx]
            # Draw right-aligned question number stub
            cv2.putText(
                canvas,
                str(row_idx + 1),
                (num_x, y + 18),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.7,
                (30, 30, 30),
                2,
            )
            # Draw 4 RTL options (Option 1 rightmost -> Option 4 leftmost)
            for opt_num in range(1, 5):
                bx = opts_right_x - (opt_num - 1) * bubble_step - bubble_w
                by = y
                cv2.rectangle(canvas, (bx, by), (bx + bubble_w, by + bubble_h), (40, 40, 40), 2)
                if mode == f"ok_{opt_num}" or (mode.startswith("wrong_") and opt_num == 1):
                    cv2.rectangle(canvas, (bx + 4, by + 4), (bx + bubble_w - 4, by + bubble_h - 4), (25, 25, 25), -1)

            if mode == "wrong_red_x":
                # Red cross over the row number / option area (BGR = (0, 0, 220))
                cv2.line(canvas, (num_x - 8, y - 4), (num_x + 28, y + bubble_h + 4), (0, 0, 220), 4)
                cv2.line(canvas, (num_x + 28, y - 4), (num_x - 8, y + bubble_h + 4), (0, 0, 220), 4)
            elif mode == "wrong_red_circle":
                # Red highlight circle over first option bubble
                cv2.circle(canvas, (opts_right_x - 16, y + bubble_h // 2), 18, (0, 0, 230), 3)
            elif mode == "unans_circle":
                # Hollow dark circle marker around question number
                cv2.circle(canvas, (num_x + 10, y + bubble_h // 2), 18, (25, 25, 25), 2)

    ok, encoded = cv2.imencode(".png", canvas)
    assert ok
    return encoded.tobytes()


def test_answer_sheet_image_parser_rtl_multicolumn_and_import_flow(client: TestClient, db_session: Session):
    from app.services.answer_sheet_parser import AnswerSheetParseError, parse_answer_sheet_image

    png_bytes = _build_synthetic_rtl_answer_sheet_png()
    parsed = parse_answer_sheet_image(png_bytes, filename="sheet.png", content_type="image/png", start_question_number=1)
    assert parsed["detected_columns"] == 2
    assert parsed["total_rows_scanned"] == 8
    assert parsed["wrong_questions"] == [2, 5]
    assert parsed["unanswered_questions"] == [3, 7]

    # Respects custom start_question_number offset
    parsed_offset = parse_answer_sheet_image(png_bytes, filename="sheet.png", content_type="image/png", start_question_number=21)
    assert parsed_offset["wrong_questions"] == [22, 25]
    assert parsed_offset["unanswered_questions"] == [23, 27]

    # Invalid file signature / unsupported extension rejected cleanly
    with pytest.raises(AnswerSheetParseError):
        parse_answer_sheet_image(b"not a png", filename="sheet.png", content_type="image/png")
    with pytest.raises(AnswerSheetParseError):
        parse_answer_sheet_image(png_bytes, filename="sheet.pdf", content_type="application/pdf")

    # Setup external exam result & ownership test via HTTP route
    sub_phys = create_subject(db_session, name="فیزیک", grades=["12"])
    track = create_track(db_session, name="ریاضی فیزیک", subject_ids=[sub_phys.id])
    student_a = create_student(
        db_session,
        username=f"ocr_a_{uuid.uuid4().hex[:6]}",
        full_name="Student OCR",
        password="Password123!",
        grade="12",
    )
    student_a = assign_student_track(db_session, student_a.id, track.id)
    student_b = create_student(
        db_session,
        username=f"ocr_b_{uuid.uuid4().hex[:6]}",
        full_name="Other Student",
        password="Password123!",
        grade="12",
    )
    student_b = assign_student_track(db_session, student_b.id, track.id)

    exam = Exam(title="ماز مرحله ۲", description="آزمون بیرونی")
    db_session.add(exam)
    db_session.flush()
    esess = ExamSession(exam_id=exam.id, title="آذر", date=date(2026, 12, 1))
    db_session.add(esess)
    db_session.flush()
    res = StudentExamResult(student_id=student_a.id, exam_session_id=esess.id)
    db_session.add(res)
    db_session.commit()

    # Cross-student IDOR blocked
    token_b, sess_b = create_session(db_session, student_b)
    client.cookies.set(SESSION_COOKIE_NAME, token_b)
    idor_resp = client.post(
        f"/student/exam-analysis/exam_result/{res.id}/parse-answer-sheet",
        headers={"X-CSRF-Token": sess_b.csrf_token},
        files={"image": ("sheet.png", png_bytes, "image/png")},
        data={"start_question_number": "1"},
    )
    assert idor_resp.status_code == 403

    # Owner parses answer sheet (review-before-save: DB remains empty until confirmed)
    token_a, sess_a = create_session(db_session, student_a)
    client.cookies.set(SESSION_COOKIE_NAME, token_a)
    parse_resp = client.post(
        f"/student/exam-analysis/exam_result/{res.id}/parse-answer-sheet",
        headers={"X-CSRF-Token": sess_a.csrf_token},
        files={"image": ("sheet.png", png_bytes, "image/png")},
        data={"start_question_number": "1"},
    )
    assert parse_resp.status_code == 200
    pdata = parse_resp.json()
    assert pdata["wrong_questions"] == [2, 5]
    assert pdata["unanswered_questions"] == [3, 7]
    assert (
        db_session.query(ExamQuestionAnalysis)
        .filter(ExamQuestionAnalysis.exam_result_id == res.id)
        .count()
        == 0
    )

    # User reviews/edits (adds Q9 to wrong) and confirms import
    imp_resp = client.post(
        f"/student/exam-analysis/exam_result/{res.id}/questions/import",
        headers={"X-CSRF-Token": sess_a.csrf_token},
        json={
            "subject_id": str(sub_phys.id),
            "wrong_numbers": "2, 5, 9",
            "unanswered_numbers": "3, 7",
        },
    )
    assert imp_resp.status_code == 200
    imp_data = imp_resp.json()
    assert imp_data["created"] == 5
    status_by_qnum = {it["question_number"]: it["status"] for it in imp_data["items"]}
    assert status_by_qnum == {2: "wrong", 3: "unanswered", 5: "wrong", 7: "unanswered", 9: "wrong"}

    # Assign mistake category & note to imported question #2
    q2 = next(it for it in imp_data["items"] if it["question_number"] == 2)
    save_q2 = client.post(
        f"/student/exam-analysis/exam_result/{res.id}/questions/save",
        headers={"X-CSRF-Token": sess_a.csrf_token},
        json={
            "analysis_id": q2["id"],
            "question_number": 2,
            "mistake_tags": ["careless"],
            "note": "واحد نیرو را تبدیل نکردم",
            "is_mastered": False,
        },
    )
    assert save_q2.status_code == 200
    assert save_q2.json()["item"]["mistake_tags"] == ["careless"]
    assert save_q2.json()["item"]["note"] == "واحد نیرو را تبدیل نکردم"


def test_portal_colored_multicolumn_decade_cards_parser():
    """Verify multi-column portal UI sheets (green correct, red wrong + X, hollow circle unanswered, 10+8 cards)."""
    import cv2
    import numpy as np
    from app.services.answer_sheet_parser import parse_answer_sheet_image

    canvas = np.full((885, 1024, 3), 252, dtype=np.uint8)
    col_x_starts = [20, 275, 528, 783]
    # Exact card structure: 4 columns left-to-right with [10+8, 10+8, 10+8, 10] rows
    expected_wrong = {5, 16, 38, 42, 65}
    expected_unans = {4, 6, 8, 11, 12, 14, 15, 18, 26, 27, 28, 29, 30, 41, 63, 68}

    cards_meta = [
        (0, 1, 10, 22),
        (0, 11, 8, 514),
        (1, 21, 10, 22),
        (1, 31, 8, 514),
        (2, 41, 10, 22),
        (2, 51, 8, 514),
        (3, 61, 10, 22),
    ]
    for col_i, q_start, count, top_y in cards_meta:
        cx = col_x_starts[col_i]
        for r in range(count):
            q = q_start + r
            y = top_y + r * 46
            # Left digit stub
            cv2.putText(canvas, str(q), (cx + 2, y + 17), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (40, 40, 40), 1)
            # 4 faint rounded option pills (BGR ~ 225)
            for opt in range(4):
                px1 = cx + 34 + opt * 38
                cv2.rectangle(canvas, (px1, y), (px1 + 32, y + 22), (225, 225, 225), 1)
            if q in expected_wrong:
                # Red filled option + red circle status icon (BGR green-low, red-high)
                cv2.rectangle(canvas, (cx + 72, y), (cx + 104, y + 22), (30, 30, 235), -1)
                cv2.circle(canvas, (cx + 200, y + 11), 9, (180, 180, 245), -1)
                cv2.line(canvas, (cx + 196, y + 7), (cx + 204, y + 15), (30, 30, 220), 2)
                cv2.line(canvas, (cx + 204, y + 7), (cx + 196, y + 15), (30, 30, 220), 2)
            elif q in expected_unans:
                # Hollow faint right circle + thin green outline on 1 pill (no solid fill)
                cv2.rectangle(canvas, (cx + 110, y), (cx + 142, y + 22), (80, 180, 70), 1)
                cv2.circle(canvas, (cx + 200, y + 11), 9, (205, 205, 205), 1)
            else:
                # Solid green filled pill + green status badge
                cv2.rectangle(canvas, (cx + 72, y), (cx + 104, y + 22), (70, 175, 45), -1)
                cv2.circle(canvas, (cx + 200, y + 11), 9, (195, 235, 190), -1)

    ok, encoded = cv2.imencode(".png", canvas)
    assert ok
    res = parse_answer_sheet_image(encoded.tobytes(), filename="portal.png", content_type="image/png")
    assert res["detected_columns"] == 4
    assert res["total_rows_scanned"] == 64
    assert res["wrong_questions"] == sorted(expected_wrong)
    assert res["unanswered_questions"] == sorted(expected_unans)

    # Also verify upscaled compact 577px-wide PNG with green checkmark strokes inside unanswered pills
    small_canvas = cv2.resize(canvas, (577, 500), interpolation=cv2.INTER_AREA)
    ok_small, encoded_small = cv2.imencode(".png", small_canvas)
    assert ok_small
    res_small = parse_answer_sheet_image(encoded_small.tobytes(), filename="portal_small.png", content_type="image/png")
    assert res_small["wrong_questions"] == sorted(expected_wrong)
    assert res_small["unanswered_questions"] == sorted(expected_unans)


def test_mistake_reason_chip_delegation_and_serialized_save():
    js_src = Path("app/static/js/exam_analysis.js").read_text(encoding="utf-8")

    # Single delegated listener on #mistake-tags-container using data-tag-id + closest()
    assert 'tagsContainer.addEventListener("click"' in js_src
    assert 'closest("button[data-tag-id]")' in js_src
    assert 'setAttribute("data-tag-id", tag.id)' in js_src
    assert 'setAttribute("aria-pressed"' in js_src
    # In-place update avoids destroying the clicked button mid-event
    assert "canUpdateInPlace" in js_src
    # Per-item save serialization prevents stale response overwriting rapid clicks
    assert "item._saveSeq" in js_src
    assert "item._saving" in js_src
    assert "item._pendingSave" in js_src
    assert "if (wasActive && state.activeKey === prevKey)" in js_src




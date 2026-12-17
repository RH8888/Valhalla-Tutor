from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.i18n import LOCALE_COOKIE_NAME
from app.core.timezone import now_utc
from app.models.billing import InvoiceStatus, PaymentMethod
from app.models.exam import HistoricalExamResult
from app.models.plan import PlanStatus, StudyPlan
from app.models.user import User
from app.services.auth_service import create_session
from app.services.billing_service import issue_invoice_for_student
from app.services.user_service import create_student


@pytest.fixture(autouse=True)
def english_responses(client):
    client.cookies.set(LOCALE_COOKIE_NAME, "en")


def test_unauthenticated_tutor_access_rejected(client: TestClient):
    response = client.get("/tutor/students")
    assert response.status_code == 401
    assert "Not authenticated" in response.json()["detail"]


def test_student_private_records_exports_reports_and_receipts(
    client, db_session, student_user, student_session, tutor_user, tutor_session, tmp_path, monkeypatch,
):
    monkeypatch.setattr("app.core.config.settings.UPLOAD_DIR", str(tmp_path))
    other_student = create_student(
        db_session, username="second_private_student", full_name="Second Synthetic Student",
        password="SyntheticPass#123",
    )
    other_token, other_session = create_session(db_session, other_student)
    today = date.today()
    plan = StudyPlan(
        student_id=student_user.id, tutor_id=tutor_user.id, title="Private Study Plan",
        start_date=today, end_date=today + timedelta(days=13), status=PlanStatus.PUBLISHED,
    )
    report_bytes = b"%PDF-1.4 synthetic academic report"
    (tmp_path / "report.pdf").write_bytes(report_bytes)
    report = HistoricalExamResult(
        student_id=student_user.id, exam_name="Private Academic Report", exam_date=today,
        report_card_file_path="report.pdf", report_card_file_name="report.pdf",
    )
    db_session.add_all([plan, report])
    db_session.commit()
    invoice = issue_invoice_for_student(
        db_session, student_id=student_user.id, title="Private Invoice", base_amount=500000,
    )
    invoice.status = InvoiceStatus.PAID.value
    invoice.payment_method = PaymentMethod.ZIBAL.value
    invoice.zibal_ref_number = "742984146"
    invoice.paid_at = now_utc()
    db_session.commit()

    plan_path = f"/student/plans/{plan.id}"
    report_path = f"/student/historical-exams/{report.id}/download-report-card"
    client.cookies.set(SESSION_COOKIE_NAME, student_session[0])
    assert "Private Study Plan" in client.get(f"{plan_path}/export?format=pdf").text
    assert client.get(report_path).content == report_bytes
    assert "742984146" in client.get("/student/billing").text

    client.cookies.set(SESSION_COOKIE_NAME, other_token)
    assert client.get("/student/profile", params={"student_id": str(student_user.id)}).json()["id"] == str(other_student.id)
    assert client.get(plan_path).status_code == 404
    assert client.get(f"{plan_path}/export?format=pdf").status_code == 404
    assert client.get(report_path).status_code == 403
    assert "Private Academic Report" not in client.get("/student/historical-exams").text
    billing = client.get("/student/billing")
    assert billing.status_code == 200
    assert "Private Invoice" not in billing.text and "742984146" not in billing.text
    student_path = f"/tutor/students/{student_user.id}"
    assert client.get(student_path).status_code == 403
    assert client.post(
        f"{student_path}/reset-password",
        data={"csrf_token": other_session.csrf_token, "new_password": "UnauthorizedPass#123"},
        follow_redirects=False,
    ).status_code == 403

    client.cookies.set(SESSION_COOKIE_NAME, tutor_session[0])
    assert client.get(student_path).status_code == 200


def test_student_cannot_access_tutor_routes(client: TestClient, student_session):
    raw_token, _ = student_session
    client.cookies.set(SESSION_COOKIE_NAME, raw_token)

    response = client.get("/tutor/students")
    assert response.status_code == 403
    assert "Tutor privileges required" in response.json()["detail"]


def test_tutor_can_access_tutor_routes(client: TestClient, tutor_session):
    raw_token, _ = tutor_session
    client.cookies.set(SESSION_COOKIE_NAME, raw_token)

    response = client.get("/tutor/students")
    assert response.status_code == 200
    assert "Student Directory" in response.text


def test_student_can_access_student_routes(client: TestClient, student_session, student_user: User):
    raw_token, _ = student_session
    client.cookies.set(SESSION_COOKIE_NAME, raw_token)

    response = client.get("/student/profile")
    assert response.status_code == 200
    data = response.json()
    assert data["id"] == str(student_user.id)
    assert data["username"] == student_user.username
    assert data["role"] == "STUDENT"


def test_tutor_cannot_access_student_only_routes(client: TestClient, tutor_session):
    raw_token, _ = tutor_session
    client.cookies.set(SESSION_COOKIE_NAME, raw_token)

    response = client.get("/student/profile")
    assert response.status_code == 403
    assert "Student privileges required" in response.json()["detail"]


def test_expired_session_rejected(client: TestClient, db_session: Session, tutor_session):
    raw_token, session_rec = tutor_session
    client.cookies.set(SESSION_COOKIE_NAME, raw_token)

    # Expire the session
    session_rec.expires_at = now_utc() - timedelta(minutes=5)
    db_session.commit()

    response = client.get("/tutor/students")
    assert response.status_code == 401
    assert "Inactive or invalid session" in response.json()["detail"]


def test_revoked_session_rejected(client: TestClient, db_session: Session, tutor_session):
    raw_token, session_rec = tutor_session
    client.cookies.set(SESSION_COOKIE_NAME, raw_token)

    session_rec.is_revoked = True
    db_session.commit()

    response = client.get("/tutor/students")
    assert response.status_code == 401
    assert "Inactive or invalid session" in response.json()["detail"]


def test_private_practice_results_and_solution_release(client, db_session, student_user, tmp_path, monkeypatch):
    monkeypatch.setattr("app.core.config.settings.UPLOAD_DIR", str(tmp_path))
    from app.services.academic_service import assign_student_track, create_subject, create_track
    from app.services.practice_exam_service import (
        add_practice_exam_booklet, configure_practice_exam_questions, create_practice_exam,
        start_practice_attempt, submit_booklet_answers,
    )

    owner = student_user
    owner.grade = "12"
    other = create_student(
        db_session, username="second_exam_student", full_name="Second Exam Student",
        password="SyntheticPass#123", grade="12",
    )
    subject = create_subject(db_session, name="Synthetic Subject", grades=["12"])
    track = create_track(db_session, name="Synthetic Track", subject_ids=[subject.id])
    assign_student_track(db_session, owner.id, track.id)
    assign_student_track(db_session, other.id, track.id)
    exam = create_practice_exam(
        db_session, title="Synthetic Practice Exam", grade="12",
        academic_track_id=track.id, is_timed=False,
    )
    booklet = add_practice_exam_booklet(
        db_session, practice_exam_id=exam.id, title="Synthetic Booklet",
        pdf_file_path="booklet.pdf", pdf_file_name="booklet.pdf", question_start=1, question_end=1,
    )
    configure_practice_exam_questions(
        db_session, exam.id, [{"question_number": 1, "correct_choice": 2, "subject_id": subject.id}],
    )
    solution = b"%PDF-1.4 synthetic restricted answer key"
    (tmp_path / "answer-key.pdf").write_bytes(solution)
    exam.solution_pdf_path = "answer-key.pdf"
    exam.solution_pdf_name = "answer-key.pdf"
    db_session.commit()
    token_owner, session_owner = create_session(db_session, owner)
    token_other, _ = create_session(db_session, other)
    attempt = start_practice_attempt(db_session, owner, exam.id, session_id=session_owner.id)
    prefix = f"/student/practice-exams/attempts/{attempt.id}"
    client.cookies.set(SESSION_COOKIE_NAME, token_owner)
    assert client.get(f"{prefix}/solution-pdf").status_code == 403
    submit_booklet_answers(db_session, owner, attempt.id, booklet.id, {1: 2}, advance_to_next=True)
    assert client.get(f"{prefix}/solution-pdf").status_code == 403

    client.cookies.set(SESSION_COOKIE_NAME, token_other)
    assert client.get(f"{prefix}/results").status_code == 403
    assert client.get(f"{prefix}/solution-pdf").status_code == 403
    db_session.refresh(attempt)
    assert attempt.result_viewed_at is None

    client.cookies.set(SESSION_COOKIE_NAME, token_owner)
    assert client.get(f"{prefix}/results").status_code == 200
    assert client.get(f"{prefix}/solution-pdf").content == solution
    client.cookies.set(SESSION_COOKIE_NAME, token_other)
    assert client.get(f"{prefix}/solution-pdf").status_code == 403

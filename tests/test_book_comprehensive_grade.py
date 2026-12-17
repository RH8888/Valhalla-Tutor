from datetime import date
from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.i18n import translate
from app.models.plan import TaskType
from app.models.user import User
from app.services.academic_service import create_subject
from app.services.auth_service import create_session
from app.services.plan_service import create_assignment, create_study_plan
from app.services.resource_service import (
    COMPREHENSIVE_BOOK_GRADE,
    create_book,
    create_book_chapter,
    sort_resources_for_student_grade,
    update_book,
)
from app.services.user_service import create_student


def test_comprehensive_book_creation_update_and_sorting_acts_like_grade_10(db_session: Session):
    sub_all = create_subject(db_session, "ریاضی جامع تست", grades=["10", "11", "12"])
    sub_11_12 = create_subject(db_session, "گسسته جامع تست", grades=["11", "12"])

    b_jame = create_book(db_session, subject_id=sub_all.id, title="میکرو جامع", grade="جامع")
    assert b_jame.grade == COMPREHENSIVE_BOOK_GRADE

    b_jame_en = create_book(db_session, subject_id=sub_11_12.id, title="گسسته جامع", grade="Comprehensive")
    assert b_jame_en.grade == COMPREHENSIVE_BOOK_GRADE

    b_edit = create_book(db_session, subject_id=sub_all.id, title="کتاب تغییر", grade="10")
    updated = update_book(db_session, book_id=b_edit.id, title="کتاب تغییر", grade="جامع")
    assert updated.grade == COMPREHENSIVE_BOOK_GRADE

    # Sorting treats جامع with grade_order=10 (acts like 10th grade)
    items = [
        SimpleNamespace(id="12", grade="12"),
        SimpleNamespace(id="11", grade="11"),
        SimpleNamespace(id="jame", grade="جامع"),
        SimpleNamespace(id="10", grade="10"),
    ]
    assert [x.id for x in sort_resources_for_student_grade(items, "10")] == ["10", "jame", "11", "12"]
    assert [x.id for x in sort_resources_for_student_grade(items, "12")][:3] == ["12", "jame", "10"]
    assert [x.id for x in sort_resources_for_student_grade(items, "11")][-1] == "12"


def test_comprehensive_book_assignable_to_10_11_12_and_renders_label_only(
    client: TestClient, db_session: Session, tutor_user: User
):
    sub = create_subject(db_session, "شیمی جامع تست", grades=["10", "11", "12"])
    b10 = create_book(db_session, subject_id=sub.id, title="شیمی دهم", grade="10")
    b11 = create_book(db_session, subject_id=sub.id, title="شیمی یازدهم", grade="11")
    b_jame = create_book(db_session, subject_id=sub.id, title="شیمی جامع خیلی سبز", grade="جامع")
    ch_jame = create_book_chapter(db_session, book_id=b_jame.id, title="فصل اول", test_count=50)

    tutor_token, _ = create_session(db_session, tutor_user)

    plans = {}
    for g in ("10", "11", "12"):
        st = create_student(
            db_session,
            username=f"st_jame_{g}",
            password="Password123!",
            full_name=f"دانش‌آموز {g}",
            grade=g,
        )
        plan = create_study_plan(db_session, st.id, tutor_user.id, date.today(), title=f"Plan {g}")
        plans[g] = (st, plan)

        task = create_assignment(
            db_session,
            plan_id=plan.id,
            scheduled_date=date.today(),
            subject_id=sub.id,
            task_type=TaskType.TEST,
            recommended_duration_minutes=45,
            book_id=b_jame.id,
            book_chapter_id=ch_jame.id,
            test_count=20,
        )
        assert task.book_id == b_jame.id

    # Translation helper emits "جامع" (not "پایه جامع") in fa and "Comprehensive" in en
    assert translate("grade_n", locale="fa", grade="جامع") == "جامع"
    assert translate("Grade {g}", locale="fa", g="جامع") == "جامع"
    assert translate("grade_n", locale="en", grade="جامع") == "Comprehensive"
    assert translate("Grade {g}", locale="en", g="جامع") == "Comprehensive"

    # Tutor views: create page has جامع option; list, detail, and plan resource dropdown show جامع without پایه جامع
    client.cookies.set(SESSION_COOKIE_NAME, tutor_token)
    client.cookies.set("valhalla_locale", "fa")

    resp_create = client.get("/tutor/books/create")
    assert resp_create.status_code == 200
    assert 'value="جامع"' in resp_create.text
    assert 'value="Konkur"' not in resp_create.text

    resp_list = client.get("/tutor/books")
    assert resp_list.status_code == 200
    assert "شیمی جامع خیلی سبز" in resp_list.text
    assert "پایه جامع" not in resp_list.text

    resp_detail = client.get(f"/tutor/books/{b_jame.id}")
    assert resp_detail.status_code == 200
    assert 'value="جامع"' in resp_detail.text
    assert "پایه جامع" not in resp_detail.text

    # Planner resources endpoint for 12th grade student includes جامع book labeled cleanly
    _, plan_12 = plans["12"]
    resp_res = client.get(f"/tutor/plans/{plan_12.id}/options/resources/{sub.id}")
    assert resp_res.status_code == 200
    assert "شیمی جامع خیلی سبز (جامع)" in resp_res.text
    assert "پایه جامع" not in resp_res.text

    # Student curriculum view for grade 11 shows جامع book cleanly
    from app.services.academic_service import customize_student_subjects

    st_11, _ = plans["11"]
    customize_student_subjects(db_session, st_11.id, [sub.id])
    st_11_token, _ = create_session(db_session, st_11)
    client.cookies.set(SESSION_COOKIE_NAME, st_11_token)
    resp_curr = client.get("/student/curriculum")
    assert resp_curr.status_code == 200
    assert "شیمی جامع خیلی سبز" in resp_curr.text
    assert "پایه جامع" not in resp_curr.text

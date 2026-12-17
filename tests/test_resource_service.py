import pytest
from sqlalchemy.orm import Session

from app.services.academic_service import create_subject, delete_subject, SubjectInUseError
from app.services.resource_service import (
    BookNotFoundError,
    BookChapterNotFoundError,
    create_book,
    create_book_chapter,
    update_book,
    update_book_chapter,
    delete_book,
    delete_book_chapter,
    get_book_by_id,
    get_book_chapter_by_id,
    list_books,
)


def test_book_and_chapters_flow(db_session: Session):
    subject = create_subject(db_session, "شیمی")

    # 1. Create book
    b1 = create_book(
        db_session,
        subject_id=subject.id,
        title="شیمی دوازدهم خیلی سبز",
        grade="دوازدهم",
        description="تست و درسنامه",
    )
    assert b1.id is not None
    assert len(list_books(db_session, subject_id=subject.id)) == 1

    # 2. Add chapters with test counts
    ch1 = create_book_chapter(
        db_session,
        book_id=b1.id,
        title="مولکول‌ها در خدمت تندرستی",
        test_count=240,
        display_order=1,
    )
    ch2 = create_book_chapter(
        db_session,
        book_id=b1.id,
        title="آسایش و رفاه در سایه شیمی",
        test_count=310,
        display_order=2,
    )
    assert ch1.test_count == 240
    assert ch2.test_count == 310

    # 3. Negative test count rejected
    with pytest.raises(ValueError, match="cannot be negative"):
        create_book_chapter(db_session, book_id=b1.id, title="شیمی برتر", test_count=-10)

    # 4. Update book chapter
    updated = update_book_chapter(db_session, ch1.id, title="فصل ۱ شیمی ۱۲", test_count=260)
    assert updated.title == "فصل ۱ شیمی ۱۲"
    assert updated.test_count == 260

    # 5. Delete chapter
    delete_book_chapter(db_session, ch2.id)
    assert get_book_chapter_by_id(db_session, ch2.id) is None

    # 6. Delete book cascades to chapters
    delete_book(db_session, b1.id)
    assert get_book_by_id(db_session, b1.id) is None
    assert get_book_chapter_by_id(db_session, ch1.id) is None


def test_subject_referenced_by_resource_prevents_deletion(db_session: Session):
    subject = create_subject(db_session, "هندسه")
    book = create_book(db_session, subject_id=subject.id, title="هندسه گاج", grade="دهم")

    # Subject deletion should fail because book references it
    with pytest.raises(SubjectInUseError):
        delete_subject(db_session, subject.id)

    # Remove book, now deletion succeeds
    delete_book(db_session, book.id)
    delete_subject(db_session, subject.id)
    assert db_session.query(type(subject)).filter_by(id=subject.id).first() is None


def test_book_and_course_academic_track_filtering_and_routes(db_session: Session, tutor_user):
    import uuid
    from datetime import date
    from starlette.requests import Request
    from app.routers.student import get_student_curriculum
    from app.routers.tutor_books import get_books_dashboard, post_create_book, post_edit_book
    from app.routers.tutor_plans import get_resources_for_subject
    from app.services.academic_service import assign_student_track, create_track, set_track_subjects
    from app.services.auth_service import create_session
    from app.services.plan_service import create_study_plan
    from app.services.resource_service import update_book
    from app.services.user_service import create_student

    def _make_request(path: str = "/", locale: str = "en") -> Request:
        return Request(
            {
                "type": "http",
                "method": "GET",
                "path": path,
                "raw_path": path.encode(),
                "query_string": b"",
                "headers": [(b"cookie", f"valhalla_locale={locale}".encode())],
                "scheme": "http",
                "server": ("testserver", 80),
            }
        )

    sub_math = create_subject(db_session, "حسابان مشترک", grades=["11", "12"])
    sub_phys = create_subject(db_session, "فیزیک مشترک", grades=["11", "12"])
    track_riazi = create_track(db_session, "ریاضی تست")
    track_tajrobi = create_track(db_session, "تجربی تست")
    set_track_subjects(db_session, track_riazi.id, [sub_math.id, sub_phys.id])
    set_track_subjects(db_session, track_tajrobi.id, [sub_math.id, sub_phys.id])

    # Invalid track ID raises ValueError
    bad_track_id = uuid.uuid4()
    with pytest.raises(ValueError):
        create_book(
            db_session,
            subject_id=sub_math.id,
            title="کتاب نامعتبر",
            grade="12",
            academic_track_id=bad_track_id,
        )

    # Create track-specific and shared books via services
    b_riazi = create_book(
        db_session,
        subject_id=sub_math.id,
        title="کتاب اختصاصی ریاضی",
        grade="12",
        academic_track_id=track_riazi.id,
    )
    b_tajrobi = create_book(
        db_session,
        subject_id=sub_math.id,
        title="کتاب اختصاصی تجربی",
        grade="12",
        academic_track_id=track_tajrobi.id,
    )
    b_shared = create_book(
        db_session,
        subject_id=sub_math.id,
        title="کتاب مشترک همه رشته‌ها",
        grade="12",
        academic_track_id=None,
    )

    # Service-level filtering: include_untracked=True vs False
    riazi_books_with_shared = {b.title for b in list_books(db_session, track_id=track_riazi.id, include_untracked=True)}
    assert riazi_books_with_shared == {"کتاب اختصاصی ریاضی", "کتاب مشترک همه رشته‌ها"}

    riazi_books_strict = {b.title for b in list_books(db_session, track_id=track_riazi.id, include_untracked=False)}
    assert riazi_books_strict == {"کتاب اختصاصی ریاضی"}

    # Updating without academic_track_id preserves existing track; passing None clears it
    b_riazi = update_book(db_session, b_riazi.id, title=b_riazi.title, grade="12")
    assert b_riazi.academic_track_id == track_riazi.id

    b_shared = update_book(db_session, b_shared.id, title=b_shared.title, grade="12", academic_track_id=track_riazi.id)
    assert b_shared.academic_track_id == track_riazi.id
    b_shared = update_book(db_session, b_shared.id, title=b_shared.title, grade="12", academic_track_id=None)
    assert b_shared.academic_track_id is None

    # Tutor routes: post_create_book, post_edit_book ("" clears track), and dashboard track filtering
    req = _make_request("/tutor/books")
    post_create_book(
        request=req,
        subject_id=sub_math.id,
        title="کتاب فرم ریاضی",
        grade="12",
        academic_track_id=str(track_riazi.id),
        description=None,
        db=db_session,
    )
    created_book = next(b for b in list_books(db_session) if b.title == "کتاب فرم ریاضی")
    assert created_book.academic_track_id == track_riazi.id

    post_edit_book(
        book_id=created_book.id,
        title="کتاب فرم ریاضی ویرایش",
        grade="12",
        academic_track_id="",
        description=None,
        db=db_session,
    )
    db_session.refresh(created_book)
    assert created_book.academic_track_id is None

    post_edit_book(
        book_id=created_book.id,
        title="کتاب فرم ریاضی ویرایش",
        grade="12",
        academic_track_id=str(track_riazi.id),
        description=None,
        db=db_session,
    )

    _, tut_sess = create_session(db_session, tutor_user)
    books_dash_html = get_books_dashboard(
        request=req,
        track_id=track_riazi.id,
        db=db_session,
        current_user=tutor_user,
        current_session=tut_sess,
    ).body.decode("utf-8")
    assert "کتاب اختصاصی ریاضی" in books_dash_html
    assert "کتاب فرم ریاضی ویرایش" in books_dash_html
    assert "کتاب اختصاصی تجربی" not in books_dash_html
    assert "کتاب مشترک همه رشته‌ها" not in books_dash_html

    # Student curriculum isolation + study planner dropdown filtering
    student_riazi = create_student(
        db_session, username="st_track_riazi", full_name="دانش‌آموز ریاضی", password="Password123!", grade="12"
    )
    assign_student_track(db_session, student_riazi.id, track_riazi.id)
    db_session.refresh(student_riazi)

    _, st_sess = create_session(db_session, student_riazi)
    curriculum_html = get_student_curriculum(
        request=_make_request("/student/curriculum"),
        db=db_session,
        current_user=student_riazi,
        current_session=st_sess,
    ).body.decode("utf-8")
    assert "کتاب اختصاصی ریاضی" in curriculum_html
    assert "کتاب مشترک همه رشته‌ها" in curriculum_html
    assert "کتاب اختصاصی تجربی" not in curriculum_html

    plan = create_study_plan(
        db_session,
        student_id=student_riazi.id,
        tutor_id=tutor_user.id,
        start_date=date(2026, 5, 2),
        title="برنامه تست رشته",
    )
    math_dropdown_html = get_resources_for_subject(
        plan_id=plan.id,
        subject_id=sub_math.id,
        request=_make_request(f"/tutor/plans/{plan.id}/options/resources/{sub_math.id}"),
        db=db_session,
        current_user=tutor_user,
    ).body.decode("utf-8")
    assert "کتاب اختصاصی ریاضی" in math_dropdown_html
    assert "کتاب مشترک همه رشته‌ها" in math_dropdown_html
    assert "کتاب اختصاصی تجربی" not in math_dropdown_html


def test_cross_grade_books_courses_in_planner_and_curriculum_while_exams_remain_grade_limited(
    db_session: Session, tutor_user
):
    from datetime import date
    from starlette.requests import Request
    from app.models.plan import TaskType
    from app.routers.student import get_student_curriculum
    from app.routers.tutor_plans import get_resources_for_subject
    from app.services.academic_service import assign_student_track, create_track, set_track_subjects
    from app.services.auth_service import create_session
    from app.services.plan_service import create_assignment, create_study_plan
    from app.services.practice_exam_service import (
        PracticeExamValidationError,
        create_practice_exam,
        get_student_available_practice_exams,
        start_practice_attempt,
    )
    from app.services.user_service import create_student

    def _make_request(path: str, locale: str = "en") -> Request:
        return Request(
            {
                "type": "http",
                "method": "GET",
                "path": path,
                "raw_path": path.encode(),
                "query_string": b"",
                "headers": [(b"cookie", f"valhalla_locale={locale}".encode())],
                "scheme": "http",
                "server": ("testserver", 80),
            }
        )

    sub_phys = create_subject(db_session, "فیزیک جامع", grades=["10", "11", "12"])
    track_exp = create_track(db_session, "تجربی کنکور")
    set_track_subjects(db_session, track_exp.id, [sub_phys.id])

    st_12 = create_student(
        db_session,
        username="konkoor12",
        full_name="دانش‌آموز دوازدهم",
        password="Password123!",
        grade="12",
    )
    assign_student_track(db_session, st_12.id, track_exp.id)
    db_session.refresh(st_12)

    b10 = create_book(
        db_session, subject_id=sub_phys.id, title="نشر الگو فیزیک ۱۰", grade="10", academic_track_id=track_exp.id
    )
    b10_ch = create_book_chapter(db_session, b10.id, title="اندازه‌گیری", test_count=40)
    b12 = create_book(
        db_session, subject_id=sub_phys.id, title="نشر الگو فیزیک ۱۲", grade="12", academic_track_id=track_exp.id
    )
    create_book_chapter(db_session, b12.id, title="حرکت‌شناسی", test_count=50)

    # 1. Student curriculum displays Grade 10 and Grade 12 books
    _, st_sess = create_session(db_session, st_12)
    curriculum_html = get_student_curriculum(
        request=_make_request("/student/curriculum"),
        db=db_session,
        current_user=st_12,
        current_session=st_sess,
    ).body.decode("utf-8")
    assert "نشر الگو فیزیک ۱۰" in curriculum_html
    assert "نشر الگو فیزیک ۱۲" in curriculum_html

    # 2. Study planner resource dropdown shows all grades (with Grade 12 sorted first) and shows grade labels
    plan = create_study_plan(
        db_session,
        student_id=st_12.id,
        tutor_id=tutor_user.id,
        start_date=date(2026, 5, 2),
        title="برنامه جمع‌بندی پایه و دوازدهم",
    )
    dropdown_html = get_resources_for_subject(
        plan_id=plan.id,
        subject_id=sub_phys.id,
        request=_make_request(f"/tutor/plans/{plan.id}/options/resources/{sub_phys.id}"),
        db=db_session,
        current_user=tutor_user,
    ).body.decode("utf-8")
    assert "نشر الگو فیزیک ۱۰ (Grade 10)" in dropdown_html
    assert "نشر الگو فیزیک ۱۲ (Grade 12)" in dropdown_html
    assert dropdown_html.index("نشر الگو فیزیک ۱۲") < dropdown_html.index("نشر الگو فیزیک ۱۰")

    # 3. Tutor can attach Grade 10 book & video assignment to Grade 12 student's plan
    t_assign = create_assignment(
        db_session,
        plan_id=plan.id,
        scheduled_date=date(2026, 5, 2),
        subject_id=sub_phys.id,
        task_type=TaskType.TEST,
        recommended_duration_minutes=45,
        book_id=b10.id,
        book_chapter_id=b10_ch.id,
        test_start_num=1,
        test_end_num=20,
    )
    v_assign = create_assignment(
        db_session,
        plan_id=plan.id,
        scheduled_date=date(2026, 5, 3),
        subject_id=sub_phys.id,
        task_type=TaskType.VIDEO,
        recommended_duration_minutes=60,
        video_count=3,
    )
    assert t_assign.book_id == b10.id
    assert v_assign.video_count == 3

    # 4. Practice exams remain strictly grade-limited
    exam_g10 = create_practice_exam(
        db_session,
        title="آزمون پایه دهم",
        grade="10",
        academic_track_id=track_exp.id,
        is_timed=False,
    )
    exam_g12 = create_practice_exam(
        db_session,
        title="آزمون پایه دوازدهم",
        grade="12",
        academic_track_id=track_exp.id,
        is_timed=False,
    )
    available_ids = {ex.id for ex in get_student_available_practice_exams(db_session, st_12)}
    assert exam_g12.id in available_ids
    assert exam_g10.id not in available_ids

    with pytest.raises(PracticeExamValidationError):
        start_practice_attempt(db_session, st_12, exam_g10.id)




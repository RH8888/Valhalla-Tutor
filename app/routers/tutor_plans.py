import html
import uuid
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional
from urllib.parse import quote
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.timezone import today_local
from app.core.dependencies import (
    get_current_session,
    get_current_user,
    require_tutor,
    verify_csrf_token,
)
from app.core.templates import templates
from app.core.i18n import get_locale_from_request, to_persian_digits
from app.models.book import Book, BookChapter
from app.models.course import Course, CourseChapter
from app.models.plan import PlanAssignment, PlanStatus, StudyPlan, TaskType
from app.models.session import UserSession
from app.models.subject import Subject
from app.models.user import User
from app.services.academic_service import get_student_effective_subjects
from app.services.plan_service import (
    AssignmentNotFoundError,
    PlanNotFoundError,
    PlanValidationError,
    calculate_plan_totals,
    create_assignment,
    create_study_plan,
    delete_assignment,
    delete_study_plan,
    get_remaining_tests_for_chapter,
    estimate_test_duration,
    estimate_video_duration,
    format_duration_minutes,
    get_active_student_plan,
    get_assignment,
    get_study_plan,
    list_student_plans,
    publish_study_plan,
    archive_study_plan,
    reorder_assignment,
    update_assignment,
)
from app.services.resource_service import list_books, list_courses, sort_resources_for_student_grade
from app.services.user_service import get_student_by_id

router = APIRouter(
    prefix="/tutor",
    tags=["tutor_plans"],
    dependencies=[Depends(require_tutor), Depends(verify_csrf_token)],
)


@router.get("/students/{student_id}/plans", response_class=HTMLResponse)
def get_student_plans_page(
    student_id: uuid.UUID,
    request: Request,
    err: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    student = get_student_by_id(db, student_id)
    if not student:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Student not found")

    plans = list_student_plans(db, student_id, tutor_id=current_user.id)
    today = today_local(getattr(current_user, "timezone", None))
    default_start_date = today.isoformat()

    return templates.TemplateResponse(
        request=request,
        name="tutor/plans/student_plans.html",
        context={
            "student": student,
            "plans": plans,
            "default_start_date": default_start_date,
            "err": err,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.post("/students/{student_id}/plans")
def post_create_plan(
    student_id: uuid.UUID,
    start_date: str = Form(...),
    title: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    student = get_student_by_id(db, student_id)
    if not student:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Student not found")

    try:
        parsed_start = date.fromisoformat(start_date)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid start date format.")

    plan = create_study_plan(
        db=db,
        student_id=student_id,
        tutor_id=current_user.id,
        start_date=parsed_start,
        title=title,
    )
    return RedirectResponse(
        url=f"/tutor/plans/{plan.id}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/plans/{plan_id}", response_class=HTMLResponse)
def get_plan_view(
    plan_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    plan = get_study_plan(db, plan_id, tutor_id=current_user.id)
    if not plan:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")

    student = plan.student
    effective_subjects = get_student_effective_subjects(student)
    assignments = plan.assignments

    # 14 days
    days = [plan.start_date + timedelta(days=i) for i in range(14)]
    daily_totals, subject_totals, plan_total = calculate_plan_totals(assignments, days, effective_subjects)

    # Format human-readable strings
    daily_totals_formatted = {d: format_duration_minutes(m) for d, m in daily_totals.items()}
    subject_totals_formatted = {sub_id: format_duration_minutes(m) for sub_id, m in subject_totals.items()}
    plan_total_formatted = format_duration_minutes(plan_total)

    # Group assignments by (scheduled_date, subject_id)
    assignments_by_cell: Dict[Tuple[date, uuid.UUID], List[PlanAssignment]] = {}
    for a in assignments:
        key = (a.scheduled_date, a.subject_id)
        if key not in assignments_by_cell:
            assignments_by_cell[key] = []
        assignments_by_cell[key].append(a)

    return templates.TemplateResponse(
        request=request,
        name="tutor/plans/planner.html",
        context={
            "plan": plan,
            "student": student,
            "effective_subjects": effective_subjects,
            "days": days,
            "assignments_by_cell": assignments_by_cell,
            "daily_totals": daily_totals,
            "daily_totals_formatted": daily_totals_formatted,
            "subject_totals": subject_totals,
            "subject_totals_formatted": subject_totals_formatted,
            "plan_total": plan_total,
            "plan_total_formatted": plan_total_formatted,
            "current_user": current_user,
            "current_session": current_session,
        },
    )


@router.get("/plans/{plan_id}/options/resources/{subject_id}", response_class=HTMLResponse)
def get_resources_for_subject(
    plan_id: uuid.UUID,
    subject_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return HTML snippet of courses and books for a subject across all grades (matching student grade first)."""
    locale = get_locale_from_request(request)
    is_fa = locale == "fa"
    plan = get_study_plan(db, plan_id, tutor_id=current_user.id)
    student = plan.student if plan else None
    student_grade = student.grade if student else None
    student_track_id = student.academic_track_id if student else None

    courses = sort_resources_for_student_grade(
        list_courses(db, subject_id=subject_id, track_id=student_track_id),
        student_grade,
    )
    books = sort_resources_for_student_grade(
        list_books(db, subject_id=subject_id, track_id=student_track_id),
        student_grade,
    )

    grade_lbl = lambda g: f"پایه {to_persian_digits(g)}" if is_fa else f"Grade {g}"
    if courses:
        course_options = "".join([
            f'<option value="{html.escape(str(c.id), quote=True)}">{html.escape(c.teacher_name or "")} - {html.escape(c.name or "")}'
            + (f' ({grade_lbl(html.escape(str(c.grade)))})' if c.grade else '')
            + '</option>'
            for c in courses
        ])
        sel_course_txt = "-- انتخاب دوره / مدرس --" if is_fa else "-- Select Course / Teacher --"
        course_select = f'<option value="">{sel_course_txt}</option>{course_options}'
    else:
        no_course_txt = "-- دوره‌ای برای این درس موجود نیست --" if is_fa else "-- No courses available for this subject --"
        course_select = f'<option value="">{no_course_txt}</option>'

    if books:
        book_options = "".join([
            f'<option value="{html.escape(str(b.id), quote=True)}">{html.escape(b.title or "")}'
            + (f' ({grade_lbl(html.escape(str(b.grade)))})' if b.grade else '')
            + '</option>'
            for b in books
        ])
        sel_book_txt = "-- انتخاب کتاب --" if is_fa else "-- Select Book --"
        book_select = f'<option value="">{sel_book_txt}</option>{book_options}'
    else:
        no_book_txt = "-- کتابی برای این درس موجود نیست --" if is_fa else "-- No books available for this subject --"
        book_select = f'<option value="">{no_book_txt}</option>'

    return HTMLResponse(
        f"""
        <div id="course-options-container" hx-swap-oob="innerHTML:#course-select">{course_select}</div>
        <div id="book-options-container" hx-swap-oob="innerHTML:#book-select">{book_select}</div>
        """
    )


@router.get("/plans/{plan_id}/options/course-chapters/{course_id}", response_class=HTMLResponse)
def get_chapters_for_course(
    plan_id: uuid.UUID,
    course_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    locale = get_locale_from_request(request)
    is_fa = locale == "fa"
    plan = get_study_plan(db, plan_id, tutor_id=current_user.id)
    if not plan:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")

    course = db.query(Course).filter(Course.id == course_id).first()
    if not course:
        return HTMLResponse(f'<option value="">{"-- فصلی وجود ندارد --" if is_fa else "-- No chapters --"}</option>')

    options = [f'<option value="">{"-- انتخاب فصل --" if is_fa else "-- Select Chapter --"}</option>']
    for ch in course.chapters:
        ch_id = html.escape(str(ch.id), quote=True)
        v_count = html.escape(str(ch.video_count), quote=True)
        ch_name = html.escape(ch.name or "")
        vid_label = f"{to_persian_digits(ch.video_count)} ویدیو" if is_fa else f"{ch.video_count} videos"
        options.append(f'<option value="{ch_id}" data-videos="{v_count}">{ch_name} ({vid_label})</option>')
    return HTMLResponse("".join(options))


@router.get("/plans/{plan_id}/options/book-chapters/{book_id}", response_class=HTMLResponse)
def get_chapters_for_book(
    plan_id: uuid.UUID,
    book_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    locale = get_locale_from_request(request)
    is_fa = locale == "fa"
    plan = get_study_plan(db, plan_id, tutor_id=current_user.id)
    if not plan:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")

    book = db.query(Book).filter(Book.id == book_id).first()
    if not book:
        return HTMLResponse(f'<option value="">{"-- فصلی وجود ندارد --" if is_fa else "-- No chapters --"}</option>')

    options = [f'<option value="">{"-- انتخاب فصل --" if is_fa else "-- Select Chapter --"}</option>']
    for ch in book.chapters:
        ch_id = html.escape(str(ch.id), quote=True)
        t_count = html.escape(str(ch.test_count), quote=True)
        ch_title = html.escape(ch.title or "")
        test_label = f"{to_persian_digits(ch.test_count)} تست" if is_fa else f"{ch.test_count} tests"
        options.append(f'<option value="{ch_id}" data-tests="{t_count}">{ch_title} ({test_label})</option>')
    return HTMLResponse("".join(options))


@router.get("/plans/{plan_id}/estimate-video", response_class=HTMLResponse)
def get_video_estimate_badge(
    plan_id: uuid.UUID,
    request: Request,
    course_id: Optional[uuid.UUID] = Query(None),
    video_count: int = Query(1),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    locale = get_locale_from_request(request)
    is_fa = locale == "fa"
    plan = get_study_plan(db, plan_id, tutor_id=current_user.id)
    if not plan or not course_id:
        return HTMLResponse("")

    est = estimate_video_duration(db, plan.student_id, course_id, video_count, tutor_id=current_user.id)
    if est.is_historical and est.suggested_duration_minutes:
        lbl = "تخمین هوشمند سوابق:" if is_fa else "Historical Estimate:"
        mins_txt = f"{to_persian_digits(est.suggested_duration_minutes)} دقیقه" if is_fa else f"{est.suggested_duration_minutes} minutes"
        return HTMLResponse(
            f"""
            <div class="mt-2 p-2.5 rounded-lg bg-indigo-50 border border-indigo-200 text-xs text-indigo-900 flex items-start gap-2">
                <span class="text-indigo-600 font-bold">📊</span>
                <div>
                    <span class="font-semibold text-indigo-800">{lbl}</span>
                    <span>{mins_txt}</span>
                    <p class="text-indigo-600 mt-0.5">{to_persian_digits(est.basis_text) if is_fa else est.basis_text}</p>
                </div>
            </div>
            <script>
                document.getElementById('video-duration-input').value = '{round(est.suggested_duration_minutes / 60, 2)}';
                document.getElementById('video-is-estimated-input').value = 'true';
                document.getElementById('video-estimated-duration-input').value = '{est.suggested_duration_minutes}';
            </script>
            """
        )
    no_hist_txt = "ℹ️ هنوز سابقه‌ای از ویدیوهای تکمیل‌شده این دوره ثبت نشده است. زمان را دستی وارد کنید." if is_fa else "ℹ️ No completed video history for this course yet. Enter duration manually."
    return HTMLResponse(
        f"""
        <div class="mt-2 p-2 rounded-lg bg-slate-50 border border-slate-200 text-xs text-slate-600">
            <span>{no_hist_txt}</span>
        </div>
        """
    )


@router.get("/plans/{plan_id}/estimate-test", response_class=HTMLResponse)
def get_test_estimate_badge(
    plan_id: uuid.UUID,
    request: Request,
    book_id: Optional[uuid.UUID] = Query(None),
    book_chapter_id: Optional[uuid.UUID] = Query(None),
    test_count: Optional[int] = Query(None),
    test_start: int = Query(1),
    test_end: int = Query(1),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    locale = get_locale_from_request(request)
    is_fa = locale == "fa"
    plan = get_study_plan(db, plan_id, tutor_id=current_user.id)
    if not plan or not book_id:
        return HTMLResponse("")

    resolved_count = test_count if test_count is not None else (test_end - test_start + 1)
    if resolved_count <= 0:
        err_txt = "تعداد تست باید حداقل ۱ باشد." if is_fa else "Test count must be at least 1."
        return HTMLResponse(f'<div class="mt-2 p-2 rounded bg-amber-50 text-xs text-amber-700">{err_txt}</div>')

    remaining_html = ""
    if book_chapter_id:
        pool_total, completed_sum, remaining = get_remaining_tests_for_chapter(db, plan.student_id, book_chapter_id)
        rem_txt = (
            f"تست باقیمانده این فصل: {to_persian_digits(remaining)} از {to_persian_digits(pool_total)} (انجام‌شده: {to_persian_digits(completed_sum)})"
            if is_fa
            else f"Remaining in chapter: {remaining} / {pool_total} (completed: {completed_sum})"
        )
        remaining_html = f'<div class="mt-2 p-2 rounded-lg bg-slate-50 border border-slate-200 text-xs font-semibold text-slate-700">{rem_txt}</div>'
        if resolved_count > remaining:
            warn_txt = (
                f"⚠️ هشدار: تعداد انتخاب‌شده ({to_persian_digits(resolved_count)}) بیشتر از تست‌های باقیمانده ({to_persian_digits(remaining)}) است."
                if is_fa
                else f"⚠️ Warning: Requested {resolved_count} tests, but only {remaining} remain in this chapter."
            )
            btn_txt = "تأیید و ثبت با وجود بیشتر بودن از باقیمانده" if is_fa else "Confirm & Assign Anyway"
            remaining_html += (
                f'<div class="mt-2 p-2.5 rounded-lg bg-rose-50 border border-rose-200 text-xs text-rose-800 space-y-2">'
                f'<p class="font-bold">{warn_txt}</p>'
                f'<button type="button" id="btn-confirm-exceed-tests" onclick="confirmExceedRemainingTests()" '
                f'class="px-3 py-1.5 rounded-lg bg-rose-600 hover:bg-rose-700 text-white font-bold text-xs transition cursor-pointer">'
                f'{btn_txt}</button></div>'
            )

    est = estimate_test_duration(db, plan.student_id, book_id, resolved_count, tutor_id=current_user.id)
    if est.is_historical and est.suggested_duration_minutes:
        lbl = "تخمین هوشمند سوابق:" if is_fa else "Historical Estimate:"
        mins_txt = f"{to_persian_digits(est.suggested_duration_minutes)} دقیقه ({to_persian_digits(resolved_count)} تست)" if is_fa else f"{est.suggested_duration_minutes} minutes ({resolved_count} tests)"
        return HTMLResponse(
            f"""
            {remaining_html}
            <div class="mt-2 p-2.5 rounded-lg bg-amber-50 border border-amber-200 text-xs text-amber-900 flex items-start gap-2">
                <span class="text-amber-600 font-bold">📊</span>
                <div>
                    <span class="font-semibold text-amber-800">{lbl}</span>
                    <span>{mins_txt}</span>
                    <p class="text-amber-600 mt-0.5">{to_persian_digits(est.basis_text) if is_fa else est.basis_text}</p>
                </div>
            </div>
            <script>
                document.getElementById('test-duration-input').value = '{round(est.suggested_duration_minutes / 60, 2)}';
                document.getElementById('test-is-estimated-input').value = 'true';
                document.getElementById('test-estimated-duration-input').value = '{est.suggested_duration_minutes}';
            </script>
            """
        )
    no_hist_txt = f"ℹ️ {to_persian_digits(resolved_count)} تست انتخاب شده است. هنوز سابقه‌ای برای این کتاب ثبت نشده؛ زمان را دستی وارد کنید." if is_fa else f"ℹ️ {resolved_count} test(s) assigned. No completed history for this book yet; enter duration manually."
    return HTMLResponse(
        f"""
        {remaining_html}
        <div class="mt-2 p-2 rounded-lg bg-slate-50 border border-slate-200 text-xs text-slate-600">
            <span>{no_hist_txt}</span>
        </div>
        """
    )


@router.post("/plans/{plan_id}/publish")
def post_publish_plan(
    plan_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        plan = publish_study_plan(db, plan_id, tutor_id=current_user.id)
    except PlanNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")
    except PlanValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return RedirectResponse(
        url=f"/tutor/plans/{plan.id}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/plans/{plan_id}/archive")
def post_archive_plan(
    plan_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        plan = archive_study_plan(db, plan_id, tutor_id=current_user.id)
    except PlanNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")
    return RedirectResponse(
        url=f"/tutor/plans/{plan.id}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/plans/{plan_id}/delete")
def post_delete_plan(
    plan_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    plan = get_study_plan(db, plan_id, tutor_id=current_user.id)
    if not plan:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")
    student_id = plan.student_id
    try:
        delete_study_plan(db, plan_id, tutor_id=current_user.id)
    except PlanNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except PlanValidationError as exc:
        return RedirectResponse(
            url=f"/tutor/students/{student_id}/plans?err={quote(str(exc), safe='')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    return RedirectResponse(
        url=f"/tutor/students/{student_id}/plans",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/plans/{plan_id}/assignments")
def post_create_assignment(
    plan_id: uuid.UUID,
    scheduled_date: str = Form(...),
    subject_id: uuid.UUID = Form(...),
    task_type: TaskType = Form(...),
    recommended_duration_hours: Optional[float] = Form(None),
    recommended_duration_minutes: Optional[int] = Form(None),
    title: Optional[str] = Form(None),
    description: Optional[str] = Form(None),
    is_estimated: bool = Form(False),
    estimated_duration_minutes: Optional[int] = Form(None),
    # Video fields
    course_id: Optional[uuid.UUID] = Form(None),
    course_chapter_id: Optional[uuid.UUID] = Form(None),
    video_start_num: Optional[int] = Form(None),
    video_end_num: Optional[int] = Form(None),
    video_count: Optional[int] = Form(None),
    # Test fields
    book_id: Optional[uuid.UUID] = Form(None),
    book_chapter_id: Optional[uuid.UUID] = Form(None),
    test_start_num: Optional[int] = Form(None),
    test_end_num: Optional[int] = Form(None),
    test_count: Optional[int] = Form(None),
    confirm_exceed_remaining: bool = Form(False),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        parsed_date = date.fromisoformat(scheduled_date)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid scheduled date format.")
    try:
        create_assignment(
            db=db,
            plan_id=plan_id,
            scheduled_date=parsed_date,
            subject_id=subject_id,
            task_type=task_type,
            recommended_duration_minutes=(
                max(1, int(round(recommended_duration_hours * 60)))
                if recommended_duration_hours is not None
                else (recommended_duration_minutes or 0)
            ),
            title=title,
            description=description,
            is_estimated=is_estimated,
            estimated_duration_minutes=estimated_duration_minutes,
            course_id=course_id,
            course_chapter_id=course_chapter_id,
            video_start_num=video_start_num,
            video_end_num=video_end_num,
            video_count=video_count,
            book_id=book_id,
            book_chapter_id=book_chapter_id,
            test_start_num=test_start_num,
            test_end_num=test_end_num,
            test_count=test_count,
            confirm_exceed_remaining=confirm_exceed_remaining,
            tutor_id=current_user.id,
        )
    except PlanNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")
    except PlanValidationError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    return RedirectResponse(
        url=f"/tutor/plans/{plan_id}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/plans/assignments/{assignment_id}/edit", response_class=HTMLResponse)
def get_edit_assignment_modal(
    assignment_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    assignment = get_assignment(db, assignment_id, tutor_id=current_user.id)
    if not assignment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")

    plan = assignment.study_plan
    effective_subjects = get_student_effective_subjects(plan.student)
    days = [plan.start_date + timedelta(days=i) for i in range(14)]

    return templates.TemplateResponse(
        request=request,
        name="tutor/plans/edit_task_modal.html",
        context={
            "assignment": assignment,
            "plan": plan,
            "effective_subjects": effective_subjects,
            "days": days,
            "current_session": current_session,
        },
    )


@router.post("/plans/assignments/{assignment_id}/edit")
def post_edit_assignment(
    assignment_id: uuid.UUID,
    title: str = Form(...),
    recommended_duration_hours: Optional[float] = Form(None),
    recommended_duration_minutes: Optional[int] = Form(None),
    description: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    assignment = get_assignment(db, assignment_id, tutor_id=current_user.id)
    if not assignment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")

    plan_id = assignment.study_plan_id
    try:
        update_assignment(
            db=db,
            assignment_id=assignment_id,
            title=title,
            recommended_duration_minutes=(
                max(1, int(round(recommended_duration_hours * 60)))
                if recommended_duration_hours is not None
                else (recommended_duration_minutes or 0)
            ),
            description=description,
            tutor_id=current_user.id,
        )
    except PlanValidationError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    return RedirectResponse(
        url=f"/tutor/plans/{plan_id}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/plans/assignments/{assignment_id}/move")
def post_move_assignment(
    assignment_id: uuid.UUID,
    new_date: str = Form(...),
    new_subject_id: uuid.UUID = Form(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    assignment = get_assignment(db, assignment_id, tutor_id=current_user.id)
    if not assignment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")

    if assignment.is_completed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot move or change the subject of a completed assignment. Reset its completion status first.",
        )

    plan_id = assignment.study_plan_id
    try:
        parsed_date = date.fromisoformat(new_date)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid target date format.")
    try:
        update_assignment(
            db=db,
            assignment_id=assignment_id,
            scheduled_date=parsed_date,
            subject_id=new_subject_id,
            tutor_id=current_user.id,
        )
    except PlanValidationError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    return RedirectResponse(
        url=f"/tutor/plans/{plan_id}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/plans/assignments/{assignment_id}/reorder")
def post_reorder_assignment(
    assignment_id: uuid.UUID,
    direction: str = Form(...),  # 'up' or 'down'
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    assignment = get_assignment(db, assignment_id, tutor_id=current_user.id)
    if not assignment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")

    plan_id = assignment.study_plan_id
    try:
        reorder_assignment(db, assignment_id, direction, tutor_id=current_user.id)
    except PlanValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return RedirectResponse(
        url=f"/tutor/plans/{plan_id}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/plans/assignments/{assignment_id}/delete")
def post_delete_assignment(
    assignment_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    assignment = get_assignment(db, assignment_id, tutor_id=current_user.id)
    if not assignment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")

    plan_id = assignment.study_plan_id
    try:
        delete_assignment(db, assignment_id, tutor_id=current_user.id)
    except PlanValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return RedirectResponse(
        url=f"/tutor/plans/{plan_id}",
        status_code=status.HTTP_303_SEE_OTHER,
    )

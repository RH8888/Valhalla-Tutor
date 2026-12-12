import json
from datetime import date, timedelta
from pathlib import Path

from app.models.plan import StudyPlan, PlanAssignment, PlanStatus, TaskType
from app.models.subject import Subject


def test_plan_export_assets_and_translations():
    css_text = Path("app/static/css/plan-export.css").read_text(encoding="utf-8")
    js_text = Path("app/static/js/plan-export.js").read_text(encoding="utf-8")
    toolbar_text = Path("app/templates/partials/plan_export_toolbar.html").read_text(encoding="utf-8")

    for theme in ("light", "dark", "emerald", "amber"):
        assert f'data-export-theme="{theme}"' in css_text
        assert f'data-export-theme-choice="{theme}"' in toolbar_text

    assert "@page" in css_text
    assert "@media print" in css_text
    assert "break-inside: avoid" in css_text
    assert "pixelRatio: scale" in js_text
    assert "Math.max(2," in js_text
    assert "<script" not in toolbar_text.lower()

    en_cat = json.loads(Path("app/locales/en.json").read_text(encoding="utf-8"))
    fa_cat = json.loads(Path("app/locales/fa.json").read_text(encoding="utf-8"))
    for key in (
        "export_theme_label",
        "export_theme_light",
        "export_theme_dark",
        "export_theme_emerald",
        "export_theme_amber",
        "export_plan_png_btn",
        "export_plan_pdf_btn",
        "export_png_generating",
        "export_png_error",
    ):
        assert key in en_cat
        assert key in fa_cat


def test_student_and_tutor_plan_views_render_export_toolbar(
    client, db_session, tutor_user, student_user, tutor_session, student_session
):
    subj = Subject(name="فیزیک")
    db_session.add(subj)
    db_session.flush()

    student_user.custom_subjects.append(subj)
    student_user.is_subjects_customized = True

    today = date.today()
    plan = StudyPlan(
        student_id=student_user.id,
        tutor_id=tutor_user.id,
        title="برنامه آزمایشی خروجی",
        start_date=today,
        end_date=today + timedelta(days=13),
        status=PlanStatus.PUBLISHED,
    )
    db_session.add(plan)
    db_session.flush()

    task = PlanAssignment(
        study_plan_id=plan.id,
        student_id=student_user.id,
        subject_id=subj.id,
        scheduled_date=today,
        task_type=TaskType.TEST,
        title="تست سینماتیک",
        recommended_duration_minutes=60,
        test_count=20,
    )
    db_session.add(task)
    db_session.commit()

    # Student plan view
    s_tok, _ = student_session
    client.cookies.set("valhalla_session", s_tok)
    s_resp = client.get("/student/plan")
    assert s_resp.status_code == 200
    assert 'id="vt-plan-export-root"' in s_resp.text
    assert 'id="vt-export-plan-png"' in s_resp.text
    assert 'id="vt-export-plan-pdf"' in s_resp.text
    assert "plan-export.css" in s_resp.text
    assert "plan-export.js" in s_resp.text
    assert "vt-plan-export-hide" in s_resp.text

    # Tutor planner view
    t_tok, _ = tutor_session
    client.cookies.set("valhalla_session", t_tok)
    t_resp = client.get(f"/tutor/plans/{plan.id}")
    assert t_resp.status_code == 200
    assert 'id="vt-plan-export-root"' in t_resp.text
    assert 'id="vt-export-plan-png"' in t_resp.text
    assert 'id="vt-export-plan-pdf"' in t_resp.text
    assert "plan-export.css" in t_resp.text
    assert "plan-export.js" in t_resp.text

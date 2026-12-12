from datetime import date, timedelta
from pathlib import Path

from app.models.plan import PlanAssignment, PlanStatus, StudyPlan, TaskType
from app.models.subject import Subject
from app.models.user import User, UserRole
from app.services.appearance_service import PRESET_DEFINITIONS
from app.services.plan_export_service import (
    build_plan_export_sheet_data,
    list_supported_sheet_palettes,
    resolve_sheet_palette,
)


def test_all_presets_map_to_sheet_palettes_with_safe_fallback(student_user):
    # Every ThemePreset in PRESET_DEFINITIONS maps cleanly in both light and dark modes
    light_palettes = list_supported_sheet_palettes("light")
    dark_palettes = list_supported_sheet_palettes("dark")
    assert set(light_palettes.keys()) == set(PRESET_DEFINITIONS.keys())
    assert set(dark_palettes.keys()) == set(PRESET_DEFINITIONS.keys())

    for preset_key, pal in light_palettes.items():
        assert pal["preset"] == preset_key
        assert pal["mode"] == "light"
        assert pal["sheet_bg"].startswith("#")
        assert pal["header_bg"].startswith("#")
        assert pal["total_col_bg"].startswith("#")
        assert pal["text_primary"].startswith("#")

    for preset_key, pal in dark_palettes.items():
        assert pal["preset"] == preset_key
        assert pal["mode"] == "dark"
        assert pal["sheet_bg"] != light_palettes[preset_key]["sheet_bg"]

    # Active user ui_preferences theme is resolved automatically
    student_user.ui_preferences = {
        "preset": "royal_amethyst",
        "mode": "dark",
        "accent_color": "#a855f7",
        "sidebar_style": "unified",
        "radius": "modern",
        "density": "comfortable",
        "liquid_glass": False,
    }
    resolved = resolve_sheet_palette(student_user)
    assert resolved["preset"] == "royal_amethyst"
    assert resolved["mode"] == "dark"
    assert resolved["accent"] == "#a85f7f" or resolved["accent"] == "#a855f7"

    # Unrecognized preset falls back safely without raising
    fallback_light = resolve_sheet_palette(student_user, mode_override="light", preset_override="nonexistent_theme")
    assert fallback_light["preset"] == "clean_light"
    assert fallback_light["mode"] == "light"

    fallback_dark = resolve_sheet_palette(student_user, mode_override="dark", preset_override="nonexistent_theme")
    assert fallback_dark["preset"] == "apple_dark"
    assert fallback_dark["mode"] == "dark"


def test_sheet_template_and_high_dpi_export_assets():
    sheet_tpl = Path("app/templates/export/study_plan_sheet.html").read_text(encoding="utf-8")
    png_tpl = Path("app/templates/export/study_plan_png.html").read_text(encoding="utf-8")
    sheet_js = Path("app/static/js/plan-sheet-export.js").read_text(encoding="utf-8")

    # PDF/Sheet template remains untouched
    assert "Vazirmatn" in sheet_tpl
    assert "@page" in sheet_tpl
    assert "@media print" in sheet_tpl
    assert "break-inside: avoid" in sheet_tpl
    assert "<colgroup>" in sheet_tpl

    # Dedicated PNG card/sheet template has fixed geometry & card styling
    assert "Vazirmatn" in png_tpl
    assert "@media (max-width" not in png_tpl
    assert "@media (min-width" not in png_tpl
    assert "png-hero-card" in png_tpl
    assert "png-matrix" in png_tpl
    assert "png-day-card" in png_tpl
    assert "png-subj-card" in png_tpl
    assert "png-task-pill" in png_tpl
    assert "png-total-card" in png_tpl
    assert "مجموع تایم" in png_tpl

    assert "pixelRatio: fixedScale" in sheet_js
    assert "width: fixedWidth" in sheet_js
    assert "devicePixelRatio" not in sheet_js


def test_db_backed_plan_export_routes_and_ownership(
    client, db_session, tutor_user, student_user, tutor_session, student_session
):
    subj = Subject(name="فیزیک")
    db_session.add(subj)
    db_session.flush()

    student_user.custom_subjects.append(subj)
    student_user.is_subjects_customized = True
    student_user.ui_preferences = {
        "preset": "emerald_noir",
        "mode": "light",
        "accent_color": "#10b981",
        "sidebar_style": "unified",
        "radius": "modern",
        "density": "comfortable",
        "liquid_glass": False,
    }

    today = date.today()
    plan = StudyPlan(
        student_id=student_user.id,
        tutor_id=tutor_user.id,
        title="برنامه مطالعاتی زمردی",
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
        title="تست حرکت‌شناسی",
        recommended_duration_minutes=75,
        test_count=25,
        is_completed=True,
    )
    db_session.add(task)
    db_session.commit()

    # Verify DB sheet data structure
    sheet = build_plan_export_sheet_data(db_session, viewer_user=student_user, locale="fa")
    assert sheet is not None
    assert sheet["plan"]["title"] == "برنامه مطالعاتی زمردی"
    assert sheet["plan"]["total_minutes"] == 75
    assert sheet["plan"]["completed_count"] == 1
    assert len(sheet["day_rows"]) == 14
    assert sheet["day_rows"][0]["total_minutes"] == 75
    assert sheet["subject_columns"][0]["name"] == "فیزیک"
    assert sheet["palette"]["preset"] == "emerald_noir"
    assert sheet["layout"]["sheet_width_px"] == 1440
    assert sheet["layout"]["day_col_width_px"] == 136
    assert sheet["layout"]["total_col_width_px"] == 112
    assert sheet["layout"]["device_scale_factor"] == 2

    # Student plan page links to DB export endpoints
    s_tok, _ = student_session
    client.cookies.set("valhalla_session", s_tok)
    s_page = client.get("/student/plan")
    assert s_page.status_code == 200
    assert 'data-plan-export-link="png"' in s_page.text
    assert 'data-plan-export-link="pdf"' in s_page.text
    assert "/student/plan/export?format=png" in s_page.text

    # Dedicated DB-backed PNG card/sheet renders cleanly with active emerald_noir theme, fixed geometry, and NO navbar chrome
    s_export = client.get("/student/plan/export?format=png")
    assert s_export.status_code == 200
    assert 'id="vt-sheet-root"' in s_export.text
    assert 'data-sheet-theme="emerald_noir-light"' in s_export.text
    assert 'data-sheet-width="1440"' in s_export.text
    assert 'data-device-scale="2"' in s_export.text
    assert '<meta name="viewport" content="width=1440">' in s_export.text
    assert "width: 1440px !important;" in s_export.text
    assert "png-hero-card" in s_export.text
    assert "png-total-card" in s_export.text
    assert "مجموع تایم" in s_export.text
    assert "تست حرکت‌شناسی" in s_export.text
    assert "<nav" not in s_export.text.lower()

    # Ownership check: second student cannot export first student's plan
    other_student = User(
        username="other_student_export",
        full_name="Other Student",
        hashed_password="x",
        role=UserRole.STUDENT,
        is_active=True,
    )
    db_session.add(other_student)
    db_session.commit()
    other_sheet = build_plan_export_sheet_data(
        db_session,
        viewer_user=other_student,
        plan_id=plan.id,
        locale="fa",
    )
    assert other_sheet is None

    # Tutor export route works cleanly
    t_tok, _ = tutor_session
    client.cookies.set("valhalla_session", t_tok)
    t_page = client.get(f"/tutor/plans/{plan.id}")
    assert t_page.status_code == 200
    assert f"/tutor/plans/{plan.id}/export?format=pdf" in t_page.text

    t_export = client.get(f"/tutor/plans/{plan.id}/export?format=pdf")
    assert t_export.status_code == 200
    assert 'data-export-format="pdf"' in t_export.text
    assert "برنامه مطالعاتی زمردی" in t_export.text
    assert "<nav" not in t_export.text.lower()

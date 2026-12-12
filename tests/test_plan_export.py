from datetime import date, timedelta
from io import BytesIO
from pathlib import Path

from PIL import Image

from app.models.plan import PlanAssignment, PlanStatus, StudyPlan, TaskType
from app.models.subject import Subject
from app.models.user import User, UserRole
from app.services.appearance_service import PRESET_DEFINITIONS
from app.services.plan_export_service import (
    build_plan_export_sheet_data,
    list_supported_sheet_palettes,
    resolve_sheet_palette,
)
from app.services.plan_png_renderer import render_study_plan_png_bytes


def test_all_presets_map_to_sheet_palettes_with_safe_fallback(student_user):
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
    assert resolved["accent"] == "#a855f7"

    fallback_light = resolve_sheet_palette(student_user, mode_override="light", preset_override="nonexistent_theme")
    assert fallback_light["preset"] == "clean_light"
    assert fallback_light["mode"] == "light"

    fallback_dark = resolve_sheet_palette(student_user, mode_override="dark", preset_override="nonexistent_theme")
    assert fallback_dark["preset"] == "apple_dark"
    assert fallback_dark["mode"] == "dark"


def test_bundled_persian_fonts_and_pdf_sheet_template_intact():
    assert Path("app/static/fonts/Vazirmatn-Regular.ttf").is_file()
    assert Path("app/static/fonts/Vazirmatn-Bold.ttf").is_file()

    sheet_tpl = Path("app/templates/export/study_plan_sheet.html").read_text(encoding="utf-8")
    assert "Vazirmatn" in sheet_tpl
    assert "@page" in sheet_tpl
    assert "@media print" in sheet_tpl
    assert "break-inside: avoid" in sheet_tpl
    assert "<colgroup>" in sheet_tpl


def test_pillow_png_renderer_and_db_backed_export_routes(
    client, db_session, tutor_user, student_user, tutor_session, student_session
):
    subj_phys = Subject(name="فیزیک")
    subj_math = Subject(name="ریاضی")
    db_session.add_all([subj_phys, subj_math])
    db_session.flush()

    student_user.custom_subjects.extend([subj_phys, subj_math])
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

    task_done = PlanAssignment(
        study_plan_id=plan.id,
        student_id=student_user.id,
        subject_id=subj_phys.id,
        scheduled_date=today,
        task_type=TaskType.TEST,
        title="تست حرکت‌شناسی فصل اول",
        description="مرور نکات نمودار سرعت-زمان",
        recommended_duration_minutes=75,
        test_count=25,
        is_completed=True,
    )
    task_pending = PlanAssignment(
        study_plan_id=plan.id,
        student_id=student_user.id,
        subject_id=subj_math.id,
        scheduled_date=today,
        task_type=TaskType.VIDEO,
        title="ویدیو تابع",
        recommended_duration_minutes=60,
        video_count=2,
        is_completed=False,
    )
    db_session.add_all([task_done, task_pending])
    db_session.commit()

    # 1. Verify DB sheet assembly + Pillow PNG generation in light emerald_noir theme
    sheet = build_plan_export_sheet_data(db_session, viewer_user=student_user, locale="fa")
    assert sheet is not None
    assert sheet["layout"]["sheet_width_px"] == 1440
    assert sheet["layout"]["device_scale_factor"] == 2

    png_bytes = render_study_plan_png_bytes(sheet)
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    img = Image.open(BytesIO(png_bytes))
    assert img.width == 2880  # fixed 1440 * 2x scale regardless of viewport/device
    assert img.height > 1800

    # Verify dark theme preset renders distinct background color matching theme palette
    dark_sheet = build_plan_export_sheet_data(
        db_session,
        viewer_user=student_user,
        locale="fa",
        preset_override="midnight_slate",
        mode_override="dark",
    )
    dark_png_bytes = render_study_plan_png_bytes(dark_sheet)
    dark_img = Image.open(BytesIO(dark_png_bytes))
    assert dark_img.width == 2880
    assert img.getpixel((20, 20)) != dark_img.getpixel((20, 20))

    # 2. Student PNG export endpoint returns binary PNG image directly (no HTML/UI screenshot)
    s_tok, _ = student_session
    client.cookies.set("valhalla_session", s_tok)
    s_png_resp = client.get("/student/plan/export?format=png")
    assert s_png_resp.status_code == 200
    assert s_png_resp.headers["content-type"].startswith("image/png")
    assert "attachment;" in s_png_resp.headers.get("content-disposition", "")
    assert s_png_resp.content.startswith(b"\x89PNG\r\n\x1a\n")
    assert Image.open(BytesIO(s_png_resp.content)).width == 2880

    # 3. Ownership check: another student cannot export this plan
    other_student = User(
        username="other_student_png_test",
        full_name="Other Student",
        hashed_password="x",
        role=UserRole.STUDENT,
        is_active=True,
    )
    db_session.add(other_student)
    db_session.commit()
    assert build_plan_export_sheet_data(db_session, viewer_user=other_student, plan_id=plan.id, locale="fa") is None

    # 4. Tutor PNG and PDF export routes both work cleanly (PDF keeps study_plan_sheet.html)
    t_tok, _ = tutor_session
    client.cookies.set("valhalla_session", t_tok)

    t_png_resp = client.get(f"/tutor/plans/{plan.id}/export?format=png")
    assert t_png_resp.status_code == 200
    assert t_png_resp.headers["content-type"].startswith("image/png")
    assert t_png_resp.content.startswith(b"\x89PNG\r\n\x1a\n")

    t_pdf_resp = client.get(f"/tutor/plans/{plan.id}/export?format=pdf")
    assert t_pdf_resp.status_code == 200
    assert 'data-export-format="pdf"' in t_pdf_resp.text
    assert "<nav" not in t_pdf_resp.text.lower()

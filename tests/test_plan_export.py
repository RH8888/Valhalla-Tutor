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
        assert pal["ink_test"].startswith("#")
        assert pal["ink_video"].startswith("#")
        assert pal["ink_done"].startswith("#")

    for preset_key, pal in dark_palettes.items():
        assert pal["preset"] == preset_key
        assert pal["mode"] == "dark"
        assert pal["sheet_bg"] != light_palettes[preset_key]["sheet_bg"]

    student_user.ui_preferences = {
        "preset": "catppuccin",
        "mode": "dark",
        "accent_color": "#cba6f7",
        "sidebar_style": "unified",
        "radius": "modern",
        "density": "comfortable",
        "liquid_glass": False,
    }
    resolved = resolve_sheet_palette(student_user)
    assert resolved["preset"] == "catppuccin"
    assert resolved["mode"] == "dark"
    assert resolved["accent"] == "#cba6f7"

    # Retired preset migrates safely via RETIRED_PRESET_FALLBACK_MAP
    student_user.ui_preferences = {
        "preset": "royal_amethyst",
        "mode": "dark",
        "accent_color": "#a855f7",
        "sidebar_style": "unified",
        "radius": "modern",
        "density": "comfortable",
        "liquid_glass": False,
    }
    migrated = resolve_sheet_palette(student_user)
    assert migrated["preset"] == "apple_dark"
    assert migrated["mode"] == "dark"

    fallback_light = resolve_sheet_palette(student_user, mode_override="light", preset_override="nonexistent_theme")
    assert fallback_light["preset"] == "clean_light"
    assert fallback_light["mode"] == "light"

    fallback_dark = resolve_sheet_palette(student_user, mode_override="dark", preset_override="nonexistent_theme")
    assert fallback_dark["preset"] == "apple_dark"
    assert fallback_dark["mode"] == "dark"


def test_splus_assets_fonts_prototype_removed_and_pdf_template():
    assert not Path("valhalla-splus-plan-v2 (1).html").exists()
    for asset in (
        "app/static/vendor/splus-export/splus-logo.webp",
        "app/static/vendor/splus-export/splus-book-art.jpg",
        "app/static/vendor/splus-export/splus-fonts.css",
        "app/static/vendor/splus-export/OFL-LICENSE.txt",
        "app/static/css/splus-plan-sheet.css",
        "app/static/js/plan-sheet-export.js",
    ):
        p = Path(asset)
        assert p.is_file(), f"Missing asset: {asset}"
        assert p.stat().st_size > 0, f"Empty asset: {asset}"

    sheet_tpl = Path("app/templates/export/study_plan_sheet.html").read_text(encoding="utf-8")
    assert "splus-fonts.css" in sheet_tpl
    assert "splus-plan-sheet.css" in sheet_tpl
    assert "plan-sheet-export.js" in sheet_tpl
    assert "splus-logo.webp" in sheet_tpl
    assert "splus-book-art.jpg" in sheet_tpl
    assert 'id="payload"' in sheet_tpl
    assert 'id="planner-canvas"' in sheet_tpl
    assert 'id="print"' in sheet_tpl
    assert "<nav" not in sheet_tpl.lower()
    assert "<script>" not in sheet_tpl.lower()
    assert "onclick=" not in sheet_tpl.lower()


def test_splus_pillow_png_and_pdf_export_routes(
    client, db_session, tutor_user, student_user, tutor_session, student_session
):
    import json

    subj_phys = Subject(name="فیزیک")
    subj_math = Subject(name="ریاضی")
    db_session.add_all([subj_phys, subj_math])
    db_session.flush()

    student_user.custom_subjects.extend([subj_phys, subj_math])
    student_user.is_subjects_customized = True
    student_user.ui_preferences = {
        "preset": "forest_sage",
        "mode": "light",
        "accent_color": "#285943",
        "sidebar_style": "unified",
        "radius": "modern",
        "density": "comfortable",
        "liquid_glass": False,
    }

    today = date.today()
    plan = StudyPlan(
        student_id=student_user.id,
        tutor_id=tutor_user.id,
        title="برنامه مطالعاتی S+",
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
        description="مرور نکات نمودار سرعت-زمان <script>",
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

    # 1. Verify S+ payload + fallback Pillow canvas 941x1672 @ 2x -> 1882x3344 PNG
    sheet = build_plan_export_sheet_data(db_session, viewer_user=student_user, locale="fa")
    assert sheet is not None
    assert sheet["layout"]["sheet_width_px"] == 941
    assert sheet["layout"]["sheet_height_px"] == 1672
    assert sheet["layout"]["device_scale_factor"] == 2
    assert sheet["plan"]["completion_pct"] == 50.0
    assert any(r["is_rest_day"] for r in sheet["day_rows"])
    assert all("clock_label" in c and "share_pct" in c for c in sheet["subject_columns"])

    payload = sheet["splus_payload"]
    assert payload["planId"] == str(plan.id)
    assert payload["title"] == "برنامه مطالعاتی S+"
    assert len(payload["subjects"]) == 2
    assert len(payload["days"]) == 14
    assert any(len(d["tasks"]) == 0 for d in payload["days"])
    # Safe JSON escaping prevents closing script tag / XSS
    assert "<script>" not in sheet["splus_payload_json"]
    parsed_payload = json.loads(sheet["splus_payload_json"])
    day0_titles = {t["title"] for t in parsed_payload["days"][0]["tasks"]}
    assert day0_titles == {"تست حرکت‌شناسی فصل اول", "ویدیو تابع"}

    png_bytes = render_study_plan_png_bytes(sheet)
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    img = Image.open(BytesIO(png_bytes))
    assert img.size == (1882, 3344)

    # Dark theme produces distinct pixels matching active dark palette
    dark_sheet = build_plan_export_sheet_data(
        db_session,
        viewer_user=student_user,
        locale="fa",
        preset_override="midnight_slate",
        mode_override="dark",
    )
    dark_png_bytes = render_study_plan_png_bytes(dark_sheet)
    dark_img = Image.open(BytesIO(dark_png_bytes))
    assert dark_img.size == (1882, 3344)
    assert img.getpixel((900, 30)) != dark_img.getpixel((900, 30))

    # 2. Student PNG (exact HTML/SVG engine), PDF, and png_raw fallback routes
    s_tok, _ = student_session
    client.cookies.set("valhalla_session", s_tok)

    s_png_resp = client.get("/student/plan/export?format=png")
    assert s_png_resp.status_code == 200
    assert s_png_resp.headers["content-type"].startswith("text/html")
    assert 'id="planner-canvas"' in s_png_resp.text
    assert 'id="payload"' in s_png_resp.text
    assert 'data-export-format="png"' in s_png_resp.text
    assert "برنامه مطالعاتی S+" in s_png_resp.text
    assert "تست حرکت‌شناسی فصل اول" in s_png_resp.text
    assert "<nav" not in s_png_resp.text.lower()

    s_png_raw_resp = client.get("/student/plan/export?format=png_raw")
    assert s_png_raw_resp.status_code == 200
    assert s_png_raw_resp.headers["content-type"].startswith("image/png")
    assert Image.open(BytesIO(s_png_raw_resp.content)).size == (1882, 3344)

    s_pdf_resp = client.get("/student/plan/export?format=pdf")
    assert s_pdf_resp.status_code == 200
    assert 'id="planner-canvas"' in s_pdf_resp.text
    assert 'id="payload"' in s_pdf_resp.text
    assert 'data-export-format="pdf"' in s_pdf_resp.text
    assert "برنامه مطالعاتی S+" in s_pdf_resp.text
    assert "تست حرکت‌شناسی فصل اول" in s_pdf_resp.text
    assert "<nav" not in s_pdf_resp.text.lower()

    # 3. Ownership check
    other_student = User(
        username="other_student_splus_test",
        full_name="Other Student",
        hashed_password="x",
        role=UserRole.STUDENT,
        is_active=True,
    )
    db_session.add(other_student)
    db_session.commit()
    assert build_plan_export_sheet_data(db_session, viewer_user=other_student, plan_id=plan.id, locale="fa") is None

    # 4. Tutor PNG, PDF, and png_raw fallback routes
    t_tok, _ = tutor_session
    client.cookies.set("valhalla_session", t_tok)

    t_png_resp = client.get(f"/tutor/plans/{plan.id}/export?format=png")
    assert t_png_resp.status_code == 200
    assert t_png_resp.headers["content-type"].startswith("text/html")
    assert 'id="planner-canvas"' in t_png_resp.text
    assert 'id="payload"' in t_png_resp.text
    assert 'data-export-format="png"' in t_png_resp.text
    assert "<nav" not in t_png_resp.text.lower()

    t_png_raw_resp = client.get(f"/tutor/plans/{plan.id}/export?format=png_raw")
    assert t_png_raw_resp.status_code == 200
    assert t_png_raw_resp.headers["content-type"].startswith("image/png")
    assert Image.open(BytesIO(t_png_raw_resp.content)).size == (1882, 3344)

    t_pdf_resp = client.get(f"/tutor/plans/{plan.id}/export?format=pdf")
    assert t_pdf_resp.status_code == 200
    assert 'id="planner-canvas"' in t_pdf_resp.text
    assert 'id="payload"' in t_pdf_resp.text
    assert 'data-export-format="pdf"' in t_pdf_resp.text
    assert "<nav" not in t_pdf_resp.text.lower()

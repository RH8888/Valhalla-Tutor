"""Comprehensive regression tests for the Smart Student Radar & configurable monitoring system."""
from __future__ import annotations

import uuid
from datetime import date, datetime, time, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import Session

from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.schema_version import detect_destructive_operations
from app.core.timezone import now_utc, to_local
from app.models.exam import Exam, ExamSession, StudentExamResult, StudentExamSubjectResult
from app.models.meeting import MeetingStatus, MeetingType, TutorMeeting
from app.models.plan import PlanAssignment, PlanStatus, StudyPlan, TaskType
from app.models.practice_exam import PracticeExam, StudentPracticeAttempt
from app.models.qa import InAppNotification, QaQuestion, QaQuestionStatus
from app.models.radar import (
    RadarAlert,
    RadarAlertStatus,
    RadarAuditLog,
    RadarFollowup,
    RadarRuleOverride,
    RadarSettings,
    RadarStudentAbsence,
)
from app.models.rbac import Role
from app.models.session import UserSession
from app.models.user import User
from app.services.academic_service import create_subject, create_track
from app.services.auth_service import create_session
from app.services.radar_service import (
    RADAR_RULE_DEFAULTS,
    add_followup_note,
    assign_alert_followup,
    create_radar_override,
    create_student_absence,
    ensure_radar_defaults,
    get_daily_briefing,
    get_radar_dashboard_summary,
    list_radar_alerts,
    preview_rule_impact,
    reset_all_radar_rules,
    reset_radar_rule_to_default,
    run_radar_evaluation,
    run_radar_scheduler_tick,
    snooze_alert,
    update_alert_status,
    update_radar_global_settings,
    update_radar_rule_config,
)
from app.services.rbac_service import (
    designate_owner,
    set_staff_access_scope,
    sync_permissions_and_builtin_roles,
)
from app.services.user_service import create_student
from app.services.vps_approval_service import request_create_staff_approval
from tests.conftest import approve_request_via_vps


def _bootstrap_owner(db: Session, tutor_user: User) -> User:
    sync_permissions_and_builtin_roles(db)
    return designate_owner(db, username=tutor_user.username)


def _login(client: TestClient, db: Session, user: User) -> str:
    token, sess = create_session(db, user)
    client.cookies.set(SESSION_COOKIE_NAME, token)
    return sess.csrf_token


def _make_student(db: Session, username: str, *, grade: str = "12", track_id=None, days_ago: int = 30, active: bool = True) -> User:
    stu = create_student(
        db,
        username=username,
        full_name=f"Student {username}",
        password="StudentPassword123!",
        grade=grade,
    )
    stu.academic_track_id = track_id
    stu.is_active = active
    stu.created_at = now_utc() - timedelta(days=days_ago)
    db.commit()
    db.refresh(stu)
    return stu


def _make_plan(db: Session, student: User, tutor_id: uuid.UUID, start: date, end: date, title: str = "Plan") -> StudyPlan:
    plan = StudyPlan(
        student_id=student.id,
        tutor_id=tutor_id,
        title=title,
        start_date=start,
        end_date=end,
        status=PlanStatus.PUBLISHED.value,
    )
    db.add(plan)
    db.commit()
    db.refresh(plan)
    return plan


def _add_task(
    db: Session,
    plan: StudyPlan,
    student: User,
    subject_id: uuid.UUID,
    scheduled_date: date,
    *,
    completed: bool = False,
    completed_at: datetime | None = None,
    recommended_min: int = 60,
    actual_min: int | None = None,
    title: str = "Task",
) -> PlanAssignment:
    task = PlanAssignment(
        study_plan_id=plan.id,
        student_id=student.id,
        subject_id=subject_id,
        task_type=TaskType.STUDY.value if hasattr(TaskType, "STUDY") else TaskType.VIDEO.value,
        scheduled_date=scheduled_date,
        title=title,
        recommended_duration_minutes=recommended_min,
        is_completed=completed,
        completed_at=completed_at,
        actual_duration_minutes=actual_min,
    )
    db.add(task)
    db.commit()
    return task


def _add_session(db: Session, user: User, days_ago: int) -> None:
    dt = now_utc() - timedelta(days=days_ago)
    db.add(
        UserSession(
            user_id=user.id,
            token_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            csrf_token=uuid.uuid4().hex,
            expires_at=dt + timedelta(days=14),
            is_revoked=False,
            created_at=dt,
            last_seen_at=dt,
        )
    )
    db.commit()


def test_all_15_rules_detection_and_data_safety(db_session: Session, tutor_user: User):
    owner = _bootstrap_owner(db_session, tutor_user)
    ensure_radar_defaults(db_session)
    track = create_track(db_session, name="Math-Radar")
    subj = create_subject(db_session, name="Math", grades=["12"])
    track.subjects.append(subj)
    db_session.commit()

    fixed_now = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)  # Tuesday
    today = to_local(fixed_now).date()

    # Disable rest-day skipping on test setup only via default_rest_weekdays=[] for deterministic counts
    update_radar_global_settings(
        db_session,
        owner,
        radar_enabled=True,
        evaluation_interval_minutes=30,
        default_rest_weekdays=[],
        new_student_grace_days=3,
        daily_briefing_enabled=True,
        briefing_hour_local=8,
        in_app_notifications_enabled=True,
        external_notifications_enabled=False,
    )

    # Risk student: triggers no_study_activity, no_login, critical_completion (suppresses low_completion),
    # missing_study_reports, overdue_assignments, study_time_under_plan, declining_exam_scores, exam_score_drop,
    # missed_meetings, unanswered_qa, plan_expiring_soon, excessive_daily_study
    risk = _make_student(db_session, "risk_stu", track_id=track.id, days_ago=40)
    risk.created_at = fixed_now - timedelta(days=40)
    db_session.commit()
    _add_session(db_session, risk, days_ago=10)
    # Adjust session timestamps explicitly relative to fixed_now
    for s in db_session.query(UserSession).filter(UserSession.user_id == risk.id).all():
        s.created_at = fixed_now - timedelta(days=10)
        s.last_seen_at = fixed_now - timedelta(days=10)
    db_session.commit()

    plan_risk = _make_plan(db_session, risk, owner.id, today - timedelta(days=10), today + timedelta(days=1), "Expiring Plan")
    # 6 overdue uncompleted tasks across past 6 days (no reports)
    for d in range(1, 7):
        _add_task(db_session, plan_risk, risk, subj.id, today - timedelta(days=d), completed=False, recommended_min=60)
    # 1 completed task with excessive study (15h) 6 days ago? Wait: keep 6 overdue & 1 excessive today so completion=0%
    _add_task(db_session, plan_risk, risk, subj.id, today, completed=True, completed_at=fixed_now - timedelta(days=5), recommended_min=60, actual_min=900, title="Huge day")
    # Add 3 tasks 5-6 days ago with logged actual duration far below planned (10/100 min = 90% under)
    # Wait: keep them completed_at old so no_study_activity still triggers (days 1..4 empty -> 4 days)
    for d in (5, 6, 7):
        _add_task(db_session, plan_risk, risk, subj.id, today - timedelta(days=d), completed=False, recommended_min=100, actual_min=10, title="Under plan")

    # External exam series with 3 declining taraz values (7000 -> 6500 -> 5500 => >10% drop on last)
    exam = Exam(title="Konkur Series A", is_active=True)
    db_session.add(exam)
    db_session.flush()
    for idx, (days_back, taraz_val) in enumerate([(40, 7000), (25, 6500), (5, 5500)]):
        sess = ExamSession(exam_id=exam.id, date=today - timedelta(days=days_back), title=f"S{idx}")
        db_session.add(sess)
        db_session.flush()
        res = StudentExamResult(student_id=risk.id, exam_session_id=sess.id, taraz=taraz_val)
        db_session.add(res)
    # 2 missed meetings
    for d in (3, 9):
        db_session.add(
            TutorMeeting(
                tutor_id=owner.id,
                student_id=risk.id,
                start_time=fixed_now - timedelta(days=d),
                end_time=fixed_now - timedelta(days=d) + timedelta(minutes=30),
                duration_minutes=30,
                meeting_type=MeetingType.ONLINE,
                status=MeetingStatus.STUDENT_ABSENT.value,
            )
        )
    # 1 unanswered Q&A older than 48h
    db_session.add(
        QaQuestion(
            student_id=risk.id,
            subject_id=subj.id,
            title="Need help",
            status=QaQuestionStatus.NEW.value,
            first_response_at=None,
            created_at=fixed_now - timedelta(hours=60),
            last_message_at=fixed_now - timedelta(hours=60),
        )
    )
    db_session.commit()

    # Star student: excellent_completion & no_active_plan=False & missing duration NOT penalized
    star = _make_student(db_session, "star_stu", track_id=track.id, days_ago=40)
    star.created_at = fixed_now - timedelta(days=40)
    db_session.commit()
    db_session.add(
        UserSession(
            user_id=star.id,
            token_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            csrf_token=uuid.uuid4().hex,
            expires_at=fixed_now + timedelta(days=10),
            created_at=fixed_now,
            last_seen_at=fixed_now,
        )
    )
    star_plan = _make_plan(db_session, star, owner.id, today - timedelta(days=10), today + timedelta(days=10), "Active Plan")
    for d in range(1, 5):
        _add_task(
            db_session,
            star_plan,
            star,
            subj.id,
            today - timedelta(days=d),
            completed=True,
            completed_at=fixed_now - timedelta(days=d - 1),
            recommended_min=60,
            actual_min=None,  # Missing duration MUST NOT trigger study_time_under_plan
        )
    # Future assignment MUST NOT hurt completion
    _add_task(db_session, star_plan, star, subj.id, today + timedelta(days=2), completed=False, recommended_min=60)
    db_session.commit()

    # No-plan student
    noplan = _make_student(db_session, "noplan_stu", track_id=track.id, days_ago=30)
    noplan.created_at = fixed_now - timedelta(days=30)
    db_session.commit()
    _make_plan(db_session, noplan, owner.id, today - timedelta(days=14), today - timedelta(days=3), "Old Plan")

    # Newly enrolled student (grace period) & inactive student -> MUST produce zero alerts
    newbie = _make_student(db_session, "newbie_stu", track_id=track.id, days_ago=1)
    newbie.created_at = fixed_now - timedelta(days=1)
    inactive = _make_student(db_session, "inactive_stu", track_id=track.id, days_ago=60, active=False)
    inactive.created_at = fixed_now - timedelta(days=60)
    db_session.commit()

    # External Telegram must remain OFF by default
    settings_row = db_session.get(RadarSettings, 1)
    assert settings_row.external_notifications_enabled is False

    with patch("app.services.telegram_service.send_radar_telegram_notification") as mock_tg:
        stats = run_radar_evaluation(db_session, now=fixed_now, dispatch_notifications=True)
        assert mock_tg.call_count == 0
    assert stats["evaluated_students"] == 4  # inactive excluded

    risk_keys = {a.rule_key for a in db_session.query(RadarAlert).filter(RadarAlert.student_id == risk.id).all()}
    for expected in (
        "no_study_activity",
        "no_login",
        "critical_completion",
        "missing_study_reports",
        "declining_exam_scores",
        "exam_score_drop",
        "study_time_under_plan",
        "overdue_assignments",
        "missed_meetings",
        "unanswered_qa",
        "plan_expiring_soon",
        "excessive_daily_study",
    ):
        assert expected in risk_keys, f"Missing rule {expected} in {risk_keys}"
    # low_completion suppressed when critical_completion fires
    assert "low_completion" not in risk_keys

    star_keys = {a.rule_key for a in db_session.query(RadarAlert).filter(RadarAlert.student_id == star.id).all()}
    assert "excellent_completion" in star_keys
    assert "study_time_under_plan" not in star_keys
    assert "low_completion" not in star_keys

    noplan_keys = {a.rule_key for a in db_session.query(RadarAlert).filter(RadarAlert.student_id == noplan.id).all()}
    assert "no_active_plan" in noplan_keys

    assert db_session.query(RadarAlert).filter(RadarAlert.student_id == newbie.id).count() == 0
    assert db_session.query(RadarAlert).filter(RadarAlert.student_id == inactive.id).count() == 0

    # Verify idempotent re-run creates ZERO duplicate alerts
    stats2 = run_radar_evaluation(db_session, now=fixed_now + timedelta(minutes=30), dispatch_notifications=False)
    assert stats2["created"] == 0


def test_overrides_exclusions_preview_absences_and_reset(db_session: Session, tutor_user: User):
    owner = _bootstrap_owner(db_session, tutor_user)
    track = create_track(db_session, name="Bio-Radar")
    subj = create_subject(db_session, name="Bio", grades=["11"])
    track.subjects.append(subj)
    db_session.commit()

    fixed_now = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
    today = to_local(fixed_now).date()

    stu = _make_student(db_session, "ov_stu", grade="11", track_id=track.id, days_ago=30)
    stu.created_at = fixed_now - timedelta(days=30)
    db_session.commit()
    plan = _make_plan(db_session, stu, owner.id, today - timedelta(days=10), today + timedelta(days=10))
    for d in range(1, 5):
        _add_task(db_session, plan, stu, subj.id, today - timedelta(days=d), completed=False)

    # Preview impact MUST NOT mutate DB
    before_count = db_session.query(RadarAlert).count()
    preview = preview_rule_impact(
        db_session,
        "overdue_assignments",
        {"threshold_value": 3, "is_enabled": True, "evaluation_period_days": 14, "min_observations": 1},
        actor=owner,
    )
    assert preview["affected_count"] == 1
    assert db_session.query(RadarAlert).count() == before_count

    # Group override lowers threshold to 10 (no trigger), student override overrides group back to 2 (triggers!)
    create_radar_override(
        db_session, owner, rule_key="overdue_assignments", scope_type="group", grade="11", threshold_value=10.0
    )
    run_radar_evaluation(db_session, now=fixed_now, dispatch_notifications=False)
    assert (
        db_session.query(RadarAlert)
        .filter(RadarAlert.student_id == stu.id, RadarAlert.rule_key == "overdue_assignments", RadarAlert.status == "open")
        .count()
        == 0
    )

    create_radar_override(
        db_session, owner, rule_key="overdue_assignments", scope_type="student", student_id=stu.id, threshold_value=2.0
    )
    run_radar_evaluation(db_session, now=fixed_now, dispatch_notifications=False)
    assert (
        db_session.query(RadarAlert)
        .filter(RadarAlert.student_id == stu.id, RadarAlert.rule_key == "overdue_assignments", RadarAlert.status == "open")
        .count()
        == 1
    )

    # Approved absence covering the task dates clears the overdue alert automatically!
    create_student_absence(
        db_session,
        owner,
        student_id=stu.id,
        start_date=today - timedelta(days=6),
        end_date=today,
        reason="Medical leave",
    )
    run_radar_evaluation(db_session, now=fixed_now + timedelta(hours=1), dispatch_notifications=False)
    alert = (
        db_session.query(RadarAlert)
        .filter(RadarAlert.student_id == stu.id, RadarAlert.rule_key == "overdue_assignments")
        .one()
    )
    assert alert.status == RadarAlertStatus.AUTO_RESOLVED.value
    assert alert.is_improved_resolution is True

    # Reset single rule & reset all
    update_radar_rule_config(
        db_session,
        owner,
        "no_login",
        is_enabled=False,
        threshold_value=12,
        evaluation_period_days=20,
        priority="low",
        min_observations=0,
        notify_in_app=False,
        notify_external=False,
        repeat_interval_hours=48,
        cooldown_hours=72,
        respect_rest_days=False,
    )
    r = reset_radar_rule_to_default(db_session, owner, "no_login")
    assert r.is_enabled is True and r.threshold_value == 5.0
    reset_all_radar_rules(db_session, owner)
    assert db_session.query(RadarRuleOverride).count() == 0
    assert db_session.query(RadarAuditLog).count() >= 5


def test_lifecycle_cooldown_snooze_and_scheduler_tick(db_session: Session, tutor_user: User):
    owner = _bootstrap_owner(db_session, tutor_user)
    stu = _make_student(db_session, "life_stu", days_ago=30)
    t0 = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
    stu.created_at = t0 - timedelta(days=30)
    db_session.commit()

    res = run_radar_scheduler_tick(db_session, now=t0)
    assert res["ran_evaluation"] is True
    assert res["ran_briefing"] is True

    # Immediate repeat tick MUST NOT re-evaluate or re-send briefing
    res2 = run_radar_scheduler_tick(db_session, now=t0 + timedelta(minutes=2))
    assert res2["ran_evaluation"] is False
    assert res2["ran_briefing"] is False

    alert = (
        db_session.query(RadarAlert)
        .filter(RadarAlert.student_id == stu.id, RadarAlert.rule_key == "no_login")
        .one()
    )
    # Snooze then expire -> auto re-opens
    snooze_alert(db_session, owner, alert.id, hours=2, note="Call tomorrow")
    assert alert.status == "snoozed"
    alert.snoozed_until = t0 + timedelta(hours=2)
    db_session.commit()
    run_radar_evaluation(db_session, now=t0 + timedelta(hours=3), dispatch_notifications=False)
    db_session.refresh(alert)
    assert alert.status == "open"

    # Manual resolve -> cooldown prevents immediate recreation
    update_alert_status(db_session, owner, alert.id, new_status="resolved", note="Contacted parent")
    alert.resolved_at = t0 + timedelta(hours=3, minutes=30)
    db_session.commit()
    stats_cd = run_radar_evaluation(db_session, now=t0 + timedelta(hours=4), dispatch_notifications=False)
    assert stats_cd["skipped_cooldown"] >= 1


def test_rbac_scope_isolation_and_ui_routes(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    vps_private_key: str,
):
    owner = _bootstrap_owner(db_session, tutor_user)
    s_in = _make_student(db_session, "in_scope_stu", grade="12", days_ago=25)
    s_out = _make_student(db_session, "out_scope_stu", grade="10", days_ago=25)
    run_radar_evaluation(db_session, dispatch_notifications=False)

    # Create filtered-scope advisor (grade 12 only)
    adv_role = db_session.query(Role).filter(Role.slug == "academic_advisor").one()
    req_adv = request_create_staff_approval(
        db_session,
        owner,
        username="adv_radar",
        full_name="Advisor 12",
        password="AdvisorPassword123!",
        role_ids=[adv_role.id],
        scope_type="filtered",
        allowed_grades=["12"],
    )
    adv = approve_request_via_vps(db_session, req_adv.request_code, vps_private_key)
    advisor = db_session.get(User, adv.result_user_id)

    adv_alerts = list_radar_alerts(db_session, advisor)["items"]
    assert all(a.student_id == s_in.id for a in adv_alerts)
    assert any(a.student_id == s_in.id for a in adv_alerts)

    # Owner UI routes render cleanly
    csrf = _login(client, db_session, owner)
    for url in ("/tutor/radar", "/tutor/radar/briefing", "/tutor/radar/history", "/tutor/radar/settings", "/tutor/students"):
        resp = client.get(url)
        assert resp.status_code == 200, f"{url} returned {resp.status_code}"

    # Preview API works with CSRF
    p_resp = client.post(
        "/tutor/radar/settings/rules/no_login/preview",
        headers={"X-CSRF-Token": csrf},
        json={"threshold_value": 5, "is_enabled": True},
    )
    assert p_resp.status_code == 200
    assert p_resp.json()["affected_count"] >= 2

    # Teacher blocked (403)
    t_role = db_session.query(Role).filter(Role.slug == "teacher").one()
    req_t = request_create_staff_approval(
        db_session,
        owner,
        username="teacher_radar_block",
        full_name="Teacher Blocked",
        password="TeacherPassword123!",
        role_ids=[t_role.id],
        scope_type="none",
    )
    t_res = approve_request_via_vps(db_session, req_t.request_code, vps_private_key)
    teacher = db_session.get(User, t_res.result_user_id)
    _login(client, db_session, teacher)
    assert client.get("/tutor/radar").status_code == 403
    assert client.get("/tutor/radar/settings").status_code == 403

    # Student blocked (403)
    _login(client, db_session, s_in)
    assert client.get("/tutor/radar").status_code == 403
    assert client.get("/tutor/radar/briefing").status_code == 403


def test_alembic_radar_migration_roundtrip(tmp_path):
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "radar_mig.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file.as_posix()}")

    command.upgrade(cfg, "head")
    eng = create_engine(f"sqlite:///{db_file.as_posix()}")
    tables = set(inspect(eng).get_table_names())
    expected = {
        "radar_settings",
        "radar_rule_configs",
        "radar_rule_overrides",
        "radar_student_absences",
        "radar_alerts",
        "radar_followups",
        "radar_audit_logs",
    }
    assert expected.issubset(tables)
    assert not detect_destructive_operations("b2d3e4f5a6b7")

    command.downgrade(cfg, "a1c2d3e4f5a6")
    tables_after_down = set(inspect(eng).get_table_names())
    assert expected.isdisjoint(tables_after_down)

    command.upgrade(cfg, "head")
    assert expected.issubset(set(inspect(eng).get_table_names()))
    eng.dispose()

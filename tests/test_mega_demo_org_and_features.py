"""End-to-end verification of the updated Mega Demo Generator, Org Tree isolation & surgical cleanup."""
from __future__ import annotations

import random

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.billing import IncomingPaymentSms, Invoice
from app.models.bug_report import BugReport, ErrorGroup, ErrorOccurrence
from app.models.comparison import SavedComparisonGroup
from app.models.exam_analysis import ExamQuestionAnalysis
from app.models.org_chart import (
    OrgDelegation,
    OrgDepartment,
    OrgMembership,
    OrgPosition,
    OrgRelationship,
    OrgStaffProfile,
    OrgStudentTeamHistory,
    OrgTeam,
)
from app.models.qa import QaQuestion, TeacherProfile, TeacherSubjectAssignment
from app.models.radar import RadarAlert, RadarFollowup
from app.models.rbac import StaffApprovalRequest, StaffStudentAssignment
from app.models.subject import Subject
from app.models.user import User, UserRole
from app.models.workspace_ux import CommandPaletteItem
from scripts.demo_cleanup import cleanup_demo_data
from scripts.demo_mega_common import SCALE_PRESETS, MegaStats
from scripts.demo_mega_curriculum import (
    ensure_curriculum,
    generate_books_and_courses,
    generate_students,
    resolve_or_create_tutor,
)
from scripts.demo_mega_engagement import (
    generate_conversations_and_messages,
    generate_meetings_and_scheduler,
)
from scripts.demo_mega_exams import (
    generate_external_and_historical_exams,
    generate_practice_exams_and_attempts,
)
from scripts.demo_mega_features import (
    generate_billing_and_invoices,
    generate_bug_reporting_demo,
    generate_comparison_and_ux,
    generate_exam_question_analyses,
    generate_smart_radar,
    generate_teachers_and_qa,
)
from scripts.demo_mega_org import generate_org_tree_and_teams
from scripts.demo_mega_plans import generate_plans_and_assignments
from app.services.org_chart_service import build_org_chart_payload
from app.services.rbac_service import can_perform_on_student, get_effective_permissions
from app.services.teacher_service import find_eligible_teachers


def test_mega_demo_org_tree_features_isolation_and_cleanup(db_session: Session, tutor_user: User, tmp_path, monkeypatch):
    # Redirect uploads to tmp_path so tests never touch workspace uploads/
    monkeypatch.setattr("app.core.storage.get_upload_base_path", lambda: tmp_path)
    monkeypatch.setattr("scripts.demo_mega_common.get_upload_base_path", lambda: tmp_path)
    monkeypatch.setattr("scripts.demo_cleanup.get_upload_base_path", lambda: tmp_path)

    # Create a real non-demo department and real student to confirm cleanup leaves them untouched
    real_dept = OrgDepartment(name="Real Dept", name_en="Real Dept", slug="real-hq-dept", description="Keep me")
    real_stu = User(
        username="real_stu_keep",
        hashed_password="x",
        role=UserRole.STUDENT,
        full_name="Real Student",
        grade="12",
        is_active=True,
    )
    db_session.add_all([real_dept, real_stu])
    db_session.commit()

    scale = SCALE_PRESETS["standard"]
    rng = random.Random(42)
    stats = MegaStats()

    owner, created_demo_owner = resolve_or_create_tutor(db_session, stats, rng)
    assert owner.id == tutor_user.id and created_demo_owner is False
    tracks_by_key, subjects_by_name = ensure_curriculum(db_session, stats)
    catalog = generate_books_and_courses(db_session, scale, rng, stats, tracks_by_key, subjects_by_name)
    profiles = generate_students(db_session, scale, rng, stats, catalog)
    org_ctx = generate_org_tree_and_teams(db_session, rng, stats, owner, created_demo_owner, profiles, catalog)
    generate_plans_and_assignments(db_session, scale, rng, stats, owner, profiles, catalog)
    generate_external_and_historical_exams(db_session, scale, rng, stats, owner, profiles, catalog)
    generate_practice_exams_and_attempts(db_session, scale, rng, stats, profiles, catalog)
    generate_exam_question_analyses(db_session, rng, stats, profiles, catalog)
    generate_meetings_and_scheduler(db_session, scale, rng, stats, owner, profiles)
    generate_conversations_and_messages(db_session, scale, rng, stats, owner, profiles)
    generate_teachers_and_qa(db_session, scale, rng, stats, org_ctx, profiles, catalog)
    generate_smart_radar(db_session, scale, rng, stats, org_ctx, profiles)
    generate_billing_and_invoices(db_session, scale, rng, stats, org_ctx, profiles)
    generate_comparison_and_ux(db_session, rng, stats, org_ctx)
    generate_bug_reporting_demo(db_session, rng, stats, org_ctx, profiles)
    db_session.commit()

    # Verify Org Chart payload builds cleanly with all demo teams, vacancies & statuses
    chart = build_org_chart_payload(db_session, owner)
    assert len(chart["departments"]) >= 9
    assert len(chart["teams"]) >= 5
    rel_statuses = {r["status"] for r in chart["relationships"]}
    assert {"active", "pending_vps", "suspended"}.issubset(rel_statuses)
    assert len(chart["delegations"]) >= 2

    # Verify strict pair-wise isolation across generated advisor teams
    adv_sen = org_ctx.advisors_by_key["adv_senior"]
    adv_math = org_ctx.advisors_by_key["adv_math"]
    adv_hum = org_ctx.advisors_by_key["adv_hum"]
    adv_b10 = org_ctx.advisors_by_key["adv_base10"]

    sen_stu = org_ctx.students_by_advisor_id[adv_sen.id][0]
    math_stu = org_ctx.students_by_advisor_id[adv_math.id][0]
    hum_stu = org_ctx.students_by_advisor_id[adv_hum.id][0]
    b10_stu = org_ctx.students_by_advisor_id[adv_b10.id][0]
    owner_stu = org_ctx.students_by_advisor_id[owner.id][0]

    sen_asst = org_ctx.staff_by_key["adv_senior_asst"]
    assert can_perform_on_student(db_session, sen_asst, "plans.edit", sen_stu.id) is True
    assert can_perform_on_student(db_session, sen_asst, "plans.edit", math_stu.id) is False
    assert can_perform_on_student(db_session, sen_asst, "plans.edit", hum_stu.id) is False
    assert can_perform_on_student(db_session, sen_asst, "plans.edit", owner_stu.id) is False

    # Senior advisor supervision is read-only and non-transitive
    assert can_perform_on_student(db_session, adv_sen, "students.view", math_stu.id) is True
    assert can_perform_on_student(db_session, adv_sen, "plans.edit", math_stu.id) is False

    # Grade-12 filtered assistant sees only grade-12 students in senior advisor's team
    sen_asst2 = org_ctx.staff_by_key["adv_senior_asst2"]
    sen_g12 = next(s for s in org_ctx.students_by_advisor_id[adv_sen.id] if s.grade == "12")
    sen_g10_or_11 = next(s for s in org_ctx.students_by_advisor_id[adv_sen.id] if s.grade != "12")
    assert can_perform_on_student(db_session, sen_asst2, "students.view", sen_g12.id) is True
    assert can_perform_on_student(db_session, sen_asst2, "students.view", sen_g10_or_11.id) is False

    # Scheduling manager scoped strictly to own advisor
    math_sched = org_ctx.staff_by_key["adv_math_sched"]
    assert can_perform_on_student(db_session, math_sched, "meetings.approve", math_stu.id) is True
    assert can_perform_on_student(db_session, math_sched, "meetings.approve", sen_stu.id) is False

    # Pending VPS & suspended assistants have ZERO permissions
    assert not get_effective_permissions(db_session, org_ctx.staff_by_key["adv_math_fin_pending"])
    assert not get_effective_permissions(db_session, org_ctx.staff_by_key["hum_temp_asst"])

    # Shared ops: billing on Math, read-only students.view on Humanities, NO plans.edit on either
    shared_ops = org_ctx.staff_by_key["shared_ops"]
    assert can_perform_on_student(db_session, shared_ops, "billing.issue", math_stu.id) is True
    assert can_perform_on_student(db_session, shared_ops, "billing.issue", hum_stu.id) is False
    assert can_perform_on_student(db_session, shared_ops, "students.view", hum_stu.id) is True
    assert can_perform_on_student(db_session, shared_ops, "plans.edit", hum_stu.id) is False

    # Teachers routing isolation
    bio_subj = db_session.execute(select(Subject).where(Subject.name == "زیستشناسی")).scalar_one()
    phys_subj = db_session.execute(select(Subject).where(Subject.name == "فیزیک")).scalar_one()
    tch_bio = org_ctx.teachers_by_key["tch_bio"]
    tch_phys_shared = org_ctx.teachers_by_key["tch_shared_phys"]
    tch_global = org_ctx.teachers_by_key["teacher_global"]

    assert tch_bio.id in {e["user"].id for e in find_eligible_teachers(db_session, student=sen_stu, subject_id=bio_subj.id)}
    assert tch_bio.id not in {e["user"].id for e in find_eligible_teachers(db_session, student=math_stu, subject_id=bio_subj.id)}

    phys_owner = {e["user"].id for e in find_eligible_teachers(db_session, student=owner_stu, subject_id=phys_subj.id)}
    phys_sen = {e["user"].id for e in find_eligible_teachers(db_session, student=sen_stu, subject_id=phys_subj.id)}
    phys_math = {e["user"].id for e in find_eligible_teachers(db_session, student=math_stu, subject_id=phys_subj.id)}
    phys_hum = {e["user"].id for e in find_eligible_teachers(db_session, student=hum_stu, subject_id=phys_subj.id)}
    phys_b10 = {e["user"].id for e in find_eligible_teachers(db_session, student=b10_stu, subject_id=phys_subj.id)}

    assert tch_phys_shared.id in phys_owner and tch_phys_shared.id in phys_sen and tch_phys_shared.id in phys_math
    assert tch_phys_shared.id not in phys_hum and tch_phys_shared.id not in phys_b10
    assert tch_global.id in phys_owner and tch_global.id in phys_hum and tch_global.id in phys_b10

    # Verify new domains populated
    assert db_session.query(QaQuestion).count() > 0
    assert db_session.query(TeacherProfile).count() == 5
    assert db_session.query(TeacherSubjectAssignment).count() > 0
    assert db_session.query(RadarAlert).count() > 0
    assert db_session.query(RadarFollowup).count() > 0
    assert db_session.query(Invoice).count() > 0
    assert db_session.query(IncomingPaymentSms).count() >= 3
    assert db_session.query(ExamQuestionAnalysis).count() > 0
    assert db_session.query(SavedComparisonGroup).count() >= 4
    assert db_session.query(CommandPaletteItem).count() > 0
    assert db_session.query(ErrorGroup).count() == 6
    assert db_session.query(ErrorOccurrence).count() >= 12
    assert db_session.query(BugReport).count() == 6
    assert db_session.query(StaffApprovalRequest).count() == 1

    # Surgical cleanup removes ALL demo rows while preserving real Owner, real Dept, and real Student
    cleanup_demo_data(db_session)
    assert db_session.query(User).filter(User.id == tutor_user.id).count() == 1
    assert db_session.query(User).filter(User.id == real_stu.id).count() == 1
    assert db_session.query(OrgDepartment).filter(OrgDepartment.id == real_dept.id).count() == 1
    assert db_session.query(User).filter(User.username.startswith("mega_")).count() == 0
    assert db_session.query(OrgDepartment).filter(OrgDepartment.slug.startswith("demo-")).count() == 0
    assert db_session.query(OrgPosition).count() == 0
    assert db_session.query(OrgRelationship).count() == 0
    assert db_session.query(OrgTeam).count() == 0
    assert db_session.query(OrgDelegation).count() == 0
    assert db_session.query(OrgMembership).count() == 0
    assert db_session.query(OrgStaffProfile).count() == 0
    assert db_session.query(OrgStudentTeamHistory).count() == 0
    assert db_session.query(StaffApprovalRequest).count() == 0
    assert db_session.query(StaffStudentAssignment).count() == 0
    assert db_session.query(QaQuestion).count() == 0
    assert db_session.query(TeacherProfile).count() == 0
    assert db_session.query(RadarAlert).count() == 0
    assert db_session.query(Invoice).count() == 0
    assert db_session.query(IncomingPaymentSms).count() == 0
    assert db_session.query(ExamQuestionAnalysis).count() == 0
    assert db_session.query(SavedComparisonGroup).count() == 0
    assert db_session.query(CommandPaletteItem).count() == 0
    assert db_session.query(ErrorGroup).count() == 0
    assert db_session.query(BugReport).count() == 0

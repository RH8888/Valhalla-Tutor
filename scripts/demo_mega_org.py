"""Organization chart, RBAC staff, advisor teams, relationships, delegations & approvals for mega demo."""
from __future__ import annotations

import hashlib
import json
import random
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.core.security import hash_password
from app.core.timezone import now_utc
from app.models.org_chart import (
    OrgAuditLog,
    OrgDelegation,
    OrgDepartment,
    OrgMembership,
    OrgPosition,
    OrgRelationship,
    OrgRelationshipTemplate,
    OrgStaffProfile,
    OrgStudentTeamHistory,
    OrgTeam,
)
from app.models.rbac import (
    AccessScopeType,
    ApprovalOperationType,
    ApprovalRequestStatus,
    RbacAuditLog,
    Role,
    StaffAccessScope,
    StaffApprovalRequest,
    StaffStudentAssignment,
    StaffUserRole,
)
from app.models.user import User, UserRole
from app.services.org_chart_service import get_org_settings
from app.services.org_relationship_service import ensure_default_relationship_templates
from app.services.rbac_service import sync_permissions_and_builtin_roles
from scripts.demo_mega_common import (
    DEFAULT_DEMO_PASSWORD,
    DEMO_EMAIL_DOMAIN,
    DEMO_TAG_MARKER,
    MegaStats,
    batched_insert,
    deterministic_uuid,
)
from scripts.demo_mega_curriculum import ResourceCatalog, StudentProfile


@dataclass
class OrgDemoContext:
    owner: User
    staff_by_key: dict[str, User]
    advisors_by_key: dict[str, User]
    teachers_by_key: dict[str, User]
    advisor_by_student_id: dict[uuid.UUID, User]
    students_by_advisor_id: dict[uuid.UUID, list[User]]
    departments_by_slug: dict[str, OrgDepartment]
    team_by_advisor_id: dict[uuid.UUID, OrgTeam]
    transferred_student_ids: list[uuid.UUID]


def _canonical_sha256(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _create_staff_user(
    db: Session,
    rng: random.Random,
    *,
    username: str,
    full_name: str,
    hashed_pwd: str,
    created_at,
    is_active: bool = True,
) -> User:
    u = User(
        id=deterministic_uuid(rng),
        username=username,
        email=f"{username}@{DEMO_EMAIL_DOMAIN}",
        hashed_password=hashed_pwd,
        role=UserRole.TUTOR,
        full_name=full_name[:100],
        timezone="Asia/Tehran",
        is_owner=False,
        is_active=is_active,
        rbac_version=1,
        created_at=created_at,
        updated_at=created_at,
    )
    db.add(u)
    return u


def generate_org_tree_and_teams(
    db: Session,
    rng: random.Random,
    stats: MegaStats,
    owner: User,
    created_demo_owner: bool,
    profiles: list[StudentProfile],
    catalog: ResourceCatalog,
) -> OrgDemoContext:
    """Create a rich realistic org chart with central Owner-only staff and 4 isolated advisor teams.

    Every advisor team has its own assistant(s), scheduling manager, and (where applicable)
    finance manager and subject teacher(s) wired exclusively through `OrgRelationship` records
    so pair-wise RBAC scoping, dynamic rosters, fixed `selected` rosters, grade filtering,
    read-only supervision (non-transitivity), pending VPS approval, suspended links, and
    historical read-only access after student transfers all light up in the Org Chart Studio.
    """
    now = now_utc()
    hashed_pwd = hash_password(DEFAULT_DEMO_PASSWORD)

    # 1. Ensure built-in RBAC catalog, OrgSettings singleton, and relationship templates exist.
    sync_permissions_and_builtin_roles(db, commit=False)
    get_org_settings(db)
    ensure_default_relationship_templates(db)

    roles_by_slug = {r.slug: r for r in db.query(Role).all()}
    templates_by_slug = {t.slug: t for t in db.query(OrgRelationshipTemplate).all()}

    # If we created a fresh demo Owner, ensure it holds the `owner` role & ALL scope.
    if created_demo_owner and "owner" in roles_by_slug:
        owner_role = roles_by_slug["owner"]
        if not db.query(StaffUserRole).filter_by(user_id=owner.id, role_id=owner_role.id).first():
            db.add(StaffUserRole(user_id=owner.id, role_id=owner_role.id, assigned_by_id=owner.id))
        if not db.query(StaffAccessScope).filter_by(user_id=owner.id).first():
            db.add(
                StaffAccessScope(
                    user_id=owner.id,
                    scope_type=AccessScopeType.ALL.value,
                    updated_by_id=owner.id,
                )
            )
        db.flush()

    # 2. Define staff accounts (central Owner-only roles + 4 isolated advisor teams + shared specialists).
    staff_specs: list[dict[str, Any]] = [
        # --- Central / Owner-Only Staff ---
        {
            "key": "admin",
            "username": "mega_admin",
            "full_name": "سارا رضوی (مدیر کل)",
            "role_slug": "general_admin",
            "scope_type": AccessScopeType.ALL.value,
            "job_fa": "مدیر کل عملیاتی",
            "job_en": "General Operations Admin",
            "dept": "demo-ops",
            "pos": "ops_gm",
            "manager": "owner",
            "status": "active",
            "capacity": None,
        },
        {
            "key": "finance_hq",
            "username": "mega_finance_hq",
            "full_name": "مهدی قاسمی (مدیر مالی)",
            "role_slug": "financial_manager",
            "scope_type": AccessScopeType.ALL.value,
            "job_fa": "مدیر مالی مرکزی",
            "job_en": "Central Finance Manager",
            "dept": "demo-sup",
            "pos": "sup_fin",
            "manager": "admin",
            "status": "active",
            "capacity": None,
        },
        {
            "key": "exam_mgr",
            "username": "mega_exam_mgr",
            "full_name": "نازنین احمدی (مدیر آزمون)",
            "role_slug": "exam_manager",
            "scope_type": AccessScopeType.ALL.value,
            "job_fa": "مدیر آزمون و کارنامه",
            "job_en": "Exam & Assessment Manager",
            "dept": "demo-sup",
            "pos": "sup_exam",
            "manager": "admin",
            "status": "active",
            "capacity": None,
        },
        {
            "key": "content_mgr",
            "username": "mega_content_mgr",
            "full_name": "آرش کریمی (مدیر محتوا)",
            "role_slug": "content_manager",
            "scope_type": AccessScopeType.NONE.value,
            "job_fa": "مدیر منابع و محتوا",
            "job_en": "Curriculum & Content Manager",
            "dept": "demo-sup",
            "pos": "sup_content",
            "manager": "admin",
            "status": "active",
            "capacity": None,
        },
        {
            "key": "support_hq",
            "username": "mega_support_hq",
            "full_name": "ریحانه نادری (پشتیبانی)",
            "role_slug": "support_agent",
            "scope_type": AccessScopeType.ASSIGNED.value,
            "job_fa": "کارشناس پشتیبانی مرکزی",
            "job_en": "Central Support Agent",
            "dept": "demo-sup",
            "pos": "sup_agent",
            "manager": "admin",
            "status": "active",
            "capacity": 40,
        },
        {
            "key": "analyst",
            "username": "mega_analyst",
            "full_name": "پویا توکلی (تحلیلگر)",
            "role_slug": "read_only_analyst",
            "scope_type": AccessScopeType.ALL.value,
            "job_fa": "تحلیلگر داده (فقط‌خواندنی)",
            "job_en": "Read-only Academic Analyst",
            "dept": "demo-ops",
            "pos": "ops_analyst",
            "manager": "owner",
            "status": "active",
            "capacity": None,
        },
        {
            "key": "developer",
            "username": "mega_developer",
            "full_name": "کسری باقری (توسعه‌دهنده)",
            "role_slug": "developer",
            "scope_type": AccessScopeType.NONE.value,
            "job_fa": "مهندس نرم‌افزار و پایداری",
            "job_en": "Platform Developer",
            "dept": "demo-dev",
            "pos": "dev_lead",
            "manager": "owner",
            "status": "active",
            "capacity": None,
        },
        # --- Owner's Own Team Helpers (zero base role -> access strictly via Owner relationship) ---
        {
            "key": "owner_asst",
            "username": "mega_owner_asst",
            "full_name": "نگار شریفی (دستیار مالک)",
            "role_slug": None,
            "scope_type": AccessScopeType.NONE.value,
            "job_fa": "دستیار اختصاصی مالک",
            "job_en": "Owner's Assistant",
            "dept": "demo-ops",
            "pos": "ops_asst",
            "manager": "owner",
            "status": "active",
            "capacity": 25,
        },
        {
            "key": "owner_sched",
            "username": "mega_owner_sched",
            "full_name": "بهراد مرادی (زمان‌بندی مالک)",
            "role_slug": None,
            "scope_type": AccessScopeType.NONE.value,
            "job_fa": "مدیر زمان‌بندی مالک",
            "job_en": "Owner's Scheduling Manager",
            "dept": "demo-ops",
            "pos": "ops_sched",
            "manager": "owner",
            "status": "active",
            "capacity": None,
        },
        {
            "key": "teacher_global",
            "username": "mega_tch_global",
            "full_name": "استاد فرهاد موسوی (دبیر عمومی)",
            "role_slug": "teacher",
            "scope_type": AccessScopeType.NONE.value,
            "job_fa": "سرگروه علمی و دبیر عمومی",
            "job_en": "Head Global Subject Teacher",
            "dept": "demo-tch",
            "pos": "tch_head",
            "manager": "owner",
            "status": "active",
            "capacity": None,
            "is_teacher": True,
        },
        # --- Advisor #1: Senior Advisor (تجربی) ---
        {
            "key": "adv_senior",
            "username": "mega_adv_senior",
            "full_name": "دکتر مریم حسینی (مشاور ارشد تجربی)",
            "role_slug": "academic_advisor",
            "scope_type": AccessScopeType.ASSIGNED.value,
            "job_fa": "مشاور ارشد گروه تجربی",
            "job_en": "Senior Experimental Advisor",
            "dept": "demo-adv-exp",
            "pos": "exp_lead",
            "manager": "owner",
            "status": "active",
            "capacity": 90,
            "is_advisor": True,
        },
        {
            "key": "adv_senior_asst",
            "username": "mega_adv_senior_asst",
            "full_name": "هستی جعفری (دستیار تجربی)",
            "role_slug": None,
            "scope_type": AccessScopeType.NONE.value,
            "job_fa": "دستیار اول مشاور تجربی",
            "job_en": "Experimental Advisor Assistant",
            "dept": "demo-adv-exp",
            "pos": "exp_asst",
            "manager": "adv_senior",
            "status": "active",
            "capacity": 60,
        },
        {
            "key": "adv_senior_asst2",
            "username": "mega_adv_senior_asst2",
            "full_name": "کیمیا رحیمی (دستیار دوازدهم تجربی)",
            "role_slug": None,
            "scope_type": AccessScopeType.NONE.value,
            "job_fa": "دستیار ویژه پایه دوازدهم",
            "job_en": "Grade 12 Assistant (Filtered)",
            "dept": "demo-adv-exp",
            "pos": "exp_asst",
            "manager": "adv_senior",
            "status": "active",
            "capacity": 35,
        },
        {
            "key": "adv_senior_sched",
            "username": "mega_adv_senior_sched",
            "full_name": "عرفان یزدانی (زمان‌بندی تجربی)",
            "role_slug": None,
            "scope_type": AccessScopeType.NONE.value,
            "job_fa": "مدیر زمان‌بندی تیم تجربی",
            "job_en": "Experimental Team Scheduler",
            "dept": "demo-adv-exp",
            "pos": "exp_sched",
            "manager": "adv_senior",
            "status": "active",
            "capacity": None,
        },
        {
            "key": "adv_senior_fin",
            "username": "mega_adv_senior_fin",
            "full_name": "سپهر اکبری (مالی تیم تجربی)",
            "role_slug": None,
            "scope_type": AccessScopeType.NONE.value,
            "job_fa": "مدیر مالی تیم تجربی",
            "job_en": "Experimental Team Finance",
            "dept": "demo-adv-exp",
            "pos": "exp_fin",
            "manager": "adv_senior",
            "status": "active",
            "capacity": None,
        },
        {
            "key": "tch_bio",
            "username": "mega_tch_bio",
            "full_name": "استاد آوا حیدری (دبیر زیست تیم تجربی)",
            "role_slug": "teacher",
            "scope_type": AccessScopeType.NONE.value,
            "job_fa": "دبیر زیست‌شناسی تیم تجربی",
            "job_en": "Experimental Team Biology Teacher",
            "dept": "demo-tch",
            "pos": "tch_bio",
            "manager": "teacher_global",
            "status": "active",
            "capacity": None,
            "is_teacher": True,
        },
        # --- Advisor #2: Math Advisor (ریاضی) ---
        {
            "key": "adv_math",
            "username": "mega_adv_math",
            "full_name": "مهندس علی صادقی (مشاور ریاضی)",
            "role_slug": "academic_advisor",
            "scope_type": AccessScopeType.ASSIGNED.value,
            "job_fa": "مشاور گروه ریاضی و فیزیک",
            "job_en": "Mathematics Advisor",
            "dept": "demo-adv-math",
            "pos": "math_lead",
            "manager": "adv_senior",
            "status": "active",
            "capacity": 80,
            "is_advisor": True,
        },
        {
            "key": "adv_math_asst",
            "username": "mega_adv_math_asst",
            "full_name": "دانیال سلیمانی (دستیار ریاضی)",
            "role_slug": None,
            "scope_type": AccessScopeType.NONE.value,
            "job_fa": "دستیار مشاور ریاضی",
            "job_en": "Math Advisor Assistant",
            "dept": "demo-adv-math",
            "pos": "math_asst",
            "manager": "adv_math",
            "status": "active",
            "capacity": 50,
        },
        {
            "key": "adv_math_sched",
            "username": "mega_adv_math_sched",
            "full_name": "ملیکا فرهادی (زمان‌بندی ریاضی)",
            "role_slug": None,
            "scope_type": AccessScopeType.NONE.value,
            "job_fa": "مدیر زمان‌بندی تیم ریاضی",
            "job_en": "Math Team Scheduler",
            "dept": "demo-adv-math",
            "pos": "math_sched",
            "manager": "adv_math",
            "status": "active",
            "capacity": None,
        },
        {
            "key": "adv_math_fin_pending",
            "username": "mega_adv_math_fin",
            "full_name": "شایان کاظمی (مالی ریاضی - منتظر VPS)",
            "role_slug": None,
            "scope_type": AccessScopeType.NONE.value,
            "job_fa": "مدیر مالی تیم ریاضی (در انتظار تأیید)",
            "job_en": "Math Team Finance (Pending VPS)",
            "dept": "demo-adv-math",
            "pos": "math_fin",
            "manager": "adv_math",
            "status": "active",
            "capacity": None,
        },
        {
            "key": "tch_math",
            "username": "mega_tch_math",
            "full_name": "استاد سروش اسماعیلی (دبیر ریاضی تیم)",
            "role_slug": "teacher",
            "scope_type": AccessScopeType.NONE.value,
            "job_fa": "دبیر ریاضی و هندسه تیم ریاضی",
            "job_en": "Math Team Subject Teacher",
            "dept": "demo-tch",
            "pos": "tch_math",
            "manager": "teacher_global",
            "status": "active",
            "capacity": None,
            "is_teacher": True,
        },
        # --- Advisor #3: Humanities Advisor (انسانی) ---
        {
            "key": "adv_hum",
            "username": "mega_adv_hum",
            "full_name": "استاد زهرا طاهری (مشاور انسانی)",
            "role_slug": "academic_advisor",
            "scope_type": AccessScopeType.ASSIGNED.value,
            "job_fa": "مشاور گروه علوم انسانی",
            "job_en": "Humanities Advisor",
            "dept": "demo-adv-hum",
            "pos": "hum_lead",
            "manager": "owner",
            "status": "active",
            "capacity": 60,
            "is_advisor": True,
        },
        {
            "key": "adv_hum_asst",
            "username": "mega_adv_hum_asst",
            "full_name": "غزل امینی (دستیار انسانی)",
            "role_slug": None,
            "scope_type": AccessScopeType.NONE.value,
            "job_fa": "دستیار مشاور انسانی",
            "job_en": "Humanities Advisor Assistant",
            "dept": "demo-adv-hum",
            "pos": "hum_asst",
            "manager": "adv_hum",
            "status": "active",
            "capacity": 40,
        },
        {
            "key": "adv_hum_sched",
            "username": "mega_adv_hum_sched",
            "full_name": "متین رشیدی (زمان‌بندی انسانی)",
            "role_slug": None,
            "scope_type": AccessScopeType.NONE.value,
            "job_fa": "مدیر زمان‌بندی تیم انسانی",
            "job_en": "Humanities Team Scheduler",
            "dept": "demo-adv-hum",
            "pos": "hum_sched",
            "manager": "adv_hum",
            "status": "active",
            "capacity": None,
        },
        {
            "key": "hum_temp_asst",
            "username": "mega_hum_temp_asst",
            "full_name": "تارا ملکی (دستیار موقت - مرخصی)",
            "role_slug": None,
            "scope_type": AccessScopeType.NONE.value,
            "job_fa": "دستیار موقت (معلق)",
            "job_en": "Temporary Assistant (On Leave)",
            "dept": "demo-adv-hum",
            "pos": "hum_asst",
            "manager": "adv_hum",
            "status": "on_leave",
            "capacity": 20,
        },
        {
            "key": "tch_hum",
            "username": "mega_tch_hum",
            "full_name": "استاد صبا خسروی (دبیر علوم انسانی)",
            "role_slug": "teacher",
            "scope_type": AccessScopeType.NONE.value,
            "job_fa": "دبیر دروس تخصصی علوم انسانی",
            "job_en": "Humanities Team Teacher",
            "dept": "demo-tch",
            "pos": "tch_hum",
            "manager": "teacher_global",
            "status": "active",
            "capacity": None,
            "is_teacher": True,
        },
        # --- Advisor #4: Grade 10 Specialist (پایه دهم) ---
        {
            "key": "adv_base10",
            "username": "mega_adv_base10",
            "full_name": "ماهان نوروزی (مشاور پایه دهم)",
            "role_slug": "academic_advisor",
            "scope_type": AccessScopeType.ASSIGNED.value,
            "job_fa": "مشاور تخصصی پایه دهم",
            "job_en": "Grade 10 Specialist Advisor",
            "dept": "demo-adv-base10",
            "pos": "b10_lead",
            "manager": "adv_senior",
            "status": "acting",
            "capacity": 35,
            "is_advisor": True,
        },
        {
            "key": "adv_base10_asst",
            "username": "mega_adv_base10_asst",
            "full_name": "درسا پناهی (دستیار ثابت دهم)",
            "role_slug": None,
            "scope_type": AccessScopeType.NONE.value,
            "job_fa": "دستیار تیم دهم (فهرست ثابت)",
            "job_en": "Grade 10 Fixed-Roster Assistant",
            "dept": "demo-adv-base10",
            "pos": "b10_asst",
            "manager": "adv_base10",
            "status": "active",
            "capacity": 20,
        },
        {
            "key": "adv_base10_sched",
            "username": "mega_adv_base10_sched",
            "full_name": "آرشام قربانی (زمان‌بندی دهم)",
            "role_slug": None,
            "scope_type": AccessScopeType.NONE.value,
            "job_fa": "مدیر زمان‌بندی تیم دهم",
            "job_en": "Grade 10 Team Scheduler",
            "dept": "demo-adv-base10",
            "pos": "b10_sched",
            "manager": "adv_base10",
            "status": "active",
            "capacity": None,
        },
        # --- Shared Cross-Team Specialists ---
        {
            "key": "tch_shared_phys",
            "username": "mega_tch_phys_shared",
            "full_name": "استاد رضا بهرامی (دبیر مشترک فیزیک)",
            "role_slug": "teacher",
            "scope_type": AccessScopeType.NONE.value,
            "job_fa": "دبیر مشترک فیزیک (مالک + تجربی + ریاضی)",
            "job_en": "Shared Physics Teacher (Owner/Exp/Math)",
            "dept": "demo-tch",
            "pos": "tch_phys",
            "manager": "teacher_global",
            "status": "external",
            "capacity": None,
            "is_teacher": True,
        },
        {
            "key": "shared_ops",
            "username": "mega_shared_ops",
            "full_name": "باران گودرزی (همکار مشترک دو تیم)",
            "role_slug": None,
            "scope_type": AccessScopeType.NONE.value,
            "job_fa": "همکار مشترک (مالی ریاضی / نظارت انسانی)",
            "job_en": "Cross-Team Ops (Math Fin / Hum RO)",
            "dept": "demo-sup",
            "pos": "sup_shared",
            "manager": "admin",
            "status": "active",
            "capacity": None,
        },
    ]

    staff_by_key: dict[str, User] = {"owner": owner}
    advisors_by_key: dict[str, User] = {"owner": owner}
    teachers_by_key: dict[str, User] = {}
    staff_role_rows: list[dict[str, Any]] = []
    scope_rows: list[dict[str, Any]] = []

    for idx, spec in enumerate(staff_specs):
        user = _create_staff_user(
            db,
            rng,
            username=spec["username"],
            full_name=spec["full_name"],
            hashed_pwd=hashed_pwd,
            created_at=now - timedelta(days=340 - idx * 5),
            is_active=True,
        )
        staff_by_key[spec["key"]] = user
        if spec.get("is_advisor"):
            advisors_by_key[spec["key"]] = user
        if spec.get("is_teacher"):
            teachers_by_key[spec["key"]] = user

        role_slug = spec["role_slug"]
        if role_slug and role_slug in roles_by_slug:
            staff_role_rows.append(
                {
                    "user_id": user.id,
                    "role_id": roles_by_slug[role_slug].id,
                    "assigned_by_id": owner.id,
                    "created_at": now - timedelta(days=300),
                }
            )
        scope_rows.append(
            {
                "id": deterministic_uuid(rng),
                "user_id": user.id,
                "scope_type": spec["scope_type"],
                "allowed_grades": None,
                "allowed_track_ids": None,
                "updated_by_id": owner.id,
                "created_at": now - timedelta(days=300),
                "updated_at": now - timedelta(days=300),
            }
        )

    db.flush()
    stats.add("users", len(staff_specs))
    batched_insert(db, StaffUserRole, staff_role_rows, stats=stats)
    batched_insert(db, StaffAccessScope, scope_rows, stats=stats)
    db.flush()

    # 3. Departments (nested bilingual hierarchy, demo- prefixed slugs & [دمو] description tag).
    dept_defs = [
        ("demo-ops", "مدیریت و عملیات", "Management & Operations", "OPS", "#6366f1", "🏛️", None, "owner", 0),
        ("demo-adv", "مشاوره و برنامه‌ریزی تحصیلی", "Academic Advisory", "ADV", "#0ea5e9", "🎯", None, "adv_senior", 1),
        ("demo-adv-exp", "تیم مشاوره تجربی", "Experimental Advisory", "EXP", "#06b6d4", "🧬", "demo-adv", "adv_senior", 2),
        ("demo-adv-math", "تیم مشاوره ریاضی", "Mathematics Advisory", "MTH", "#3b82f6", "📐", "demo-adv", "adv_math", 3),
        ("demo-adv-hum", "تیم مشاوره علوم انسانی", "Humanities Advisory", "HUM", "#f59e0b", "📖", "demo-adv", "adv_hum", 4),
        ("demo-adv-base10", "تیم تخصصی پایه دهم", "Grade 10 Advisory", "G10", "#ec4899", "🌱", "demo-adv", "adv_base10", 5),
        ("demo-tch", "دپارتمان علمی و رفع اشکال", "Teaching & Academic Q&A", "TCH", "#10b981", "📚", None, "teacher_global", 6),
        ("demo-sup", "مالی، آزمون و پشتیبانی", "Finance, Exams & Support", "SUP", "#f97316", "💼", None, "admin", 7),
        ("demo-dev", "فناوری و توسعه", "Engineering & Platform", "DEV", "#8b5cf6", "🛠️", None, "developer", 8),
    ]
    departments_by_slug: dict[str, OrgDepartment] = {}
    for slug, fa, en, code, color, icon, parent_slug, head_key, sort_ord in dept_defs:
        dept = OrgDepartment(
            id=deterministic_uuid(rng),
            name=fa,
            name_en=en,
            slug=slug,
            code=code,
            color=color,
            icon=icon,
            description=f"{en} department {DEMO_TAG_MARKER}",
            parent_department_id=departments_by_slug[parent_slug].id if parent_slug else None,
            head_user_id=staff_by_key[head_key].id,
            sort_order=sort_ord,
            is_archived=False,
            version=1,
            created_at=now - timedelta(days=320),
            updated_at=now - timedelta(days=320),
        )
        db.add(dept)
        departments_by_slug[slug] = dept
    db.flush()
    stats.add("org_departments", len(departments_by_slug))

    # 4. Positions (including 2 intentional vacant seats for org intelligence vacancy warnings).
    pos_defs = [
        ("ops_gm", "مدیر کل عملیاتی", "General Manager", "demo-ops", None, True, 1, None),
        ("ops_analyst", "تحلیلگر داده", "Data Analyst", "demo-ops", "ops_gm", False, 1, None),
        ("ops_asst", "دستیار دفتر مالک", "Owner Assistant", "demo-ops", None, False, 1, 25),
        ("ops_sched", "مدیر زمان‌بندی مالک", "Owner Scheduler", "demo-ops", None, False, 1, None),
        ("exp_lead", "مشاور ارشد تجربی", "Senior Exp Advisor", "demo-adv-exp", "ops_gm", True, 1, 90),
        ("exp_asst", "دستیار تیم تجربی", "Exp Team Assistant", "demo-adv-exp", "exp_lead", False, 3, 60),  # 1 vacancy!
        ("exp_sched", "مدیر زمان‌بندی تجربی", "Exp Team Scheduler", "demo-adv-exp", "exp_lead", False, 1, None),
        ("exp_fin", "مدیر مالی تیم تجربی", "Exp Team Finance", "demo-adv-exp", "exp_lead", False, 1, None),
        ("math_lead", "مشاور ریاضی", "Math Advisor", "demo-adv-math", "exp_lead", True, 1, 80),
        ("math_asst", "دستیار تیم ریاضی", "Math Team Assistant", "demo-adv-math", "math_lead", False, 1, 50),
        ("math_sched", "مدیر زمان‌بندی ریاضی", "Math Team Scheduler", "demo-adv-math", "math_lead", False, 1, None),
        ("math_fin", "مدیر مالی تیم ریاضی", "Math Team Finance", "demo-adv-math", "math_lead", False, 1, None),
        ("hum_lead", "مشاور انسانی", "Humanities Advisor", "demo-adv-hum", "ops_gm", True, 1, 60),
        ("hum_asst", "دستیار تیم انسانی", "Hum Team Assistant", "demo-adv-hum", "hum_lead", False, 2, 40),
        ("hum_sched", "مدیر زمان‌بندی انسانی", "Hum Team Scheduler", "demo-adv-hum", "hum_lead", False, 1, None),
        ("b10_lead", "مشاور پایه دهم", "Grade 10 Advisor", "demo-adv-base10", "exp_lead", True, 1, 35),
        ("b10_asst", "دستیار پایه دهم", "Grade 10 Assistant", "demo-adv-base10", "b10_lead", False, 1, 20),
        ("b10_sched", "مدیر زمان‌بندی دهم", "Grade 10 Scheduler", "demo-adv-base10", "b10_lead", False, 1, None),
        ("tch_head", "سرگروه علمی", "Head Teacher", "demo-tch", "ops_gm", True, 1, None),
        ("tch_bio", "دبیر زیست‌شناسی", "Biology Teacher", "demo-tch", "tch_head", False, 1, None),
        ("tch_math", "دبیر ریاضی و هندسه", "Math Teacher", "demo-tch", "tch_head", False, 1, None),
        ("tch_hum", "دبیر علوم انسانی", "Humanities Teacher", "demo-tch", "tch_head", False, 1, None),
        ("tch_phys", "دبیر فیزیک (مشترک)", "Shared Physics Teacher", "demo-tch", "tch_head", False, 1, None),
        ("tch_chem_vacant", "دبیر شیمی (جایگاه خالی)", "Chemistry Teacher (Vacant)", "demo-tch", "tch_head", False, 1, None),
        ("sup_fin", "مدیر مالی مرکزی", "Central Finance Mgr", "demo-sup", "ops_gm", True, 1, None),
        ("sup_exam", "مدیر آزمون‌ها", "Exam Manager", "demo-sup", "ops_gm", False, 1, None),
        ("sup_content", "مدیر محتوا و منابع", "Content Manager", "demo-sup", "ops_gm", False, 1, None),
        ("sup_agent", "پشتیبان مرکزی", "Support Agent", "demo-sup", "ops_gm", False, 1, 40),
        ("sup_shared", "هماهنگ‌کننده بین‌تیمی", "Cross-Team Coordinator", "demo-sup", "ops_gm", False, 1, None),
        ("dev_lead", "مهندس نرم‌افزار", "Platform Developer", "demo-dev", "ops_gm", True, 1, None),
    ]
    positions_by_key: dict[str, OrgPosition] = {}
    for sort_ord, (pkey, title, title_en, dept_slug, mgr_pkey, is_mgmt, headcount, cap) in enumerate(pos_defs):
        pos = OrgPosition(
            id=deterministic_uuid(rng),
            title=title,
            title_en=title_en,
            department_id=departments_by_slug[dept_slug].id,
            reports_to_position_id=positions_by_key[mgr_pkey].id if mgr_pkey else None,
            is_management=is_mgmt,
            target_headcount=headcount,
            max_student_capacity=cap,
            sort_order=sort_ord,
            is_archived=False,
            version=1,
            created_at=now - timedelta(days=310),
            updated_at=now - timedelta(days=310),
        )
        db.add(pos)
        positions_by_key[pkey] = pos
    db.flush()
    stats.add("org_positions", len(positions_by_key))

    # 5. OrgStaffProfile & OrgMembership for every demo staff (never mutate real Owner profile).
    profile_rows: list[dict[str, Any]] = []
    membership_rows: list[dict[str, Any]] = []
    for sort_ord, spec in enumerate(staff_specs):
        u = staff_by_key[spec["key"]]
        mgr_user = staff_by_key[spec["manager"]]
        dept = departments_by_slug[spec["dept"]]
        pos = positions_by_key[spec["pos"]]
        profile_rows.append(
            {
                "user_id": u.id,
                "manager_user_id": mgr_user.id,
                "primary_department_id": dept.id,
                "job_title": spec["job_fa"],
                "job_title_en": spec["job_en"],
                "employment_status": spec["status"],
                "max_student_capacity": spec["capacity"],
                "sort_order": sort_ord,
                "notes": f"ساختار سازمانی آزمایشی {DEMO_TAG_MARKER}",
                "version": 1,
                "updated_at": now - timedelta(days=200),
            }
        )
        membership_rows.append(
            {
                "id": deterministic_uuid(rng),
                "user_id": u.id,
                "department_id": dept.id,
                "position_id": pos.id,
                "responsibility_label": spec["job_fa"],
                "allocation_pct": 60 if spec["key"] in ("shared_ops", "tch_shared_phys") else 100,
                "is_primary": True,
                "created_at": now - timedelta(days=280),
                "updated_at": now - timedelta(days=280),
            }
        )
    # Secondary memberships for cross-team staff so matrix/department views look rich.
    for skey, dept_slug, label, pct in (
        ("shared_ops", "demo-adv-math", "امور مالی تیم ریاضی", 50),
        ("shared_ops", "demo-adv-hum", "نظارت فقط‌خواندنی تیم انسانی", 30),
        ("tch_shared_phys", "demo-adv-exp", "دبیر فیزیک تیم تجربی", 35),
        ("tch_shared_phys", "demo-adv-math", "دبیر فیزیک تیم ریاضی", 35),
        ("adv_senior", "demo-adv", "سرپرست مشاوران", 20),
    ):
        membership_rows.append(
            {
                "id": deterministic_uuid(rng),
                "user_id": staff_by_key[skey].id,
                "department_id": departments_by_slug[dept_slug].id,
                "position_id": None,
                "responsibility_label": label,
                "allocation_pct": pct,
                "is_primary": False,
                "created_at": now - timedelta(days=260),
                "updated_at": now - timedelta(days=260),
            }
        )
    batched_insert(db, OrgStaffProfile, profile_rows, stats=stats)
    batched_insert(db, OrgMembership, membership_rows, stats=stats)
    db.flush()

    # 6. OrgTeams (reuse Owner's existing team untouched if present).
    team_defs = [
        ("owner", "تیم مستقیم مالک", "Owner's Direct Team", "#6366f1", None, None, True, True),
        ("adv_senior", "تیم مشاوره تجربی (دکتر حسینی)", "Experimental Team (Dr. Hosseini)", "#06b6d4", 45, 70, True, True),
        ("adv_math", "تیم مشاوره ریاضی (مهندس صادقی)", "Math Team (Eng. Sadeghi)", "#3b82f6", 40, 65, True, True),
        ("adv_hum", "تیم مشاوره انسانی (استاد طاهری)", "Humanities Team (Ms. Taheri)", "#f59e0b", 30, 50, True, True),
        ("adv_base10", "تیم پایه دهم (ماهان نوروزی)", "Grade 10 Team (Mahan Norouzi)", "#ec4899", 18, 28, False, True),
    ]
    team_by_advisor_id: dict[uuid.UUID, OrgTeam] = {}
    created_teams = 0
    for akey, name_fa, name_en, color, warn_ov, over_ov, allow_bill, allow_acad in team_defs:
        adv_user = advisors_by_key[akey]
        existing_team = db.query(OrgTeam).filter(OrgTeam.advisor_user_id == adv_user.id).first()
        if existing_team is not None:
            team_by_advisor_id[adv_user.id] = existing_team
            continue
        team = OrgTeam(
            id=deterministic_uuid(rng),
            advisor_user_id=adv_user.id,
            name=name_fa,
            name_en=name_en,
            color=color,
            description=f"{name_en} {DEMO_TAG_MARKER}",
            is_collapsed_default=False,
            advisor_student_warn_override=warn_ov,
            advisor_student_overload_override=over_ov,
            notify_on_student_transfer=True,
            notify_on_overload=True,
            allow_team_billing_ops=allow_bill,
            allow_team_academic_edits=allow_acad,
            operational_notes=f"تنظیمات تیم دمو {DEMO_TAG_MARKER}",
            version=1,
            created_at=now - timedelta(days=270),
            updated_at=now - timedelta(days=270),
        )
        db.add(team)
        team_by_advisor_id[adv_user.id] = team
        created_teams += 1
    db.flush()
    stats.add("org_teams", created_teams)

    # 7. Partition ALL generated students across Owner + 4 advisors (+ StaffStudentAssignment + Team History).
    advisor_by_student_id: dict[uuid.UUID, User] = {}
    students_by_advisor_id: dict[uuid.UUID, list[User]] = {u.id: [] for u in advisors_by_key.values()}
    assignment_rows: list[dict[str, Any]] = []
    history_rows: list[dict[str, Any]] = []

    grade10_counter = 0
    for idx, sp in enumerate(profiles):
        stu = sp.user
        if sp.persona_tag == "mega_empty":
            adv_key = "owner"
        elif sp.persona_tag == "mega_top":
            adv_key = "adv_senior"
        elif sp.persona_tag in ("mega_heavy_chat", "mega_active_exam"):
            adv_key = "adv_math"
        elif stu.grade == "10" and (grade10_counter % 2 == 0):
            grade10_counter += 1
            adv_key = "adv_base10"
        else:
            if stu.grade == "10":
                grade10_counter += 1
            if sp.track_key == "exp":
                adv_key = "owner" if idx % 7 == 0 else "adv_senior"
            elif sp.track_key == "math":
                adv_key = "owner" if idx % 8 == 0 else "adv_math"
            else:
                adv_key = "owner" if idx % 9 == 0 else "adv_hum"

        adv = advisors_by_key[adv_key]
        advisor_by_student_id[stu.id] = adv
        students_by_advisor_id[adv.id].append(stu)
        assignment_rows.append(
            {
                "id": deterministic_uuid(rng),
                "staff_user_id": adv.id,
                "student_id": stu.id,
                "relationship_type": "advisor",
                "assigned_by_id": owner.id,
                "created_at": stu.created_at,
            }
        )
        history_rows.append(
            {
                "id": deterministic_uuid(rng),
                "advisor_user_id": adv.id,
                "student_id": stu.id,
                "assigned_at": stu.created_at,
                "removed_at": None,
                "transferred_to_advisor_id": None,
                "actor_id": owner.id,
            }
        )

    # Also assign a few Owner students directly to central support agent (`mega_support_hq`).
    owner_students = students_by_advisor_id[owner.id]
    for stu in owner_students[: min(8, len(owner_students))]:
        assignment_rows.append(
            {
                "id": deterministic_uuid(rng),
                "staff_user_id": staff_by_key["support_hq"].id,
                "student_id": stu.id,
                "relationship_type": "support",
                "assigned_by_id": owner.id,
                "created_at": now - timedelta(days=120),
            }
        )

    # Add closed historical team rows simulating past student transfers -> enables read-only history testing!
    transferred_student_ids: list[uuid.UUID] = []
    base10_students = [s for s in students_by_advisor_id[advisors_by_key["adv_base10"].id]]
    for stu in base10_students[: min(6, len(base10_students))]:
        history_rows.append(
            {
                "id": deterministic_uuid(rng),
                "advisor_user_id": advisors_by_key["adv_senior"].id,
                "student_id": stu.id,
                "assigned_at": now - timedelta(days=250),
                "removed_at": now - timedelta(days=90),
                "transferred_to_advisor_id": advisors_by_key["adv_base10"].id,
                "actor_id": owner.id,
            }
        )
        transferred_student_ids.append(stu.id)
    senior_students = [s for s in students_by_advisor_id[advisors_by_key["adv_senior"].id]]
    for stu in senior_students[: min(5, len(senior_students))]:
        history_rows.append(
            {
                "id": deterministic_uuid(rng),
                "advisor_user_id": advisors_by_key["adv_math"].id,
                "student_id": stu.id,
                "assigned_at": now - timedelta(days=240),
                "removed_at": now - timedelta(days=75),
                "transferred_to_advisor_id": advisors_by_key["adv_senior"].id,
                "actor_id": owner.id,
            }
        )
        transferred_student_ids.append(stu.id)

    batched_insert(db, StaffStudentAssignment, assignment_rows, stats=stats)
    batched_insert(db, OrgStudentTeamHistory, history_rows, stats=stats)
    db.flush()

    # 8. Build operational OrgRelationships across all templates & lifecycle states.
    def _subj_ids(*names: str) -> list[str]:
        return [str(catalog.subjects_by_name[n].id) for n in names if n in catalog.subjects_by_name]

    def _tpl(slug: str) -> tuple[uuid.UUID | None, list[str]]:
        t = templates_by_slug.get(slug)
        if t is None:
            return None, []
        return t.id, list(t.default_permission_keys or [])

    asst_tpl_id, asst_perms = _tpl("advisor_assistant")
    sched_tpl_id, sched_perms = _tpl("advisor_scheduling")
    fin_tpl_id, fin_perms = _tpl("advisor_finance")
    tch_tpl_id, tch_perms = _tpl("advisor_teacher")
    sup_tpl_id, sup_perms = _tpl("senior_advisor_supervision")

    fixed_b10_sids = [str(s.id) for s in base10_students[: max(1, min(8, len(base10_students)))]]

    rel_specs: list[dict[str, Any]] = [
        # Owner's own isolated assistant & scheduling manager
        ("owner", "owner_asst", "advisor_assistant", asst_tpl_id, asst_perms, "team_all", True, None, None, None, False, "none", "active", "دستیار مستقیم مالک", None),
        ("owner", "owner_sched", "advisor_scheduling", sched_tpl_id, sched_perms, "team_all", True, None, None, None, False, "none", "active", "زمان‌بندی مستقیم مالک", None),
        # Advisor #1 (Senior Experimental) full team
        ("adv_senior", "adv_senior_asst", "advisor_assistant", asst_tpl_id, asst_perms, "team_all", True, None, None, None, False, "none", "active", "دستیار کل تیم تجربی", None),
        ("adv_senior", "adv_senior_asst2", "advisor_assistant", asst_tpl_id, asst_perms, "team_filtered", True, None, None, ["12"], False, "none", "active", "دستیار پایه دوازدهم تجربی", None),
        ("adv_senior", "adv_senior_sched", "advisor_scheduling", sched_tpl_id, sched_perms, "team_all", True, None, None, None, False, "none", "active", "زمان‌بندی تیم تجربی", None),
        ("adv_senior", "adv_senior_fin", "advisor_finance", fin_tpl_id, fin_perms, "team_all", True, None, None, None, False, "read_only", "active", "مالی تیم تجربی + سوابق", None),
        ("adv_senior", "tch_bio", "advisor_teacher", tch_tpl_id, tch_perms, "team_all", True, None, _subj_ids("زیستشناسی"), None, False, "none", "active", "دبیر اختصاصی زیست", None),
        # Advisor #2 (Math) full team + read-only supervision from Senior Advisor (non-transitive!)
        ("adv_math", "adv_math_asst", "advisor_assistant", asst_tpl_id, asst_perms, "team_all", True, None, None, None, False, "none", "active", "دستیار تیم ریاضی", None),
        ("adv_math", "adv_math_sched", "advisor_scheduling", sched_tpl_id, sched_perms, "team_all", True, None, None, None, False, "none", "active", "زمان‌بندی تیم ریاضی", None),
        ("adv_math", "tch_math", "advisor_teacher", tch_tpl_id, tch_perms, "team_all", True, None, _subj_ids("حسابان", "هندسه", "آمار و احتمال و گسسته", "ریاضی"), None, False, "none", "active", "دبیر اختصاصی ریاضی", None),
        ("adv_math", "adv_senior", "senior_advisor_supervision", sup_tpl_id, sup_perms, "team_all", True, None, None, None, True, "none", "active", "نظارت مشاور ارشد (فقط‌خواندنی)", None),
        ("adv_math", "adv_math_fin_pending", "advisor_finance", fin_tpl_id, fin_perms, "team_all", True, None, None, None, False, "none", "pending_vps", "مالی تیم ریاضی (منتظر VPS)", None),
        # Advisor #3 (Humanities) full team + suspended temporary assistant
        ("adv_hum", "adv_hum_asst", "advisor_assistant", asst_tpl_id, asst_perms, "team_all", True, None, None, None, False, "none", "active", "دستیار تیم انسانی", None),
        ("adv_hum", "adv_hum_sched", "advisor_scheduling", sched_tpl_id, sched_perms, "team_all", True, None, None, None, False, "none", "active", "زمان‌بندی تیم انسانی", None),
        ("adv_hum", "tch_hum", "advisor_teacher", tch_tpl_id, tch_perms, "team_all", True, None, _subj_ids("علوم و فنون ادبی", "فلسفه و منطق", "عربی تخصصی", "جامعه‌شناسی و روان‌شناسی", "ریاضی و آمار انسانی", "اقتصاد و تاریخ"), None, False, "none", "active", "دبیر اختصاصی انسانی", None),
        ("adv_hum", "hum_temp_asst", "advisor_assistant", asst_tpl_id, asst_perms, "team_all", True, None, None, None, False, "none", "suspended", "دستیار موقت (تعلیق)", now + timedelta(days=30)),
        # Advisor #4 (Grade 10) with fixed `selected` roster assistant
        ("adv_base10", "adv_base10_asst", "advisor_assistant", asst_tpl_id, asst_perms, "selected", False, fixed_b10_sids, None, None, False, "none", "active", "دستیار فهرست ثابت دهم", None),
        ("adv_base10", "adv_base10_sched", "advisor_scheduling", sched_tpl_id, sched_perms, "team_all", True, None, None, None, False, "none", "active", "زمان‌بندی تیم دهم", None),
        # Shared Physics teacher (Owner + Senior Experimental + Math ONLY; NOT Humanities or Base10)
        ("owner", "tch_shared_phys", "advisor_teacher", tch_tpl_id, tch_perms, "team_all", True, None, _subj_ids("فیزیک"), None, False, "none", "active", "دبیر فیزیک تیم مالک", None),
        ("adv_senior", "tch_shared_phys", "advisor_teacher", tch_tpl_id, tch_perms, "team_all", True, None, _subj_ids("فیزیک"), None, False, "none", "active", "دبیر فیزیک تیم تجربی", None),
        ("adv_math", "tch_shared_phys", "advisor_teacher", tch_tpl_id, tch_perms, "team_all", True, None, _subj_ids("فیزیک"), None, False, "none", "active", "دبیر فیزیک تیم ریاضی", None),
        # Cross-team pair-wise isolation showcase: Finance on Math + Read-only Assistant on Humanities
        ("adv_math", "shared_ops", "advisor_finance", fin_tpl_id, fin_perms, "team_all", True, None, None, None, False, "read_only", "active", "مالی مشترک (فقط تیم ریاضی)", None),
        ("adv_hum", "shared_ops", "advisor_assistant", asst_tpl_id, asst_perms, "team_all", True, None, None, None, True, "none", "active", "مشاهده فقط‌خواندنی (تیم انسانی)", None),
    ]

    pending_rel_obj: OrgRelationship | None = None
    rel_count = 0
    for (
        src_key, tgt_key, rtype, tpl_id, perms, scope_mode, auto_fut, sel_sids,
        subj_ids, grades, read_only, hist_mode, status_val, label, exp_at,
    ) in rel_specs:
        src_u = staff_by_key[src_key]
        tgt_u = staff_by_key[tgt_key]
        team = team_by_advisor_id[src_u.id]
        rel = OrgRelationship(
            id=deterministic_uuid(rng),
            source_user_id=src_u.id,
            target_user_id=tgt_u.id,
            team_id=team.id,
            template_id=tpl_id,
            relationship_type=rtype,
            label=label,
            status=status_val,
            permission_keys=sorted(set(perms)),
            student_scope_mode=scope_mode,
            auto_include_future_students=auto_fut,
            selected_student_ids=sel_sids,
            allowed_subject_ids=subj_ids,
            allowed_grades=grades,
            allowed_track_ids=None,
            read_only=read_only,
            historical_access_mode=hist_mode,
            starts_at=now - timedelta(days=180),
            expires_at=exp_at,
            notes=f"ارتباط دمو {DEMO_TAG_MARKER}",
            created_by_id=owner.id,
            version=1,
            created_at=now - timedelta(days=180),
            updated_at=now - timedelta(days=15),
        )
        db.add(rel)
        rel_count += 1
        if status_val == "pending_vps":
            pending_rel_obj = rel

    db.flush()
    stats.add("org_relationships", rel_count)

    # 9. Link pending_vps relationship to a realistic StaffApprovalRequest (no VPS key needed).
    if pending_rel_obj is not None:
        math_adv = staff_by_key["adv_math"]
        fin_pend = staff_by_key["adv_math_fin_pending"]
        proposed = {
            "label": pending_rel_obj.label,
            "permission_keys": pending_rel_obj.permission_keys,
            "student_scope_mode": pending_rel_obj.student_scope_mode,
            "auto_include_future_students": pending_rel_obj.auto_include_future_students,
            "selected_student_ids": pending_rel_obj.selected_student_ids,
            "allowed_subject_ids": pending_rel_obj.allowed_subject_ids,
            "allowed_grades": pending_rel_obj.allowed_grades,
            "allowed_track_ids": pending_rel_obj.allowed_track_ids,
            "read_only": pending_rel_obj.read_only,
            "historical_access_mode": pending_rel_obj.historical_access_mode,
            "starts_at": pending_rel_obj.starts_at.isoformat(),
            "expires_at": None,
            "notes": pending_rel_obj.notes,
        }
        payload = {
            "relationship_id": str(pending_rel_obj.id),
            "proposed": proposed,
            "action": "activate",
            "source_user_id": str(math_adv.id),
            "target_user_id": str(fin_pend.id),
            "relationship_type": "advisor_finance",
        }
        req_id = deterministic_uuid(rng)
        req_code = f"DM-{req_id.hex[:8].upper()}"
        req = StaffApprovalRequest(
            id=req_id,
            request_code=req_code,
            operation_type=ApprovalOperationType.APPROVE_ORG_RELATIONSHIP.value,
            status=ApprovalRequestStatus.PENDING.value,
            requester_id=owner.id,
            target_user_id=fin_pend.id,
            target_label=f"{fin_pend.full_name} {DEMO_TAG_MARKER}",
            payload_json=payload,
            payload_sha256=_canonical_sha256(payload),
            summary_json={
                "action": "activate",
                "source_name": math_adv.full_name,
                "target_name": fin_pend.full_name,
                "relationship_type": "advisor_finance",
                "label": pending_rel_obj.label,
                "team_name": team_by_advisor_id[math_adv.id].name,
                "proposed": proposed,
                "added_permissions": pending_rel_obj.permission_keys,
            },
            nonce=f"demo_nonce_{req_id.hex}",
            requester_ip="127.0.0.1",
            expires_at=now + timedelta(days=7),
            created_at=now - timedelta(hours=6),
            updated_at=now - timedelta(hours=6),
        )
        db.add(req)
        db.flush()
        pending_rel_obj.pending_approval_id = req.id
        stats.add("staff_approval_requests", 1)

    # 10. Temporary organizational delegations (2 active, 1 expired, 1 revoked).
    delegation_rows = [
        {
            "id": deterministic_uuid(rng),
            "delegator_user_id": staff_by_key["adv_senior"].id,
            "delegate_user_id": staff_by_key["adv_senior_asst"].id,
            "department_id": departments_by_slug["demo-adv-exp"].id,
            "title": "هماهنگی هفتگی برنامه‌ها در زمان جلسه",
            "reason": f"تفویض موقت مسئولیت پیگیری {DEMO_TAG_MARKER}",
            "starts_at": now - timedelta(days=2),
            "expires_at": now + timedelta(days=12),
            "status": "active",
            "created_by_id": owner.id,
            "revoked_by_id": None,
            "revoked_at": None,
            "created_at": now - timedelta(days=2),
        },
        {
            "id": deterministic_uuid(rng),
            "delegator_user_id": staff_by_key["adv_math"].id,
            "delegate_user_id": staff_by_key["adv_math_sched"].id,
            "department_id": departments_by_slug["demo-adv-math"].id,
            "title": "تنظیم جلسات جبرانی آخر هفته",
            "reason": f"هماهنگی زمان‌بندی تیم ریاضی {DEMO_TAG_MARKER}",
            "starts_at": now - timedelta(days=1),
            "expires_at": now + timedelta(days=6),
            "status": "active",
            "created_by_id": owner.id,
            "revoked_by_id": None,
            "revoked_at": None,
            "created_at": now - timedelta(days=1),
        },
        {
            "id": deterministic_uuid(rng),
            "delegator_user_id": staff_by_key["adv_hum"].id,
            "delegate_user_id": staff_by_key["hum_temp_asst"].id,
            "department_id": departments_by_slug["demo-adv-hum"].id,
            "title": "پیگیری موقت آزمون مهرماه",
            "reason": f"پایان بازه تفویض {DEMO_TAG_MARKER}",
            "starts_at": now - timedelta(days=45),
            "expires_at": now - timedelta(days=15),
            "status": "expired",
            "created_by_id": owner.id,
            "revoked_by_id": None,
            "revoked_at": None,
            "created_at": now - timedelta(days=45),
        },
    ]
    batched_insert(db, OrgDelegation, delegation_rows, stats=stats)

    # 11. Org & RBAC audit log entries (tagged [دمو] for surgical cleanup).
    org_audit_rows = [
        {
            "id": deterministic_uuid(rng),
            "actor_id": owner.id,
            "action": "STARTER_STRUCTURE_CREATED",
            "entity_type": "department",
            "entity_id": str(departments_by_slug["demo-adv"].id),
            "target_user_id": None,
            "summary": f"ساختار دپارتمان‌ها و ۴ تیم مشاوره راه‌اندازی شد {DEMO_TAG_MARKER}",
            "before_json": None,
            "after_json": {"departments": len(departments_by_slug), "teams": len(team_by_advisor_id)},
            "ip_address": "127.0.0.1",
            "created_at": now - timedelta(days=30),
        },
        {
            "id": deterministic_uuid(rng),
            "actor_id": owner.id,
            "action": "ORG_RELATIONSHIP_APPROVED",
            "entity_type": "relationship",
            "entity_id": None,
            "target_user_id": staff_by_key["adv_senior_asst"].id,
            "summary": f"اتصال دستیار تیم تجربی فعال شد {DEMO_TAG_MARKER}",
            "before_json": None,
            "after_json": {"relationship_type": "advisor_assistant"},
            "ip_address": "127.0.0.1",
            "created_at": now - timedelta(days=20),
        },
        {
            "id": deterministic_uuid(rng),
            "actor_id": owner.id,
            "action": "STUDENT_TEAM_TRANSFERRED",
            "entity_type": "student_transfer",
            "entity_id": str(staff_by_key["adv_base10"].id),
            "target_user_id": staff_by_key["adv_base10"].id,
            "summary": f"انتقال گروهی دانش‌آموزان پایه دهم با حفظ سوابق {DEMO_TAG_MARKER}",
            "before_json": None,
            "after_json": {"count": len(base10_students[:6])},
            "ip_address": "127.0.0.1",
            "created_at": now - timedelta(days=10),
        },
    ]
    batched_insert(db, OrgAuditLog, org_audit_rows, stats=stats)

    rbac_audit_rows = [
        {
            "id": deterministic_uuid(rng),
            "actor_id": owner.id,
            "target_user_id": staff_by_key["adv_senior"].id,
            "target_role_id": roles_by_slug["academic_advisor"].id if "academic_advisor" in roles_by_slug else None,
            "action": "STAFF_ROLES_ASSIGNED",
            "details": {"demo": True, "role": "academic_advisor"},
            "ip_address": "127.0.0.1",
            "created_at": now - timedelta(days=28),
        },
        {
            "id": deterministic_uuid(rng),
            "actor_id": owner.id,
            "target_user_id": staff_by_key["developer"].id,
            "target_role_id": roles_by_slug["developer"].id if "developer" in roles_by_slug else None,
            "action": "STAFF_ROLES_ASSIGNED",
            "details": {"demo": True, "role": "developer"},
            "ip_address": "127.0.0.1",
            "created_at": now - timedelta(days=25),
        },
    ]
    batched_insert(db, RbacAuditLog, rbac_audit_rows, stats=stats)
    db.flush()

    return OrgDemoContext(
        owner=owner,
        staff_by_key=staff_by_key,
        advisors_by_key=advisors_by_key,
        teachers_by_key=teachers_by_key,
        advisor_by_student_id=advisor_by_student_id,
        students_by_advisor_id=students_by_advisor_id,
        departments_by_slug=departments_by_slug,
        team_by_advisor_id=team_by_advisor_id,
        transferred_student_ids=transferred_student_ids,
    )

"""Global Spotlight/Raycast-inspired Command Palette search, ranking, and RBAC engine."""
from __future__ import annotations

import re
import uuid
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

from fastapi import Request
from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload

from app.core.timezone import now_utc
from app.models.book import Book
from app.models.exam import Exam
from app.models.plan import PlanStatus, StudyPlan
from app.models.practice_exam import PracticeExam
from app.models.subject import Subject
from app.models.user import User, UserRole
from app.models.workspace_ux import CommandPaletteItem
from app.services.rbac_service import (
    can_access_student,
    get_accessible_student_ids,
    get_effective_permissions,
    user_has_permission,
)
from app.services.student_preview_service import (
    append_preview_params,
    get_command_palette_max_results,
    is_student_preview_request,
)
from app.services.subject_matching_service import normalize_subject_base

_STUDENT_PATH_RE = re.compile(r"^/tutor/students/([0-9a-fA-F-]{36})")


def _norm(text: Optional[str]) -> str:
    return normalize_subject_base(text or "")


def _edit_distance_le_2(a: str, b: str) -> bool:
    """Fast bounded Levenshtein distance check (True if distance <= 2 for typo tolerance)."""
    if abs(len(a) - len(b)) > 2:
        return False
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        min_row = i
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            val = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            cur[j] = val
            if val < min_row:
                min_row = val
        if min_row > 2:
            return False
        prev = cur
    return prev[-1] <= 2


def score_fuzzy_match(query: str, title: str, subtitle: str = "", aliases: Sequence[str] = ()) -> int:
    """Score relevance (higher = better, 0 = no match) with Persian/English normalization & typos."""
    nq = _norm(query)
    if not nq:
        return 10
    nt = _norm(title)
    ns = _norm(subtitle)
    best = 0

    if nt == nq:
        best = max(best, 120)
    elif nt.startswith(nq):
        best = max(best, 100)
    elif nq in nt:
        best = max(best, 80)

    for al in aliases:
        na = _norm(al)
        if not na:
            continue
        if na == nq:
            best = max(best, 105)
        elif na.startswith(nq):
            best = max(best, 90)
        elif nq in na:
            best = max(best, 70)

    if ns and nq in ns:
        best = max(best, 55)

    # Token-level prefix & typo tolerance (for tokens >= 4 chars)
    if best == 0:
        q_tokens = nq.split()
        cand_tokens = (nt + " " + " ".join(_norm(a) for a in aliases) + " " + ns).split()
        matched_tokens = 0
        for qt in q_tokens:
            hit = False
            for ct in cand_tokens:
                if ct.startswith(qt) or (len(qt) >= 3 and qt in ct):
                    hit = True
                    break
                if len(qt) >= 4 and len(ct) >= 4 and _edit_distance_le_2(qt, ct):
                    hit = True
                    break
            if hit:
                matched_tokens += 1
        if matched_tokens == len(q_tokens):
            best = 48
    return best


def _build_static_catalog(
    user: User,
    perms: FrozenSet[str],
    locale: str,
    *,
    in_preview: bool = False,
    preview_token: Optional[str] = None,
    preview_embed: bool = False,
) -> List[Dict[str, Any]]:
    fa = locale == "fa"

    def _has(p: str) -> bool:
        return bool(user.is_owner) or p in perms

    def _has_any(*ps: str) -> bool:
        return bool(user.is_owner) or any(p in perms for p in ps)

    def _t(fa_txt: str, en_txt: str) -> str:
        return fa_txt if fa else en_txt

    def _surl(path: str) -> str:
        return append_preview_params(path, preview_token or "", embed=preview_embed) if in_preview else path

    items: List[Dict[str, Any]] = []

    if in_preview:
        # Strictly read-only student portal commands + Exit Preview ONLY
        items.extend([
            {"key": "cmd:exit_preview", "group": "commands", "type": "action", "action": "exit_preview", "title": _t("خروج از مشاهده دانش‌آموز", "Exit Student Preview"), "subtitle": _t("بازگشت به پنل اصلی", "Return to staff page"), "url": "", "icon": "↩️", "aliases": ["exit", "preview", "خروج", "بازگشت"]},
            {"key": "nav:s_dash", "group": "navigation", "type": "link", "title": _t("داشبورد دانش‌آموز", "Student Dashboard"), "subtitle": "/student/dashboard", "url": _surl("/student/dashboard"), "icon": "🏠", "aliases": ["dashboard", "home", "داشبورد"]},
            {"key": "nav:s_plan", "group": "navigation", "type": "link", "title": _t("برنامه ۱۴ روزه", "Current 14-Day Plan"), "subtitle": "/student/plan", "url": _surl("/student/plan"), "icon": "🎯", "aliases": ["plan", "برنامه"]},
            {"key": "nav:s_hist", "group": "navigation", "type": "link", "title": _t("سوابق انجام تکالیف", "Completion History"), "subtitle": "/student/history", "url": _surl("/student/history"), "icon": "📜", "aliases": ["history", "سابقه"]},
            {"key": "nav:s_pexam", "group": "navigation", "type": "link", "title": _t("آزمون‌های تمرینی", "Practice Exams"), "subtitle": "/student/practice-exams", "url": _surl("/student/practice-exams"), "icon": "✍️", "aliases": ["practice", "آزمون تمرینی"]},
            {"key": "nav:s_exam", "group": "navigation", "type": "link", "title": _t("آزمون‌های بیرونی", "External Exams"), "subtitle": "/student/exams", "url": _surl("/student/exams"), "icon": "📝", "aliases": ["exam", "آزمون"]},
            {"key": "nav:s_prog", "group": "navigation", "type": "link", "title": _t("روند پیشرفت", "Progress & Analysis"), "subtitle": "/student/progress", "url": _surl("/student/progress"), "icon": "📈", "aliases": ["progress", "پیشرفت"]},
            {"key": "nav:s_curr", "group": "navigation", "type": "link", "title": _t("منابع و درس‌ها", "My Curriculum"), "subtitle": "/student/curriculum", "url": _surl("/student/curriculum"), "icon": "📚", "aliases": ["curriculum", "books", "منابع"]},
            {"key": "cmd:theme", "group": "commands", "type": "action", "action": "toggle_theme", "title": _t("تغییر تم روشن / تاریک", "Toggle Light / Dark Theme"), "subtitle": _t("ظاهر", "Appearance"), "url": "", "icon": "🌓", "aliases": ["theme", "dark", "light", "تم", "تاریک", "روشن"]},
        ])
        return items

    if user.role == UserRole.STUDENT:
        items.extend([
            {"key": "nav:s_dash", "group": "navigation", "type": "link", "title": _t("داشبورد", "Dashboard"), "subtitle": "/student/dashboard", "url": "/student/dashboard", "icon": "🏠", "aliases": ["dashboard", "home", "داشبورد", "خانه"]},
            {"key": "nav:s_plan", "group": "navigation", "type": "link", "title": _t("برنامه مطالعاتی فعلی", "Current 14-Day Plan"), "subtitle": "/student/plan", "url": "/student/plan", "icon": "🎯", "aliases": ["plan", "study", "برنامه", "مطالعه"]},
            {"key": "nav:s_plans_arch", "group": "navigation", "type": "link", "title": _t("آرشیو برنامه‌ها", "Plan Archives"), "subtitle": "/student/plans/history", "url": "/student/plans/history", "icon": "🗂️", "aliases": ["archive", "آرشیو"]},
            {"key": "nav:s_hist", "group": "navigation", "type": "link", "title": _t("تاریخچه تکمیل تکالیف", "Completion History"), "subtitle": "/student/history", "url": "/student/history", "icon": "📜", "aliases": ["history", "تکالیف", "تاریخچه"]},
            {"key": "nav:s_pexam", "group": "navigation", "type": "link", "title": _t("آزمون‌های تمرینی", "Practice Exams"), "subtitle": "/student/practice-exams", "url": "/student/practice-exams", "icon": "✍️", "aliases": ["practice", "quiz", "تمرینی", "آزمون"]},
            {"key": "nav:s_exam", "group": "navigation", "type": "link", "title": _t("آزمون‌های بیرونی", "External Exams"), "subtitle": "/student/exams", "url": "/student/exams", "icon": "📝", "aliases": ["exam", "آزمون بیرونی"]},
            {"key": "nav:s_prog", "group": "navigation", "type": "link", "title": _t("پیشرفت و تحلیل مباحث", "Progress & Topic Analysis"), "subtitle": "/student/progress", "url": "/student/progress", "icon": "📈", "aliases": ["progress", "analytics", "پیشرفت", "تحلیل"]},
            {"key": "nav:s_curr", "group": "navigation", "type": "link", "title": _t("منابع درسی من", "My Curriculum"), "subtitle": "/student/curriculum", "url": "/student/curriculum", "icon": "📚", "aliases": ["books", "curriculum", "کتاب", "منابع"]},
            {"key": "nav:s_billing", "group": "navigation", "type": "link", "title": _t("شهریه و صورتحساب‌ها", "Tuition & Billing"), "subtitle": "/student/billing", "url": "/student/billing", "icon": "💳", "aliases": ["billing", "payment", "شهریه", "پرداخت"]},
            {"key": "nav:s_qa", "group": "navigation", "type": "link", "title": _t("رفع اشکال علمی", "Academic Q&A"), "subtitle": "/student/qa", "url": "/student/qa", "icon": "❓", "aliases": ["qa", "question", "سوال", "رفع اشکال"]},
            {"key": "nav:s_chat", "group": "navigation", "type": "link", "title": _t("پیام‌ها", "Messages"), "subtitle": "/student/chat", "url": "/student/chat", "icon": "💬", "aliases": ["chat", "message", "پیام", "چت"]},
            {"key": "nav:s_sec", "group": "navigation", "type": "link", "title": _t("امنیت و ورود دومرحله‌ای", "Security & 2FA"), "subtitle": "/student/sessions", "url": "/student/sessions", "icon": "🔒", "aliases": ["security", "2fa", "password", "امنیت", "رمز"]},
            {"key": "nav:s_app", "group": "navigation", "type": "link", "title": _t("ظاهر و تم", "Appearance"), "subtitle": "/student/appearance", "url": "/student/appearance", "icon": "🎨", "aliases": ["appearance", "theme", "ظاهر", "تم"]},
        ])
    else:
        # Staff role-specific navigation & multi-step commands
        if _has("students.view_as"):
            items.append({
                "key": "cmd:view_as_student",
                "group": "commands",
                "type": "multi_step",
                "multi_step": "student_picker",
                "step_action": "view_as_student",
                "title": _t("مشاهده از دید دانش‌آموز…", "View as Student…"),
                "subtitle": _t("پیش‌نمایش فقط‌خواندنی صفحه دانش‌آموز", "Open read-only preview"),
                "url": "",
                "icon": "👁️",
                "aliases": ["view as", "impersonate", "preview", "student", "مشاهده", "دید دانش آموز", "دانشاموز", "پریویو"],
            })
        if _has("students.view"):
            items.append({
                "key": "nav:students", "group": "navigation", "type": "link",
                "title": _t("دانش‌آموزان", "Students Directory"), "subtitle": "/tutor/students",
                "url": "/tutor/students", "icon": "👥",
                "aliases": ["students", "directory", "دانش آموز", "دانشآموز", "دانشاموز", "لیست"],
            })
            items.append({
                "key": "cmd:open_student_360", "group": "commands", "type": "multi_step",
                "multi_step": "student_picker", "step_action": "open_student_360",
                "title": _t("باز کردن پرونده جامع دانش‌آموز…", "Open Student 360°…"),
                "subtitle": _t("انتخاب دانش‌آموز", "Choose a student"), "url": "", "icon": "🧭",
                "aliases": ["360", "profile", "پرونده", "دانش آموز"],
            })
        if _has("students.create"):
            items.append({
                "key": "cmd:create_student", "group": "commands", "type": "link",
                "title": _t("افزودن دانش‌آموز جدید", "Create New Student"), "subtitle": "/tutor/students/create",
                "url": "/tutor/students/create", "icon": "➕",
                "aliases": ["new student", "add student", "ایجاد دانش آموز", "افزودن"],
            })
        if _has("plans.view"):
            items.append({
                "key": "cmd:open_student_plans", "group": "commands", "type": "multi_step",
                "multi_step": "student_picker", "step_action": "open_student_plans",
                "title": _t("برنامه‌های مطالعاتی دانش‌آموز…", "Open Student Plans…"),
                "subtitle": _t("انتخاب دانش‌آموز", "Choose a student"), "url": "", "icon": "📅",
                "aliases": ["plan", "برنامه", "تکلیف"],
            })
        if _has("exams.view"):
            items.extend([
                {"key": "nav:exams", "group": "navigation", "type": "link", "title": _t("آزمون‌های بیرونی", "External Exams"), "subtitle": "/tutor/exams", "url": "/tutor/exams", "icon": "📝", "aliases": ["exams", "آزمون"]},
                {"key": "nav:pexams", "group": "navigation", "type": "link", "title": _t("آزمون‌های تمرینی", "Practice Exams"), "subtitle": "/tutor/practice-exams", "url": "/tutor/practice-exams", "icon": "✍️", "aliases": ["practice", "تمرینی"]},
                {"key": "nav:hexams", "group": "navigation", "type": "link", "title": _t("سوابق آزمون‌ها", "Historical Exams"), "subtitle": "/tutor/historical-exams", "url": "/tutor/historical-exams", "icon": "📊", "aliases": ["historical", "سابقه"]},
                {"key": "cmd:open_student_exams", "group": "commands", "type": "multi_step", "multi_step": "student_picker", "step_action": "open_student_exams", "title": _t("نتایج آزمون دانش‌آموز…", "Open Student Exam Results…"), "subtitle": _t("انتخاب دانش‌آموز", "Choose a student"), "url": "", "icon": "📋", "aliases": ["exam results", "کارنامه"]},
            ])
        if _has("analytics.view"):
            items.append({"key": "nav:analytics", "group": "navigation", "type": "link", "title": _t("تحلیل پیشرفت و گروهی", "Progress & Cohort Analytics"), "subtitle": "/tutor/analytics", "url": "/tutor/analytics", "icon": "📈", "aliases": ["analytics", "cohort", "تحلیل", "نمودار"]})
        if _has_any("analytics.view", "qa.view_assigned"):
            items.append({"key": "nav:compare", "group": "navigation", "type": "link", "title": _t("مقایسه دانش‌آموزان", "Student Comparison"), "subtitle": "/tutor/compare", "url": "/tutor/compare", "icon": "⚖️", "aliases": ["compare", "comparison", "مقایسه"]})
            items.append({"key": "cmd:compare_student", "group": "commands", "type": "multi_step", "multi_step": "student_picker", "step_action": "compare_student", "title": _t("شروع مقایسه با دانش‌آموز…", "Compare Student…"), "subtitle": _t("انتخاب دانش‌آموز اول", "Select starting student"), "url": "", "icon": "⚖️", "aliases": ["compare", "مقایسه"]})
        if _has("analytics.configure"):
            items.append({"key": "nav:compare_cfg", "group": "navigation", "type": "link", "title": _t("تنظیمات مقایسه و تطبیق دروس", "Comparison & Subject Matching Settings"), "subtitle": "/tutor/compare/settings", "url": "/tutor/compare/settings", "icon": "🧩", "aliases": ["equivalence", "comparison settings", "تطبیق دروس"]})
        if _has("radar.view"):
            items.append({"key": "nav:radar", "group": "navigation", "type": "link", "title": _t("رادار هوشمند دانش‌آموزان", "Smart Student Radar"), "subtitle": "/tutor/radar", "url": "/tutor/radar", "icon": "📡", "aliases": ["radar", "alerts", "رادار", "هشدار"]})
            items.append({"key": "nav:radar_brief", "group": "navigation", "type": "link", "title": _t("گزارش روزانه رادار", "Radar Daily Briefing"), "subtitle": "/tutor/radar/briefing", "url": "/tutor/radar/briefing", "icon": "🗞️", "aliases": ["briefing", "گزارش روزانه"]})
        if _has("billing.view"):
            items.append({"key": "nav:billing", "group": "navigation", "type": "link", "title": _t("شهریه و امور مالی", "Tuition & Billing"), "subtitle": "/tutor/billing", "url": "/tutor/billing", "icon": "💳", "aliases": ["billing", "finance", "شهریه", "مالی"]})
        if _has("chat.view"):
            items.append({"key": "nav:messages", "group": "navigation", "type": "link", "title": _t("پیام‌های دانش‌آموزان", "Direct Messages"), "subtitle": "/tutor/messages", "url": "/tutor/messages", "icon": "💬", "aliases": ["chat", "messages", "پیام", "چت"]})
        if _has("meetings.view"):
            items.extend([
                {"key": "nav:calendar", "group": "navigation", "type": "link", "title": _t("تقویم و جلسات", "Calendar & Meetings"), "subtitle": "/tutor/calendar", "url": "/tutor/calendar", "icon": "🗓️", "aliases": ["calendar", "meetings", "تقویم", "جلسات"]},
                {"key": "nav:scheduler", "group": "navigation", "type": "link", "title": _t("زمان‌بندی هفتگی", "Weekly Availability"), "subtitle": "/tutor/scheduler", "url": "/tutor/scheduler", "icon": "⏱️", "aliases": ["schedule", "availability", "زمان بندی"]},
            ])
        if _has("curriculum.view"):
            items.extend([
                {"key": "nav:books", "group": "navigation", "type": "link", "title": _t("کتاب‌ها و منابع", "Books & Resources"), "subtitle": "/tutor/books", "url": "/tutor/books", "icon": "📑", "aliases": ["books", "کتاب"]},
                {"key": "nav:subjects", "group": "navigation", "type": "link", "title": _t("درس‌ها", "Subjects"), "subtitle": "/tutor/subjects", "url": "/tutor/subjects", "icon": "📖", "aliases": ["subjects", "درس"]},
                {"key": "nav:tracks", "group": "navigation", "type": "link", "title": _t("رشته‌های تحصیلی", "Academic Tracks"), "subtitle": "/tutor/tracks", "url": "/tutor/tracks", "icon": "🧭", "aliases": ["tracks", "رشته"]},
            ])
        if _has_any("qa.view_assigned", "qa.answer"):
            items.append({"key": "nav:teacher_dash", "group": "navigation", "type": "link", "title": _t("پنل دبیر", "Teacher Panel"), "subtitle": "/teacher/dashboard", "url": "/teacher/dashboard", "icon": "🎓", "aliases": ["teacher", "qa", "دبیر"]})
        if _has("qa.view_all"):
            items.append({"key": "nav:qa_admin", "group": "navigation", "type": "link", "title": _t("مدیریت رفع اشکال علمی", "Academic Q&A Admin"), "subtitle": "/tutor/admin/qa", "url": "/tutor/admin/qa", "icon": "❓", "aliases": ["qa", "رفع اشکال"]})
        if _has("teachers.view"):
            items.append({"key": "nav:teachers", "group": "navigation", "type": "link", "title": _t("مدیریت دبیران", "Teacher Management"), "subtitle": "/tutor/admin/teachers", "url": "/tutor/admin/teachers", "icon": "👨‍🏫", "aliases": ["teachers", "دبیران"]})
        if _has("org.view"):
            items.append({"key": "nav:org_chart", "group": "navigation", "type": "link", "title": _t("چارت سازمانی", "Organization Chart"), "subtitle": "/tutor/admin/org-chart", "url": "/tutor/admin/org-chart", "icon": "🏛️", "aliases": ["org", "organization", "chart", "hierarchy", "چارت", "سازمانی", "ساختار"]})
        if _has("staff.view"):
            items.append({"key": "nav:staff", "group": "navigation", "type": "link", "title": _t("مدیریت کارکنان", "Staff Management"), "subtitle": "/tutor/admin/staff", "url": "/tutor/admin/staff", "icon": "🛡️", "aliases": ["staff", "admin", "کارکنان", "مدیران"]})
        if _has("roles.view"):
            items.append({"key": "nav:roles", "group": "navigation", "type": "link", "title": _t("نقش‌ها و دسترسی‌ها", "Role Builder"), "subtitle": "/tutor/admin/roles", "url": "/tutor/admin/roles", "icon": "🔐", "aliases": ["roles", "rbac", "نقش", "دسترسی"]})
        if _has_any("staff.view", "roles.manage", "audit.view"):
            items.append({"key": "nav:approvals", "group": "navigation", "type": "link", "title": _t("تأییدهای VPS", "VPS Approvals"), "subtitle": "/tutor/admin/approvals", "url": "/tutor/admin/approvals", "icon": "✅", "aliases": ["vps", "approvals", "تایید"]})
        if _has("audit.view"):
            items.append({"key": "nav:audit", "group": "navigation", "type": "link", "title": _t("تاریخچه امنیتی", "Audit Logs"), "subtitle": "/tutor/admin/audit", "url": "/tutor/admin/audit", "icon": "📜", "aliases": ["audit", "logs", "لاگ", "رویداد"]})
        # Developer Center nav item ONLY visible to non-owner developers
        if not user.is_owner and _has("bugs.view"):
            items.append({"key": "nav:dev_center", "group": "navigation", "type": "link", "title": _t("مرکز توسعه‌دهندگان", "Developer Center"), "subtitle": "/developer", "url": "/developer", "icon": "🛠️", "aliases": ["developer", "bugs", "errors", "توسعه دهنده", "خطاها"]})
        # Settings tabs
        if _has("system.backups"):
            items.append({"key": "nav:set_backup", "group": "navigation", "type": "link", "title": _t("تنظیمات پشتیبان‌گیری", "Backup Settings"), "subtitle": "/tutor/settings/backup", "url": "/tutor/settings/backup", "icon": "☁️", "aliases": ["backup", "بکاپ", "پشتیبان"]})
        if _has("system.database"):
            items.append({"key": "nav:set_db", "group": "navigation", "type": "link", "title": _t("تنظیمات پایگاه داده", "Database Settings"), "subtitle": "/tutor/settings/database", "url": "/tutor/settings/database", "icon": "🗄️", "aliases": ["database", "postgres", "دیتابیس"]})
        if _has("system.view"):
            items.append({"key": "nav:set_sys", "group": "navigation", "type": "link", "title": _t("وضعیت سیستم و تنظیمات پیش‌نمایش", "System Status & Preview Settings"), "subtitle": "/tutor/settings/system", "url": "/tutor/settings/system", "icon": "🖥️", "aliases": ["system", "maintenance", "سیستم"]})
        if _has("integrations.view"):
            items.append({"key": "nav:set_cap", "group": "navigation", "type": "link", "title": _t("تنظیمات کپچا", "Captcha Settings"), "subtitle": "/tutor/settings/captcha", "url": "/tutor/settings/captcha", "icon": "🛡️", "aliases": ["captcha", "کپچا"]})
        if _has("ai_support.view"):
            items.append({"key": "nav:set_ai", "group": "navigation", "type": "link", "title": _t("تنظیمات پشتیبان هوش مصنوعی", "AI Support Settings"), "subtitle": "/tutor/settings/ai-support", "url": "/tutor/settings/ai-support", "icon": "🤖", "aliases": ["ai", "gemini", "groq", "هوش مصنوعی"]})
        items.append({"key": "nav:set_app", "group": "navigation", "type": "link", "title": _t("ظاهر و تم", "Appearance"), "subtitle": "/tutor/settings/appearance", "url": "/tutor/settings/appearance", "icon": "🎨", "aliases": ["appearance", "theme", "ظاهر", "تم"]})

    # Common authenticated commands
    items.extend([
        {"key": "cmd:theme", "group": "commands", "type": "action", "action": "toggle_theme", "title": _t("تغییر تم روشن / تاریک", "Toggle Light / Dark Theme"), "subtitle": _t("تغییر سریع ظاهر", "Switch color mode"), "url": "", "icon": "🌓", "aliases": ["theme", "dark", "light", "تم", "تاریک", "روشن"]},
        {"key": "cmd:lang_fa", "group": "commands", "type": "link", "title": _t("تغییر زبان به فارسی", "Switch Language to Persian (FA)"), "subtitle": "RTL", "url": "/set-language?lang=fa", "icon": "🇮🇷", "aliases": ["persian", "farsi", "fa", "فارسی", "زبان"]},
        {"key": "cmd:lang_en", "group": "commands", "type": "link", "title": _t("تغییر زبان به انگلیسی", "Switch Language to English (EN)"), "subtitle": "LTR", "url": "/set-language?lang=en", "icon": "🇺🇸", "aliases": ["english", "en", "انگلیسی", "زبان"]},
        {"key": "cmd:report_bug", "group": "commands", "type": "action", "action": "open_bug_modal", "title": _t("گزارش مشکل", "Report an Issue"), "subtitle": _t("ارسال گزارش باگ جدید", "Open bug reporter"), "url": "", "icon": "🐞", "aliases": ["bug", "report", "issue", "گزارش مشکل", "باگ"]},
        {"key": "nav:my_bugs", "group": "navigation", "type": "link", "title": _t("گزارش‌های من", "My Bug Reports"), "subtitle": "/bugs/my-reports", "url": "/bugs/my-reports", "icon": "📋", "aliases": ["my reports", "bugs", "گزارش های من"]},
        {"key": "cmd:logout", "group": "commands", "type": "action", "action": "logout", "confirm_required": True, "title": _t("خروج از حساب کاربری", "Sign Out"), "subtitle": _t("نیاز به تأیید", "Confirmation required"), "url": "/auth/logout", "icon": "🚪", "aliases": ["logout", "sign out", "خروج"]},
    ])
    return items


def _resolve_accessible_students(db: Session, user: User, perms: FrozenSet[str]) -> Optional[Set[uuid.UUID]]:
    if user.role != UserRole.TUTOR:
        return set()
    if user.is_owner:
        return None
    if "students.view" in perms or "plans.view" in perms or "exams.view" in perms or "analytics.view" in perms or "students.view_as" in perms:
        return get_accessible_student_ids(db, user, permission_key="students.view")
    return set()


def search_step_students(
    db: Session,
    user: User,
    *,
    action: str,
    q: str = "",
    limit: int = 15,
) -> List[Dict[str, Any]]:
    """Authorized student search for multi-step commands (e.g. View as Student)."""
    if user.role != UserRole.TUTOR or not user.is_active:
        return []
    perms = get_effective_permissions(db, user)
    required_perm_map = {
        "view_as_student": ("students.view_as",),
        "open_student_360": ("students.view",),
        "open_student_plans": ("plans.view",),
        "open_student_exams": ("exams.view",),
        "compare_student": ("analytics.view", "qa.view_assigned"),
    }
    req_perms = required_perm_map.get(action)
    if not req_perms:
        return []
    if not user.is_owner and not any(p in perms for p in req_perms):
        return []

    acc = get_accessible_student_ids(db, user, permission_key="students.view")
    query = db.query(User).options(joinedload(User.academic_track)).filter(User.role == UserRole.STUDENT)
    if acc is not None:
        if not acc:
            return []
        query = query.filter(User.id.in_(list(acc)))
    students = query.order_by(User.is_active.desc(), User.full_name.asc()).limit(250).all()

    scored: List[Tuple[int, User]] = []
    clean_q = (q or "").strip()
    for st in students:
        sc = score_fuzzy_match(clean_q, st.full_name, f"@{st.username}", [st.username, st.grade or ""])
        if sc > 0:
            scored.append((sc, st))
    scored.sort(key=lambda x: (-x[0], x[1].full_name))
    out: List[Dict[str, Any]] = []
    for _, st in scored[: max(1, min(30, limit))]:
        url = ""
        method = "GET"
        if action == "view_as_student":
            url = "/tutor/preview/start"
            method = "POST"
        elif action == "open_student_360":
            url = f"/tutor/students/{st.id}"
        elif action == "open_student_plans":
            url = f"/tutor/students/{st.id}/plans"
        elif action == "open_student_exams":
            url = f"/tutor/exams/students/{st.id}"
        elif action == "compare_student":
            url = f"/tutor/compare?students={st.id}"
        meta = " · ".join(p for p in [f"@{st.username}", st.grade or "", st.academic_track.name if st.academic_track else ""] if p)
        out.append({
            "id": str(st.id),
            "title": st.full_name,
            "subtitle": meta,
            "url": url,
            "method": method,
            "icon": "🎓",
        })
    return out


def _item_still_authorized(db: Session, user: User, perms: FrozenSet[str], row: CommandPaletteItem) -> bool:
    url = row.url or ""
    if row.item_type == "student" or url.startswith("/tutor/students/"):
        m = _STUDENT_PATH_RE.match(url)
        if m:
            try:
                sid = uuid.UUID(m.group(1))
            except ValueError:
                return False
            if user.role != UserRole.TUTOR:
                return False
            if not user.is_owner and "students.view" not in perms:
                return False
            return can_access_student(db, user, sid, permission_key="students.view")
    if url.startswith("/developer"):
        return bool(not user.is_owner and "bugs.view" in perms)
    if url.startswith("/tutor/billing"):
        return bool(user.is_owner or "billing.view" in perms)
    if url.startswith("/tutor/compare"):
        return bool(user.is_owner or "analytics.view" in perms or "qa.view_assigned" in perms)
    if url.startswith("/tutor/analytics"):
        return bool(user.is_owner or "analytics.view" in perms)
    if url.startswith("/tutor/messages"):
        return bool(user.is_owner or "chat.view" in perms)
    if url.startswith("/tutor/exams"):
        return bool(user.is_owner or "exams.view" in perms)
    return True


def search_command_palette(
    db: Session,
    request: Request,
    user: User,
    *,
    q: str = "",
    context_path: str = "",
    locale: str = "fa",
    limit: Optional[int] = None,
) -> Dict[str, Any]:
    in_preview = is_student_preview_request(request)
    preview_token = getattr(request.state, "preview_token", None) if in_preview else None
    preview_embed = bool(getattr(request.state, "preview_embed", False)) if in_preview else False
    eff_limit = max(3, min(15, int(limit or get_command_palette_max_results(db))))
    perms = get_effective_permissions(db, user) if (user.role == UserRole.TUTOR and not in_preview) else frozenset()

    raw_q = (q or "").strip()
    command_only = raw_q.startswith(">")
    search_q = raw_q[1:].strip() if command_only else raw_q

    catalog = _build_static_catalog(
        user, perms, locale,
        in_preview=in_preview,
        preview_token=preview_token,
        preview_embed=preview_embed,
    )

    groups: List[Dict[str, Any]] = []
    fa = locale == "fa"

    # 1. Contextual suggestions (when query is empty and not in preview)
    if not search_q and not command_only and not in_preview and user.role == UserRole.TUTOR:
        ctx_items: List[Dict[str, Any]] = []
        m = _STUDENT_PATH_RE.match(context_path or "")
        if m:
            try:
                sid = uuid.UUID(m.group(1))
                if can_access_student(db, user, sid, permission_key="students.view"):
                    st = db.get(User, sid)
                    if st and st.role == UserRole.STUDENT:
                        if user.is_owner or "students.view_as" in perms:
                            ctx_items.append({
                                "key": f"ctx:view_as:{sid}", "type": "post_preview",
                                "title": f"{'مشاهده از دید' if fa else 'View as'} {st.full_name}",
                                "subtitle": f"@{st.username}", "url": "/tutor/preview/start",
                                "student_id": str(sid), "icon": "👁️",
                            })
                        if user.is_owner or "plans.view" in perms:
                            ctx_items.append({
                                "key": f"ctx:plans:{sid}", "type": "link",
                                "title": f"{'برنامه‌های' if fa else 'Plans for'} {st.full_name}",
                                "subtitle": f"/tutor/students/{sid}/plans",
                                "url": f"/tutor/students/{sid}/plans", "icon": "📅",
                            })
                        if user.is_owner or "analytics.view" in perms:
                            ctx_items.append({
                                "key": f"ctx:compare:{sid}", "type": "link",
                                "title": f"{'مقایسه' if fa else 'Compare'} {st.full_name}",
                                "subtitle": "/tutor/compare",
                                "url": f"/tutor/compare?students={sid}", "icon": "⚖️",
                            })
            except ValueError:
                pass
        if ctx_items:
            groups.append({"id": "contextual", "label": "پیشنهادهای این صفحه" if fa else "Contextual", "items": ctx_items[:eff_limit]})

    # 2. Favorites & Recent (when query empty and NOT in preview mode — prevents leaking staff history!)
    if not search_q and not command_only and not in_preview:
        saved_rows = (
            db.query(CommandPaletteItem)
            .filter(CommandPaletteItem.user_id == user.id)
            .order_by(CommandPaletteItem.is_favorite.desc(), CommandPaletteItem.use_count.desc(), CommandPaletteItem.last_used_at.desc())
            .limit(30)
            .all()
        )
        favs: List[Dict[str, Any]] = []
        recents: List[Dict[str, Any]] = []
        for row in saved_rows:
            if not _item_still_authorized(db, user, perms, row):
                continue
            item_obj = {
                "key": row.item_key,
                "type": "link",
                "title": row.title,
                "subtitle": row.subtitle or "",
                "url": row.url,
                "icon": row.icon,
                "is_favorite": bool(row.is_favorite),
                "item_type": row.item_type,
            }
            if row.is_favorite:
                favs.append(item_obj)
            else:
                recents.append(item_obj)
        if favs:
            groups.append({"id": "favorites", "label": "علاقه‌مندی‌ها" if fa else "Favorites", "items": favs[:eff_limit]})
        if recents:
            groups.append({"id": "recent", "label": "اخیر و پراستفاده" if fa else "Recent & Frequent", "items": recents[:eff_limit]})

    # 3. Matched Commands & Navigation
    cmd_hits: List[Tuple[int, Dict[str, Any]]] = []
    nav_hits: List[Tuple[int, Dict[str, Any]]] = []
    for item in catalog:
        if command_only and item["group"] != "commands":
            continue
        sc = score_fuzzy_match(search_q, item["title"], item.get("subtitle", ""), item.get("aliases", ()))
        if sc > 0:
            if item["group"] == "commands":
                cmd_hits.append((sc, item))
            else:
                nav_hits.append((sc, item))
    cmd_hits.sort(key=lambda x: (-x[0], x[1]["title"]))
    nav_hits.sort(key=lambda x: (-x[0], x[1]["title"]))

    if cmd_hits:
        groups.append({
            "id": "commands",
            "label": "دستورات سریع" if fa else "Commands",
            "items": [it for _, it in cmd_hits[:eff_limit]],
        })
    if nav_hits and not command_only:
        groups.append({
            "id": "navigation",
            "label": "ناوبری و صفحات" if fa else "Navigation",
            "items": [it for _, it in nav_hits[:eff_limit]],
        })

    # 4. Server-side Scoped Entity Search (when query non-empty and NOT command_only and NOT preview)
    if search_q and not command_only and not in_preview:
        # 4a. Students (staff only)
        acc_ids = _resolve_accessible_students(db, user, perms)
        if user.role == UserRole.TUTOR and (user.is_owner or "students.view" in perms):
            sq = db.query(User).options(joinedload(User.academic_track)).filter(User.role == UserRole.STUDENT)
            if acc_ids is not None:
                if acc_ids:
                    sq = sq.filter(User.id.in_(list(acc_ids)))
                else:
                    sq = None
            if sq is not None:
                stu_rows = sq.limit(250).all()
                st_scored = []
                for st in stu_rows:
                    sc = score_fuzzy_match(search_q, st.full_name, f"@{st.username}", [st.username, st.grade or ""])
                    if sc > 0:
                        st_scored.append((sc, st))
                st_scored.sort(key=lambda x: (-x[0], x[1].full_name))
                if st_scored:
                    groups.append({
                        "id": "students",
                        "label": "دانش‌آموزان" if fa else "Students",
                        "items": [
                            {
                                "key": f"student:{st.id}",
                                "type": "link",
                                "item_type": "student",
                                "title": st.full_name,
                                "subtitle": " · ".join(p for p in [f"@{st.username}", st.grade or "", st.academic_track.name if st.academic_track else ""] if p),
                                "url": f"/tutor/students/{st.id}",
                                "icon": "🎓",
                            }
                            for _, st in st_scored[:eff_limit]
                        ],
                    })

        # 4b. Exams (External & Practice)
        if user.role == UserRole.STUDENT or user.is_owner or "exams.view" in perms:
            ex_hits: List[Tuple[int, Dict[str, Any]]] = []
            for ex in db.query(Exam).filter(Exam.is_archived.is_(False)).limit(100).all():
                sc = score_fuzzy_match(search_q, ex.title, ex.description or "")
                if sc > 0:
                    ex_hits.append((sc, {
                        "key": f"exam:{ex.id}", "type": "link", "item_type": "exam",
                        "title": ex.title, "subtitle": "آزمون بیرونی" if fa else "External Exam",
                        "url": "/student/exams" if user.role == UserRole.STUDENT else f"/tutor/exams",
                        "icon": "📝",
                    }))
            for pe in db.query(PracticeExam).filter(PracticeExam.is_active.is_(True)).limit(100).all():
                sc = score_fuzzy_match(search_q, pe.title, pe.grade or "")
                if sc > 0:
                    ex_hits.append((sc, {
                        "key": f"pexam:{pe.id}", "type": "link", "item_type": "exam",
                        "title": pe.title, "subtitle": "آزمون تمرینی" if fa else "Practice Exam",
                        "url": "/student/practice-exams" if user.role == UserRole.STUDENT else f"/tutor/practice-exams/{pe.id}",
                        "icon": "✍️",
                    }))
            ex_hits.sort(key=lambda x: (-x[0], x[1]["title"]))
            if ex_hits:
                groups.append({
                    "id": "exams",
                    "label": "آزمون‌ها" if fa else "Exams",
                    "items": [it for _, it in ex_hits[:eff_limit]],
                })

        # 4c. Study Plans
        if user.role == UserRole.STUDENT or user.is_owner or "plans.view" in perms:
            pq = db.query(StudyPlan).options(joinedload(StudyPlan.student))
            if user.role == UserRole.STUDENT:
                pq = pq.filter(StudyPlan.student_id == user.id, StudyPlan.status.in_((PlanStatus.PUBLISHED.value, PlanStatus.ARCHIVED.value)))
            elif acc_ids is not None:
                pq = pq.filter(StudyPlan.student_id.in_(list(acc_ids))) if acc_ids else None
            if pq is not None:
                plan_hits: List[Tuple[int, Dict[str, Any]]] = []
                for pl in pq.order_by(StudyPlan.start_date.desc()).limit(120).all():
                    st_name = pl.student.full_name if pl.student else ""
                    p_title = pl.title or (f"برنامه {st_name}" if fa else f"Plan for {st_name}")
                    sc = score_fuzzy_match(search_q, p_title, st_name)
                    if sc > 0:
                        plan_hits.append((sc, {
                            "key": f"plan:{pl.id}", "type": "link", "item_type": "plan",
                            "title": p_title, "subtitle": st_name,
                            "url": "/student/plan" if user.role == UserRole.STUDENT else f"/tutor/plans/{pl.id}",
                            "icon": "📅",
                        }))
                plan_hits.sort(key=lambda x: (-x[0], x[1]["title"]))
                if plan_hits:
                    groups.append({
                        "id": "plans",
                        "label": "برنامه‌های مطالعاتی" if fa else "Study Plans",
                        "items": [it for _, it in plan_hits[:eff_limit]],
                    })

        # 4d. Books & Subjects (Resources)
        if user.role == UserRole.STUDENT or user.is_owner or "curriculum.view" in perms:
            res_hits: List[Tuple[int, Dict[str, Any]]] = []
            for bk in db.query(Book).limit(120).all():
                sc = score_fuzzy_match(search_q, bk.title, getattr(bk, "publisher", "") or "")
                if sc > 0:
                    res_hits.append((sc, {
                        "key": f"book:{bk.id}", "type": "link", "item_type": "resource",
                        "title": bk.title, "subtitle": "کتاب" if fa else "Book",
                        "url": "/student/curriculum" if user.role == UserRole.STUDENT else "/tutor/books",
                        "icon": "📑",
                    }))
            for sb in db.query(Subject).limit(100).all():
                sc = score_fuzzy_match(search_q, sb.name, sb.description or "")
                if sc > 0:
                    res_hits.append((sc, {
                        "key": f"subject:{sb.id}", "type": "link", "item_type": "resource",
                        "title": sb.name, "subtitle": "درس" if fa else "Subject",
                        "url": "/student/curriculum" if user.role == UserRole.STUDENT else "/tutor/subjects",
                        "icon": "📖",
                    }))
            res_hits.sort(key=lambda x: (-x[0], x[1]["title"]))
            if res_hits:
                groups.append({
                    "id": "resources",
                    "label": "منابع و دروس" if fa else "Resources",
                    "items": [it for _, it in res_hits[:eff_limit]],
                })

    return {
        "query": q,
        "command_only": command_only,
        "in_preview": in_preview,
        "groups": groups,
    }


def record_palette_usage(
    db: Session,
    user: User,
    *,
    item_key: str,
    item_type: str,
    title: str,
    subtitle: str = "",
    url: str,
    icon: str = "⚡",
) -> None:
    clean_key = (item_key or "").strip()[:160]
    clean_url = (url or "").strip()[:400]
    if not clean_key or not clean_url or not clean_url.startswith("/"):
        return
    existing = (
        db.query(CommandPaletteItem)
        .filter(CommandPaletteItem.user_id == user.id, CommandPaletteItem.item_key == clean_key)
        .first()
    )
    if existing is not None:
        existing.title = (title or existing.title)[:180]
        existing.subtitle = (subtitle or "")[:200] or None
        existing.url = clean_url
        existing.icon = (icon or existing.icon)[:16]
        existing.use_count = int(existing.use_count or 0) + 1
        existing.last_used_at = now_utc()
    else:
        db.add(
            CommandPaletteItem(
                user_id=user.id,
                item_key=clean_key,
                item_type=(item_type or "link")[:32],
                title=(title or clean_key)[:180],
                subtitle=(subtitle or "")[:200] or None,
                url=clean_url,
                icon=(icon or "⚡")[:16],
                is_favorite=False,
                use_count=1,
                last_used_at=now_utc(),
            )
        )
    db.commit()


def toggle_palette_favorite(
    db: Session,
    user: User,
    *,
    item_key: str,
    item_type: str,
    title: str,
    subtitle: str = "",
    url: str,
    icon: str = "⚡",
) -> bool:
    clean_key = (item_key or "").strip()[:160]
    clean_url = (url or "").strip()[:400]
    if not clean_key:
        return False
    existing = (
        db.query(CommandPaletteItem)
        .filter(CommandPaletteItem.user_id == user.id, CommandPaletteItem.item_key == clean_key)
        .first()
    )
    if existing is not None:
        existing.is_favorite = not bool(existing.is_favorite)
        existing.last_used_at = now_utc()
        db.commit()
        return bool(existing.is_favorite)
    if not clean_url.startswith("/"):
        return False
    rec = CommandPaletteItem(
        user_id=user.id,
        item_key=clean_key,
        item_type=(item_type or "link")[:32],
        title=(title or clean_key)[:180],
        subtitle=(subtitle or "")[:200] or None,
        url=clean_url,
        icon=(icon or "⚡")[:16],
        is_favorite=True,
        use_count=1,
        last_used_at=now_utc(),
    )
    db.add(rec)
    db.commit()
    return True

"""Granular permission registry and built-in role templates for Valhalla-Tutor RBAC."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, FrozenSet, Iterable, List, Tuple


@dataclass(frozen=True)
class PermissionDefinition:
    """Metadata describing a single registered application permission."""

    key: str
    domain: str
    action: str
    label: str
    description: str
    is_owner_only: bool = False
    is_sensitive: bool = False
    supports_scope: bool = False


@dataclass(frozen=True)
class RoleTemplate:
    """Immutable template for a built-in system role."""

    slug: str
    name: str
    description: str
    default_scope_type: str
    permissions: FrozenSet[str]
    is_owner_role: bool = False


PERMISSION_REGISTRY: Dict[str, PermissionDefinition] = {}


def register_permission(defn: PermissionDefinition) -> PermissionDefinition:
    """Register a permission in the global application registry.

    Future features should call this during module import or startup so new
    permissions automatically flow into database seeding and custom role builders.
    """
    if not defn.key or "." not in defn.key:
        raise ValueError(f"Permission key must use 'domain.action' format: {defn.key!r}")
    existing = PERMISSION_REGISTRY.get(defn.key)
    if existing is not None and existing != defn:
        raise ValueError(f"Conflicting permission registration for key {defn.key!r}")
    PERMISSION_REGISTRY[defn.key] = defn
    return defn


def _register_many(defs: Iterable[PermissionDefinition]) -> None:
    for d in defs:
        register_permission(d)


# ---------------------------------------------------------------------------
# Registered Application Permissions (14 Domains)
# ---------------------------------------------------------------------------

_register_many(
    [
        # 1. Student Management
        PermissionDefinition(
            "students.view", "students", "view", "View students",
            "View student profiles, status, and directory entries.", supports_scope=True,
        ),
        PermissionDefinition(
            "students.create", "students", "create", "Create students",
            "Create new student accounts.",
        ),
        PermissionDefinition(
            "students.edit", "students", "edit", "Edit students",
            "Update student grade, academic track, and subject customizations.", supports_scope=True,
        ),
        PermissionDefinition(
            "students.view_as", "students", "view_as", "View as Student (read-only preview)",
            "Preview the student interface in strictly read-only mode for authorized students without exposing credentials or triggering side effects.",
            is_owner_only=True, is_sensitive=True, supports_scope=True,
        ),
        PermissionDefinition(
            "students.manage_status", "students", "manage_status", "Manage student status & access",
            "Activate/deactivate student accounts, reset passwords/2FA, and revoke student sessions.",
            is_sensitive=True, supports_scope=True,
        ),
        PermissionDefinition(
            "students.delete", "students", "delete", "Delete students",
            "Permanently remove student accounts.", is_sensitive=True, supports_scope=True,
        ),
        PermissionDefinition(
            "students.assign_staff", "students", "assign_staff", "Assign staff to students",
            "Assign or unassign staff members to student records.",
            is_sensitive=True, supports_scope=True,
        ),
        # 2. Study Plans & Assignments
        PermissionDefinition(
            "plans.view", "plans", "view", "View study plans",
            "View student study plans, assignments, and estimates.", supports_scope=True,
        ),
        PermissionDefinition(
            "plans.create", "plans", "create", "Create study plans",
            "Create draft study plans and add assignments.", supports_scope=True,
        ),
        PermissionDefinition(
            "plans.edit", "plans", "edit", "Edit study plans",
            "Edit, move, reorder, and reset completion on assignments.", supports_scope=True,
        ),
        PermissionDefinition(
            "plans.publish", "plans", "publish", "Publish & archive study plans",
            "Publish draft study plans to students and archive plans.", supports_scope=True,
        ),
        PermissionDefinition(
            "plans.delete", "plans", "delete", "Delete study plans",
            "Delete draft study plans and assignments.", supports_scope=True,
        ),
        PermissionDefinition(
            "plans.export", "plans", "export", "Export study plans",
            "Export study plan sheets and PNG renders.", supports_scope=True,
        ),
        # 3. Exams, Grading & Restricted Answer Keys
        PermissionDefinition(
            "exams.view", "exams", "view", "View exams & results",
            "View external, practice, and historical exams, attempts, and report cards.",
            supports_scope=True,
        ),
        PermissionDefinition(
            "exams.create", "exams", "create", "Create exams & sessions",
            "Create exam series, sessions, practice exams, booklets, and historical records.",
        ),
        PermissionDefinition(
            "exams.edit", "exams", "edit", "Edit exams & assignments",
            "Edit exam metadata, schedules, student assignments, deadlines, and device locks.",
            supports_scope=True,
        ),
        PermissionDefinition(
            "exams.delete", "exams", "delete", "Delete & archive exams",
            "Archive, restore, or delete exam series and sessions.", is_sensitive=True,
        ),
        PermissionDefinition(
            "exams.grade", "exams", "grade", "Grade & review exam results",
            "Review, reopen, and correct student exam results.", supports_scope=True,
        ),
        PermissionDefinition(
            "exams.answer_keys", "exams", "answer_keys", "Manage restricted answer keys",
            "Configure/seal answer keys, unlock sealed exams, and upload/download solution PDFs.",
            is_sensitive=True,
        ),
        # 4. Academic Reports & Analytics
        PermissionDefinition(
            "analytics.view", "analytics", "view", "View analytics",
            "View cohort and individual student progress analytics.", supports_scope=True,
        ),
        PermissionDefinition(
            "analytics.export", "analytics", "export", "Export analytics",
            "Export academic analytics reports.", supports_scope=True,
        ),
        PermissionDefinition(
            "analytics.configure", "analytics", "configure", "Configure analytics thresholds",
            "Modify weak/mastered/drop thresholds and cache settings.", is_sensitive=True,
        ),
        # 5. Billing, Settlement & Financial Reports
        PermissionDefinition(
            "billing.view", "billing", "view", "View billing & invoices",
            "View student tuition profiles, invoices, and payment SMS logs.", supports_scope=True,
        ),
        PermissionDefinition(
            "billing.issue", "billing", "issue", "Issue invoices & overrides",
            "Issue single/bulk invoices and adjust student tuition overrides.", supports_scope=True,
        ),
        PermissionDefinition(
            "billing.settle", "billing", "settle", "Settle & reconcile payments",
            "Manually mark invoices paid, link bank SMS payments, and send billing reminders.",
            is_sensitive=True, supports_scope=True,
        ),
        PermissionDefinition(
            "billing.cancel", "billing", "cancel", "Cancel invoices",
            "Cancel unpaid invoices.", is_sensitive=True, supports_scope=True,
        ),
        PermissionDefinition(
            "billing.reports", "billing", "reports", "View & export financial reports",
            "Access financial KPIs, reconciliation conflicts, and revenue summaries.",
        ),
        PermissionDefinition(
            "billing.configure", "billing", "configure", "Configure billing & payment gateways",
            "Modify tuition defaults, payment provider settings, and webhook secrets.",
            is_sensitive=True,
        ),
        # 6. Chat, Conversations & Attachments
        PermissionDefinition(
            "chat.view", "chat", "view", "View conversations",
            "Read student messaging threads, inbox counts, and receive real-time chat events.",
            supports_scope=True,
        ),
        PermissionDefinition(
            "chat.send", "chat", "send", "Send, edit & delete messages",
            "Send replies and edit/delete own messages in authorized conversations.",
            supports_scope=True,
        ),
        PermissionDefinition(
            "chat.attachments", "chat", "attachments", "Upload & download chat attachments",
            "Upload and download files, images, and voice notes in authorized conversations.",
            supports_scope=True,
        ),
        # 7. Meetings & Scheduling
        PermissionDefinition(
            "meetings.view", "meetings", "view", "View meetings & scheduler",
            "View calendar, meetings, reminders, and scheduler proposals.", supports_scope=True,
        ),
        PermissionDefinition(
            "meetings.create", "meetings", "create", "Create meetings & proposals",
            "Schedule new student meetings and generate weekly proposals.", supports_scope=True,
        ),
        PermissionDefinition(
            "meetings.edit", "meetings", "edit", "Edit & reschedule meetings",
            "Edit, reschedule, update status, and dismiss reminders for meetings.", supports_scope=True,
        ),
        PermissionDefinition(
            "meetings.approve", "meetings", "approve", "Approve schedule proposals",
            "Approve generated weekly schedule proposals into live meetings.", supports_scope=True,
        ),
        PermissionDefinition(
            "meetings.calendar_sync", "meetings", "calendar_sync", "Manage calendar sync",
            "Configure and trigger Google/Notion calendar integrations for own schedule.",
        ),
        # 8. Books, Videos & Curriculum
        PermissionDefinition(
            "curriculum.view", "curriculum", "view", "View curriculum",
            "View books, chapters, subjects, and academic tracks.",
        ),
        PermissionDefinition(
            "curriculum.create", "curriculum", "create", "Create curriculum resources",
            "Create books, chapters, subjects, and academic tracks.",
        ),
        PermissionDefinition(
            "curriculum.edit", "curriculum", "edit", "Edit curriculum resources",
            "Edit books, chapters, subjects, tracks, and subject weights.",
        ),
        PermissionDefinition(
            "curriculum.delete", "curriculum", "delete", "Delete curriculum resources",
            "Delete books, chapters, subjects, and academic tracks.", is_sensitive=True,
        ),
        # 9. AI Support Management
        PermissionDefinition(
            "ai_support.view", "ai_support", "view", "View AI support settings",
            "Inspect AI support assistant configuration and status.",
        ),
        PermissionDefinition(
            "ai_support.configure", "ai_support", "configure", "Configure AI support",
            "Update AI support mode, models, API keys, and system prompt.", is_sensitive=True,
        ),
        # 10. Public Landing Page & Student Achievements
        PermissionDefinition(
            "landing.view", "landing", "view", "View public content",
            "View public landing page and student achievement management data.",
        ),
        PermissionDefinition(
            "landing.edit", "landing", "edit", "Edit public content",
            "Create and edit landing page sections and student achievements.",
        ),
        PermissionDefinition(
            "landing.publish", "landing", "publish", "Publish public content",
            "Publish or unpublish public landing page content and achievements.",
            is_sensitive=True,
        ),
        # 11. Staff & Role Management
        PermissionDefinition(
            "staff.view", "staff", "view", "View staff accounts",
            "List and inspect staff accounts, assigned roles, and scopes.",
        ),
        PermissionDefinition(
            "staff.create", "staff", "create", "Create staff accounts",
            "Create new staff accounts within delegable permission limits.", is_sensitive=True,
        ),
        PermissionDefinition(
            "staff.edit", "staff", "edit", "Edit staff roles & scopes",
            "Modify staff role assignments and record-level scopes within delegable limits.",
            is_sensitive=True,
        ),
        PermissionDefinition(
            "staff.suspend", "staff", "suspend", "Suspend & activate staff",
            "Suspend or reactivate non-owner staff accounts and revoke their sessions.",
            is_sensitive=True,
        ),
        PermissionDefinition(
            "staff.delete", "staff", "delete", "Delete staff accounts",
            "Delete non-owner staff accounts.", is_sensitive=True,
        ),
        PermissionDefinition(
            "roles.view", "roles", "view", "View roles & permissions",
            "Inspect built-in and custom RBAC roles and permission definitions.",
        ),
        PermissionDefinition(
            "roles.manage", "roles", "manage", "Manage custom roles",
            "Create, edit, and delete custom roles within delegable permission limits.",
            is_sensitive=True,
        ),
        # 12. Integrations & Configuration
        PermissionDefinition(
            "integrations.view", "integrations", "view", "View integrations",
            "View captcha and webhook integration settings.",
        ),
        PermissionDefinition(
            "integrations.configure", "integrations", "configure", "Configure integrations",
            "Modify captcha keys and sync Telegram webhooks.", is_sensitive=True,
        ),
        PermissionDefinition(
            "system.view", "system", "view", "View system status",
            "View system diagnostics, disk usage, and app metrics.",
        ),
        PermissionDefinition(
            "system.maintenance", "system", "maintenance", "Manage maintenance mode",
            "Toggle maintenance mode and bypass maintenance lockout.", is_sensitive=True,
        ),
        # 13. Audit Logs
        PermissionDefinition(
            "audit.view", "audit", "view", "View audit logs",
            "View assignment, exam, and RBAC security audit histories.", supports_scope=True,
        ),
        PermissionDefinition(
            "audit.export", "audit", "export", "Export audit logs",
            "Export security and operational audit logs.", is_sensitive=True,
        ),
        # 14. Sensitive Owner-Only System Operations
        PermissionDefinition(
            "system.database", "system_owner", "database", "Database administration",
            "Test, migrate, and roll back application database connections.",
            is_owner_only=True, is_sensitive=True,
        ),
        PermissionDefinition(
            "system.backups", "system_owner", "backups", "Backups & snapshots",
            "Configure Telegram backups, run manual backups, and download DB snapshots.",
            is_owner_only=True, is_sensitive=True,
        ),
        PermissionDefinition(
            "system.credentials", "system_owner", "credentials", "Infrastructure credentials",
            "Manage sensitive infrastructure secrets and encryption credentials.",
            is_owner_only=True, is_sensitive=True,
        ),
        PermissionDefinition(
            "system.ownership", "system_owner", "ownership", "Ownership transfer",
            "Transfer protected Owner status to another active staff account.",
            is_owner_only=True, is_sensitive=True,
        ),
        PermissionDefinition(
            "system.branding", "system_owner", "branding", "Manage white-label branding",
            "Configure deployment organization name, logos, favicons, PWA icons, brand colors, and footer contact/social branding.",
            is_owner_only=True, is_sensitive=True,
        ),
        # 15. Teacher Management
        PermissionDefinition(
            "teachers.view", "teachers", "view", "View teachers",
            "View subject teachers, assignments, workload, and performance overview.",
        ),
        PermissionDefinition(
            "teachers.create", "teachers", "create", "Create teachers",
            "Request creation of new teacher accounts (requires VPS approval).",
            is_sensitive=True,
        ),
        PermissionDefinition(
            "teachers.edit", "teachers", "edit", "Edit teachers",
            "Edit teacher profiles, subjects, grades, tracks, student scope, availability, and capacity.",
            is_sensitive=True,
        ),
        PermissionDefinition(
            "teachers.suspend", "teachers", "suspend", "Suspend & activate teachers",
            "Suspend or reactivate teacher accounts and revoke active sessions.",
            is_sensitive=True,
        ),
        # 16. Academic Q&A
        PermissionDefinition(
            "qa.view_assigned", "qa", "view_assigned", "View assigned Q&A questions",
            "View academic Q&A threads assigned to this teacher and minimal student context.",
        ),
        PermissionDefinition(
            "qa.answer", "qa", "answer", "Answer Q&A questions",
            "Reply to assigned Q&A threads with text, attachments, or voice, request clarification, update status, and bookmark.",
        ),
        PermissionDefinition(
            "qa.manage_availability", "qa", "manage_availability", "Manage own Q&A availability",
            "Toggle own availability for receiving new questions and update daily capacity.",
        ),
        PermissionDefinition(
            "qa.templates", "qa", "templates", "Manage own Q&A templates",
            "Create, edit, and delete personal reusable Q&A answer templates.",
        ),
        PermissionDefinition(
            "qa.view_all", "qa", "view_all", "View all Q&A threads & analytics",
            "Inspect all academic Q&A threads, unanswered queues, and performance analytics.",
            supports_scope=True,
        ),
        PermissionDefinition(
            "qa.reassign", "qa", "reassign", "Reassign Q&A questions",
            "Reassign questions between eligible teachers and assign pending-assignment questions.",
            is_sensitive=True,
        ),
        PermissionDefinition(
            "qa.moderate", "qa", "moderate", "Moderate Q&A content",
            "Hide/unhide Q&A messages and close or reopen threads with audit logging.",
            is_sensitive=True,
        ),
        PermissionDefinition(
            "qa.configure", "qa", "configure", "Configure Q&A settings",
            "Manage Q&A limits, attachment rules, auto-assignment, SLA thresholds, reopen policy, ratings, and subject availability.",
            is_sensitive=True,
        ),
        # 17. Smart Student Radar
        PermissionDefinition(
            "radar.view", "radar", "view", "View Smart Student Radar",
            "View Smart Student Radar alerts, dashboard summary widget, and daily briefing within student scope.",
            supports_scope=True,
        ),
        PermissionDefinition(
            "radar.manage_rules", "radar", "manage_rules", "Manage Radar rules & settings",
            "Configure Radar thresholds, overrides, exclusions, approved absences, and global notification settings.",
            is_sensitive=True,
        ),
        PermissionDefinition(
            "radar.resolve", "radar", "resolve", "Resolve & snooze Radar alerts",
            "Mark Radar alerts reviewed or resolved, snooze, or dismiss alerts within student scope.",
            supports_scope=True,
        ),
        PermissionDefinition(
            "radar.history", "radar", "history", "View Radar history & audit",
            "View historical Radar alerts, advisor interventions, and Radar audit logs within student scope.",
            supports_scope=True,
        ),
        PermissionDefinition(
            "radar.followups", "radar", "followups", "Manage Radar follow-ups",
            "Add private advisor follow-up notes, assign follow-up responsibility, and schedule reminders within student scope.",
            supports_scope=True,
        ),
        # 18. Bug Reporting & Developer Center
        PermissionDefinition(
            "bugs.view", "bugs", "view", "View Developer Center & bugs",
            "View sanitized automatic error groups, occurrences, and user bug reports without student/financial access.",
        ),
        PermissionDefinition(
            "bugs.triage", "bugs", "triage", "Triage errors & bug reports",
            "Update severity/status, assign, merge, reopen, mark regressions, add internal notes, and reply to reporters.",
        ),
        PermissionDefinition(
            "bugs.export", "bugs", "export", "Export sanitized debug reports",
            "Generate copyable sanitized debugging reports for Codex or Antigravity.",
        ),
        PermissionDefinition(
            "bugs.configure", "bugs", "configure", "Configure bug reporting",
            "Configure reporting categories, enabled sources, retention, sampling, notification thresholds, and rate limits.",
            is_owner_only=True, is_sensitive=True,
        ),
        # 19. Organizational Structure & Visual Org Chart
        PermissionDefinition(
            "org.view", "org", "view", "View organization chart",
            "View interactive organization chart, departments, positions, and reporting relationships.",
        ),
        PermissionDefinition(
            "org.manage", "org", "manage", "Manage organization structure",
            "Create, edit, reorder, archive, and restructure departments, positions, reporting lines, and delegations.",
            is_sensitive=True,
        ),
        PermissionDefinition(
            "org.transfer", "org", "transfer", "Transfer org responsibilities",
            "Preview restructuring impact, manage temporary delegations, and initiate responsibility or student transfers (VPS approval still applies to access expansion).",
            is_sensitive=True,
        ),
        PermissionDefinition(
            "org.export", "org", "export", "Export organization chart",
            "Export permission-filtered PNG and printable PDF views of the organization chart.",
        ),
        PermissionDefinition(
            "org.configure", "org", "configure", "Configure organization defaults",
            "Configure workload thresholds, span-of-control warnings, and default chart display preferences.",
            is_sensitive=True,
        ),
        PermissionDefinition(
            "org.relationships", "org", "relationships", "Manage operational org relationships",
            "Create, configure, suspend, or remove operational team relationships, connection permissions, templates, and team settings (Owner-only by default; expansions require VPS approval).",
            is_owner_only=True, is_sensitive=True,
        ),
    ]
)


def get_registered_permissions() -> List[PermissionDefinition]:
    """Return all registered permissions ordered by domain and key."""
    return sorted(PERMISSION_REGISTRY.values(), key=lambda p: (p.domain, p.key))


def get_permission_keys() -> FrozenSet[str]:
    """Return the immutable set of all registered permission keys."""
    return frozenset(PERMISSION_REGISTRY.keys())


def get_owner_only_permissions() -> FrozenSet[str]:
    """Return permission keys strictly reserved for the Owner."""
    return frozenset(k for k, v in PERMISSION_REGISTRY.items() if v.is_owner_only)


def get_permissions_grouped_by_domain() -> Dict[str, List[PermissionDefinition]]:
    """Return registered permissions grouped by domain name."""
    grouped: Dict[str, List[PermissionDefinition]] = {}
    for perm in get_registered_permissions():
        grouped.setdefault(perm.domain, []).append(perm)
    return grouped


OWNER_ONLY_PERMISSIONS: FrozenSet[str] = get_owner_only_permissions()


# ---------------------------------------------------------------------------
# Built-in Role Templates (Least Privilege)
# ---------------------------------------------------------------------------

_GENERAL_ADMIN_PERMISSIONS: FrozenSet[str] = frozenset(
    {
        "students.view", "students.create", "students.edit", "students.manage_status",
        "students.delete", "students.assign_staff",
        "plans.view", "plans.create", "plans.edit", "plans.publish", "plans.delete", "plans.export",
        "exams.view", "exams.create", "exams.edit", "exams.delete", "exams.grade", "exams.answer_keys",
        "analytics.view", "analytics.export", "analytics.configure",
        "billing.view", "billing.issue", "billing.settle", "billing.cancel", "billing.reports",
        "chat.view", "chat.send", "chat.attachments",
        "meetings.view", "meetings.create", "meetings.edit", "meetings.approve", "meetings.calendar_sync",
        "curriculum.view", "curriculum.create", "curriculum.edit", "curriculum.delete",
        "ai_support.view", "ai_support.configure",
        "landing.view", "landing.edit", "landing.publish",
        "staff.view", "staff.create", "staff.edit", "staff.suspend",
        "roles.view", "roles.manage",
        "integrations.view", "integrations.configure",
        "system.view", "system.maintenance",
        "audit.view",
        "teachers.view", "teachers.create", "teachers.edit", "teachers.suspend",
        "qa.view_all", "qa.reassign", "qa.moderate", "qa.configure",
        "radar.view", "radar.manage_rules", "radar.resolve", "radar.history", "radar.followups",
        "org.view", "org.manage", "org.transfer", "org.export", "org.configure",
    }
)

BUILTIN_ROLE_TEMPLATES: Tuple[RoleTemplate, ...] = (
    RoleTemplate(
        slug="owner",
        name="Owner",
        description="Protected organization owner with unrestricted access including sensitive system operations.",
        default_scope_type="all",
        permissions=frozenset(PERMISSION_REGISTRY.keys()),
        is_owner_role=True,
    ),
    RoleTemplate(
        slug="general_admin",
        name="General Administrator",
        description="Broad operational administrator without Owner-only database, backup, credential, or ownership privileges.",
        default_scope_type="all",
        permissions=_GENERAL_ADMIN_PERMISSIONS,
    ),
    RoleTemplate(
        slug="academic_advisor",
        name="Academic Advisor",
        description="Manages study plans, progress reviews, grading, chat, and meetings for assigned students.",
        default_scope_type="assigned",
        permissions=frozenset(
            {
                "students.view", "students.edit",
                "plans.view", "plans.create", "plans.edit", "plans.publish", "plans.delete", "plans.export",
                "exams.view", "exams.grade",
                "analytics.view",
                "chat.view", "chat.send", "chat.attachments",
                "meetings.view", "meetings.create", "meetings.edit", "meetings.approve", "meetings.calendar_sync",
                "curriculum.view",
                "radar.view", "radar.resolve", "radar.history", "radar.followups",
            }
        ),
    ),
    RoleTemplate(
        slug="assistant_advisor",
        name="Assistant Advisor",
        description="Supports drafting plans, viewing exam/analytics progress, and messaging assigned students.",
        default_scope_type="assigned",
        permissions=frozenset(
            {
                "students.view",
                "plans.view", "plans.create", "plans.edit", "plans.export",
                "exams.view",
                "analytics.view",
                "chat.view", "chat.send", "chat.attachments",
                "meetings.view",
                "curriculum.view",
                "radar.view", "radar.history", "radar.followups",
            }
        ),
    ),
    RoleTemplate(
        slug="financial_manager",
        name="Financial Manager",
        description="Manages tuition billing, invoices, SMS/manual settlement, financial reports, and billing config.",
        default_scope_type="all",
        permissions=frozenset(
            {
                "billing.view", "billing.issue", "billing.settle", "billing.cancel",
                "billing.reports", "billing.configure",
                "audit.view",
            }
        ),
    ),
    RoleTemplate(
        slug="exam_manager",
        name="Exam Manager",
        description="Manages external, practice, and historical exams, grading, and restricted answer keys.",
        default_scope_type="all",
        permissions=frozenset(
            {
                "exams.view", "exams.create", "exams.edit", "exams.delete",
                "exams.grade", "exams.answer_keys",
                "analytics.view",
                "curriculum.view",
                "audit.view",
                "radar.view", "radar.history",
            }
        ),
    ),
    RoleTemplate(
        slug="content_manager",
        name="Content Manager",
        description="Manages books, subjects, academic tracks, and public landing/achievement content without student access.",
        default_scope_type="none",
        permissions=frozenset(
            {
                "curriculum.view", "curriculum.create", "curriculum.edit", "curriculum.delete",
                "landing.view", "landing.edit", "landing.publish",
            }
        ),
    ),
    RoleTemplate(
        slug="support_agent",
        name="Support Agent",
        description="Handles messaging and support inquiries for assigned students.",
        default_scope_type="assigned",
        permissions=frozenset(
            {
                "students.view",
                "chat.view", "chat.send", "chat.attachments",
                "ai_support.view",
                "meetings.view",
            }
        ),
    ),
    RoleTemplate(
        slug="scheduling_manager",
        name="Scheduling Manager",
        description="Coordinates meetings, weekly schedule proposals, and calendar synchronization.",
        default_scope_type="all",
        permissions=frozenset(
            {
                "students.view",
                "meetings.view", "meetings.create", "meetings.edit", "meetings.approve", "meetings.calendar_sync",
            }
        ),
    ),
    RoleTemplate(
        slug="read_only_analyst",
        name="Read-only Analyst",
        description="Read-only visibility into students, plans, exams, analytics, billing reports, curriculum, and audit logs.",
        default_scope_type="all",
        permissions=frozenset(
            {
                "students.view",
                "plans.view",
                "exams.view",
                "analytics.view", "analytics.export",
                "billing.view", "billing.reports",
                "curriculum.view",
                "audit.view",
                "radar.view", "radar.history",
                "org.view",
            }
        ),
    ),
    RoleTemplate(
        slug="teacher",
        name="Teacher",
        description="Subject teacher answering assigned academic Q&A questions with strict privacy isolation.",
        default_scope_type="none",
        permissions=frozenset(
            {
                "qa.view_assigned",
                "qa.answer",
                "qa.manage_availability",
                "qa.templates",
            }
        ),
    ),
    RoleTemplate(
        slug="developer",
        name="Developer",
        description="Maintains application reliability via sanitized error diagnostics, bug reports, and system settings with no student, financial, or admin access.",
        default_scope_type="none",
        permissions=frozenset(
            {
                "bugs.view",
                "bugs.triage",
                "bugs.export",
                "bugs.configure",
                "system.view",
                "system.maintenance",
                "system.database",
                "system.backups",
                "system.credentials",
                "integrations.view",
                "integrations.configure",
                "ai_support.view",
                "ai_support.configure",
                "analytics.configure",
                "meetings.calendar_sync",
            }
        ),
    ),
)

BUILTIN_ROLE_TEMPLATES_BY_SLUG: Dict[str, RoleTemplate] = {
    tpl.slug: tpl for tpl in BUILTIN_ROLE_TEMPLATES
}

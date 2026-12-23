"""Relationship-driven Advisor Teams, Dynamic Pair-Wise Authorization & Access Inspector.

Security Invariants:
    1. Effective authorization evaluates EVERY grant independently as a `(permissions, students)`
       pair. Permissions from Team A NEVER combine with student access from Team B.
    2. Only `status == 'active'` relationships within `[starts_at, expires_at)` grant access.
       `pending_vps`, `suspended`, `revoked`, and `expired` grant ZERO access.
    3. `OWNER_ONLY_PERMISSIONS` are stripped unconditionally from all relationships.
    4. Any relationship creation/update that expands permissions or student access requires
       independent Ed25519 VPS approval (`APPROVE_ORG_RELATIONSHIP`).
    5. Student transfers between advisor teams require VPS approval (`TRANSFER_ORG_STUDENT`),
       preserve historical record ownership untouched, and update `OrgStudentTeamHistory`.
    6. Relationships are NON-TRANSITIVE: Advisor A supervising Advisor B never grants A
       access to B's team unless explicitly configured via B's own direct relationship.
"""
from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Sequence, Set, Tuple

from sqlalchemy import inspect, or_
from sqlalchemy.orm import Session

from app.core.permissions import OWNER_ONLY_PERMISSIONS, PERMISSION_REGISTRY
from app.core.timezone import now_utc
from app.models.org_chart import (
    OrgNodePosition,
    OrgRelationship,
    OrgRelationshipTemplate,
    OrgStudentTeamHistory,
    OrgTeam,
)
from app.models.rbac import (
    AccessScopeType,
    ApprovalOperationType,
    StaffAccessScope,
    StaffStudentAssignment,
)
from app.models.user import User, UserRole
from app.services.org_chart_service import (
    OrgConflictError,
    OrgNotFoundError,
    OrgPermissionError,
    OrgValidationError,
    _clean_color,
    _parse_iso_dt,
    _parse_uuid,
    _slugify,
    log_org_audit,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

VALID_RELATIONSHIP_TYPES = (
    "advisor_student",
    "advisor_assistant",
    "advisor_finance",
    "advisor_teacher",
    "senior_advisor_supervision",
    "custom",
)
VALID_SCOPE_MODES = ("team_all", "selected", "team_filtered")
VALID_HIST_MODES = ("none", "read_only")
VALID_LINE_STYLES = ("solid", "dashed", "dotted")

_READ_ONLY_SUFFIXES = (".view", ".reports", ".history", ".export", ".view_assigned", ".view_all")
_ACADEMIC_MUTATING_PREFIXES = ("plans.create", "plans.edit", "plans.publish", "plans.delete", "exams.create", "exams.edit", "exams.delete", "exams.grade", "students.edit")
_BILLING_PREFIX = "billing."

DEFAULT_TEMPLATES: Tuple[Dict[str, Any], ...] = (
    {
        "slug": "advisor_assistant",
        "name": "دستیار مشاور",
        "name_en": "Advisor Assistant",
        "relationship_type": "advisor_assistant",
        "default_permission_keys": [
            "students.view", "plans.view", "plans.create", "plans.edit",
            "exams.view", "analytics.view", "chat.view", "chat.send",
            "meetings.view", "radar.view", "radar.history",
        ],
        "default_student_scope_mode": "team_all",
        "default_read_only": False,
        "default_historical_access": "none",
        "color": "#0ea5e9",
        "line_style": "solid",
    },
    {
        "slug": "advisor_finance",
        "name": "مدیر مالی تیم",
        "name_en": "Team Finance Manager",
        "relationship_type": "advisor_finance",
        "default_permission_keys": [
            "students.view", "billing.view", "billing.issue", "billing.settle", "billing.reports",
        ],
        "default_student_scope_mode": "team_all",
        "default_read_only": False,
        "default_historical_access": "read_only",
        "color": "#10b981",
        "line_style": "solid",
    },
    {
        "slug": "advisor_teacher",
        "name": "دبیر علمی تیم",
        "name_en": "Team Subject Teacher",
        "relationship_type": "advisor_teacher",
        "default_permission_keys": ["qa.view_assigned", "qa.answer", "qa.templates"],
        "default_student_scope_mode": "team_filtered",
        "default_read_only": False,
        "default_historical_access": "none",
        "color": "#8b5cf6",
        "line_style": "dashed",
    },
    {
        "slug": "senior_advisor_supervision",
        "name": "نظارت مشاور ارشد",
        "name_en": "Senior Advisor Supervision",
        "relationship_type": "senior_advisor_supervision",
        "default_permission_keys": [
            "students.view", "plans.view", "exams.view", "analytics.view", "radar.view", "radar.history",
        ],
        "default_student_scope_mode": "team_all",
        "default_read_only": True,
        "default_historical_access": "none",
        "color": "#f59e0b",
        "line_style": "dotted",
    },
    {
        "slug": "advisor_student",
        "name": "تخصیص دانش‌آموز",
        "name_en": "Student Assignment",
        "relationship_type": "advisor_student",
        "default_permission_keys": [],
        "default_student_scope_mode": "selected",
        "default_read_only": False,
        "default_historical_access": "none",
        "color": "#6366f1",
        "line_style": "solid",
    },
)


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_read_only_perm(key: str) -> bool:
    return key.endswith(_READ_ONLY_SUFFIXES)


def _tables_ready(db: Session) -> bool:
    try:
        bind = db.get_bind()
        if bind is None:
            return False
        insp = inspect(bind)
        return insp.has_table("org_relationships")
    except Exception:
        return False


def _sanitize_perm_list(raw: Optional[Iterable[str]]) -> List[str]:
    if not raw:
        return []
    out = sorted({str(k).strip() for k in raw if str(k).strip()})
    unknown = [k for k in out if k not in PERMISSION_REGISTRY]
    if unknown:
        raise OrgValidationError(f"Unknown permission key(s): {', '.join(unknown)}")
    owner_only = sorted(set(out) & OWNER_ONLY_PERMISSIONS)
    if owner_only:
        raise OrgPermissionError(
            f"Owner-only permissions cannot be granted via relationships: {', '.join(owner_only)}"
        )
    return out


def _uuid_str_list(raw: Optional[Iterable[Any]]) -> List[str]:
    if not raw:
        return []
    out: List[str] = []
    for item in raw:
        if item is None or str(item).strip() == "":
            continue
        try:
            s = str(uuid.UUID(str(item).strip()))
            if s not in out:
                out.append(s)
        except ValueError:
            continue
    return out


def _str_list(raw: Optional[Iterable[Any]]) -> List[str]:
    if not raw:
        return []
    out: List[str] = []
    for item in raw:
        s = str(item or "").strip()
        if s and s not in out:
            out.append(s)
    return out


# ---------------------------------------------------------------------------
# Templates Seeding & CRUD
# ---------------------------------------------------------------------------


def ensure_default_relationship_templates(db: Session) -> None:
    if not _tables_ready(db):
        return
    try:
        existing = {t.slug for t in db.query(OrgRelationshipTemplate.slug).all()}
    except Exception:
        return
    changed = False
    for tpl in DEFAULT_TEMPLATES:
        if tpl["slug"] in existing:
            continue
        db.add(
            OrgRelationshipTemplate(
                slug=tpl["slug"],
                name=tpl["name"],
                name_en=tpl["name_en"],
                relationship_type=tpl["relationship_type"],
                default_permission_keys=list(tpl["default_permission_keys"]),
                default_student_scope_mode=tpl["default_student_scope_mode"],
                default_read_only=bool(tpl["default_read_only"]),
                default_historical_access=tpl["default_historical_access"],
                color=tpl["color"],
                line_style=tpl["line_style"],
                is_system=True,
            )
        )
        changed = True
    if changed:
        db.commit()


def serialize_template(t: OrgRelationshipTemplate) -> Dict[str, Any]:
    return {
        "id": str(t.id),
        "slug": t.slug,
        "name": t.name,
        "name_en": t.name_en or t.name,
        "relationship_type": t.relationship_type,
        "default_permission_keys": list(t.default_permission_keys or []),
        "default_student_scope_mode": t.default_student_scope_mode,
        "default_read_only": bool(t.default_read_only),
        "default_historical_access": t.default_historical_access,
        "color": t.color,
        "line_style": t.line_style,
        "is_system": bool(t.is_system),
    }


def list_relationship_templates(db: Session) -> List[Dict[str, Any]]:
    ensure_default_relationship_templates(db)
    rows = db.query(OrgRelationshipTemplate).order_by(OrgRelationshipTemplate.is_system.desc(), OrgRelationshipTemplate.name.asc()).all()
    return [serialize_template(r) for r in rows]


def upsert_relationship_template(db: Session, actor: User, data: Dict[str, Any], *, ip_address: Optional[str] = None) -> OrgRelationshipTemplate:
    if not actor.is_owner:
        raise OrgPermissionError("Only the Owner can manage relationship templates.")
    tpl_id = _parse_uuid(data.get("id"), "id")
    tpl = db.query(OrgRelationshipTemplate).filter(OrgRelationshipTemplate.id == tpl_id).first() if tpl_id else None
    name = str(data.get("name") or "").strip()
    if not name:
        raise OrgValidationError("Template name is required.")
    rel_type = str(data.get("relationship_type") or (tpl.relationship_type if tpl else "custom")).strip()
    if rel_type not in VALID_RELATIONSHIP_TYPES:
        raise OrgValidationError("Invalid relationship type.")
    perms = _sanitize_perm_list(data.get("default_permission_keys") or [])
    scope_mode = str(data.get("default_student_scope_mode") or "team_all").strip()
    if scope_mode not in VALID_SCOPE_MODES:
        raise OrgValidationError("Invalid scope mode.")
    hist_mode = str(data.get("default_historical_access") or "none").strip()
    if hist_mode not in VALID_HIST_MODES:
        raise OrgValidationError("Invalid historical access mode.")
    line_style = str(data.get("line_style") or "solid").strip()
    if line_style not in VALID_LINE_STYLES:
        line_style = "solid"

    if tpl is None:
        slug_base = _slugify(str(data.get("slug") or data.get("name_en") or name), "tpl")
        slug = slug_base
        n = 2
        while db.query(OrgRelationshipTemplate.id).filter(OrgRelationshipTemplate.slug == slug).first() is not None:
            slug = f"{slug_base[:58]}-{n}"
            n += 1
        tpl = OrgRelationshipTemplate(slug=slug, is_system=False)
        db.add(tpl)

    tpl.name = name[:120]
    tpl.name_en = (str(data.get("name_en") or "").strip()[:120] or None)
    tpl.relationship_type = rel_type
    tpl.default_permission_keys = perms
    tpl.default_student_scope_mode = scope_mode
    tpl.default_read_only = bool(data.get("default_read_only", False))
    tpl.default_historical_access = hist_mode
    tpl.color = _clean_color(data.get("color"))
    tpl.line_style = line_style
    db.flush()
    log_org_audit(
        db,
        actor_id=actor.id,
        action="RELATIONSHIP_TEMPLATE_SAVED",
        entity_type="template",
        entity_id=str(tpl.id),
        summary=f"Saved relationship template '{tpl.name}'",
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(tpl)
    return tpl


def delete_relationship_template(db: Session, actor: User, tpl_id: uuid.UUID, *, ip_address: Optional[str] = None) -> None:
    if not actor.is_owner:
        raise OrgPermissionError("Only the Owner can delete relationship templates.")
    tpl = db.query(OrgRelationshipTemplate).filter(OrgRelationshipTemplate.id == tpl_id).first()
    if tpl is None:
        raise OrgNotFoundError("Template not found.")
    if tpl.is_system:
        raise OrgValidationError("Built-in system templates cannot be deleted (edit defaults instead).")
    db.delete(tpl)
    log_org_audit(
        db,
        actor_id=actor.id,
        action="RELATIONSHIP_TEMPLATE_DELETED",
        entity_type="template",
        entity_id=str(tpl_id),
        summary=f"Deleted relationship template '{tpl.name}'",
        ip_address=ip_address,
    )
    db.commit()


# ---------------------------------------------------------------------------
# Core Pair-Wise Grant Evaluator (Called by rbac_service)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RelationshipGrant:
    relationship_id: uuid.UUID
    relationship_type: str
    label: str
    source_user_id: uuid.UUID
    team_id: Optional[uuid.UUID]
    permissions: FrozenSet[str]
    student_ids: FrozenSet[uuid.UUID]
    historical_student_ids: FrozenSet[uuid.UUID]
    historical_permissions: FrozenSet[str]
    allowed_subject_ids: Optional[FrozenSet[uuid.UUID]]
    read_only: bool
    expires_at: Optional[datetime]


def expire_stale_relationships(db: Session, *, commit: bool = False) -> int:
    if not _tables_ready(db):
        return 0
    now = now_utc()
    rows = (
        db.query(OrgRelationship)
        .filter(
            OrgRelationship.status == "active",
            OrgRelationship.expires_at.is_not(None),
            OrgRelationship.expires_at <= now,
        )
        .all()
    )
    if not rows:
        return 0
    affected_users: Set[uuid.UUID] = set()
    for r in rows:
        r.status = "expired"
        affected_users.add(r.target_user_id)
    for uid in affected_users:
        u = db.query(User).filter(User.id == uid).first()
        if u:
            u.rbac_version = int(u.rbac_version or 1) + 1
    if commit:
        db.commit()
    else:
        db.flush()
    return len(rows)


def _apply_team_and_readonly_filters(
    raw_perms: Iterable[str],
    *,
    read_only: bool,
    team: Optional[OrgTeam],
) -> FrozenSet[str]:
    clean = {k for k in raw_perms if k in PERMISSION_REGISTRY and k not in OWNER_ONLY_PERMISSIONS}
    if team is not None:
        if not team.allow_team_billing_ops:
            clean = {k for k in clean if not k.startswith(_BILLING_PREFIX)}
        if not team.allow_team_academic_edits:
            clean = {k for k in clean if k not in _ACADEMIC_MUTATING_PREFIXES}
    if read_only:
        clean = {k for k in clean if _is_read_only_perm(k)}
    return frozenset(clean)


def _resolve_relationship_students(
    db: Session,
    rel: OrgRelationship,
) -> Tuple[FrozenSet[uuid.UUID], FrozenSet[uuid.UUID]]:
    """Resolve current team students (non-transitive) and optional historical read-only students."""
    # Direct students assigned to source advisor ONLY (never transitive!)
    team_pool: Set[uuid.UUID] = {
        row[0]
        for row in (
            db.query(StaffStudentAssignment.student_id)
            .join(User, User.id == StaffStudentAssignment.student_id)
            .filter(
                StaffStudentAssignment.staff_user_id == rel.source_user_id,
                User.role == UserRole.STUDENT,
            )
            .all()
        )
    }

    current_ids: Set[uuid.UUID] = set()
    if rel.student_scope_mode == "team_all":
        if rel.auto_include_future_students:
            current_ids = set(team_pool)
        else:
            fixed = {uuid.UUID(s) for s in _uuid_str_list(rel.selected_student_ids)}
            current_ids = fixed & team_pool
    elif rel.student_scope_mode == "selected":
        fixed = {uuid.UUID(s) for s in _uuid_str_list(rel.selected_student_ids)}
        current_ids = fixed & team_pool
    elif rel.student_scope_mode == "team_filtered":
        if not team_pool:
            current_ids = set()
        else:
            grades = _str_list(rel.allowed_grades)
            track_ids = [uuid.UUID(t) for t in _uuid_str_list(rel.allowed_track_ids)]
            if not grades and not track_ids:
                current_ids = set(team_pool) if rel.auto_include_future_students else set()
            else:
                q = db.query(User.id).filter(User.id.in_(team_pool), User.role == UserRole.STUDENT)
                clauses = []
                if grades:
                    clauses.append(User.grade.in_(grades))
                if track_ids:
                    clauses.append(User.academic_track_id.in_(track_ids))
                current_ids = {row[0] for row in q.filter(or_(*clauses)).all()}

    hist_ids: Set[uuid.UUID] = set()
    if rel.historical_access_mode == "read_only":
        hist_rows = (
            db.query(OrgStudentTeamHistory.student_id)
            .filter(
                OrgStudentTeamHistory.advisor_user_id == rel.source_user_id,
                OrgStudentTeamHistory.removed_at.is_not(None),
            )
            .all()
        )
        hist_ids = {row[0] for row in hist_rows} - current_ids

    return frozenset(current_ids), frozenset(hist_ids)


def get_active_relationship_grants(db: Session, user: Optional[User]) -> List[RelationshipGrant]:
    """Return active, non-expired, non-pending relationship grants for a staff user."""
    if user is None or not user.is_active or user.role != UserRole.TUTOR:
        return []
    if not _tables_ready(db):
        return []
    try:
        now = now_utc()
        rels = (
            db.query(OrgRelationship)
            .filter(
                OrgRelationship.target_user_id == user.id,
                OrgRelationship.relationship_type != "advisor_student",
                OrgRelationship.status == "active",
                OrgRelationship.starts_at <= now,
                or_(OrgRelationship.expires_at.is_(None), OrgRelationship.expires_at > now),
            )
            .all()
        )
    except Exception:
        return []
    if not rels:
        return []

    source_ids = {r.source_user_id for r in rels}
    teams_by_advisor = {
        t.advisor_user_id: t
        for t in db.query(OrgTeam).filter(OrgTeam.advisor_user_id.in_(source_ids)).all()
    }

    grants: List[RelationshipGrant] = []
    for r in rels:
        team = teams_by_advisor.get(r.source_user_id)
        eff_perms = _apply_team_and_readonly_filters(
            r.permission_keys or [],
            read_only=bool(r.read_only),
            team=team,
        )
        if not eff_perms:
            continue
        cur_sids, hist_sids = _resolve_relationship_students(db, r)
        hist_perms = frozenset(k for k in eff_perms if _is_read_only_perm(k)) if hist_sids else frozenset()
        subj_list = _uuid_str_list(r.allowed_subject_ids)
        allowed_subjs = frozenset(uuid.UUID(s) for s in subj_list) if subj_list else None
        grants.append(
            RelationshipGrant(
                relationship_id=r.id,
                relationship_type=r.relationship_type,
                label=r.label or r.relationship_type,
                source_user_id=r.source_user_id,
                team_id=team.id if team else r.team_id,
                permissions=eff_perms,
                student_ids=cur_sids,
                historical_student_ids=hist_sids,
                historical_permissions=hist_perms,
                allowed_subject_ids=allowed_subjs,
                read_only=bool(r.read_only),
                expires_at=_as_utc(r.expires_at),
            )
        )
    return grants


def bump_team_dependents_rbac_version(db: Session, advisor_user_id: uuid.UUID) -> None:
    """Invalidate cached permission state for every staff member connected to this advisor."""
    dep_ids = {
        row[0]
        for row in db.query(OrgRelationship.target_user_id)
        .filter(
            OrgRelationship.source_user_id == advisor_user_id,
            OrgRelationship.relationship_type != "advisor_student",
        )
        .all()
    }
    dep_ids.add(advisor_user_id)
    for u in db.query(User).filter(User.id.in_(dep_ids)).all():
        u.rbac_version = int(u.rbac_version or 1) + 1
    db.flush()


def sync_student_team_history_delta(
    db: Session,
    *,
    advisor_user_id: uuid.UUID,
    removed_student_ids: Iterable[uuid.UUID],
    added_student_ids: Iterable[uuid.UUID],
    transferred_to_advisor_id: Optional[uuid.UUID] = None,
    actor_id: Optional[uuid.UUID] = None,
) -> None:
    """Record auditable student team membership intervals without duplicating live state."""
    if not _tables_ready(db):
        return
    now = now_utc()
    rem_set = set(removed_student_ids)
    if rem_set:
        open_rows = (
            db.query(OrgStudentTeamHistory)
            .filter(
                OrgStudentTeamHistory.advisor_user_id == advisor_user_id,
                OrgStudentTeamHistory.student_id.in_(rem_set),
                OrgStudentTeamHistory.removed_at.is_(None),
            )
            .all()
        )
        found = set()
        for row in open_rows:
            row.removed_at = now
            if transferred_to_advisor_id is not None:
                row.transferred_to_advisor_id = transferred_to_advisor_id
            found.add(row.student_id)
        for sid in rem_set - found:
            db.add(
                OrgStudentTeamHistory(
                    advisor_user_id=advisor_user_id,
                    student_id=sid,
                    assigned_at=now,
                    removed_at=now,
                    transferred_to_advisor_id=transferred_to_advisor_id,
                    actor_id=actor_id,
                )
            )
    for sid in set(added_student_ids):
        db.add(
            OrgStudentTeamHistory(
                advisor_user_id=advisor_user_id,
                student_id=sid,
                assigned_at=now,
                removed_at=None,
                actor_id=actor_id,
            )
        )
    db.flush()


# ---------------------------------------------------------------------------
# Teams & Team-Specific Settings
# ---------------------------------------------------------------------------


def _get_or_create_team(db: Session, advisor: User) -> OrgTeam:
    team = db.query(OrgTeam).filter(OrgTeam.advisor_user_id == advisor.id).first()
    if team is None:
        team = OrgTeam(
            advisor_user_id=advisor.id,
            name=f"تیم {advisor.full_name}",
            name_en=f"{advisor.full_name}'s Team",
            color="#4f46e5",
            version=1,
        )
        db.add(team)
        db.flush()
    return team


def serialize_team(t: OrgTeam, advisor_name: str = "", student_count: int = 0, member_count: int = 0) -> Dict[str, Any]:
    return {
        "id": str(t.id),
        "advisor_user_id": str(t.advisor_user_id),
        "advisor_name": advisor_name,
        "name": t.name,
        "name_en": t.name_en or t.name,
        "color": t.color,
        "description": t.description,
        "is_collapsed_default": bool(t.is_collapsed_default),
        "advisor_student_warn_override": t.advisor_student_warn_override,
        "advisor_student_overload_override": t.advisor_student_overload_override,
        "notify_on_student_transfer": bool(t.notify_on_student_transfer),
        "notify_on_overload": bool(t.notify_on_overload),
        "allow_team_billing_ops": bool(t.allow_team_billing_ops),
        "allow_team_academic_edits": bool(t.allow_team_academic_edits),
        "operational_notes": t.operational_notes or "",
        "student_count": student_count,
        "member_count": member_count,
        "version": int(t.version or 1),
    }


def upsert_org_team(db: Session, actor: User, data: Dict[str, Any], *, ip_address: Optional[str] = None) -> OrgTeam:
    if not actor.is_owner:
        raise OrgPermissionError("Only the Owner can create or edit advisor teams.")
    advisor_id = _parse_uuid(data.get("advisor_user_id"), "advisor_user_id")
    if advisor_id is None:
        raise OrgValidationError("advisor_user_id is required.")
    advisor = db.query(User).filter(User.id == advisor_id, User.role == UserRole.TUTOR).first()
    if advisor is None:
        raise OrgNotFoundError("Advisor account not found.")
    team = _get_or_create_team(db, advisor)
    return update_team_settings(db, actor, team.id, data, ip_address=ip_address)


def update_team_settings(db: Session, actor: User, team_id: uuid.UUID, data: Dict[str, Any], *, ip_address: Optional[str] = None) -> OrgTeam:
    if not actor.is_owner:
        raise OrgPermissionError("Only the Owner can modify team-level settings.")
    team = db.query(OrgTeam).filter(OrgTeam.id == team_id).first()
    if team is None:
        raise OrgNotFoundError("Team not found.")
    exp_ver = data.get("expected_version")
    if exp_ver is not None and int(team.version) != int(exp_ver):
        raise OrgConflictError("Team settings were modified by another user.")

    if "name" in data and str(data["name"]).strip():
        team.name = str(data["name"]).strip()[:120]
    if "name_en" in data:
        team.name_en = (str(data["name_en"] or "").strip()[:120] or None)
    if "color" in data:
        team.color = _clean_color(data.get("color"))
    if "description" in data:
        team.description = str(data["description"] or "").strip()[:500]
    if "operational_notes" in data:
        team.operational_notes = (str(data["operational_notes"] or "").strip()[:600] or None)
    for bfield in ("is_collapsed_default", "notify_on_student_transfer", "notify_on_overload", "allow_team_billing_ops", "allow_team_academic_edits"):
        if bfield in data and data[bfield] is not None:
            setattr(team, bfield, bool(data[bfield]))

    warn_raw = data.get("advisor_student_warn_override", team.advisor_student_warn_override)
    over_raw = data.get("advisor_student_overload_override", team.advisor_student_overload_override)
    warn_val = None if warn_raw in (None, "") else max(1, int(warn_raw))
    over_val = None if over_raw in (None, "") else max(1, int(over_raw))
    if warn_val is not None and over_val is not None and over_val < warn_val:
        raise OrgValidationError("Team overload threshold must be >= warning threshold.")
    team.advisor_student_warn_override = warn_val
    team.advisor_student_overload_override = over_val
    team.version = int(team.version or 1) + 1

    # Bump dependent staff versions so billing/academic kill-switches take effect immediately!
    bump_team_dependents_rbac_version(db, team.advisor_user_id)
    log_org_audit(
        db,
        actor_id=actor.id,
        action="TEAM_SETTINGS_UPDATED",
        entity_type="team",
        entity_id=str(team.id),
        target_user_id=team.advisor_user_id,
        summary=f"Updated team settings for '{team.name}'",
        after_json={
            "allow_team_billing_ops": team.allow_team_billing_ops,
            "allow_team_academic_edits": team.allow_team_academic_edits,
            "warn_override": team.advisor_student_warn_override,
            "overload_override": team.advisor_student_overload_override,
        },
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(team)
    return team


# ---------------------------------------------------------------------------
# Cycle Validation, Access-Expansion Detection & Preview
# ---------------------------------------------------------------------------


def validate_relationship_cycle(
    db: Session,
    source_id: uuid.UUID,
    target_id: uuid.UUID,
    rel_type: str,
    *,
    exclude_rel_id: Optional[uuid.UUID] = None,
) -> None:
    if source_id == target_id:
        raise OrgValidationError("Cannot connect a node to itself.")
    if rel_type == "advisor_student":
        return
    # Prevent cycles across active/pending supervision & team hierarchy links of same type
    adj: Dict[uuid.UUID, List[uuid.UUID]] = defaultdict(list)
    q = db.query(OrgRelationship).filter(
        OrgRelationship.relationship_type == rel_type,
        OrgRelationship.status.in_(("active", "pending_vps")),
    )
    if exclude_rel_id is not None:
        q = q.filter(OrgRelationship.id != exclude_rel_id)
    for r in q.all():
        adj[r.source_user_id].append(r.target_user_id)

    # Check if source_id is reachable from target_id (adding source -> target would close a cycle)
    visited: Set[uuid.UUID] = set()
    stack = [target_id]
    while stack:
        cur = stack.pop()
        if cur == source_id:
            raise OrgValidationError("Circular relationship is not allowed.")
        if cur in visited:
            continue
        visited.add(cur)
        stack.extend(adj.get(cur, ()))


def does_relationship_expand_access(
    *,
    rel_type: str,
    new_perms: Iterable[str],
    new_scope_mode: str,
    new_auto_future: bool,
    new_selected_sids: Set[str],
    new_read_only: bool,
    new_hist_mode: str,
    existing: Optional[OrgRelationship] = None,
) -> Tuple[bool, Dict[str, Any]]:
    """Fail-closed detector: returns True whenever a relationship creates or expands access."""
    n_perms = set(new_perms)
    if existing is None:
        if rel_type == "advisor_student":
            return True, {"reason": "new_student_assignment"}
        requires = bool(n_perms)
        return requires, {
            "added_permissions": sorted(n_perms),
            "student_scope_mode": new_scope_mode,
            "auto_include_future_students": bool(new_auto_future),
        }

    old_perms = set(existing.permission_keys or [])
    added_perms = sorted(n_perms - old_perms)
    removed_perms = sorted(old_perms - n_perms)
    old_sel = set(_uuid_str_list(existing.selected_student_ids))
    added_sids = sorted(new_selected_sids - old_sel)
    widened_ro = bool(existing.read_only) and not bool(new_read_only)
    widened_hist = existing.historical_access_mode == "none" and new_hist_mode == "read_only"
    widened_future = (not bool(existing.auto_include_future_students)) and bool(new_auto_future)
    mode_rank = {"selected": 1, "team_filtered": 2, "team_all": 3}
    widened_mode = mode_rank.get(new_scope_mode, 3) > mode_rank.get(existing.student_scope_mode, 1)

    expands = bool(added_perms or added_sids or widened_ro or widened_hist or widened_future or widened_mode)
    return expands, {
        "added_permissions": added_perms,
        "removed_permissions": removed_perms,
        "added_student_ids": added_sids,
        "widened_read_only": widened_ro,
        "widened_historical_access": widened_hist,
        "widened_auto_future": widened_future,
        "widened_scope_mode": widened_mode,
    }


def serialize_relationship(
    r: OrgRelationship,
    user_names: Optional[Dict[uuid.UUID, str]] = None,
    team_names: Optional[Dict[uuid.UUID, str]] = None,
) -> Dict[str, Any]:
    un = user_names or {}
    tn = team_names or {}
    return {
        "id": str(r.id),
        "source_user_id": str(r.source_user_id),
        "source_name": un.get(r.source_user_id, ""),
        "target_user_id": str(r.target_user_id),
        "target_name": un.get(r.target_user_id, ""),
        "team_id": str(r.team_id) if r.team_id else None,
        "team_name": tn.get(r.team_id, "") if r.team_id else "",
        "template_id": str(r.template_id) if r.template_id else None,
        "relationship_type": r.relationship_type,
        "label": r.label or "",
        "status": r.status,
        "permission_keys": list(r.permission_keys or []),
        "student_scope_mode": r.student_scope_mode,
        "auto_include_future_students": bool(r.auto_include_future_students),
        "selected_student_ids": list(r.selected_student_ids or []),
        "allowed_subject_ids": list(r.allowed_subject_ids or []),
        "allowed_grades": list(r.allowed_grades or []),
        "allowed_track_ids": list(r.allowed_track_ids or []),
        "read_only": bool(r.read_only),
        "historical_access_mode": r.historical_access_mode,
        "starts_at": _as_utc(r.starts_at).isoformat() if r.starts_at else None,
        "expires_at": _as_utc(r.expires_at).isoformat() if r.expires_at else None,
        "pending_approval_id": str(r.pending_approval_id) if r.pending_approval_id else None,
        "has_pending_patch": bool(r.pending_patch_json),
        "notes": r.notes or "",
        "version": int(r.version or 1),
    }


def _normalize_rel_inputs(db: Session, data: Dict[str, Any], existing: Optional[OrgRelationship] = None) -> Dict[str, Any]:
    rel_type = str(data.get("relationship_type") or (existing.relationship_type if existing else "custom")).strip()
    if rel_type not in VALID_RELATIONSHIP_TYPES:
        raise OrgValidationError(f"Invalid relationship_type '{rel_type}'.")
    perms = _sanitize_perm_list(data["permission_keys"]) if "permission_keys" in data else (
        list(existing.permission_keys or []) if existing else []
    )
    scope_mode = str(data.get("student_scope_mode") or (existing.student_scope_mode if existing else "team_all")).strip()
    if scope_mode not in VALID_SCOPE_MODES:
        raise OrgValidationError("Invalid student_scope_mode.")
    hist_mode = str(data.get("historical_access_mode") or (existing.historical_access_mode if existing else "none")).strip()
    if hist_mode not in VALID_HIST_MODES:
        raise OrgValidationError("Invalid historical_access_mode.")
    read_only = bool(data["read_only"]) if "read_only" in data else (bool(existing.read_only) if existing else False)
    auto_future = bool(data["auto_include_future_students"]) if "auto_include_future_students" in data else (
        bool(existing.auto_include_future_students) if existing else True
    )
    selected_sids = _uuid_str_list(data["selected_student_ids"]) if "selected_student_ids" in data else (
        list(existing.selected_student_ids or []) if existing else []
    )
    subject_ids = _uuid_str_list(data["allowed_subject_ids"]) if "allowed_subject_ids" in data else (
        list(existing.allowed_subject_ids or []) if existing else []
    )
    grades = _str_list(data["allowed_grades"]) if "allowed_grades" in data else (
        list(existing.allowed_grades or []) if existing else []
    )
    track_ids = _uuid_str_list(data["allowed_track_ids"]) if "allowed_track_ids" in data else (
        list(existing.allowed_track_ids or []) if existing else []
    )
    starts_at = _parse_iso_dt(data["starts_at"], "starts_at") if data.get("starts_at") else (
        _as_utc(existing.starts_at) if existing and existing.starts_at else now_utc()
    )
    expires_at = None
    if "expires_at" in data:
        expires_at = _parse_iso_dt(data["expires_at"], "expires_at") if data.get("expires_at") else None
    elif existing is not None:
        expires_at = _as_utc(existing.expires_at)
    if expires_at is not None and expires_at <= starts_at:
        raise OrgValidationError("Relationship expiration must be after start time.")
    return {
        "relationship_type": rel_type,
        "label": (str(data.get("label") if "label" in data else (existing.label if existing else "")).strip()[:120] or None),
        "permission_keys": perms,
        "student_scope_mode": scope_mode,
        "auto_include_future_students": auto_future,
        "selected_student_ids": selected_sids,
        "allowed_subject_ids": subject_ids,
        "allowed_grades": grades,
        "allowed_track_ids": track_ids,
        "read_only": read_only,
        "historical_access_mode": hist_mode,
        "starts_at": starts_at,
        "expires_at": expires_at,
        "notes": (str(data.get("notes") if "notes" in data else (existing.notes if existing else "")).strip()[:500] or None),
    }


def preview_relationship_impact(db: Session, actor: User, data: Dict[str, Any]) -> Dict[str, Any]:
    if not actor.is_owner:
        raise OrgPermissionError("Only the Owner can preview relationship permission changes.")
    rel_id = _parse_uuid(data.get("relationship_id"), "relationship_id")
    existing = db.query(OrgRelationship).filter(OrgRelationship.id == rel_id).first() if rel_id else None
    source_id = existing.source_user_id if existing else _parse_uuid(data.get("source_user_id"), "source_user_id")
    target_id = existing.target_user_id if existing else _parse_uuid(data.get("target_user_id"), "target_user_id")
    if source_id is None or target_id is None:
        raise OrgValidationError("source_user_id and target_user_id are required.")

    src = db.query(User).filter(User.id == source_id).first()
    tgt = db.query(User).filter(User.id == target_id).first()
    if src is None or tgt is None:
        raise OrgNotFoundError("Source or target user not found.")

    norm = _normalize_rel_inputs(db, data, existing)
    blockers: List[str] = []
    warnings: List[str] = []
    try:
        validate_relationship_cycle(db, source_id, target_id, norm["relationship_type"], exclude_rel_id=rel_id)
    except OrgError as exc:
        blockers.append(str(exc))

    expands, diff = does_relationship_expand_access(
        rel_type=norm["relationship_type"],
        new_perms=norm["permission_keys"],
        new_scope_mode=norm["student_scope_mode"],
        new_auto_future=norm["auto_include_future_students"],
        new_selected_sids=set(norm["selected_student_ids"]),
        new_read_only=norm["read_only"],
        new_hist_mode=norm["historical_access_mode"],
        existing=existing,
    )
    team_count = db.query(StaffStudentAssignment).filter(StaffStudentAssignment.staff_user_id == source_id).count()
    if norm["relationship_type"] == "advisor_student":
        affected_students = 1
    elif norm["student_scope_mode"] == "selected":
        affected_students = len(norm["selected_student_ids"])
    else:
        affected_students = team_count
    if expands:
        warnings.append("This change expands operational permissions or student access and requires independent VPS approval before taking effect.")
    return {
        "valid": len(blockers) == 0,
        "blockers": blockers,
        "warnings": warnings,
        "source_name": src.full_name,
        "target_name": tgt.full_name,
        "affected_student_count": affected_students,
        "vps_approval_required": expands,
        "diff": diff,
    }


def create_relationship(db: Session, actor: User, data: Dict[str, Any], *, ip_address: Optional[str] = None) -> Dict[str, Any]:
    """Create a directional operational relationship (pending VPS whenever it expands access)."""
    if not actor.is_owner:
        raise OrgPermissionError("Only the Owner can create operational relationships.")
    source_id = _parse_uuid(data.get("source_user_id"), "source_user_id")
    target_id = _parse_uuid(data.get("target_user_id"), "target_user_id")
    if source_id is None or target_id is None:
        raise OrgValidationError("source_user_id and target_user_id are required.")

    src = db.query(User).filter(User.id == source_id, User.role == UserRole.TUTOR).first()
    if src is None:
        raise OrgNotFoundError("Source advisor/staff account not found.")
    tgt = db.query(User).filter(User.id == target_id).first()
    if tgt is None:
        raise OrgNotFoundError("Target user not found.")

    norm = _normalize_rel_inputs(db, data, None)
    if norm["relationship_type"] == "advisor_student" and tgt.role != UserRole.STUDENT:
        raise OrgValidationError("Target of advisor_student relationship must be a student.")
    if norm["relationship_type"] != "advisor_student" and tgt.role != UserRole.TUTOR:
        raise OrgValidationError("Target of staff relationship must be a staff account.")
    if tgt.is_owner and norm["relationship_type"] != "advisor_student":
        raise OrgPermissionError("Owner already holds full access; cannot attach subordinate relationship to Owner.")

    validate_relationship_cycle(db, source_id, target_id, norm["relationship_type"])
    team = _get_or_create_team(db, src)
    tpl_id = _parse_uuid(data.get("template_id"), "template_id")

    expands, diff = does_relationship_expand_access(
        rel_type=norm["relationship_type"],
        new_perms=norm["permission_keys"],
        new_scope_mode=norm["student_scope_mode"],
        new_auto_future=norm["auto_include_future_students"],
        new_selected_sids=set(norm["selected_student_ids"]),
        new_read_only=norm["read_only"],
        new_hist_mode=norm["historical_access_mode"],
        existing=None,
    )

    rel = OrgRelationship(
        source_user_id=src.id,
        target_user_id=tgt.id,
        team_id=team.id,
        template_id=tpl_id,
        relationship_type=norm["relationship_type"],
        label=norm["label"],
        status="pending_vps" if expands else "active",
        permission_keys=norm["permission_keys"],
        student_scope_mode=norm["student_scope_mode"],
        auto_include_future_students=norm["auto_include_future_students"],
        selected_student_ids=norm["selected_student_ids"] or None,
        allowed_subject_ids=norm["allowed_subject_ids"] or None,
        allowed_grades=norm["allowed_grades"] or None,
        allowed_track_ids=norm["allowed_track_ids"] or None,
        read_only=norm["read_only"],
        historical_access_mode=norm["historical_access_mode"],
        starts_at=norm["starts_at"],
        expires_at=norm["expires_at"],
        notes=norm["notes"],
        created_by_id=actor.id,
        version=1,
    )
    db.add(rel)
    db.flush()

    if expands:
        from app.services.vps_approval_service import (
            format_ssh_approval_command,
            request_org_relationship_approval,
        )

        req = request_org_relationship_approval(
            db,
            actor,
            relationship_id=rel.id,
            action="activate",
            source_user=src,
            target_user=tgt,
            relationship_type=rel.relationship_type,
            diff=diff,
            summary_extra={"label": rel.label or rel.relationship_type, "team_name": team.name},
            ip_address=ip_address,
        )
        rel.pending_approval_id = req.id
        log_org_audit(
            db,
            actor_id=actor.id,
            action="ORG_RELATIONSHIP_PENDING_VPS",
            entity_type="relationship",
            entity_id=str(rel.id),
            target_user_id=tgt.id,
            summary=f"Created pending relationship {src.full_name} -> {tgt.full_name} ({rel.relationship_type}), awaiting VPS approval {req.request_code}",
            after_json={"request_code": req.request_code, "permissions": rel.permission_keys},
            ip_address=ip_address,
        )
        db.commit()
        db.refresh(rel)
        return {
            "vps_approval_required": True,
            "relationship": serialize_relationship(rel, {src.id: src.full_name, tgt.id: tgt.full_name}, {team.id: team.name}),
            "approval_request_id": str(req.id),
            "request_code": req.request_code,
            "ssh_command": format_ssh_approval_command(req.request_code),
        }

    tgt.rbac_version = int(tgt.rbac_version or 1) + 1
    log_org_audit(
        db,
        actor_id=actor.id,
        action="ORG_RELATIONSHIP_CREATED",
        entity_type="relationship",
        entity_id=str(rel.id),
        target_user_id=tgt.id,
        summary=f"Created relationship {src.full_name} -> {tgt.full_name} ({rel.relationship_type})",
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(rel)
    return {
        "vps_approval_required": False,
        "relationship": serialize_relationship(rel, {src.id: src.full_name, tgt.id: tgt.full_name}, {team.id: team.name}),
    }


def update_relationship(
    db: Session,
    actor: User,
    rel_id: uuid.UUID,
    data: Dict[str, Any],
    *,
    ip_address: Optional[str] = None,
) -> Dict[str, Any]:
    if not actor.is_owner:
        raise OrgPermissionError("Only the Owner can modify operational relationships.")
    rel = db.query(OrgRelationship).filter(OrgRelationship.id == rel_id).first()
    if rel is None:
        raise OrgNotFoundError("Relationship not found.")
    exp_ver = data.get("expected_version")
    if exp_ver is not None and int(rel.version) != int(exp_ver):
        raise OrgConflictError("Relationship was modified by another user. Please refresh.")

    src = db.query(User).filter(User.id == rel.source_user_id).first()
    tgt = db.query(User).filter(User.id == rel.target_user_id).first()
    if src is None or tgt is None:
        raise OrgNotFoundError("Relationship endpoint user missing.")

    norm = _normalize_rel_inputs(db, data, rel)
    expands, diff = does_relationship_expand_access(
        rel_type=norm["relationship_type"],
        new_perms=norm["permission_keys"],
        new_scope_mode=norm["student_scope_mode"],
        new_auto_future=norm["auto_include_future_students"],
        new_selected_sids=set(norm["selected_student_ids"]),
        new_read_only=norm["read_only"],
        new_hist_mode=norm["historical_access_mode"],
        existing=rel,
    )

    if expands and rel.status in ("active", "suspended"):
        from app.services.vps_approval_service import (
            format_ssh_approval_command,
            request_org_relationship_approval,
        )

        patch = {
            "label": norm["label"],
            "permission_keys": norm["permission_keys"],
            "student_scope_mode": norm["student_scope_mode"],
            "auto_include_future_students": norm["auto_include_future_students"],
            "selected_student_ids": norm["selected_student_ids"] or None,
            "allowed_subject_ids": norm["allowed_subject_ids"] or None,
            "allowed_grades": norm["allowed_grades"] or None,
            "allowed_track_ids": norm["allowed_track_ids"] or None,
            "read_only": norm["read_only"],
            "historical_access_mode": norm["historical_access_mode"],
            "starts_at": norm["starts_at"].isoformat(),
            "expires_at": norm["expires_at"].isoformat() if norm["expires_at"] else None,
            "notes": norm["notes"],
        }
        req = request_org_relationship_approval(
            db,
            actor,
            relationship_id=rel.id,
            action="update",
            source_user=src,
            target_user=tgt,
            relationship_type=rel.relationship_type,
            diff=diff,
            summary_extra={"label": norm["label"] or rel.relationship_type},
            ip_address=ip_address,
        )
        rel.pending_approval_id = req.id
        rel.pending_patch_json = patch
        rel.version = int(rel.version or 1) + 1
        log_org_audit(
            db,
            actor_id=actor.id,
            action="ORG_RELATIONSHIP_UPDATE_PENDING_VPS",
            entity_type="relationship",
            entity_id=str(rel.id),
            target_user_id=tgt.id,
            summary=f"Expansion update on relationship {src.full_name} -> {tgt.full_name} queued for VPS {req.request_code}",
            ip_address=ip_address,
        )
        db.commit()
        db.refresh(rel)
        return {
            "vps_approval_required": True,
            "relationship": serialize_relationship(rel, {src.id: src.full_name, tgt.id: tgt.full_name}),
            "approval_request_id": str(req.id),
            "request_code": req.request_code,
            "ssh_command": format_ssh_approval_command(req.request_code),
        }

    # Narrowing / metadata edit: applies immediately!
    rel.label = norm["label"]
    rel.permission_keys = norm["permission_keys"]
    rel.student_scope_mode = norm["student_scope_mode"]
    rel.auto_include_future_students = norm["auto_include_future_students"]
    rel.selected_student_ids = norm["selected_student_ids"] or None
    rel.allowed_subject_ids = norm["allowed_subject_ids"] or None
    rel.allowed_grades = norm["allowed_grades"] or None
    rel.allowed_track_ids = norm["allowed_track_ids"] or None
    rel.read_only = norm["read_only"]
    rel.historical_access_mode = norm["historical_access_mode"]
    rel.starts_at = norm["starts_at"]
    rel.expires_at = norm["expires_at"]
    rel.notes = norm["notes"]
    rel.version = int(rel.version or 1) + 1
    tgt.rbac_version = int(tgt.rbac_version or 1) + 1

    log_org_audit(
        db,
        actor_id=actor.id,
        action="ORG_RELATIONSHIP_UPDATED",
        entity_type="relationship",
        entity_id=str(rel.id),
        target_user_id=tgt.id,
        summary=f"Updated relationship {src.full_name} -> {tgt.full_name}",
        after_json={"permissions": rel.permission_keys, "read_only": rel.read_only},
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(rel)
    return {
        "vps_approval_required": False,
        "relationship": serialize_relationship(rel, {src.id: src.full_name, tgt.id: tgt.full_name}),
    }


def suspend_or_resume_relationship(
    db: Session,
    actor: User,
    rel_id: uuid.UUID,
    *,
    suspend: bool,
    ip_address: Optional[str] = None,
) -> OrgRelationship:
    if not actor.is_owner:
        raise OrgPermissionError("Only the Owner can suspend or resume relationships.")
    rel = db.query(OrgRelationship).filter(OrgRelationship.id == rel_id).first()
    if rel is None:
        raise OrgNotFoundError("Relationship not found.")
    if suspend:
        if rel.status != "active":
            raise OrgValidationError("Only active relationships can be suspended.")
        rel.status = "suspended"
        action = "ORG_RELATIONSHIP_SUSPENDED"
    else:
        if rel.status != "suspended":
            raise OrgValidationError("Only suspended relationships can be resumed.")
        if rel.expires_at is not None and _as_utc(rel.expires_at) <= now_utc():
            rel.status = "expired"
            db.commit()
            raise OrgValidationError("Relationship has already expired.")
        rel.status = "active"
        action = "ORG_RELATIONSHIP_RESUMED"

    rel.version = int(rel.version or 1) + 1
    tgt = db.query(User).filter(User.id == rel.target_user_id).first()
    if tgt:
        tgt.rbac_version = int(tgt.rbac_version or 1) + 1
    log_org_audit(
        db,
        actor_id=actor.id,
        action=action,
        entity_type="relationship",
        entity_id=str(rel.id),
        target_user_id=rel.target_user_id,
        summary=f"{'Suspended' if suspend else 'Resumed'} relationship {rel.id}",
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(rel)
    return rel


def remove_relationship(
    db: Session,
    actor: User,
    rel_id: uuid.UUID,
    *,
    ip_address: Optional[str] = None,
) -> OrgRelationship:
    if not actor.is_owner:
        raise OrgPermissionError("Only the Owner can remove operational relationships.")
    rel = db.query(OrgRelationship).filter(OrgRelationship.id == rel_id).first()
    if rel is None:
        raise OrgNotFoundError("Relationship not found.")
    rel.status = "revoked"
    rel.pending_patch_json = None
    rel.version = int(rel.version or 1) + 1

    if rel.relationship_type == "advisor_student":
        db.query(StaffStudentAssignment).filter(
            StaffStudentAssignment.staff_user_id == rel.source_user_id,
            StaffStudentAssignment.student_id == rel.target_user_id,
        ).delete(synchronize_session=False)
        sync_student_team_history_delta(
            db,
            advisor_user_id=rel.source_user_id,
            removed_student_ids=[rel.target_user_id],
            added_student_ids=[],
            actor_id=actor.id,
        )
        bump_team_dependents_rbac_version(db, rel.source_user_id)
    else:
        tgt = db.query(User).filter(User.id == rel.target_user_id).first()
        if tgt:
            tgt.rbac_version = int(tgt.rbac_version or 1) + 1

    log_org_audit(
        db,
        actor_id=actor.id,
        action="ORG_RELATIONSHIP_REVOKED",
        entity_type="relationship",
        entity_id=str(rel.id),
        target_user_id=rel.target_user_id,
        summary=f"Revoked relationship ({rel.relationship_type}); independent access preserved",
        ip_address=ip_address,
    )
    db.commit()
    db.refresh(rel)
    return rel


def apply_approved_org_relationship(
    db: Session,
    actor: User,
    payload: Dict[str, Any],
    *,
    _vps_approval: Any = None,
    _commit: bool = False,
) -> OrgRelationship:
    """Apply a VPS-approved relationship activation or expansion patch."""
    from app.services.vps_approval_service import require_verified_vps_approval

    require_verified_vps_approval(_vps_approval, ApprovalOperationType.APPROVE_ORG_RELATIONSHIP.value)
    rel_id = uuid.UUID(payload["relationship_id"])
    rel = db.query(OrgRelationship).filter(OrgRelationship.id == rel_id).first()
    if rel is None:
        raise OrgNotFoundError("Relationship not found.")

    action = payload.get("action") or "activate"
    if action == "update" and rel.pending_patch_json:
        p = rel.pending_patch_json
        rel.label = p.get("label")
        rel.permission_keys = p.get("permission_keys") or []
        rel.student_scope_mode = p.get("student_scope_mode") or "team_all"
        rel.auto_include_future_students = bool(p.get("auto_include_future_students", True))
        rel.selected_student_ids = p.get("selected_student_ids")
        rel.allowed_subject_ids = p.get("allowed_subject_ids")
        rel.allowed_grades = p.get("allowed_grades")
        rel.allowed_track_ids = p.get("allowed_track_ids")
        rel.read_only = bool(p.get("read_only", False))
        rel.historical_access_mode = p.get("historical_access_mode") or "none"
        if p.get("starts_at"):
            rel.starts_at = _parse_iso_dt(p["starts_at"], "starts_at")
        rel.expires_at = _parse_iso_dt(p["expires_at"], "expires_at") if p.get("expires_at") else None
        rel.notes = p.get("notes")
        rel.pending_patch_json = None
    else:
        rel.status = "active"
        if rel.relationship_type == "advisor_student":
            exists = (
                db.query(StaffStudentAssignment)
                .filter(
                    StaffStudentAssignment.staff_user_id == rel.source_user_id,
                    StaffStudentAssignment.student_id == rel.target_user_id,
                )
                .first()
            )
            if exists is None:
                db.add(
                    StaffStudentAssignment(
                        staff_user_id=rel.source_user_id,
                        student_id=rel.target_user_id,
                        relationship_type="advisor",
                        assigned_by_id=actor.id,
                    )
                )
                sync_student_team_history_delta(
                    db,
                    advisor_user_id=rel.source_user_id,
                    removed_student_ids=[],
                    added_student_ids=[rel.target_user_id],
                    actor_id=actor.id,
                )
            bump_team_dependents_rbac_version(db, rel.source_user_id)

    rel.version = int(rel.version or 1) + 1
    tgt = db.query(User).filter(User.id == rel.target_user_id).first()
    if tgt:
        tgt.rbac_version = int(tgt.rbac_version or 1) + 1
    log_org_audit(
        db,
        actor_id=actor.id,
        action="ORG_RELATIONSHIP_APPROVED",
        entity_type="relationship",
        entity_id=str(rel.id),
        target_user_id=rel.target_user_id,
        summary=f"VPS approved relationship ({action}, {rel.relationship_type})",
    )
    if _commit:
        db.commit()
        db.refresh(rel)
    else:
        db.flush()
    return rel


# ---------------------------------------------------------------------------
# VPS-Approved Student Team Transfer (Preserves Historical Record Ownership)
# ---------------------------------------------------------------------------


def request_student_team_transfer(
    db: Session,
    actor: User,
    *,
    from_advisor_id: uuid.UUID,
    to_advisor_id: uuid.UUID,
    student_ids: Sequence[uuid.UUID],
    ip_address: Optional[str] = None,
) -> Dict[str, Any]:
    if not actor.is_owner:
        raise OrgPermissionError("Only the Owner can transfer students between advisor teams.")
    if from_advisor_id == to_advisor_id:
        raise OrgValidationError("Source and destination advisors must differ.")
    from_adv = db.query(User).filter(User.id == from_advisor_id, User.role == UserRole.TUTOR).first()
    to_adv = db.query(User).filter(User.id == to_advisor_id, User.role == UserRole.TUTOR, User.is_active.is_(True)).first()
    if from_adv is None or to_adv is None:
        raise OrgNotFoundError("Valid active destination advisor and source advisor required.")
    unique_sids = list(dict.fromkeys(student_ids))
    if not unique_sids:
        raise OrgValidationError("Select at least one student to transfer.")

    from app.services.vps_approval_service import (
        format_ssh_approval_command,
        request_org_student_transfer_approval,
    )

    req = request_org_student_transfer_approval(
        db,
        actor,
        from_advisor=from_adv,
        to_advisor=to_adv,
        student_ids=unique_sids,
        ip_address=ip_address,
    )
    log_org_audit(
        db,
        actor_id=actor.id,
        action="STUDENT_TEAM_TRANSFER_PENDING_VPS",
        entity_type="approval",
        entity_id=str(req.id),
        target_user_id=to_adv.id,
        summary=f"Requested VPS transfer {req.request_code} of {len(unique_sids)} student(s): {from_adv.full_name} -> {to_adv.full_name}",
        after_json={"request_code": req.request_code, "student_count": len(unique_sids)},
        ip_address=ip_address,
    )
    db.commit()
    return {
        "vps_approval_required": True,
        "approval_request_id": str(req.id),
        "request_code": req.request_code,
        "ssh_command": format_ssh_approval_command(req.request_code),
        "student_count": len(unique_sids),
    }


def apply_approved_student_transfer(
    db: Session,
    actor: User,
    payload: Dict[str, Any],
    *,
    _vps_approval: Any = None,
    _commit: bool = False,
) -> Dict[str, Any]:
    """Atomically move students from source advisor team to destination without transferring historical record ownership."""
    from app.services.vps_approval_service import require_verified_vps_approval

    require_verified_vps_approval(_vps_approval, ApprovalOperationType.TRANSFER_ORG_STUDENT.value)
    from_adv_id = uuid.UUID(payload["from_advisor_id"])
    to_adv_id = uuid.UUID(payload["to_advisor_id"])
    sids = [uuid.UUID(s) for s in (payload.get("student_ids") or [])]

    # Remove from source advisor team
    db.query(StaffStudentAssignment).filter(
        StaffStudentAssignment.staff_user_id == from_adv_id,
        StaffStudentAssignment.student_id.in_(sids),
    ).delete(synchronize_session=False)

    # Add to destination advisor team if not already assigned
    existing_dest = {
        row[0]
        for row in db.query(StaffStudentAssignment.student_id)
        .filter(
            StaffStudentAssignment.staff_user_id == to_adv_id,
            StaffStudentAssignment.student_id.in_(sids),
        )
        .all()
    }
    added_to_dest = []
    for sid in sids:
        if sid not in existing_dest:
            db.add(
                StaffStudentAssignment(
                    staff_user_id=to_adv_id,
                    student_id=sid,
                    relationship_type="advisor",
                    assigned_by_id=actor.id,
                )
            )
            added_to_dest.append(sid)

    # Close history on source team & open history on destination team
    sync_student_team_history_delta(
        db,
        advisor_user_id=from_adv_id,
        removed_student_ids=sids,
        added_student_ids=[],
        transferred_to_advisor_id=to_adv_id,
        actor_id=actor.id,
    )
    sync_student_team_history_delta(
        db,
        advisor_user_id=to_adv_id,
        removed_student_ids=[],
        added_student_ids=added_to_dest,
        actor_id=actor.id,
    )

    # Invalidate cached permissions for BOTH advisors & all staff linked to either team
    bump_team_dependents_rbac_version(db, from_adv_id)
    bump_team_dependents_rbac_version(db, to_adv_id)

    log_org_audit(
        db,
        actor_id=actor.id,
        action="STUDENT_TEAM_TRANSFERRED",
        entity_type="student_transfer",
        entity_id=str(to_adv_id),
        target_user_id=to_adv_id,
        summary=f"Transferred {len(sids)} student(s) between teams (historical record ownership preserved)",
        after_json={"from_advisor_id": str(from_adv_id), "to_advisor_id": str(to_adv_id), "count": len(sids)},
    )
    if _commit:
        db.commit()
    else:
        db.flush()
    return {"transferred_count": len(sids)}


# ---------------------------------------------------------------------------
# Manual Canvas Node Positions (Purely Visual)
# ---------------------------------------------------------------------------


def save_node_positions(db: Session, actor: User, positions: List[Dict[str, Any]]) -> int:
    count = 0
    for item in positions:
        key = str(item.get("node_key") or "").strip()[:80]
        if not key:
            continue
        x = float(item.get("x") or 0.0)
        y = float(item.get("y") or 0.0)
        row = db.query(OrgNodePosition).filter(OrgNodePosition.node_key == key).first()
        if row is None:
            row = OrgNodePosition(node_key=key, pos_x=x, pos_y=y, is_pinned=True, updated_by_id=actor.id)
            db.add(row)
        else:
            row.pos_x = x
            row.pos_y = y
            row.is_pinned = True
            row.updated_by_id = actor.id
        count += 1
    db.commit()
    return count


def reset_node_positions(db: Session) -> None:
    db.query(OrgNodePosition).delete(synchronize_session=False)
    db.commit()


# ---------------------------------------------------------------------------
# Interactive Access Inspector
# ---------------------------------------------------------------------------


def inspect_staff_access(db: Session, viewer: User, target_user_id: uuid.UUID) -> Dict[str, Any]:
    expire_stale_relationships(db)
    target = db.query(User).filter(User.id == target_user_id, User.role == UserRole.TUTOR).first()
    if target is None:
        raise OrgNotFoundError("Staff member not found.")

    from app.services.rbac_service import get_effective_permissions, get_staff_access_scope, get_user_roles

    roles = get_user_roles(db, target.id)
    base_perms = sorted({rp.permission_key for r in roles for rp in r.role_permissions})
    scope = get_staff_access_scope(db, target)
    grants = get_active_relationship_grants(db, target)

    # User names lookup
    src_ids = {g.source_user_id for g in grants}
    src_names = {
        u.id: u.full_name for u in db.query(User.id, User.full_name).filter(User.id.in_(src_ids)).all()
    } if src_ids else {}

    perm_provenance: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    if target.is_owner:
        perm_provenance["*"] = [{"source": "owner", "label": "Protected Owner"}]
    else:
        for pk in base_perms:
            perm_provenance[pk].append({"source": "base_role", "label": "Role template"})
        for g in grants:
            for pk in sorted(g.permissions):
                perm_provenance[pk].append({
                    "source": "relationship",
                    "relationship_id": str(g.relationship_id),
                    "label": g.label,
                    "team_advisor": src_names.get(g.source_user_id, ""),
                    "student_count": len(g.student_ids),
                    "read_only": g.read_only,
                })

    # What-if-removed impact per active relationship
    all_stu_ids = set()
    for g in grants:
        all_stu_ids |= g.student_ids | g.historical_student_ids
    stu_names = {
        u.id: u.full_name for u in db.query(User.id, User.full_name).filter(User.id.in_(all_stu_ids)).all()
    } if all_stu_ids else {}

    rel_summaries = []
    for g in grants:
        other_perms = set(base_perms)
        other_students = set()
        for og in grants:
            if og.relationship_id == g.relationship_id:
                continue
            other_perms |= og.permissions
            other_students |= og.student_ids
        lost_perms = sorted(g.permissions - other_perms)
        lost_students = len(g.student_ids - other_students)
        rel_summaries.append({
            "relationship_id": str(g.relationship_id),
            "source_user_id": str(g.source_user_id),
            "source_name": src_names.get(g.source_user_id, ""),
            "label": g.label,
            "relationship_type": g.relationship_type,
            "read_only": g.read_only,
            "permissions": sorted(g.permissions),
            "current_students": [{"id": str(s), "full_name": stu_names.get(s, "")} for s in sorted(g.student_ids, key=str)[:40]],
            "current_student_count": len(g.student_ids),
            "historical_student_count": len(g.historical_student_ids),
            "what_if_removed": {
                "lost_permissions": lost_perms,
                "lost_team_student_count": lost_students,
            },
            "expires_at": g.expires_at.isoformat() if g.expires_at else None,
        })

    return {
        "user": {"id": str(target.id), "full_name": target.full_name, "username": target.username, "is_owner": bool(target.is_owner)},
        "base_scope": scope.scope_type if scope else AccessScopeType.NONE.value,
        "base_permissions": base_perms,
        "effective_permission_count": len(get_effective_permissions(db, target)),
        "permission_provenance": dict(perm_provenance),
        "relationships": rel_summaries,
        "highlight_relationship_ids": [str(g.relationship_id) for g in grants],
        "highlight_node_ids": sorted({str(target.id)} | {str(g.source_user_id) for g in grants}),
    }


def inspect_student_access(db: Session, viewer: User, student_id: uuid.UUID) -> Dict[str, Any]:
    from app.services.rbac_service import can_access_student, get_effective_permissions, get_staff_access_scope

    if not viewer.is_owner and not can_access_student(db, viewer, student_id, permission_key="students.view"):
        raise OrgPermissionError("Student is outside your access scope.")
    student = db.query(User).filter(User.id == student_id, User.role == UserRole.STUDENT).first()
    if student is None:
        raise OrgNotFoundError("Student not found.")

    expire_stale_relationships(db)
    staff_users = db.query(User).filter(User.role == UserRole.TUTOR, User.is_active.is_(True)).all()
    direct_advisor_ids = {
        row[0]
        for row in db.query(StaffStudentAssignment.staff_user_id)
        .filter(StaffStudentAssignment.student_id == student_id)
        .all()
    }
    hist_advisor_ids = {
        row[0]
        for row in db.query(OrgStudentTeamHistory.advisor_user_id)
        .filter(
            OrgStudentTeamHistory.student_id == student_id,
            OrgStudentTeamHistory.removed_at.is_not(None),
        )
        .all()
    }

    access_entries = []
    highlight_edges = []
    highlight_nodes = []
    for staff in staff_users:
        reasons = []
        if staff.is_owner:
            reasons.append({"kind": "owner", "label": "Protected Owner", "permissions": ["*"]})
        else:
            sc = get_staff_access_scope(db, staff)
            base_perms = sorted(get_effective_permissions(db, staff))
            if sc and sc.scope_type == AccessScopeType.ALL.value:
                reasons.append({"kind": "global_scope", "label": "Global ALL student scope", "permissions": base_perms})
            elif staff.id in direct_advisor_ids:
                reasons.append({"kind": "direct_advisor", "label": "Direct Advisor Assignment", "permissions": base_perms})
            for g in get_active_relationship_grants(db, staff):
                if student_id in g.student_ids:
                    highlight_edges.append(str(g.relationship_id))
                    reasons.append({
                        "kind": "relationship",
                        "relationship_id": str(g.relationship_id),
                        "label": g.label,
                        "read_only": g.read_only,
                        "permissions": sorted(g.permissions),
                    })
                elif student_id in g.historical_student_ids:
                    highlight_edges.append(str(g.relationship_id))
                    reasons.append({
                        "kind": "historical_read_only",
                        "relationship_id": str(g.relationship_id),
                        "label": f"{g.label} (historical read-only)",
                        "read_only": True,
                        "permissions": sorted(g.historical_permissions),
                    })
        if reasons:
            highlight_nodes.append(str(staff.id))
            access_entries.append({
                "user_id": str(staff.id),
                "full_name": staff.full_name,
                "username": staff.username,
                "reasons": reasons,
            })

    names_map = {u.id: u.full_name for u in staff_users}
    return {
        "student": {"id": str(student.id), "full_name": student.full_name, "grade": student.grade or ""},
        "current_advisors": [{"id": str(aid), "full_name": names_map.get(aid, "")} for aid in direct_advisor_ids],
        "historical_advisors": [{"id": str(aid), "full_name": names_map.get(aid, "")} for aid in hist_advisor_ids],
        "access_list": access_entries,
        "highlight_relationship_ids": sorted(set(highlight_edges)),
        "highlight_node_ids": sorted(set(highlight_nodes)),
    }

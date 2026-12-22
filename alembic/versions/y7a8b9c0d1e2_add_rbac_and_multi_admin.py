"""Add multi-administrator RBAC tables, access scopes, audit logs, and owner flag."""
import logging
import os

from alembic import op
import sqlalchemy as sa
from sqlalchemy.orm import Session

revision = "y7a8b9c0d1e2"
down_revision = "x6f7a8b9c0d1"
branch_labels = None
depends_on = None

_logger = logging.getLogger(__name__)


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("is_owner", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        "users",
        sa.Column("rbac_version", sa.Integer(), nullable=False, server_default=sa.text("1")),
    )
    op.create_index("ix_users_is_owner", "users", ["is_owner"])
    op.create_index(
        "uq_users_single_owner",
        "users",
        ["is_owner"],
        unique=True,
        postgresql_where=sa.text("is_owner IS TRUE"),
        sqlite_where=sa.text("is_owner = 1"),
    )

    op.create_table(
        "permissions",
        sa.Column("key", sa.String(length=100), primary_key=True),
        sa.Column("domain", sa.String(length=50), nullable=False),
        sa.Column("action", sa.String(length=50), nullable=False),
        sa.Column("label", sa.String(length=120), nullable=False),
        sa.Column("description", sa.String(length=500), nullable=False, server_default=""),
        sa.Column("is_owner_only", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("is_sensitive", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("supports_scope", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_permissions_domain", "permissions", ["domain"])

    op.create_table(
        "roles",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("slug", sa.String(length=64), nullable=False, unique=True),
        sa.Column("name", sa.String(length=100), nullable=False, unique=True),
        sa.Column("description", sa.String(length=500), nullable=False, server_default=""),
        sa.Column("is_system", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("is_owner_role", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("default_scope_type", sa.String(length=20), nullable=False, server_default="none"),
        sa.Column("created_by_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_roles_slug", "roles", ["slug"])

    op.create_table(
        "role_permissions",
        sa.Column("role_id", sa.Uuid(), sa.ForeignKey("roles.id", ondelete="CASCADE"), primary_key=True),
        sa.Column(
            "permission_key",
            sa.String(length=100),
            sa.ForeignKey("permissions.key", ondelete="CASCADE"),
            primary_key=True,
        ),
    )

    op.create_table(
        "staff_user_roles",
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("role_id", sa.Uuid(), sa.ForeignKey("roles.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("assigned_by_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "staff_access_scopes",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True),
        sa.Column("scope_type", sa.String(length=20), nullable=False, server_default="none"),
        sa.Column("allowed_grades", sa.JSON(), nullable=True),
        sa.Column("allowed_track_ids", sa.JSON(), nullable=True),
        sa.Column("updated_by_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_staff_access_scopes_user_id", "staff_access_scopes", ["user_id"])

    op.create_table(
        "staff_student_assignments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("staff_user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("student_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("relationship_type", sa.String(length=30), nullable=False, server_default="advisor"),
        sa.Column("assigned_by_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("staff_user_id", "student_id", name="uq_staff_student_assignment"),
    )
    op.create_index("ix_staff_student_assignments_staff_user_id", "staff_student_assignments", ["staff_user_id"])
    op.create_index("ix_staff_student_assignments_student_id", "staff_student_assignments", ["student_id"])

    op.create_table(
        "rbac_audit_logs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("target_user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("target_role_id", sa.Uuid(), sa.ForeignKey("roles.id", ondelete="SET NULL"), nullable=True),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("details", sa.JSON(), nullable=True),
        sa.Column("ip_address", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_rbac_audit_logs_actor_id", "rbac_audit_logs", ["actor_id"])
    op.create_index("ix_rbac_audit_logs_target_user_id", "rbac_audit_logs", ["target_user_id"])
    op.create_index("ix_rbac_audit_logs_target_role_id", "rbac_audit_logs", ["target_role_id"])
    op.create_index("ix_rbac_audit_logs_action", "rbac_audit_logs", ["action"])
    op.create_index("ix_rbac_audit_logs_created_at", "rbac_audit_logs", ["created_at"])

    # Safe data backfill: seed permissions & built-in roles; never promote ambiguous tutors.
    bind = op.get_bind()
    session = Session(bind=bind)
    try:
        from app.services.rbac_service import initialize_rbac_and_ownership

        owner_env = (os.getenv("VALHALLA_OWNER_USERNAME") or "").strip() or None
        result = initialize_rbac_and_ownership(
            session,
            owner_username=owner_env,
            strict=False,
            commit=False,
        )
        if result["status"] == "ambiguous":
            _logger.warning(
                "RBAC migration left ownership unset because multiple tutors exist (%s). "
                "Run `python -m app.cli designate-owner --username <username>`.",
                ", ".join(result["candidates"]),
            )
        session.flush()
    finally:
        session.close()


def downgrade() -> None:
    op.drop_index("ix_rbac_audit_logs_created_at", table_name="rbac_audit_logs")
    op.drop_index("ix_rbac_audit_logs_action", table_name="rbac_audit_logs")
    op.drop_index("ix_rbac_audit_logs_target_role_id", table_name="rbac_audit_logs")
    op.drop_index("ix_rbac_audit_logs_target_user_id", table_name="rbac_audit_logs")
    op.drop_index("ix_rbac_audit_logs_actor_id", table_name="rbac_audit_logs")
    op.drop_table("rbac_audit_logs")

    op.drop_index("ix_staff_student_assignments_student_id", table_name="staff_student_assignments")
    op.drop_index("ix_staff_student_assignments_staff_user_id", table_name="staff_student_assignments")
    op.drop_table("staff_student_assignments")

    op.drop_index("ix_staff_access_scopes_user_id", table_name="staff_access_scopes")
    op.drop_table("staff_access_scopes")

    op.drop_table("staff_user_roles")
    op.drop_table("role_permissions")

    op.drop_index("ix_roles_slug", table_name="roles")
    op.drop_table("roles")

    op.drop_index("ix_permissions_domain", table_name="permissions")
    op.drop_table("permissions")

    op.drop_index("uq_users_single_owner", table_name="users")
    op.drop_index("ix_users_is_owner", table_name="users")
    op.drop_column("users", "rbac_version")
    op.drop_column("users", "is_owner")

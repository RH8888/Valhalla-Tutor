"""Add independent VPS approval request table for privileged staff administration."""
from alembic import op
import sqlalchemy as sa

revision = "z8b9c0d1e2f3"
down_revision = "y7a8b9c0d1e2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "staff_approval_requests",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("request_code", sa.String(length=24), nullable=False),
        sa.Column("operation_type", sa.String(length=40), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="pending"),
        sa.Column(
            "requester_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "target_user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "target_role_id",
            sa.Uuid(),
            sa.ForeignKey("roles.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("target_label", sa.String(length=200), nullable=False, server_default=""),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("payload_sha256", sa.String(length=64), nullable=False),
        sa.Column("summary_json", sa.JSON(), nullable=False),
        sa.Column("nonce", sa.String(length=64), nullable=False),
        sa.Column("requester_ip", sa.String(length=64), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("executed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_by", sa.String(length=120), nullable=True),
        sa.Column("decision_reason", sa.String(length=500), nullable=True),
        sa.Column("vps_signature", sa.String(length=256), nullable=True),
        sa.Column("result_user_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("request_code", name="uq_staff_approval_requests_code"),
        sa.UniqueConstraint("nonce", name="uq_staff_approval_requests_nonce"),
    )
    op.create_index("ix_staff_approval_requests_request_code", "staff_approval_requests", ["request_code"])
    op.create_index("ix_staff_approval_requests_operation_type", "staff_approval_requests", ["operation_type"])
    op.create_index("ix_staff_approval_requests_status", "staff_approval_requests", ["status"])
    op.create_index("ix_staff_approval_requests_requester_id", "staff_approval_requests", ["requester_id"])
    op.create_index("ix_staff_approval_requests_target_user_id", "staff_approval_requests", ["target_user_id"])
    op.create_index("ix_staff_approval_requests_target_role_id", "staff_approval_requests", ["target_role_id"])
    op.create_index("ix_staff_approval_requests_expires_at", "staff_approval_requests", ["expires_at"])
    op.create_index("ix_staff_approval_requests_created_at", "staff_approval_requests", ["created_at"])


def downgrade() -> None:
    op.drop_table("staff_approval_requests")

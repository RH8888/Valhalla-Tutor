"""add_tuition_billing_and_sms_tables

Revision ID: k2f3a4b5c6d7
Revises: j1e2f3a4b5c6
Create Date: 2026-12-02 16:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "k2f3a4b5c6d7"
down_revision: Union[str, Sequence[str], None] = "j1e2f3a4b5c6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    is_sqlite = bind.dialect.name == "sqlite"

    # 1. Per-student tuition overrides on users
    op.add_column(
        "users",
        sa.Column(
            "billing_mode",
            sa.String(length=20),
            nullable=False,
            server_default="default",
        ),
    )
    op.add_column(
        "users",
        sa.Column("custom_tuition_amount", sa.BigInteger(), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column("custom_due_days", sa.Integer(), nullable=True),
    )

    # 2. Global billing & card-to-card settings singleton table
    op.create_table(
        "billing_settings",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column(
            "default_tuition_amount",
            sa.BigInteger(),
            nullable=False,
            server_default="500000",
        ),
        sa.Column(
            "default_due_days",
            sa.Integer(),
            nullable=False,
            server_default="14",
        ),
        sa.Column("card_number", sa.String(length=32), nullable=True),
        sa.Column("card_holder_name", sa.String(length=120), nullable=True),
        sa.Column("webhook_secret", sa.String(length=128), nullable=False),
        sa.Column(
            "sms_amount_in_rials",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_billing_settings_singleton"),
        sa.CheckConstraint("default_tuition_amount >= 0", name="ck_billing_settings_default_amount"),
        sa.CheckConstraint(
            "default_due_days >= 1 AND default_due_days <= 365",
            name="ck_billing_settings_due_days",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_billing_settings"),
    )

    # 3. Student invoices table
    op.create_table(
        "invoices",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("student_id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(length=150), nullable=False),
        sa.Column("base_amount", sa.BigInteger(), nullable=False),
        sa.Column("unique_offset", sa.Integer(), nullable=False),
        sa.Column("payable_amount", sa.BigInteger(), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("due_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="pending"),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("payment_method", sa.String(length=30), nullable=True),
        sa.Column("matched_sms_id", sa.Uuid(), nullable=True),
        sa.Column("notes", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["student_id"],
            ["users.id"],
            name="fk_invoices_student_id_users",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("base_amount >= 0", name="ck_invoices_base_amount"),
        sa.CheckConstraint(
            "unique_offset >= 101 AND unique_offset <= 999 AND unique_offset % 10 != 0",
            name="ck_invoices_unique_offset",
        ),
        sa.CheckConstraint(
            "payable_amount = base_amount + unique_offset",
            name="ck_invoices_payable_amount_match",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'paid', 'overdue', 'cancelled')",
            name="ck_invoices_status",
        ),
        sa.CheckConstraint(
            "payment_method IS NULL OR payment_method IN ('sms_auto', 'manual_tutor')",
            name="ck_invoices_payment_method",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_invoices"),
    )
    op.create_index("ix_invoices_student_id", "invoices", ["student_id"], unique=False)
    op.create_index("ix_invoices_payable_amount", "invoices", ["payable_amount"], unique=False)
    op.create_index("ix_invoices_due_date", "invoices", ["due_date"], unique=False)
    op.create_index("ix_invoices_status", "invoices", ["status"], unique=False)
    op.create_index(
        "uq_invoices_open_payable_amount",
        "invoices",
        ["payable_amount"],
        unique=True,
        postgresql_where=sa.text("status IN ('pending', 'overdue')"),
        sqlite_where=sa.text("status IN ('pending', 'overdue')"),
    )

    # 4. Incoming SMS audit log table
    op.create_table(
        "incoming_payment_sms",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("external_id", sa.String(length=128), nullable=True),
        sa.Column("sender", sa.String(length=100), nullable=True),
        sa.Column("bank_name", sa.String(length=100), nullable=True),
        sa.Column("raw_text", sa.Text(), nullable=False),
        sa.Column("reported_amount_rials", sa.BigInteger(), nullable=True),
        sa.Column("parsed_amount_toman", sa.BigInteger(), nullable=True),
        sa.Column(
            "transaction_type",
            sa.String(length=20),
            nullable=False,
            server_default="unknown",
        ),
        sa.Column("matched_invoice_id", sa.Uuid(), nullable=True),
        sa.Column("idempotency_hash", sa.String(length=64), nullable=False),
        sa.Column("sms_timestamp", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "is_test",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("raw_payload", sa.JSON(), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["matched_invoice_id"],
            ["invoices.id"],
            name="fk_incoming_payment_sms_matched_invoice_id_invoices",
            ondelete="SET NULL",
        ),
        sa.CheckConstraint(
            "transaction_type IN ('deposit', 'withdrawal', 'unknown')",
            name="ck_incoming_payment_sms_tx_type",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_incoming_payment_sms"),
        sa.UniqueConstraint("idempotency_hash", name="uq_incoming_payment_sms_idempotency_hash"),
    )
    op.create_index(
        "ix_incoming_payment_sms_external_id",
        "incoming_payment_sms",
        ["external_id"],
        unique=False,
    )
    op.create_index(
        "ix_incoming_payment_sms_parsed_amount_toman",
        "incoming_payment_sms",
        ["parsed_amount_toman"],
        unique=False,
    )
    op.create_index(
        "ix_incoming_payment_sms_matched_invoice_id",
        "incoming_payment_sms",
        ["matched_invoice_id"],
        unique=False,
    )
    op.create_index(
        "ix_incoming_payment_sms_received_at",
        "incoming_payment_sms",
        ["received_at"],
        unique=False,
    )

    # Deferred cross-reference FK for PostgreSQL and other ALTER-FK dialects
    if not is_sqlite:
        op.create_foreign_key(
            "fk_invoices_matched_sms_id",
            "invoices",
            "incoming_payment_sms",
            ["matched_sms_id"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        op.drop_constraint("fk_invoices_matched_sms_id", "invoices", type_="foreignkey")

    op.drop_index("ix_incoming_payment_sms_received_at", table_name="incoming_payment_sms")
    op.drop_index("ix_incoming_payment_sms_matched_invoice_id", table_name="incoming_payment_sms")
    op.drop_index("ix_incoming_payment_sms_parsed_amount_toman", table_name="incoming_payment_sms")
    op.drop_index("ix_incoming_payment_sms_external_id", table_name="incoming_payment_sms")
    op.drop_table("incoming_payment_sms")

    op.drop_index(
        "uq_invoices_open_payable_amount",
        table_name="invoices",
        postgresql_where=sa.text("status IN ('pending', 'overdue')"),
        sqlite_where=sa.text("status IN ('pending', 'overdue')"),
    )
    op.drop_index("ix_invoices_status", table_name="invoices")
    op.drop_index("ix_invoices_due_date", table_name="invoices")
    op.drop_index("ix_invoices_payable_amount", table_name="invoices")
    op.drop_index("ix_invoices_student_id", table_name="invoices")
    op.drop_table("invoices")

    op.drop_table("billing_settings")

    op.drop_column("users", "custom_due_days")
    op.drop_column("users", "custom_tuition_amount")
    op.drop_column("users", "billing_mode")

"""add_zibal_payment_gateway

Revision ID: m4b5c6d7e8f9
Revises: l3a4b5c6d7e8
Create Date: 2026-12-03 15:05:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "m4b5c6d7e8f9"
down_revision: Union[str, Sequence[str], None] = "l3a4b5c6d7e8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_OLD_UNIQUE_OFFSET_SQL = (
    "unique_offset >= 101 AND unique_offset <= 999 AND unique_offset % 10 != 0"
)
_NEW_UNIQUE_OFFSET_SQL = (
    "(unique_offset = 0) OR (unique_offset >= 101 AND unique_offset <= 999 AND unique_offset % 10 != 0)"
)
_OLD_PAYABLE_MATCH_SQL = (
    "(payable_amount = (base_amount * 10) + unique_offset) OR "
    "(status IN ('paid', 'cancelled') AND payable_amount = base_amount + unique_offset)"
)
_NEW_PAYABLE_MATCH_SQL = (
    "(unique_offset = 0 AND payable_amount = base_amount) OR "
    "(unique_offset > 0 AND payable_amount = (base_amount * 10) + unique_offset) OR "
    "(status IN ('paid', 'cancelled') AND payable_amount = base_amount + unique_offset)"
)
_OLD_PAYMENT_METHOD_SQL = "payment_method IS NULL OR payment_method IN ('sms_auto', 'manual_tutor')"
_NEW_PAYMENT_METHOD_SQL = (
    "payment_method IS NULL OR payment_method IN ('sms_auto', 'manual_tutor', 'zibal')"
)


def upgrade() -> None:
    # 1. Add payment_provider and zibal_merchant to billing_settings
    with op.batch_alter_table("billing_settings") as batch_op:
        batch_op.add_column(
            sa.Column(
                "payment_provider",
                sa.String(length=20),
                nullable=False,
                server_default="forapp",
            )
        )
        batch_op.add_column(
            sa.Column("zibal_merchant", sa.String(length=128), nullable=True)
        )
        batch_op.create_check_constraint(
            "ck_billing_settings_payment_provider",
            "payment_provider IN ('zibal', 'forapp', 'none')",
        )

    # 2. Add Zibal tracking columns and update invoice constraints & partial unique index
    op.drop_index("uq_invoices_open_payable_amount", table_name="invoices")

    with op.batch_alter_table("invoices") as batch_op:
        batch_op.add_column(sa.Column("zibal_track_id", sa.BigInteger(), nullable=True))
        batch_op.add_column(sa.Column("zibal_ref_number", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("zibal_card_number", sa.String(length=32), nullable=True))
        batch_op.drop_constraint("ck_invoices_unique_offset", type_="check")
        batch_op.drop_constraint("ck_invoices_payable_amount_match", type_="check")
        batch_op.drop_constraint("ck_invoices_payment_method", type_="check")
        batch_op.create_check_constraint("ck_invoices_unique_offset", _NEW_UNIQUE_OFFSET_SQL)
        batch_op.create_check_constraint("ck_invoices_payable_amount_match", _NEW_PAYABLE_MATCH_SQL)
        batch_op.create_check_constraint("ck_invoices_payment_method", _NEW_PAYMENT_METHOD_SQL)

    op.create_index("ix_invoices_zibal_track_id", "invoices", ["zibal_track_id"], unique=False)
    op.create_index(
        "uq_invoices_open_payable_amount",
        "invoices",
        ["payable_amount"],
        unique=True,
        postgresql_where=sa.text("status IN ('pending', 'overdue') AND unique_offset > 0"),
        sqlite_where=sa.text("status IN ('pending', 'overdue') AND unique_offset > 0"),
    )


def downgrade() -> None:
    op.drop_index("uq_invoices_open_payable_amount", table_name="invoices")
    op.drop_index("ix_invoices_zibal_track_id", table_name="invoices")

    with op.batch_alter_table("invoices") as batch_op:
        batch_op.drop_constraint("ck_invoices_unique_offset", type_="check")
        batch_op.drop_constraint("ck_invoices_payable_amount_match", type_="check")
        batch_op.drop_constraint("ck_invoices_payment_method", type_="check")
        batch_op.create_check_constraint("ck_invoices_unique_offset", _OLD_UNIQUE_OFFSET_SQL)
        batch_op.create_check_constraint("ck_invoices_payable_amount_match", _OLD_PAYABLE_MATCH_SQL)
        batch_op.create_check_constraint("ck_invoices_payment_method", _OLD_PAYMENT_METHOD_SQL)
        batch_op.drop_column("zibal_card_number")
        batch_op.drop_column("zibal_ref_number")
        batch_op.drop_column("zibal_track_id")

    op.create_index(
        "uq_invoices_open_payable_amount",
        "invoices",
        ["payable_amount"],
        unique=True,
        postgresql_where=sa.text("status IN ('pending', 'overdue')"),
        sqlite_where=sa.text("status IN ('pending', 'overdue')"),
    )

    with op.batch_alter_table("billing_settings") as batch_op:
        batch_op.drop_constraint("ck_billing_settings_payment_provider", type_="check")
        batch_op.drop_column("zibal_merchant")
        batch_op.drop_column("payment_provider")

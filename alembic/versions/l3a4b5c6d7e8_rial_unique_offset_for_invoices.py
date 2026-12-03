"""rial_unique_offset_for_invoices

Revision ID: l3a4b5c6d7e8
Revises: k2f3a4b5c6d7
Create Date: 2026-12-03 14:42:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "l3a4b5c6d7e8"
down_revision: Union[str, Sequence[str], None] = "k2f3a4b5c6d7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_NEW_CHECK_SQL = (
    "(payable_amount = (base_amount * 10) + unique_offset) OR "
    "(status IN ('paid', 'cancelled') AND payable_amount = base_amount + unique_offset)"
)
_OLD_CHECK_SQL = "payable_amount = base_amount + unique_offset"


def upgrade() -> None:
    # 1. Drop old Toman check constraint first
    with op.batch_alter_table("invoices") as batch_op:
        batch_op.drop_constraint("ck_invoices_payable_amount_match", type_="check")

    # 2. Migrate existing uncompleted invoices (pending / overdue) to Rial payable amounts
    op.execute(
        sa.text(
            """
            UPDATE invoices
            SET payable_amount = (base_amount * 10) + unique_offset
            WHERE status IN ('pending', 'overdue')
              AND base_amount > 0
              AND payable_amount = base_amount + unique_offset
            """
        )
    )

    # 3. Re-add check constraint allowing Rial invoices + legacy Toman paid/cancelled rows
    with op.batch_alter_table("invoices") as batch_op:
        batch_op.create_check_constraint(
            "ck_invoices_payable_amount_match",
            _NEW_CHECK_SQL,
        )


def downgrade() -> None:
    with op.batch_alter_table("invoices") as batch_op:
        batch_op.drop_constraint("ck_invoices_payable_amount_match", type_="check")

    op.execute(
        sa.text(
            """
            UPDATE invoices
            SET payable_amount = base_amount + unique_offset
            WHERE status IN ('pending', 'overdue')
              AND base_amount > 0
              AND payable_amount = (base_amount * 10) + unique_offset
            """
        )
    )

    with op.batch_alter_table("invoices") as batch_op:
        batch_op.create_check_constraint(
            "ck_invoices_payable_amount_match",
            _OLD_CHECK_SQL,
        )

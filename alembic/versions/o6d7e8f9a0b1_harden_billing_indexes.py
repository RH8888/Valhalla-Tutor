"""harden_billing_indexes

Revision ID: o6d7e8f9a0b1
Revises: n5c6d7e8f9a0
Create Date: 2026-12-04 16:58:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "o6d7e8f9a0b1"
down_revision: Union[str, Sequence[str], None] = "n5c6d7e8f9a0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index(
        "uq_invoices_zibal_track_id_not_null",
        "invoices",
        ["zibal_track_id"],
        unique=True,
        postgresql_where=sa.text("zibal_track_id IS NOT NULL"),
        sqlite_where=sa.text("zibal_track_id IS NOT NULL"),
    )
    op.create_index(
        "ix_invoices_status_due_date",
        "invoices",
        ["status", "due_date"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_invoices_status_due_date", table_name="invoices")
    op.drop_index("uq_invoices_zibal_track_id_not_null", table_name="invoices")

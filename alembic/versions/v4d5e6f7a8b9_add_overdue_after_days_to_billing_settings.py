"""add overdue_after_days to billing_settings

Revision ID: v4d5e6f7a8b9
Revises: u3c4d5e6f7a8
Create Date: 2026-12-10 18:10:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "v4d5e6f7a8b9"
down_revision: Union[str, Sequence[str], None] = "u3c4d5e6f7a8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("billing_settings", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "overdue_after_days",
                sa.Integer(),
                nullable=False,
                server_default="5",
            )
        )
        batch_op.create_check_constraint(
            "ck_billing_settings_overdue_after_days",
            "overdue_after_days >= 0 AND overdue_after_days <= 365",
        )


def downgrade() -> None:
    with op.batch_alter_table("billing_settings", schema=None) as batch_op:
        batch_op.drop_constraint(
            "ck_billing_settings_overdue_after_days",
            type_="check",
        )
        batch_op.drop_column("overdue_after_days")

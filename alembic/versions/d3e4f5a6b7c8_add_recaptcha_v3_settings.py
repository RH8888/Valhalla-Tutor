"""add_recaptcha_v3_settings

Revision ID: d3e4f5a6b7c8
Revises: c2d3e4f5a6b7
Create Date: 2026-11-30 13:30:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa


revision: str = "d3e4f5a6b7c8"
down_revision: Union[str, Sequence[str], None] = "c2d3e4f5a6b7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("captcha_settings", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("recaptcha_version", sa.String(length=8), nullable=False, server_default="v2")
        )
        batch_op.add_column(
            sa.Column("recaptcha_v3_min_score", sa.Float(), nullable=False, server_default="0.5")
        )
        batch_op.create_check_constraint(
            "recaptcha_version",
            "recaptcha_version IN ('v2', 'v3')",
        )
        batch_op.create_check_constraint(
            "recaptcha_v3_min_score",
            "recaptcha_v3_min_score >= 0.0 AND recaptcha_v3_min_score <= 1.0",
        )


def downgrade() -> None:
    with op.batch_alter_table("captcha_settings", schema=None) as batch_op:
        batch_op.drop_constraint("recaptcha_v3_min_score", type_="check")
        batch_op.drop_constraint("recaptcha_version", type_="check")
        batch_op.drop_column("recaptcha_v3_min_score")
        batch_op.drop_column("recaptcha_version")

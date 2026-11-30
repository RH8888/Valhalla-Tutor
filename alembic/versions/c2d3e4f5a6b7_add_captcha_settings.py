"""add_captcha_settings

Revision ID: c2d3e4f5a6b7
Revises: b1c2d3e4f5a6
Create Date: 2026-11-30 13:20:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa


revision: str = "c2d3e4f5a6b7"
down_revision: Union[str, Sequence[str], None] = "b1c2d3e4f5a6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "captcha_settings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False, server_default="off"),
        sa.Column("hcaptcha_site_key", sa.String(length=255), nullable=True),
        sa.Column("hcaptcha_secret_key_encrypted", sa.Text(), nullable=True),
        sa.Column("hcaptcha_secret_key_mask", sa.String(length=64), nullable=True),
        sa.Column("recaptcha_site_key", sa.String(length=255), nullable=True),
        sa.Column("recaptcha_secret_key_encrypted", sa.Text(), nullable=True),
        sa.Column("recaptcha_secret_key_mask", sa.String(length=64), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_captcha_settings_singleton"),
        sa.CheckConstraint(
            "provider IN ('off', 'hcaptcha', 'recaptcha')",
            name="ck_captcha_settings_provider",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_captcha_settings"),
    )


def downgrade() -> None:
    op.drop_table("captcha_settings")

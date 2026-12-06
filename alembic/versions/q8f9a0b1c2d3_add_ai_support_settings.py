"""add_ai_support_settings

Revision ID: q8f9a0b1c2d3
Revises: p7e8f9a0b1c2
Create Date: 2026-12-06 23:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "q8f9a0b1c2d3"
down_revision: Union[str, Sequence[str], None] = "p7e8f9a0b1c2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "ai_support_settings",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("mode", sa.String(length=40), server_default="disabled", nullable=False),
        sa.Column("gemini_api_key_encrypted", sa.Text(), nullable=True),
        sa.Column("gemini_api_key_mask", sa.String(length=64), nullable=True),
        sa.Column("gemini_model", sa.String(length=120), server_default="gemini-2.5-flash-lite", nullable=False),
        sa.Column("groq_api_key_encrypted", sa.Text(), nullable=True),
        sa.Column("groq_api_key_mask", sa.String(length=64), nullable=True),
        sa.Column("groq_model", sa.String(length=120), server_default="llama-3.1-8b-instant", nullable=False),
        sa.Column("system_prompt", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("id = 1", name=op.f("ck_ai_support_settings_singleton")),
        sa.CheckConstraint(
            "mode IN ('disabled', 'gemini_only', 'groq_only', 'gemini_with_groq_fallback', 'groq_with_gemini_fallback')",
            name=op.f("ck_ai_support_settings_mode"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_support_settings")),
    )


def downgrade() -> None:
    op.drop_table("ai_support_settings")

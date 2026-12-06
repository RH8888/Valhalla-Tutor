"""update_default_groq_model

Revision ID: r9a0b1c2d3e4
Revises: q8f9a0b1c2d3
Create Date: 2026-12-06 23:25:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "r9a0b1c2d3e4"
down_revision: Union[str, Sequence[str], None] = "q8f9a0b1c2d3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("ai_support_settings") as batch_op:
        batch_op.alter_column(
            "groq_model",
            existing_type=sa.String(length=120),
            existing_nullable=False,
            server_default="openai/gpt-oss-20b",
        )
    op.execute(
        sa.text(
            "UPDATE ai_support_settings SET groq_model = 'openai/gpt-oss-20b' "
            "WHERE id = 1 AND groq_model = 'llama-3.1-8b-instant'"
        )
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            "UPDATE ai_support_settings SET groq_model = 'llama-3.1-8b-instant' "
            "WHERE id = 1 AND groq_model = 'openai/gpt-oss-20b'"
        )
    )
    with op.batch_alter_table("ai_support_settings") as batch_op:
        batch_op.alter_column(
            "groq_model",
            existing_type=sa.String(length=120),
            existing_nullable=False,
            server_default="llama-3.1-8b-instant",
        )

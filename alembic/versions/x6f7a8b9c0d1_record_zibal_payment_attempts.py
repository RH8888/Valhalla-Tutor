"""Preserve Zibal payment attempts and verified reconciliation conflicts."""

from alembic import op
import sqlalchemy as sa

revision = "x6f7a8b9c0d1"
down_revision = "w5e6f7a8b9c0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "zibal_payment_attempts",
        sa.Column("track_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("invoice_id", sa.Uuid(), sa.ForeignKey("invoices.id", ondelete="CASCADE"), nullable=False),
        sa.Column("outcome", sa.String(12)),
        sa.Column("verified_at", sa.DateTime(timezone=True)),
        sa.Column("amount_rials", sa.BigInteger()),
        sa.Column("ref_number", sa.String(64)),
        sa.CheckConstraint("outcome IN ('settled', 'conflict')", name="ck_zibal_payment_attempt_outcome"),
    )
    op.create_index("ix_zibal_payment_attempts_invoice_id", "zibal_payment_attempts", ["invoice_id"])
    op.create_index(
        "ix_zibal_payment_attempts_outcome_verified", "zibal_payment_attempts", ["outcome", "verified_at"],
    )
    op.execute("""
        INSERT INTO zibal_payment_attempts (track_id, invoice_id, outcome, verified_at, ref_number)
        SELECT zibal_track_id, id,
            CASE WHEN status = 'paid' AND payment_method = 'zibal' THEN 'settled' END,
            CASE WHEN status = 'paid' AND payment_method = 'zibal' THEN COALESCE(paid_at, updated_at) END,
            CASE WHEN status = 'paid' AND payment_method = 'zibal' THEN zibal_ref_number END
        FROM invoices WHERE zibal_track_id IS NOT NULL
    """)


def downgrade() -> None:
    op.drop_table("zibal_payment_attempts")

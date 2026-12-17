import enum
import secrets
import uuid
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.timezone import now_utc
from app.models.base import Base

if TYPE_CHECKING:
    from app.models.user import User


def generate_webhook_secret() -> str:
    """Return a URL-safe high-entropy webhook API secret for ForApp."""
    return secrets.token_urlsafe(32)


class BillingMode(str, enum.Enum):
    DEFAULT = "default"
    CUSTOM = "custom"
    DISABLED = "disabled"


class InvoiceStatus(str, enum.Enum):
    PENDING = "pending"
    PAID = "paid"
    OVERDUE = "overdue"
    CANCELLED = "cancelled"


class PaymentMethod(str, enum.Enum):
    SMS_AUTO = "sms_auto"
    MANUAL_TUTOR = "manual_tutor"
    ZIBAL = "zibal"


class PaymentProvider(str, enum.Enum):
    ZIBAL = "zibal"
    FORAPP = "forapp"
    NONE = "none"


class SmsTransactionType(str, enum.Enum):
    DEPOSIT = "deposit"
    WITHDRAWAL = "withdrawal"
    UNKNOWN = "unknown"


class BillingSettings(Base):
    """Singleton billing & Iranian card-to-card webhook settings."""

    __tablename__ = "billing_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_billing_settings_singleton"),
        CheckConstraint("default_tuition_amount >= 0", name="ck_billing_settings_default_amount"),
        CheckConstraint(
            "default_due_days >= 1 AND default_due_days <= 365",
            name="ck_billing_settings_due_days",
        ),
        CheckConstraint(
            "overdue_after_days >= 0 AND overdue_after_days <= 365",
            name="ck_billing_settings_overdue_after_days",
        ),
        CheckConstraint(
            "payment_provider IN ('zibal', 'forapp', 'none')",
            name="ck_billing_settings_payment_provider",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False, default=1)
    default_tuition_amount: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=500000,
        server_default="500000",
    )
    default_due_days: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=14,
        server_default="14",
    )
    overdue_after_days: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=5,
        server_default="5",
    )
    payment_provider: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=PaymentProvider.FORAPP.value,
        server_default="forapp",
    )
    zibal_merchant: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    card_number: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    card_holder_name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    webhook_secret: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        default=generate_webhook_secret,
    )
    sms_amount_in_rials: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default="true",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=now_utc,
        onupdate=now_utc,
    )


class Invoice(Base):
    """Tuition invoice assigned to a student with collision-free 3-digit payable suffix."""

    __tablename__ = "invoices"
    __table_args__ = (
        CheckConstraint("base_amount >= 0", name="ck_invoices_base_amount"),
        CheckConstraint(
            "(unique_offset = 0) OR (unique_offset >= 101 AND unique_offset <= 999 AND unique_offset % 10 != 0)",
            name="ck_invoices_unique_offset",
        ),
        CheckConstraint(
            "(unique_offset = 0 AND payable_amount = base_amount) OR "
            "(unique_offset > 0 AND payable_amount = (base_amount * 10) + unique_offset) OR "
            "(status IN ('paid', 'cancelled') AND payable_amount = base_amount + unique_offset)",
            name="ck_invoices_payable_amount_match",
        ),
        CheckConstraint(
            "status IN ('pending', 'paid', 'overdue', 'cancelled')",
            name="ck_invoices_status",
        ),
        CheckConstraint(
            "payment_method IS NULL OR payment_method IN ('sms_auto', 'manual_tutor', 'zibal')",
            name="ck_invoices_payment_method",
        ),
        Index(
            "uq_invoices_open_payable_amount",
            "payable_amount",
            unique=True,
            postgresql_where=text("status IN ('pending', 'overdue') AND unique_offset > 0"),
            sqlite_where=text("status IN ('pending', 'overdue') AND unique_offset > 0"),
        ),
        Index(
            "uq_invoices_zibal_track_id_not_null",
            "zibal_track_id",
            unique=True,
            postgresql_where=text("zibal_track_id IS NOT NULL"),
            sqlite_where=text("zibal_track_id IS NOT NULL"),
        ),
        Index(
            "ix_invoices_status_due_date",
            "status",
            "due_date",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    student_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    title: Mapped[str] = mapped_column(String(150), nullable=False)
    base_amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    unique_offset: Mapped[int] = mapped_column(Integer, nullable=False)
    payable_amount: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    due_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=InvoiceStatus.PENDING.value,
        index=True,
    )
    paid_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    payment_method: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    zibal_track_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)
    zibal_ref_number: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    zibal_card_number: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    matched_sms_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid,
        ForeignKey(
            "incoming_payment_sms.id",
            ondelete="SET NULL",
            use_alter=True,
            name="fk_invoices_matched_sms_id",
        ),
        nullable=True,
    )
    notes: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=now_utc,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=now_utc,
        onupdate=now_utc,
    )

    student: Mapped["User"] = relationship("User", foreign_keys=[student_id])
    matched_sms: Mapped[Optional["IncomingPaymentSms"]] = relationship(
        "IncomingPaymentSms",
        foreign_keys=[matched_sms_id],
        post_update=True,
    )


class ZibalPaymentAttempt(Base):
    """Keep earlier gateway links addressable and retain verified settlement conflicts."""

    __tablename__ = "zibal_payment_attempts"
    __table_args__ = (
        CheckConstraint("outcome IN ('settled', 'conflict')", name="ck_zibal_payment_attempt_outcome"),
        Index("ix_zibal_payment_attempts_outcome_verified", "outcome", "verified_at"),
    )

    track_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("invoices.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    outcome: Mapped[Optional[str]] = mapped_column(String(12), nullable=True)
    verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    amount_rials: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    ref_number: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    invoice: Mapped["Invoice"] = relationship("Invoice")


class IncomingPaymentSms(Base):
    """Audit log of every incoming bank SMS webhook payload from forapp-master."""

    __tablename__ = "incoming_payment_sms"
    __table_args__ = (
        CheckConstraint(
            "transaction_type IN ('deposit', 'withdrawal', 'unknown')",
            name="ck_incoming_payment_sms_tx_type",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    external_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)
    sender: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    bank_name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    raw_text: Mapped[str] = mapped_column(Text, nullable=False)
    reported_amount_rials: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    parsed_amount_toman: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)
    transaction_type: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=SmsTransactionType.UNKNOWN.value,
    )
    matched_invoice_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        Uuid,
        ForeignKey("invoices.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    idempotency_hash: Mapped[str] = mapped_column(
        String(64),
        unique=True,
        nullable=False,
        index=True,
    )
    sms_timestamp: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    is_test: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
    )
    raw_payload: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=now_utc,
        index=True,
    )

    matched_invoice: Mapped[Optional["Invoice"]] = relationship(
        "Invoice",
        foreign_keys=[matched_invoice_id],
        post_update=True,
    )

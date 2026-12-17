from concurrent.futures import ThreadPoolExecutor
import subprocess
import tempfile
from threading import Barrier
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.i18n import to_ascii_digits
from app.core.timezone import today_local
from app.models.billing import (
    BillingMode,
    IncomingPaymentSms,
    Invoice,
    InvoiceStatus,
    PaymentMethod,
    SmsTransactionType,
)
from app.models.user import User
from app.services.auth_service import create_session
from app.services.billing_service import (
    BillingValidationError,
    cancel_invoice,
    get_or_create_billing_settings,
    issue_bulk_invoices,
    issue_invoice_for_student,
    mark_invoice_paid_manual,
    rotate_webhook_secret,
    sync_overdue_invoices,
    update_billing_settings,
    update_student_billing_profile,
)
from app.services.sms_parser import parse_iranian_bank_sms
from app.services.user_service import create_student


@pytest.fixture
def extra_students(db_session: Session):
    s2 = create_student(
        db=db_session,
        username="billing_student2",
        full_name="سارا محمدی",
        password="StudentTwoPassword123!",
        email="billing_s2@valhalla.local",
    )
    s3 = create_student(
        db=db_session,
        username="billing_student3",
        full_name="رضا کریمی",
        password="StudentThreePassword123!",
        email="billing_s3@valhalla.local",
    )
    return s2, s3


def test_forapp_master_has_zero_modifications():
    """Verify strict read-only rule on forapp-master/ (no modified or staged changes)."""
    diff_res = subprocess.run(
        ["git", "diff", "--", "forapp-master/"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert diff_res.stdout.strip() == ""
    cached_res = subprocess.run(
        ["git", "diff", "--cached", "--", "forapp-master/"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert cached_res.stdout.strip() == ""
    status_res = subprocess.run(
        ["git", "status", "--porcelain", "--", "forapp-master/"],
        capture_output=True,
        text=True,
        check=True,
    )
    lines = [ln for ln in status_res.stdout.splitlines() if ln.strip()]
    # Either clean or strictly untracked original upload (`?? forapp-master/`)
    assert all(ln.startswith("?? ") for ln in lines)


def test_alembic_upgrade_downgrade_head_roundtrip():
    """Verify Alembic migrations upgrade to head, downgrade cleanly, and re-upgrade."""
    from sqlalchemy import create_engine

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "alembic_verify.db"
        engine = create_engine(f"sqlite:///{db_path}")
        try:
            cfg = Config("alembic.ini")
            cfg.attributes["connection"] = engine
            command.upgrade(cfg, "head")
            command.downgrade(cfg, "j1e2f3a4b5c6")
            command.upgrade(cfg, "head")
        finally:
            engine.dispose()


def test_unique_offset_generation_and_collision_avoidance(
    db_session: Session, student_user: User, extra_students
):
    """Open invoices get non-round 3-digit offsets (101..999, %10 != 0) without collisions."""
    s2, s3 = extra_students
    students = [student_user, s2, s3]
    issued_invoices = []

    for i in range(25):
        inv = issue_invoice_for_student(
            db_session,
            student_id=students[i % len(students)].id,
            title=f"دوره آزمایشی {i}",
            base_amount=500000,
            start_date=date(2026, 12, 1),
            due_days=14,
            respect_disabled=False,
        )
        assert 101 <= inv.unique_offset <= 999
        assert inv.unique_offset % 10 != 0
        assert inv.payable_amount == (500000 * 10) + inv.unique_offset
        issued_invoices.append(inv)

    payables = [inv.payable_amount for inv in issued_invoices]
    assert len(set(payables)) == 25

    # Direct duplicate open payable_amount must be blocked by DB partial unique index
    first = issued_invoices[0]
    duplicate = Invoice(
        student_id=s2.id,
        title="تکراری",
        base_amount=first.base_amount,
        unique_offset=first.unique_offset,
        payable_amount=first.payable_amount,
        start_date=date(2026, 12, 1),
        due_date=date(2026, 12, 15),
        status=InvoiceStatus.PENDING.value,
    )
    db_session.add(duplicate)
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    # Cancelling or marking paid frees the payable_amount for future reuse
    cancel_invoice(db_session, first.id)
    reused = Invoice(
        student_id=s2.id,
        title="تست آزادسازی",
        base_amount=first.base_amount,
        unique_offset=first.unique_offset,
        payable_amount=first.payable_amount,
        start_date=date(2026, 12, 1),
        due_date=date(2026, 12, 15),
        status=InvoiceStatus.PENDING.value,
    )
    db_session.add(reused)
    db_session.commit()
    assert reused.id is not None


def test_per_student_overrides_bulk_issue_and_due_dates(
    db_session: Session, student_user: User, extra_students, monkeypatch
):
    """Default, Custom, and Disabled modes behave accurately during individual and bulk issuance."""
    s2, s3 = extra_students
    update_billing_settings(
        db_session,
        default_tuition_amount=600000,
        default_due_days=14,
        card_number="6037-9912-3456-7890",
        card_holder_name="کیان رضایی",
        sms_amount_in_rials=True,
    )

    # student_user stays default; s2 -> custom; s3 -> disabled
    update_student_billing_profile(
        db_session,
        student_id=s2.id,
        billing_mode=BillingMode.CUSTOM.value,
        custom_tuition_amount=950000,
        custom_due_days=10,
    )
    update_student_billing_profile(
        db_session,
        student_id=s3.id,
        billing_mode=BillingMode.DISABLED.value,
    )

    start_d = date(2026, 12, 1)
    monkeypatch.setattr("app.services.billing_service.today_local", lambda: start_d)
    res = issue_bulk_invoices(
        db_session,
        title="شهریه آذر ۱۴۰۵",
        start_date=start_d,
    )
    assert res["issued_count"] == 2
    assert res["skipped_disabled"] == 1
    assert res["skipped_existing"] == 0

    by_student = {inv.student_id: inv for inv in res["issued"]}
    assert student_user.id in by_student
    assert s2.id in by_student
    assert s3.id not in by_student

    inv1 = by_student[student_user.id]
    inv2 = by_student[s2.id]
    assert inv1.base_amount == 600000
    assert inv1.due_date == start_d + timedelta(days=14)
    assert inv2.base_amount == 950000
    assert inv2.due_date == start_d + timedelta(days=10)

    # Exempt student cannot be issued when respect_disabled=True
    with pytest.raises(BillingValidationError):
        issue_invoice_for_student(db_session, student_id=s3.id, title="تست معاف")

    # Re-running bulk for the same title skips already open invoices
    res2 = issue_bulk_invoices(db_session, title="شهریه آذر ۱۴۰۵", start_date=start_d)
    assert res2["issued_count"] == 0
    assert res2["skipped_disabled"] == 1
    assert res2["skipped_existing"] == 2

    # Overdue synchronization transitions pending past due_date -> overdue
    moved = sync_overdue_invoices(db_session, today=date(2026, 12, 13))
    assert moved == 1
    db_session.expire_all()
    assert db_session.get(Invoice, inv2.id).status == InvoiceStatus.OVERDUE.value
    assert db_session.get(Invoice, inv1.id).status == InvoiceStatus.PENDING.value


def test_iranian_bank_sms_parser_formats_and_withdrawal_guard():
    """Real Iranian bank SMS formats convert Rial->Toman cleanly and ignore withdrawals/OTPs."""
    mellat = parse_iranian_bank_sms(
        "بانک ملت\nواریز:5,003,470\nحساب:9812*\nمانده:15,200,000\n1405/09/12-14:20",
        sms_amount_in_rials=True,
    )
    assert mellat.transaction_type == SmsTransactionType.DEPOSIT.value
    assert mellat.reported_amount_rials == 5_003_470
    assert mellat.parsed_amount_toman == 500_347

    melli = parse_iranian_bank_sms(
        "بانک ملی ایران\nواریز به حساب ۰۱۲۳۴۵۶۷۸۹\nمبلغ: ۵٬۰۰۳٬۴۷۰ ریال\nمانده: ۸۵٬۰۰۰٬۰۰۰ ریال",
        sms_amount_in_rials=True,
    )
    assert melli.transaction_type == SmsTransactionType.DEPOSIT.value
    assert melli.parsed_amount_toman == 500_347

    blu = parse_iranian_bank_sms(
        "بلو\nدریافت پل\nکاربر عزیز، 5,003,470 ریال به حساب شما نشست.\nموجودی: 100,000,000 ریال\n۲۳:۴۲\n۱۴۰۵.۰۸.۲۳",
        sms_amount_in_rials=True,
    )
    assert blu.transaction_type == SmsTransactionType.DEPOSIT.value
    assert blu.parsed_amount_toman == 500_347
    assert blu.detected_bank == "بلوبانک"

    saderat = parse_iranian_bank_sms(
        "بانک صادرات ایران\nانتقال به حساب شما\nاز کارت 6037-9912-3456-7890\nمبلغ ۵٬۰۰۳٬۴۷۰ ریال\nمانده: ۹۰٬۰۰۰٬۰۰۰ ریال",
        sms_amount_in_rials=True,
    )
    assert saderat.transaction_type == SmsTransactionType.DEPOSIT.value
    assert saderat.parsed_amount_toman == 500_347

    explicit_toman = parse_iranian_bank_sms(
        "مبلغ 500,347 تومان به حساب شما واریز شد",
        sms_amount_in_rials=True,
    )
    assert explicit_toman.transaction_type == SmsTransactionType.DEPOSIT.value
    assert explicit_toman.parsed_amount_toman == 500_347

    # Withdrawals, purchases, minus signs, and OTPs must NEVER be classified as deposits
    saman_purchase = parse_iranian_bank_sms(
        "بانک سامان\nخرید: 5,003,470 ریال\nکارت 6037****1234\nمانده: 1,000,000",
        sms_amount_in_rials=True,
    )
    assert saman_purchase.transaction_type == SmsTransactionType.WITHDRAWAL.value

    melli_withdraw = parse_iranian_bank_sms(
        "بانک ملی\nبرداشت از حساب ۱۰۲۳۴۵۶\nمبلغ: ۵٬۰۰۳٬۴۷۰ ریال\nمانده: ۸۰٬۰۰۰٬۰۰۰ ریال",
        sms_amount_in_rials=True,
    )
    assert melli_withdraw.transaction_type == SmsTransactionType.WITHDRAWAL.value

    minus_withdraw = parse_iranian_bank_sms(
        "حساب 1234\n5,003,470-\nمانده 3,000,000",
        sms_amount_in_rials=True,
    )
    assert minus_withdraw.transaction_type == SmsTransactionType.WITHDRAWAL.value

    otp = parse_iranian_bank_sms("رمز پویا: 500347\nمعتبر تا 2 دقیقه")
    assert otp.transaction_type == SmsTransactionType.UNKNOWN.value


def test_webhook_forapp_protocol_auth_match_idempotency_and_withdrawals(
    client: TestClient,
    db_session: Session,
    student_user: User,
    tutor_session,
):
    """End-to-end test of `forapp-master` webhook contract, auth, matching, and idempotency."""
    settings = get_or_create_billing_settings(db_session)
    secret = settings.webhook_secret

    inv = issue_invoice_for_student(
        db_session,
        student_id=student_user.id,
        title="شهریه آزمایشی وبهوک",
        base_amount=500000,
    )
    exact_rials = inv.payable_amount

    sample_payload = {
        "id": str(uuid.uuid4()),
        "test": False,
        "sender": "+983000123",
        "bank": "ملت",
        "body": f"بانک ملت\nواریز:{exact_rials:,}\nحساب:9812*\nمانده:15,200,000\n1405/09/12-14:20",
        "amount": exact_rials,
        "code": f"{exact_rials % 1000:03d}",
        "unit": "rial",
        "is_deposit": True,
        "received_at": "2026-12-02T14:20:00+03:30",
        "received_at_ms": 1796208600000,
        "attempt": 1,
        "device": "Xiaomi 23049PCD8G",
    }

    # 1. Missing or wrong secret is rejected (and CSRF is not required)
    no_auth = client.post("/api/webhooks/forapp-sms", json=sample_payload)
    assert no_auth.status_code == 401

    bad_auth = client.post(
        "/api/webhooks/forapp-sms",
        json=sample_payload,
        headers={"X-API-Key": "wrong-secret"},
    )
    assert bad_auth.status_code == 403

    # 2. ForApp "ارسال آزمایشی" (test: true) returns 200 without modifying invoices
    test_payload = dict(sample_payload, id=f"test-{uuid.uuid4()}", test=True, sender="ForApp", bank="آزمایشی")
    test_resp = client.post(
        "/api/webhooks/forapp-sms",
        json=test_payload,
        headers={"X-API-Key": secret, "Idempotency-Key": test_payload["id"]},
    )
    assert test_resp.status_code == 200
    assert test_resp.json()["test"] is True
    assert test_resp.json()["matched"] is False
    db_session.expire_all()
    assert db_session.get(Invoice, inv.id).status == InvoiceStatus.PENDING.value

    # 3. Withdrawal SMS carrying exact same Rial amount must NOT mark invoice paid
    withdraw_payload = {
        "id": str(uuid.uuid4()),
        "test": False,
        "sender": "+983000123",
        "bank": "ملت",
        "body": f"بانک ملت\nبرداشت:{exact_rials:,}\nحساب:9812*\nمانده:10,200,000",
        "amount": exact_rials,
        "unit": "rial",
        "is_deposit": False,
        "received_at": "2026-12-02T14:21:00+03:30",
        "received_at_ms": 1796208660000,
        "attempt": 1,
    }
    wd_resp = client.post(
        "/api/webhooks/forapp-sms",
        json=withdraw_payload,
        headers={"X-API-Key": secret, "Idempotency-Key": withdraw_payload["id"]},
    )
    assert wd_resp.status_code == 200
    assert wd_resp.json()["transaction_type"] == "withdrawal"
    assert wd_resp.json()["matched"] is False
    db_session.expire_all()
    assert db_session.get(Invoice, inv.id).status == InvoiceStatus.PENDING.value

    # 4. Valid deposit SMS from ForApp auto-marks matching invoice paid
    ok_resp = client.post(
        "/api/webhooks/forapp-sms",
        json=sample_payload,
        headers={"X-API-Key": secret, "Idempotency-Key": sample_payload["id"]},
    )
    assert ok_resp.status_code == 200
    body = ok_resp.json()
    assert body["status"] == "ok"
    assert body["matched"] is True
    assert body["matched_invoice_id"] == str(inv.id)

    db_session.expire_all()
    paid_inv = db_session.get(Invoice, inv.id)
    assert paid_inv.status == InvoiceStatus.PAID.value
    assert paid_inv.payment_method == PaymentMethod.SMS_AUTO.value
    assert paid_inv.paid_at is not None
    assert paid_inv.matched_sms_id == uuid.UUID(body["sms_id"])

    # 5. Duplicate retry (e.g. attempt=2 from ForApp) is strictly idempotent
    retry_payload = dict(sample_payload, attempt=2)
    retry_resp = client.post(
        "/api/webhooks/forapp-sms",
        json=retry_payload,
        headers={"X-API-Key": secret, "Idempotency-Key": retry_payload["id"]},
    )
    assert retry_resp.status_code == 200
    retry_json = retry_resp.json()
    assert retry_json["idempotent"] is True
    assert retry_json["sms_id"] == body["sms_id"]
    assert db_session.query(IncomingPaymentSms).filter(IncomingPaymentSms.id == paid_inv.matched_sms_id).count() == 1

    # 6. Rotating secret invalidates old key immediately
    rotated = rotate_webhook_secret(db_session)
    old_key_resp = client.post(
        "/api/webhooks/forapp-sms",
        json=sample_payload,
        headers={"X-API-Key": secret},
    )
    assert old_key_resp.status_code == 403

    new_key_resp = client.post(
        "/api/webhooks/forapp-sms",
        json=retry_payload,
        headers={"X-API-Key": rotated.webhook_secret},
    )
    assert new_key_resp.status_code == 200
    assert new_key_resp.json()["idempotent"] is True


def test_manual_sms_link_and_tutor_student_billing_ui_rbac(
    client: TestClient,
    db_session: Session,
    student_user: User,
    tutor_session,
    student_session,
):
    """Test Tutor/Student billing routes, manual SMS linking for rounded transfers, and RBAC."""
    tutor_token, tutor_rec = tutor_session
    student_token, student_rec = student_session

    # Tutor configures settings via POST
    client.cookies.set(SESSION_COOKIE_NAME, tutor_token)
    set_resp = client.post(
        "/tutor/billing/settings",
        data={
            "default_tuition_amount": "750000",
            "default_due_days": "14",
            "card_number": "6037991234567890",
            "card_holder_name": "کیان مدرس",
            "sms_amount_in_rials": "1",
        },
        headers={"X-CSRF-Token": tutor_rec.csrf_token},
        follow_redirects=False,
    )
    assert set_resp.status_code == 303

    # Tutor issues single invoice via POST
    issue_resp = client.post(
        "/tutor/billing/invoices/issue-single",
        data={"student_id": str(student_user.id), "title": "شهریه دی ۱۴۰۵"},
        headers={"X-CSRF-Token": tutor_rec.csrf_token},
        follow_redirects=False,
    )
    assert issue_resp.status_code == 303

    inv = db_session.query(Invoice).filter(Invoice.student_id == student_user.id).first()
    assert inv is not None
    assert inv.base_amount == 750000

    # Student views /student/dashboard and /student/billing
    client.cookies.set(SESSION_COOKIE_NAME, student_token)
    dash = client.get("/student/dashboard")
    assert dash.status_code == 200
    assert "/student/billing" in dash.text

    st_billing = client.get("/student/billing")
    assert st_billing.status_code == 200
    assert "شهریه دی ۱۴۰۵" in st_billing.text
    assert "6037991234567890" in st_billing.text
    assert "/static/js/billing.js" in st_billing.text

    # Student is forbidden from accessing tutor billing endpoints
    forbidden = client.get("/tutor/billing")
    assert forbidden.status_code == 403
    forbidden_post = client.post(
        f"/tutor/billing/invoices/{inv.id}/mark-paid",
        headers={"X-CSRF-Token": student_rec.csrf_token},
    )
    assert forbidden_post.status_code == 403

    # Student accidentally transfers rounded 750,000 Toman -> arrives as unmatched deposit SMS
    settings = get_or_create_billing_settings(db_session)
    unmatched_resp = client.post(
        "/api/webhooks/forapp-sms",
        json={
            "id": str(uuid.uuid4()),
            "test": False,
            "sender": "+982000",
            "bank": "ملی",
            "body": "بانک ملی\nواریز مبلغ 7,500,000 ریال\nمانده: 50,000,000 ریال",
            "amount": 7500000,
            "unit": "rial",
            "is_deposit": True,
        },
        headers={"X-API-Key": settings.webhook_secret},
    )
    assert unmatched_resp.status_code == 200
    unmatched_data = unmatched_resp.json()
    assert unmatched_data["matched"] is False
    sms_id = unmatched_data["sms_id"]

    # Tutor views workspace and links the unmatched deposit SMS manually with 1 click
    client.cookies.set(SESSION_COOKIE_NAME, tutor_token)
    tutor_page = client.get("/tutor/billing?tab=sms")
    assert tutor_page.status_code == 200
    assert "/api/webhooks/forapp-sms" in tutor_page.text

    link_resp = client.post(
        f"/tutor/billing/sms/{sms_id}/link",
        data={"invoice_id": str(inv.id)},
        headers={"X-CSRF-Token": tutor_rec.csrf_token},
        follow_redirects=False,
    )
    assert link_resp.status_code == 303

    db_session.expire_all()
    linked_inv = db_session.get(Invoice, inv.id)
    assert linked_inv.status == InvoiceStatus.PAID.value
    assert linked_inv.matched_sms_id == uuid.UUID(sms_id)


def test_rial_matching_code_display_matches_forapp_example(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    student_user: User,
    tutor_session,
    student_session,
):
    from datetime import date
    from app.services.billing_service import _enrich_invoice_display

    tutor_token, _ = tutor_session
    student_token, _ = student_session

    inv = Invoice(
        student_id=student_user.id,
        title="شهریه نمونه ریالی",
        base_amount=5_000_000,
        unique_offset=575,
        payable_amount=50_000_575,
        start_date=today_local(),
        due_date=today_local() + timedelta(days=14),
        status=InvoiceStatus.PENDING.value,
    )
    db_session.add(inv)
    db_session.commit()
    db_session.refresh(inv)

    display = _enrich_invoice_display(inv, date(2026, 12, 3))
    assert display["suffix_digits"] == "575"
    assert display["payable_rials"] == 50_000_575
    assert display["rial_suffix_digits"] == "575"

    client.cookies.set(SESSION_COOKIE_NAME, tutor_token)
    tutor_resp = client.get("/tutor/billing?tab=invoices")
    assert tutor_resp.status_code == 200
    assert "کد تطبیق: 575" in to_ascii_digits(tutor_resp.text)
    assert "ریال" in tutor_resp.text

    client.cookies.set(SESSION_COOKIE_NAME, student_token)
    student_resp = client.get("/student/billing")
    assert student_resp.status_code == 200
    assert "مبلغ دقیق قابل واریز (به ریال)" in student_resp.text
    assert 'data-copy-value="50000575"' in student_resp.text
    assert "کپی مبلغ دقیق (تومان)" not in student_resp.text
    assert "575" in to_ascii_digits(student_resp.text)


def test_alembic_migrates_uncompleted_invoices_to_rial_offsets():
    """Verify l3a4b5c6d7e8 migrates pending/overdue invoices to Rials while preserving paid ones."""
    from sqlalchemy import create_engine, text

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "alembic_rial_migrate.db"
        engine = create_engine(f"sqlite:///{db_path}")
        try:
            cfg = Config("alembic.ini")
            cfg.attributes["connection"] = engine
            command.upgrade(cfg, "k2f3a4b5c6d7")

            uid = uuid.uuid4().hex
            pending_id = uuid.uuid4().hex
            paid_id = uuid.uuid4().hex
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO users (id, username, email, full_name, hashed_password, role, is_active, timezone, billing_mode, created_at, updated_at) "
                        "VALUES (:id, 's_mig', 's@example.com', 'Test Student', 'hash', 'student', 1, 'Asia/Tehran', 'default', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                    ),
                    {"id": uid},
                )
                conn.execute(
                    text(
                        "INSERT INTO invoices (id, student_id, title, base_amount, unique_offset, payable_amount, start_date, due_date, status, created_at, updated_at) "
                        "VALUES (:id, :sid, 'Pending Inv', 5000000, 575, 5000575, '2026-12-01', '2026-12-15', 'pending', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                    ),
                    {"id": pending_id, "sid": uid},
                )
                conn.execute(
                    text(
                        "INSERT INTO invoices (id, student_id, title, base_amount, unique_offset, payable_amount, start_date, due_date, status, payment_method, created_at, updated_at) "
                        "VALUES (:id, :sid, 'Paid Inv', 4000000, 234, 4000234, '2026-11-01', '2026-11-15', 'paid', 'manual_tutor', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                    ),
                    {"id": paid_id, "sid": uid},
                )

            command.upgrade(cfg, "head")
            with engine.connect() as conn:
                p_amt = conn.execute(text("SELECT payable_amount FROM invoices WHERE id = :id"), {"id": pending_id}).scalar_one()
                d_amt = conn.execute(text("SELECT payable_amount FROM invoices WHERE id = :id"), {"id": paid_id}).scalar_one()
                assert p_amt == 50_000_575
                assert d_amt == 4_000_234

            command.downgrade(cfg, "k2f3a4b5c6d7")
            with engine.connect() as conn:
                p_amt_rev = conn.execute(text("SELECT payable_amount FROM invoices WHERE id = :id"), {"id": pending_id}).scalar_one()
                assert p_amt_rev == 5_000_575
        finally:
            engine.dispose()


def _create_reused_amount_invoice(db_session: Session, student_id: uuid.UUID, base_amount: int, offset: int, title: str) -> Invoice:
    inv = Invoice(
        student_id=student_id,
        title=title,
        base_amount=base_amount,
        unique_offset=offset,
        payable_amount=(base_amount * 10) + offset,
        start_date=date(2026, 12, 1),
        due_date=date(2026, 12, 15),
        status=InvoiceStatus.PENDING.value,
    )
    db_session.add(inv)
    db_session.commit()
    db_session.refresh(inv)
    return inv


def test_unidentified_forapp_sms_routes_to_reconciliation_and_delayed_duplicate_never_settles_reused_amount(
    client: TestClient,
    db_session: Session,
    student_user: User,
    extra_students,
    monkeypatch,
):
    from app.services import billing_service as billing

    s2, _ = extra_students
    settled_notifications: list[uuid.UUID] = []
    monkeypatch.setattr(billing, "notify_invoice_settled", lambda _db, inv: settled_notifications.append(inv.id))

    current_time = [datetime(2026, 12, 10, 10, 0, 0, tzinfo=timezone.utc)]
    monkeypatch.setattr(billing, "now_utc", lambda: current_time[0])

    settings = get_or_create_billing_settings(db_session)
    secret = settings.webhook_secret

    inv_a = _create_reused_amount_invoice(db_session, student_user.id, 500_000, 321, "شهریه دانش‌آموز اول")
    exact_rials = inv_a.payable_amount

    # 1. SMS lacking external_id and received_at/received_at_ms must NOT auto-settle;
    #    it is preserved for manual reconciliation.
    unidentified_payload = {
        "test": False,
        "sender": "+983000123",
        "bank": "ملت",
        "body": f"بانک ملت\nواریز:{exact_rials:,}\nحساب:9812*",
        "amount": exact_rials,
        "unit": "rial",
        "is_deposit": True,
    }
    first_resp = client.post(
        "/api/webhooks/forapp-sms",
        json=unidentified_payload,
        headers={"X-API-Key": secret},
    )
    assert first_resp.status_code == 200
    first_data = first_resp.json()
    assert first_data["status"] == "ok"
    assert first_data["matched"] is False
    assert first_data["needs_reconciliation"] is True
    assert first_data["reconciliation_reason"] == "missing_transaction_identity"
    sms_id = uuid.UUID(first_data["sms_id"])

    db_session.expire_all()
    assert db_session.get(Invoice, inv_a.id).status == InvoiceStatus.PENDING.value
    assert settled_notifications == []

    # 2. Tutor manually reconciles SMS to inv_a
    _, settled_inv = billing.link_sms_to_invoice(db_session, sms_id=sms_id, invoice_id=inv_a.id)
    assert settled_inv.status == InvoiceStatus.PAID.value
    assert settled_notifications == [inv_a.id]

    # 3. Another student reuses the exact same payable amount later; a delayed duplicate
    #    of the unidentified SMS arriving hours later is deduplicated and leaves inv_b pending.
    inv_b = _create_reused_amount_invoice(db_session, s2.id, 500_000, 321, "شهریه دانش‌آموز دوم")
    current_time[0] += timedelta(hours=3, minutes=17)

    delayed_dup = client.post(
        "/api/webhooks/forapp-sms",
        json=unidentified_payload,
        headers={"X-API-Key": secret},
    )
    assert delayed_dup.status_code == 200
    dup_data = delayed_dup.json()
    assert dup_data["status"] == "duplicate"
    assert dup_data["idempotent"] is True
    assert dup_data["sms_id"] == str(sms_id)
    assert dup_data["matched"] is True
    assert dup_data["matched_invoice_id"] == str(inv_a.id)
    assert dup_data["needs_reconciliation"] is False

    db_session.expire_all()
    assert db_session.get(Invoice, inv_b.id).status == InvoiceStatus.PENDING.value
    assert db_session.query(IncomingPaymentSms).count() == 1
    assert settled_notifications == [inv_a.id]


def test_timestamped_forapp_sms_deduplicates_delayed_retries_and_allows_legitimate_equal_payments(
    client: TestClient,
    db_session: Session,
    student_user: User,
    extra_students,
    monkeypatch,
):
    from app.services import billing_service as billing

    s2, _ = extra_students
    settled_notifications: list[uuid.UUID] = []
    monkeypatch.setattr(billing, "notify_invoice_settled", lambda _db, inv: settled_notifications.append(inv.id))

    current_time = [datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)]
    monkeypatch.setattr(billing, "now_utc", lambda: current_time[0])

    settings = get_or_create_billing_settings(db_session)
    secret = settings.webhook_secret

    inv_a = _create_reused_amount_invoice(db_session, student_user.id, 600_000, 443, "دوره اول")
    exact_rials = inv_a.payable_amount

    # 1. Timestamped SMS (no external_id, explicit received_at) settles inv_a once
    ts_payload_1 = {
        "id": "   ",  # blank id must fall back to timestamp identity, not empty string
        "test": False,
        "sender": "+983000123",
        "bank": "ملت",
        "body": f"بانک ملت\nواریز:{exact_rials:,}\nحساب:9812*",
        "amount": exact_rials,
        "unit": "rial",
        "is_deposit": True,
        "received_at": "2026-12-10T11:59:10Z",
    }
    resp1 = client.post("/api/webhooks/forapp-sms", json=ts_payload_1, headers={"X-API-Key": secret})
    assert resp1.status_code == 200
    assert resp1.json()["matched"] is True
    assert resp1.json()["matched_invoice_id"] == str(inv_a.id)
    assert settled_notifications == [inv_a.id]

    # 2. Reuse exact amount on inv_b, then deliver delayed retry of ts_payload_1 hours later -> duplicate
    inv_b = _create_reused_amount_invoice(db_session, s2.id, 600_000, 443, "دوره دوم")
    current_time[0] += timedelta(hours=2)

    delayed_retry = client.post("/api/webhooks/forapp-sms", json=ts_payload_1, headers={"X-API-Key": secret})
    assert delayed_retry.status_code == 200
    assert delayed_retry.json()["status"] == "duplicate"
    assert delayed_retry.json()["matched_invoice_id"] == str(inv_a.id)
    db_session.expire_all()
    assert db_session.get(Invoice, inv_b.id).status == InvoiceStatus.PENDING.value
    assert settled_notifications == [inv_a.id]

    # 3. Legitimate second payment with distinct bank SMS timestamp settles inv_b cleanly
    ts_payload_2 = dict(ts_payload_1, received_at="2026-12-10T14:00:05Z")
    resp2 = client.post("/api/webhooks/forapp-sms", json=ts_payload_2, headers={"X-API-Key": secret})
    assert resp2.status_code == 200
    assert resp2.json()["status"] == "ok"
    assert resp2.json()["matched"] is True
    assert resp2.json()["matched_invoice_id"] == str(inv_b.id)
    db_session.expire_all()
    assert db_session.get(Invoice, inv_b.id).status == InvoiceStatus.PAID.value
    assert settled_notifications == [inv_a.id, inv_b.id]


def test_concurrent_unidentified_forapp_duplicates_create_single_sms_row(tmp_path: Path, monkeypatch):
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import sessionmaker
    from app.models.base import Base
    from app.services import billing_service as billing

    db_path = tmp_path / "forapp_concurrent.db"
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 15},
    )
    Base.metadata.create_all(engine)
    SessionMaker = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    settled_notifications: list[uuid.UUID] = []
    monkeypatch.setattr(billing, "notify_invoice_settled", lambda _db, inv: settled_notifications.append(inv.id))

    with SessionMaker() as seed:
        stu = create_student(
            seed, username="conc_stu", full_name="Conc Student", password="ConcPassword123!"
        )
        inv = issue_invoice_for_student(seed, student_id=stu.id, title="Concurrency Invoice", base_amount=400_000)
        amount = inv.payable_amount
        inv_id = inv.id

    barrier = Barrier(2, timeout=10)

    def _send_unidentified(_idx: int):
        with SessionMaker() as s:
            barrier.wait()
            return billing.process_forapp_webhook(
                s,
                external_id=None,
                sender="+983000123",
                bank_name="ملت",
                raw_text=f"بانک ملت\nواریز:{amount:,}",
                reported_amount=amount,
                is_deposit_hint=True,
                received_at_raw=None,
                received_at_ms=None,
            )

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(_send_unidentified, (1, 2)))

        statuses = sorted(r["status"] for r in results)
        assert statuses == ["duplicate", "ok"]
        assert all(r["matched"] is False for r in results)
        assert all(r["needs_reconciliation"] is True for r in results)
        assert all(r["reconciliation_reason"] == "missing_transaction_identity" for r in results)
        assert len({r["sms_id"] for r in results}) == 1
        assert settled_notifications == []

        with SessionMaker() as check:
            assert len(check.scalars(select(IncomingPaymentSms)).all()) == 1
            assert check.get(Invoice, inv_id).status == InvoiceStatus.PENDING.value
    finally:
        engine.dispose()


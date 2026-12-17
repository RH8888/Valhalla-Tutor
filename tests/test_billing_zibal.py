import tempfile
import uuid
from datetime import date
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import unquote

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.i18n import to_ascii_digits
from app.models.billing import Invoice, InvoiceStatus, PaymentMethod, PaymentProvider
from app.models.user import User
from app.services.auth_service import create_session
from app.services.billing_service import (
    get_or_create_billing_settings,
    issue_bulk_invoices,
    issue_invoice_for_student,
    resolve_invoice_rials,
    update_billing_settings,
)
from app.services.user_service import create_student


@pytest.fixture
def extra_student(db_session: Session) -> User:
    return create_student(
        db=db_session,
        username="zibal_student2",
        full_name="دانش‌آموز دوم زیبال",
        password="StudentPass#123",
    )


def _install_mock_zibal_httpx(monkeypatch, handler):
    """Replace httpx.AsyncClient in zibal_service with a deterministic async mock."""
    captured: List[Dict[str, Any]] = []

    class MockResponse:
        def __init__(self, status_code: int, data: Any):
            self.status_code = status_code
            self._data = data

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise httpx.HTTPStatusError(
                    f"HTTP {self.status_code}",
                    request=httpx.Request("POST", "https://gateway.zibal.ir"),
                    response=httpx.Response(self.status_code),
                )

        def json(self) -> Any:
            return self._data

    class MockAsyncClient:
        def __init__(self, *args, **kwargs):
            self.timeout = kwargs.get("timeout")

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url: str, json=None, headers=None):
            captured.append({"url": url, "json": json, "headers": headers, "timeout": self.timeout})
            result = handler(url, json or {})
            if isinstance(result, Exception):
                raise result
            status_code, body = result
            return MockResponse(status_code, body)

    monkeypatch.setattr("app.services.zibal_service.httpx.AsyncClient", MockAsyncClient)
    return captured


def test_zibal_alembic_upgrade_downgrade_head_roundtrip():
    """Verify Zibal migration m4b5c6d7e8f9 upgrades cleanly and downgrades reversibly."""
    from sqlalchemy import create_engine, inspect

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "alembic_zibal_verify.db"
        engine = create_engine(f"sqlite:///{db_path}")
        try:
            cfg = Config("alembic.ini")
            cfg.attributes["connection"] = engine
            command.upgrade(cfg, "head")

            insp = inspect(engine)
            bs_cols = {c["name"] for c in insp.get_columns("billing_settings")}
            inv_cols = {c["name"] for c in insp.get_columns("invoices")}
            assert {"payment_provider", "zibal_merchant"}.issubset(bs_cols)
            assert {"zibal_track_id", "zibal_ref_number", "zibal_card_number"}.issubset(inv_cols)

            command.downgrade(cfg, "l3a4b5c6d7e8")
            insp_down = inspect(engine)
            assert "zibal_merchant" not in {c["name"] for c in insp_down.get_columns("billing_settings")}
            assert "zibal_track_id" not in {c["name"] for c in insp_down.get_columns("invoices")}

            command.upgrade(cfg, "head")
        finally:
            engine.dispose()


def test_tutor_switches_payment_provider_without_losing_forapp_credentials(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    tutor_session,
):
    tutor_token, tutor_rec = tutor_session
    client.cookies.set(SESSION_COOKIE_NAME, tutor_token)

    # Save ForApp credentials first
    r1 = client.post(
        "/tutor/billing/settings",
        data={
            "csrf_token": tutor_rec.csrf_token,
            "default_tuition_amount": "550000",
            "default_due_days": "10",
            "payment_provider": "forapp",
            "card_number": "6037-9912-3456-7890",
            "card_holder_name": "کیان رضایی",
            "sms_amount_in_rials": "1",
        },
        follow_redirects=False,
    )
    assert r1.status_code == 303

    settings = get_or_create_billing_settings(db_session)
    saved_secret = settings.webhook_secret
    assert settings.payment_provider == PaymentProvider.FORAPP.value
    assert settings.card_number == "6037991234567890"
    assert settings.card_holder_name == "کیان رضایی"

    # Switch to Zibal WITHOUT re-sending card_number/card_holder_name
    r2 = client.post(
        "/tutor/billing/settings",
        data={
            "csrf_token": tutor_rec.csrf_token,
            "default_tuition_amount": "600000",
            "default_due_days": "14",
            "payment_provider": "zibal",
            "zibal_merchant": "zibal",
        },
        follow_redirects=False,
    )
    assert r2.status_code == 303
    db_session.expire_all()
    settings = get_or_create_billing_settings(db_session)
    assert settings.payment_provider == PaymentProvider.ZIBAL.value
    assert settings.zibal_merchant == "zibal"
    assert settings.card_number == "6037991234567890"
    assert settings.card_holder_name == "کیان رضایی"
    assert settings.webhook_secret == saved_secret

    # Switch to none (disabled/manual) WITHOUT clearing Zibal merchant or ForApp card
    r3 = client.post(
        "/tutor/billing/settings",
        data={
            "csrf_token": tutor_rec.csrf_token,
            "default_tuition_amount": "600000",
            "default_due_days": "14",
            "payment_provider": "none",
        },
        follow_redirects=False,
    )
    assert r3.status_code == 303
    db_session.expire_all()
    settings = get_or_create_billing_settings(db_session)
    assert settings.payment_provider == PaymentProvider.NONE.value
    assert settings.zibal_merchant == "zibal"
    assert settings.card_number == "6037991234567890"
    assert settings.webhook_secret == saved_secret


def test_invoice_offset_rule_by_payment_provider(
    db_session: Session,
    student_user: User,
    extra_student: User,
):
    # 1. Under Zibal, bulk issuance gives unique_offset == 0 and round payable_amount == base_amount
    update_billing_settings(
        db_session,
        default_tuition_amount=750000,
        default_due_days=14,
        payment_provider=PaymentProvider.ZIBAL.value,
        zibal_merchant="zibal",
    )
    zibal_bulk = issue_bulk_invoices(
        db_session,
        title="شهریه زیبال",
        start_date=date(2026, 12, 1),
    )
    zibal_invs = zibal_bulk["issued"]
    assert len(zibal_invs) >= 2
    for inv in zibal_invs:
        assert inv.unique_offset == 0
        assert inv.payable_amount == 750000
        assert resolve_invoice_rials(inv) == 7_500_000

    # 2. Under None (manual), unique_offset == 0 and payable_amount == base_amount
    update_billing_settings(
        db_session,
        default_tuition_amount=800000,
        default_due_days=14,
        payment_provider=PaymentProvider.NONE.value,
    )
    manual_inv = issue_invoice_for_student(
        db_session,
        student_id=student_user.id,
        title="شهریه دستی",
        start_date=date(2026, 12, 1),
    )
    assert manual_inv.unique_offset == 0
    assert manual_inv.payable_amount == 800000
    assert resolve_invoice_rials(manual_inv) == 8_000_000

    # 3. Under ForApp, non-round 3-digit unique_offset (101..999) in Rials is allocated
    update_billing_settings(
        db_session,
        default_tuition_amount=900000,
        default_due_days=14,
        payment_provider=PaymentProvider.FORAPP.value,
    )
    forapp_inv = issue_invoice_for_student(
        db_session,
        student_id=extra_student.id,
        title="شهریه فوراپ",
        start_date=date(2026, 12, 1),
    )
    assert 101 <= forapp_inv.unique_offset <= 999
    assert forapp_inv.unique_offset % 10 != 0
    assert forapp_inv.payable_amount == (900000 * 10) + forapp_inv.unique_offset


def test_zibal_request_and_verify_callback_full_lifecycle(
    client: TestClient,
    db_session: Session,
    student_user: User,
    extra_student: User,
    student_session,
    monkeypatch,
):
    student_token, student_rec = student_session
    update_billing_settings(
        db_session,
        default_tuition_amount=500000,
        default_due_days=14,
        payment_provider=PaymentProvider.ZIBAL.value,
        zibal_merchant="zibal",
    )
    inv = issue_invoice_for_student(
        db_session,
        student_id=student_user.id,
        title="شهریه آذر زیبال",
        base_amount=500000,
    )
    other_inv = issue_invoice_for_student(
        db_session,
        student_id=extra_student.id,
        title="شهریه دانش‌آموز دیگر",
        base_amount=500000,
    )

    ws_events: List[Any] = []
    monkeypatch.setattr(
        "app.services.billing_service.emit_tuition_paid_ws_event",
        lambda i: ws_events.append(i.id),
    )

    mock_track_id = 15966442233311
    captured = _install_mock_zibal_httpx(
        monkeypatch,
        lambda url, body: (
            (200, {"trackId": mock_track_id, "result": 100, "message": "success"})
            if url.endswith("/v1/request")
            else (
                200,
                {
                    "paidAt": "2026-12-03T15:10:00",
                    "amount": 5_000_000,
                    "result": 100,
                    "status": 1,
                    "refNumber": 987654321,
                    "description": "شهریه آذر زیبال",
                    "cardNumber": "62741****44",
                    "orderId": str(inv.id),
                    "message": "success",
                },
            )
        ),
    )

    client.cookies.set(SESSION_COOKIE_NAME, student_token)

    # Other student's invoice cannot be paid by student_user
    unowned_resp = client.post(
        f"/student/billing/invoices/{other_inv.id}/pay/zibal",
        data={"csrf_token": student_rec.csrf_token},
        follow_redirects=False,
    )
    assert unowned_resp.status_code == 303
    assert "err=" in unowned_resp.headers["location"]
    assert len(captured) == 0

    # Student initiates Zibal payment for their own invoice (behind X-Forwarded-Proto/Host proxy)
    pay_resp = client.post(
        f"/student/billing/invoices/{inv.id}/pay/zibal",
        data={"csrf_token": student_rec.csrf_token},
        headers={
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "tutor.example.ir",
        },
        follow_redirects=False,
    )
    assert pay_resp.status_code == 303
    assert pay_resp.headers["location"] == f"https://gateway.zibal.ir/start/{mock_track_id}"
    assert len(captured) == 1
    req_call = captured[0]
    assert req_call["url"] == "https://gateway.zibal.ir/v1/request"
    assert req_call["timeout"] == 15.0
    assert req_call["json"]["merchant"] == "zibal"
    assert req_call["json"]["amount"] == 5_000_000  # payable_amount * 10 (Rials)
    assert req_call["json"]["callbackUrl"] == "https://tutor.example.ir/student/billing/zibal/callback"
    assert req_call["json"]["orderId"] == str(inv.id)

    db_session.expire_all()
    assert db_session.get(Invoice, inv.id).zibal_track_id == mock_track_id

    # Cancelled payment callback keeps invoice open
    cancel_cb = client.get(
        f"/student/billing/zibal/callback?trackId={mock_track_id}&success=0&status=3&orderId={inv.id}",
        follow_redirects=False,
    )
    assert cancel_cb.status_code == 303
    assert "err=" in cancel_cb.headers["location"]
    db_session.expire_all()
    assert db_session.get(Invoice, inv.id).status == InvoiceStatus.PENDING.value
    assert len(captured) == 1  # verify was NOT called

    # Successful GET callback verifies server-side and settles invoice
    ok_cb = client.get(
        f"/student/billing/zibal/callback?trackId={mock_track_id}&success=1&status=2&orderId={inv.id}",
        follow_redirects=False,
    )
    assert ok_cb.status_code == 303
    loc = unquote(ok_cb.headers["location"])
    assert "987654321" in loc
    assert len(captured) == 2
    assert captured[1]["url"] == "https://gateway.zibal.ir/v1/verify"
    assert captured[1]["json"] == {"merchant": "zibal", "trackId": mock_track_id}

    db_session.expire_all()
    paid_inv = db_session.get(Invoice, inv.id)
    assert paid_inv.status == InvoiceStatus.PAID.value
    assert paid_inv.payment_method == PaymentMethod.ZIBAL.value
    assert paid_inv.zibal_ref_number == "987654321"
    assert paid_inv.zibal_card_number == "62741****44"
    assert paid_inv.paid_at is not None
    assert ws_events == [inv.id]

    # Duplicate callback (even via CSRF-less POST) is idempotent and does not re-verify or duplicate WS
    dup_cb = client.post(
        "/student/billing/zibal/callback",
        data={"trackId": str(mock_track_id), "success": "1", "status": "1", "orderId": str(inv.id)},
        follow_redirects=False,
    )
    assert dup_cb.status_code == 303
    assert "987654321" in unquote(dup_cb.headers["location"])
    assert len(captured) == 2
    assert ws_events == [inv.id]

    # A callback may be sent by the gateway or another browser. Neither can
    # read the owner's receipt, nor distinguish this track from an unknown one.
    other_token, _ = create_session(db_session, extra_student)
    for token in (other_token, None):
        client.cookies.clear()
        if token:
            client.cookies.set(SESSION_COOKIE_NAME, token)
        assert client.get(
            f"/student/billing/zibal/callback?trackId={mock_track_id}",
            follow_redirects=False,
        ).headers["location"] == "/student/billing"
        assert client.get(
            "/student/billing/zibal/callback?trackId=1",
            follow_redirects=False,
        ).headers["location"] == "/student/billing"
    assert len(captured) == 2
    assert ws_events == [inv.id]


def test_zibal_verify_amount_mismatch_already_verified_and_network_error(
    client: TestClient,
    db_session: Session,
    student_user: User,
    extra_student: User,
    student_session,
    monkeypatch,
):
    student_token, student_rec = student_session
    update_billing_settings(
        db_session,
        default_tuition_amount=400000,
        default_due_days=14,
        payment_provider=PaymentProvider.ZIBAL.value,
        zibal_merchant="zibal",
    )
    inv_mismatch = issue_invoice_for_student(
        db_session,
        student_id=student_user.id,
        title="تست مغایرت مبلغ",
        base_amount=400000,
    )
    inv_mismatch.zibal_track_id = 777111
    inv_201 = issue_invoice_for_student(
        db_session,
        student_id=extra_student.id,
        title="تست کد 201",
        base_amount=300000,
    )
    inv_201.zibal_track_id = 888222
    db_session.commit()

    # 1. Verify returns tampered/smaller amount (1000 Rials != 4,000,000 Rials) -> rejected
    _install_mock_zibal_httpx(
        monkeypatch,
        lambda url, body: (
            200,
            {"result": 100, "status": 1, "amount": 1000, "refNumber": 1111, "orderId": str(inv_mismatch.id)},
        ),
    )
    client.cookies.set(SESSION_COOKIE_NAME, student_token)
    mismatch_resp = client.post(
        "/student/billing/zibal/callback",
        json={"trackId": 777111, "success": "1", "orderId": str(inv_mismatch.id)},
        follow_redirects=False,
    )
    assert mismatch_resp.status_code == 303
    assert "err=" in mismatch_resp.headers["location"]
    db_session.expire_all()
    assert db_session.get(Invoice, inv_mismatch.id).status == InvoiceStatus.PENDING.value

    # 2. Verify returns result=201 (already verified on Zibal side) with exact Rials -> accepted idempotently
    _install_mock_zibal_httpx(
        monkeypatch,
        lambda url, body: (
            200,
            {"result": 201, "status": 1, "amount": 3_000_000, "refNumber": 445566, "orderId": str(inv_201.id)},
        ),
    )
    client.cookies.clear()
    cb_201 = client.get(
        f"/student/billing/zibal/callback?trackId=888222&success=1&orderId={inv_201.id}",
        follow_redirects=False,
    )
    assert cb_201.status_code == 303
    assert cb_201.headers["location"] == "/student/billing"
    db_session.expire_all()
    assert db_session.get(Invoice, inv_201.id).status == InvoiceStatus.PAID.value
    assert db_session.get(Invoice, inv_201.id).zibal_ref_number == "445566"

    # 3. Network timeout on /v1/request gracefully redirects back with error (never 500)
    _install_mock_zibal_httpx(
        monkeypatch,
        lambda url, body: httpx.ReadTimeout("timeout"),
    )
    client.cookies.set(SESSION_COOKIE_NAME, student_token)
    timeout_resp = client.post(
        f"/student/billing/invoices/{inv_mismatch.id}/pay/zibal",
        data={"csrf_token": student_rec.csrf_token},
        follow_redirects=False,
    )
    assert timeout_resp.status_code == 303
    assert "err=" in timeout_resp.headers["location"]


def test_student_billing_renders_distinct_ui_for_zibal_forapp_and_none(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    student_user: User,
    tutor_session,
    student_session,
):
    tutor_token, _ = tutor_session
    student_token, _ = student_session

    # Seed an invoice under Zibal first
    update_billing_settings(
        db_session,
        default_tuition_amount=500000,
        default_due_days=14,
        card_number="6037-9912-3456-7890",
        card_holder_name="کیان",
        payment_provider=PaymentProvider.ZIBAL.value,
        zibal_merchant="zibal",
    )
    inv = issue_invoice_for_student(
        db_session,
        student_id=student_user.id,
        title="شهریه نمایش سه‌گانه",
        base_amount=500000,
    )

    client.cookies.set(SESSION_COOKIE_NAME, student_token)

    # 1. Zibal mode
    r_zibal = client.get("/student/billing")
    assert r_zibal.status_code == 200
    assert "پرداخت آنلاین از طریق درگاه زیبال" in r_zibal.text
    assert f"/student/billing/invoices/{inv.id}/pay/zibal" in r_zibal.text
    assert "شماره کارت مقصد جهت واریز" not in r_zibal.text

    # 2. ForApp mode
    update_billing_settings(
        db_session,
        default_tuition_amount=500000,
        default_due_days=14,
        card_number="6037-9912-3456-7890",
        card_holder_name="کیان",
        payment_provider=PaymentProvider.FORAPP.value,
    )
    r_forapp = client.get("/student/billing")
    assert r_forapp.status_code == 200
    assert "شماره کارت مقصد جهت واریز" in r_forapp.text
    assert "پرداخت آنلاین از طریق درگاه زیبال" not in r_forapp.text

    # 3. None (manual) mode
    update_billing_settings(
        db_session,
        default_tuition_amount=500000,
        default_due_days=14,
        payment_provider=PaymentProvider.NONE.value,
    )
    r_none = client.get("/student/billing")
    assert r_none.status_code == 200
    assert "پرداخت آنلاین در حال حاضر غیرفعال است" in r_none.text
    assert "پرداخت آنلاین از طریق درگاه زیبال" not in r_none.text
    assert "شماره کارت مقصد جهت واریز" not in r_none.text

    # 4. Paid Zibal receipt renders tracking number in student & tutor UI
    from app.core.timezone import now_utc

    inv.status = InvoiceStatus.PAID.value
    inv.payment_method = PaymentMethod.ZIBAL.value
    inv.paid_at = now_utc()
    inv.zibal_ref_number = "55443322"
    db_session.commit()

    r_receipt = client.get("/student/billing")
    assert r_receipt.status_code == 200
    assert "درگاه زیبال" in r_receipt.text
    assert "55443322" in to_ascii_digits(r_receipt.text)

    client.cookies.set(SESSION_COOKIE_NAME, tutor_token)
    r_tutor = client.get("/tutor/billing?tab=invoices")
    assert r_tutor.status_code == 200
    assert "درگاه زیبال" in r_tutor.text
    assert "55443322" in to_ascii_digits(r_tutor.text)

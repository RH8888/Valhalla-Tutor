import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import SESSION_COOKIE_NAME
from app.models.base import Base
from app.models.billing import IncomingPaymentSms, Invoice, InvoiceStatus, PaymentMethod, ZibalPaymentAttempt
from app.routers import student_billing
from app.services import billing_service as billing
from app.services.auth_service import create_session
from app.services.user_service import create_student


@pytest.fixture
def postgres_database():
    url = os.environ.get("BILLING_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set BILLING_TEST_POSTGRES_URL to a disposable local PostgreSQL server")
    url = make_url(url).set(drivername="postgresql+psycopg2")
    if url.host not in ("localhost", "127.0.0.1", "::1") or url.database != "postgres":
        pytest.fail("Use the postgres database on a disposable loopback PostgreSQL server")
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    name = f"valhalla_billing_test_{uuid4().hex}"
    with admin.connect() as conn:
        conn.exec_driver_sql(f"CREATE DATABASE {name}")
    engine = create_engine(url.set(database=name), connect_args={"options": "-c statement_timeout=10000"})
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.exec_driver_sql(f"DROP DATABASE {name} WITH (FORCE)")
        admin.dispose()


@pytest.fixture
def postgres(postgres_database):
    Base.metadata.create_all(postgres_database)
    return postgres_database


@pytest.fixture
def notifications(monkeypatch):
    ws, telegram = [], []
    monkeypatch.setattr(billing, "emit_tuition_paid_ws_event", lambda inv: ws.append(inv.id))
    monkeypatch.setattr("app.services.telegram_service.notify_invoice_paid", lambda db, inv: telegram.append(inv.id))
    return ws, telegram


def issue_invoice(db, *, provider="forapp"):
    student = create_student(
        db, username=f"billing_{uuid4().hex}", full_name="Synthetic Student", password="SyntheticPass#123",
    )
    billing.update_billing_settings(
        db, default_tuition_amount=500000, default_due_days=14, payment_provider=provider,
        zibal_merchant="zibal" if provider == "zibal" else None,
    )
    return billing.issue_invoice_for_student(db, student_id=student.id)


def add_sms(db):
    sms = IncomingPaymentSms(raw_text="Synthetic deposit", transaction_type="deposit", idempotency_hash=uuid4().hex)
    db.add(sms)
    db.commit()
    return sms


def race(engine, *operations, invoice_ids=(), sms_ids=()):
    barrier = Barrier(len(operations), timeout=10)

    def run(operation):
        with Session(engine) as db:
            # Keep both identity maps populated with the same pre-transition state.
            preloaded = [db.get(Invoice, invoice_id) for invoice_id in invoice_ids]
            preloaded += [db.get(IncomingPaymentSms, sms_id) for sms_id in sms_ids]
            assert all(preloaded)
            barrier.wait()
            try:
                operation(db)
            except billing.BillingValidationError:
                # Committing after a rejected operation must not leave a partial SMS link.
                db.commit()
                return False
            return True

    with ThreadPoolExecutor(max_workers=len(operations)) as pool:
        return list(pool.map(run, operations))


def test_tutor_settlement_and_cancel_have_one_winner(postgres, notifications):
    with Session(postgres) as db:
        invoice_id = issue_invoice(db).id

    paid, cancelled = race(
        postgres,
        lambda db: billing.mark_invoice_paid_manual(db, invoice_id, notes="Tutor settlement"),
        lambda db: billing.cancel_invoice(db, invoice_id),
        invoice_ids=(invoice_id,),
    )
    assert paid != cancelled
    with Session(postgres) as db:
        invoice = db.get(Invoice, invoice_id)
        if paid:
            assert invoice.status == "paid"
            assert invoice.payment_method == "manual_tutor"
            assert invoice.notes == "Tutor settlement"
            assert invoice.paid_at is not None
        else:
            assert invoice.status == "cancelled"
            assert invoice.paid_at is None and invoice.payment_method is None and invoice.notes is None
            assert billing.cancel_invoice(db, invoice_id).status == "cancelled"
    assert notifications == (([invoice_id], [invoice_id]) if paid else ([], []))


@pytest.mark.parametrize("shared_sms", [True, False])
def test_manual_sms_link_claims_each_invoice_and_sms_once(postgres, notifications, shared_sms):
    with Session(postgres) as db:
        first_invoice = issue_invoice(db).id
        second_invoice = issue_invoice(db).id if shared_sms else first_invoice
        first_sms = add_sms(db).id
        second_sms = first_sms if shared_sms else add_sms(db).id
    args = [(first_sms, first_invoice), (second_sms, second_invoice)]

    linked = race(
        postgres,
        *(lambda db, sms=sms, inv=inv: billing.link_sms_to_invoice(db, sms_id=sms, invoice_id=inv)
          for sms, inv in args),
        invoice_ids={first_invoice, second_invoice},
        sms_ids={first_sms, second_sms},
    )
    assert sum(linked) == 1
    winner_sms, winner_invoice = args[linked.index(True)]
    with Session(postgres) as db:
        assert db.get(Invoice, winner_invoice).matched_sms_id == winner_sms
        assert db.get(Invoice, winner_invoice).payment_method == "sms_auto"
        assert db.get(IncomingPaymentSms, winner_sms).matched_invoice_id == winner_invoice
        assert db.scalars(select(Invoice.id).where(Invoice.status == "paid")).all() == [winner_invoice]
        nonwinning_sms = set((first_sms, second_sms)) - {winner_sms}
        assert all(db.get(IncomingPaymentSms, sms).matched_invoice_id is None for sms in nonwinning_sms)
    assert notifications == ([winner_invoice], [winner_invoice])


def test_concurrent_forapp_webhooks_match_once_and_preserve_unmatched_sms(postgres, notifications):
    with Session(postgres) as db:
        invoice = issue_invoice(db)
        invoice_id, amount = invoice.id, invoice.payable_amount
        invoice.due_date = billing.today_local() - timedelta(days=1)
        db.commit()
    barrier = Barrier(3, timeout=10)

    def receive(external_id):
        with Session(postgres) as db:
            barrier.wait()
            return billing.process_forapp_webhook(
                db, external_id=external_id, sender="SyntheticBank", bank_name=None,
                raw_text=f"واریز:{amount:,}", reported_amount=amount, is_deposit_hint=True,
            )

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(receive, ("deposit-a", "deposit-a", "deposit-b")))
    assert sum(result["status"] == "duplicate" for result in results) == 1
    with Session(postgres) as db:
        invoice = db.get(Invoice, invoice_id)
        rows = db.scalars(select(IncomingPaymentSms)).all()
        assert len(rows) == 2
        assert [row.id for row in rows if row.matched_invoice_id] == [invoice.matched_sms_id]
        assert invoice.payment_method == "sms_auto"
    assert notifications == ([invoice_id], [invoice_id])


def test_forapp_failure_during_settlement_leaves_sms_retryable(postgres, notifications, monkeypatch):
    with Session(postgres) as db:
        invoice = issue_invoice(db)
        invoice.due_date = billing.today_local() - timedelta(days=1)
        invoice_id, amount = invoice.id, invoice.payable_amount
        db.commit()

    def fail_settlement(*args, **kwargs):
        raise RuntimeError("Synthetic failure after inserting SMS")

    payload = {
        "external_id": "retryable-deposit", "sender": "SyntheticBank", "bank_name": None,
        "raw_text": f"واریز:{amount:,}", "reported_amount": amount, "is_deposit_hint": True,
    }
    with monkeypatch.context() as patch:
        patch.setattr(billing, "transition_open_invoice", fail_settlement)
        with pytest.raises(RuntimeError, match="Synthetic failure"), Session(postgres) as db:
            billing.process_forapp_webhook(db, **payload)
    with Session(postgres) as db:
        assert db.scalars(select(IncomingPaymentSms)).all() == []
        assert db.get(Invoice, invoice_id).status == "pending"
        assert billing.process_forapp_webhook(db, **payload)["matched"] is True
    assert notifications == ([invoice_id], [invoice_id])


@pytest.fixture
def payment_app(postgres):
    app = FastAPI()
    app.include_router(student_billing.router)
    app.include_router(student_billing.callback_router)

    def database():
        with Session(postgres) as db:
            yield db

    app.dependency_overrides[get_db] = database
    return app


def callback(app, track, invoice_id):
    with TestClient(app) as client:
        response = client.get(
            "/student/billing/zibal/callback",
            params={"trackId": track, "success": 1, "orderId": str(invoice_id)},
            follow_redirects=False,
        )
    assert response.status_code == 303
    return response


def verified(invoice_id, amount, ref="synthetic-ref"):
    return {"result": 100, "status": 1, "orderId": str(invoice_id), "amount": amount, "refNumber": ref}


def test_concurrent_zibal_callbacks_settle_once(postgres, payment_app, notifications, monkeypatch):
    track = 501
    with Session(postgres) as db:
        invoice = issue_invoice(db, provider="zibal")
        invoice.zibal_track_id = track
        invoice_id, amount = invoice.id, billing.resolve_invoice_rials(invoice)
        db.add(ZibalPaymentAttempt(track_id=track, invoice_id=invoice_id))
        db.commit()
    barrier = Barrier(2, timeout=10)
    calls = []

    async def verify(**kwargs):
        calls.append(kwargs["track_id"])
        barrier.wait()
        return verified(invoice_id, amount)

    monkeypatch.setattr(student_billing, "verify_zibal_payment", verify)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(callback, payment_app, track, invoice_id) for _ in range(2)]
        for future in futures:
            future.result(timeout=15)
    callback(payment_app, track, invoice_id)
    assert calls == [track, track]
    with Session(postgres) as db:
        assert db.get(Invoice, invoice_id).zibal_ref_number == "synthetic-ref"
        assert db.get(ZibalPaymentAttempt, track).outcome == "settled"
    assert notifications == ([invoice_id], [invoice_id])


@pytest.mark.parametrize("winner", ["cancel", "manual", "forapp"])
def test_zibal_verification_losing_to_another_transition_is_recorded(
    postgres, payment_app, notifications, monkeypatch, winner,
):
    track = 502
    with Session(postgres) as db:
        invoice = issue_invoice(db, provider="forapp" if winner == "forapp" else "zibal")
        if winner == "forapp":
            billing.update_billing_settings(
                db, default_tuition_amount=500000, default_due_days=14, payment_provider="zibal",
                zibal_merchant="zibal",
            )
        invoice.zibal_track_id = track
        invoice_id, amount = invoice.id, billing.resolve_invoice_rials(invoice)
        db.commit()

    verifying, finish = Event(), Event()
    calls = []

    async def verify(**kwargs):
        calls.append(kwargs["track_id"])
        verifying.set()
        assert finish.wait(10)
        return verified(invoice_id, amount)

    monkeypatch.setattr(student_billing, "verify_zibal_payment", verify)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(callback, payment_app, track, invoice_id)
        try:
            assert verifying.wait(10)
            with Session(postgres) as db:
                if winner == "cancel":
                    billing.cancel_invoice(db, invoice_id)
                elif winner == "manual":
                    billing.mark_invoice_paid_manual(db, invoice_id)
                else:
                    assert billing.process_forapp_webhook(
                        db, external_id="winning-forapp", sender="SyntheticBank", bank_name=None,
                        raw_text=f"واریز:{amount:,}", reported_amount=amount, is_deposit_hint=True,
                    )["matched"]
        finally:
            finish.set()
        result.result(timeout=15)
    callback(payment_app, track, invoice_id)

    with Session(postgres) as db:
        invoice = db.get(Invoice, invoice_id)
        attempt = db.get(ZibalPaymentAttempt, track)
        assert invoice.zibal_ref_number is None
        assert attempt.outcome == "conflict"
        assert attempt.amount_rials == amount and attempt.ref_number == "synthetic-ref"
        assert [row.track_id for row in billing.get_tutor_billing_workspace(db)["zibal_conflicts"]] == [track]
        cancelled = winner == "cancel"
        assert invoice.status == (InvoiceStatus.CANCELLED.value if cancelled else InvoiceStatus.PAID.value)
        assert invoice.payment_method == {
            "cancel": None, "manual": PaymentMethod.MANUAL_TUTOR.value, "forapp": PaymentMethod.SMS_AUTO.value,
        }[winner]
    assert calls == [track]
    assert notifications == (([], []) if cancelled else ([invoice_id], [invoice_id]))


def test_retry_keeps_old_zibal_link_and_preserves_winning_receipt(
    postgres, payment_app, notifications, monkeypatch,
):
    with Session(postgres) as db:
        invoice = issue_invoice(db, provider="zibal")
        invoice_id, amount = invoice.id, billing.resolve_invoice_rials(invoice)
        token, session = create_session(db, invoice.student)
        csrf = session.csrf_token
    tracks = iter((600, 601))

    async def request_payment(**kwargs):
        track = next(tracks)
        return track, f"https://gateway.zibal.ir/start/{track}"

    async def verify(*, track_id, **kwargs):
        return verified(invoice_id, amount, ref=f"synthetic-{track_id}")

    monkeypatch.setattr(student_billing, "request_zibal_payment", request_payment)
    monkeypatch.setattr(student_billing, "verify_zibal_payment", verify)
    with TestClient(payment_app, base_url="https://billing.example.test") as client:
        client.cookies.set(SESSION_COOKIE_NAME, token)
        for track in (600, 601):
            response = client.post(
                f"/student/billing/invoices/{invoice_id}/pay/zibal",
                data={"csrf_token": csrf}, follow_redirects=False,
            )
            assert response.headers["location"] == f"https://gateway.zibal.ir/start/{track}"

    callback(payment_app, 600, invoice_id)
    callback(payment_app, 601, invoice_id)
    with Session(postgres) as db:
        invoice = db.get(Invoice, invoice_id)
        assert invoice.zibal_track_id == 600
        assert invoice.zibal_ref_number == "synthetic-600"
        assert db.get(ZibalPaymentAttempt, 600).outcome == "settled"
        conflict = db.get(ZibalPaymentAttempt, 601)
        assert conflict.outcome == "conflict" and conflict.ref_number == "synthetic-601"
    assert notifications == ([invoice_id], [invoice_id])


def test_postgres_migration_preserves_existing_zibal_receipts(postgres_database):
    cfg = Config("alembic.ini")
    cfg.attributes["connection"] = postgres_database
    command.upgrade(cfg, "w5e6f7a8b9c0")
    with Session(postgres_database) as db:
        settled = issue_invoice(db, provider="zibal")
        pending = issue_invoice(db, provider="zibal")
        settled.zibal_track_id = 700
        settled.status = "paid"
        settled.payment_method = "zibal"
        settled.zibal_ref_number = "legacy-receipt"
        pending.zibal_track_id = 701
        settled_id, pending_id = settled.id, pending.id
        db.commit()
    command.upgrade(cfg, "head")
    with Session(postgres_database) as db:
        settled = db.get(ZibalPaymentAttempt, 700)
        pending = db.get(ZibalPaymentAttempt, 701)
        assert (settled.invoice_id, settled.outcome, settled.ref_number) == (settled_id, "settled", "legacy-receipt")
        assert pending.invoice_id == pending_id and pending.outcome is None


def test_delayed_and_concurrent_unidentified_forapp_sms_never_double_settles(
    postgres, notifications, monkeypatch,
):
    from datetime import datetime, timezone

    with Session(postgres) as db:
        inv_a = issue_invoice(db, provider="forapp")
        inv_a_id, amount, base_amt, offset = (
            inv_a.id, inv_a.payable_amount, inv_a.base_amount, inv_a.unique_offset,
        )
        stu_b = create_student(
            db, username=f"billing_b_{uuid4().hex}", full_name="Second Student", password="SyntheticPass#123",
        )

    current_time = [datetime(2026, 12, 10, 8, 0, 0, tzinfo=timezone.utc)]
    monkeypatch.setattr(billing, "now_utc", lambda: current_time[0])

    barrier = Barrier(2, timeout=10)

    def send_unidentified(_idx):
        with Session(postgres) as db:
            barrier.wait()
            return billing.process_forapp_webhook(
                db,
                external_id=None,
                sender="SyntheticBank",
                bank_name=None,
                raw_text=f"واریز:{amount:,}",
                reported_amount=amount,
                is_deposit_hint=True,
                received_at_raw=None,
                received_at_ms=None,
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(send_unidentified, (1, 2)))

    assert sorted(r["status"] for r in results) == ["duplicate", "ok"]
    assert all(r["matched"] is False and r["reconciliation_reason"] == "missing_transaction_identity" for r in results)
    sms_id = results[0]["sms_id"]

    with Session(postgres) as db:
        billing.link_sms_to_invoice(db, sms_id=billing.uuid.UUID(sms_id), invoice_id=inv_a_id)
        inv_b = Invoice(
            student_id=stu_b.id,
            title="Reused Amount Invoice",
            base_amount=base_amt,
            unique_offset=offset,
            payable_amount=amount,
            start_date=billing.today_local(),
            due_date=billing.today_local() + timedelta(days=14),
            status=InvoiceStatus.PENDING.value,
        )
        db.add(inv_b)
        db.commit()
        inv_b_id = inv_b.id

    current_time[0] += timedelta(hours=4)
    with Session(postgres) as db:
        delayed = billing.process_forapp_webhook(
            db,
            external_id=None,
            sender="SyntheticBank",
            bank_name=None,
            raw_text=f"واریز:{amount:,}",
            reported_amount=amount,
            is_deposit_hint=True,
            received_at_raw=None,
            received_at_ms=None,
        )
        assert delayed["status"] == "duplicate"
        assert delayed["matched_invoice_id"] == str(inv_a_id)
        assert db.get(Invoice, inv_b_id).status == InvoiceStatus.PENDING.value
    assert notifications == ([inv_a_id], [inv_a_id])

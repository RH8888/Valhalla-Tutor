import inspect
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from markupsafe import Markup
from sqlalchemy import create_engine, inspect as sa_inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool, StaticPool

from app.core.database import _build_engine_kwargs, get_db
from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.security import is_safe_redirect_url, resolve_safe_prefixed_redirect
from app.core.storage import build_safe_attachment_response
from app.core.templates import format_chat_time
from app.models.billing import Invoice, InvoiceStatus, PaymentProvider
from app.models.telegram import TelegramNotificationLog
from app.models.user import User
from app.routers.ws import websocket_messages
from app.services.billing_service import (
    get_or_create_billing_settings,
    issue_invoice_for_student,
    process_forapp_webhook,
    resolve_safe_public_origin,
    update_billing_settings,
)
from app.services.telegram_service import _persist_notification_log
from app.services.two_factor_service import get_two_factor_context, start_two_factor_setup
from app.services.user_service import create_student
from app.services.zibal_service import ZIBAL_MAX_AMOUNT_RIALS, ZibalGatewayError, request_zibal_payment


# ---------------------------------------------------------------------------
# Batch 1: Pool limits, WebSockets, External I/O DB Release, Ops Scripts
# ---------------------------------------------------------------------------


def test_build_engine_kwargs_enforces_aiven_limits_and_sqlite_pools():
    pg_kwargs = _build_engine_kwargs("postgresql+psycopg2://u:p@host:5432/db")
    assert pg_kwargs["pool_pre_ping"] is True
    assert pg_kwargs["pool_size"] == 3
    assert pg_kwargs["max_overflow"] == 2
    assert pg_kwargs["pool_timeout"] == 15
    assert pg_kwargs["pool_recycle"] == 1800

    mem_kwargs = _build_engine_kwargs("sqlite:///:memory:")
    assert mem_kwargs["poolclass"] is StaticPool
    assert mem_kwargs["connect_args"] == {"check_same_thread": False}

    file_kwargs = _build_engine_kwargs("sqlite:///tmp/test_file.db")
    assert file_kwargs["poolclass"] is NullPool
    assert file_kwargs["connect_args"] == {"check_same_thread": False}


def test_websocket_messages_uses_short_lived_sessions_not_depends_get_db(
    client: TestClient,
    student_session,
):
    sig = inspect.signature(websocket_messages)
    assert "db" not in sig.parameters
    for param in sig.parameters.values():
        default_dep = getattr(param.default, "dependency", None)
        assert default_dep is not get_db

    student_token, _ = student_session
    client.cookies.set(SESSION_COOKIE_NAME, student_token)
    with client.websocket_connect("/ws/messages?visible=1", headers={"Origin": "http://testserver"}) as ws:
        init_msg = ws.receive_json()
        assert init_msg["type"] == "unread_sync"
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}


def test_ops_scripts_hardened_for_tar_exit_1_and_immediate_slot_stop():
    backup_sh = Path("scripts/backup.sh").read_text(encoding="utf-8")
    assert '"$tar_rc" -eq 1' in backup_sh
    assert '"$tar_rc" -ne 0' in backup_sh
    assert 'gzip -t "$STAGING_DIR/uploads.tar.gz"' in backup_sh
    assert 'tar -tzf "$STAGING_DIR/uploads.tar.gz"' in backup_sh

    manage_sh = Path("scripts/manage.sh").read_text(encoding="utf-8")
    assert 'sleep "$DRAIN_SECONDS"' not in manage_sh
    assert 'stop_and_remove_slot "$OLD_SLOT"' in manage_sh
    assert 'stop_and_remove_slot "$CURRENT_SLOT"' in manage_sh
    assert 'stop_and_remove_slot "$other_slot"' in manage_sh


# ---------------------------------------------------------------------------
# Batch 2: Financial Integrity — Zibal IPG & ForApp SMS Webhook
# ---------------------------------------------------------------------------


def test_resolve_safe_public_origin_blocks_host_poisoning(monkeypatch):
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("APP_BASE_URL", raising=False)

    # Untrusted peer cannot spoof X-Forwarded-Host
    untrusted_req = SimpleNamespace(
        client=SimpleNamespace(host="198.51.100.25"),
        headers={
            "x-forwarded-proto": "https",
            "x-forwarded-host": "evil.attacker.com",
            "host": "good.valhalla.ir",
        },
        url=SimpleNamespace(scheme="https", netloc="good.valhalla.ir"),
    )
    assert resolve_safe_public_origin(untrusted_req) == "https://good.valhalla.ir"

    # Poisoned Host / X-Forwarded-Host values with userinfo/path are rejected
    poisoned_req = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={
            "x-forwarded-proto": "javascript",
            "x-forwarded-host": "evil.com@good.ir",
            "host": "good.valhalla.ir/redirect",
        },
        url=SimpleNamespace(scheme="https", netloc="good.valhalla.ir"),
    )
    assert resolve_safe_public_origin(poisoned_req) == "https://good.valhalla.ir"

    # Canonical PUBLIC_BASE_URL overrides all Host headers
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://canonical.valhalla.ir")
    assert resolve_safe_public_origin(untrusted_req) == "https://canonical.valhalla.ir"


@pytest.mark.anyio
async def test_zibal_service_enforces_upper_bound():
    with pytest.raises(ZibalGatewayError) as exc_info:
        await request_zibal_payment(
            merchant="zibal",
            amount_rials=ZIBAL_MAX_AMOUNT_RIALS + 10,
            callback_url="https://valhalla.ir/student/billing/zibal/callback",
            order_id="123",
            description="Over limit",
        )
    assert exc_info.value.result_code == 113


def test_zibal_verify_rejects_non_confirmed_status_and_over_limit_invoice(
    client: TestClient,
    db_session: Session,
    student_user: User,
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

    # Invoice exceeding 4,000,000,000 Rials (i.e., > 400,000,000 Toman) rejected cleanly
    huge_inv = issue_invoice_for_student(
        db_session,
        student_id=student_user.id,
        title="سقف بیش از مجاز",
        base_amount=450_000_000,
    )
    client.cookies.set(SESSION_COOKIE_NAME, student_token)
    over_resp = client.post(
        f"/student/billing/invoices/{huge_inv.id}/pay/zibal",
        data={"csrf_token": student_rec.csrf_token},
        follow_redirects=False,
    )
    assert over_resp.status_code == 303
    assert "err=" in over_resp.headers["location"]

    # Normal invoice where /v1/verify returns result=100 but status=2 (unconfirmed) must NOT settle
    inv = issue_invoice_for_student(
        db_session,
        student_id=student_user.id,
        title="تست وضعیت تاییدنشده",
        base_amount=100000,
    )
    inv.zibal_track_id = 999111222
    db_session.commit()

    class MockResp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {
                "result": 100,
                "status": 2,
                "amount": 1_000_000,
                "orderId": str(inv.id),
                "refNumber": 123456,
            }

    class MockClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, *args, **kwargs):
            return MockResp()

    monkeypatch.setattr("app.services.zibal_service.httpx.AsyncClient", MockClient)
    cb_resp = client.get(
        f"/student/billing/zibal/callback?trackId=999111222&success=1&status=1&orderId={inv.id}",
        follow_redirects=False,
    )
    assert cb_resp.status_code == 303
    assert "err=" in cb_resp.headers["location"]
    db_session.expire_all()
    assert db_session.get(Invoice, inv.id).status == InvoiceStatus.PENDING.value


def test_forapp_webhook_blocks_is_deposit_false_toman_confusion_and_overflow(
    client: TestClient,
    db_session: Session,
    student_user: User,
):
    # 1. Create Zibal invoice (unique_offset == 0, stored in Toman = 500,000)
    update_billing_settings(
        db_session,
        default_tuition_amount=500000,
        default_due_days=14,
        payment_provider=PaymentProvider.ZIBAL.value,
        zibal_merchant="zibal",
    )
    secret = get_or_create_billing_settings(db_session).webhook_secret
    zibal_inv = issue_invoice_for_student(
        db_session,
        student_id=student_user.id,
        title="فاکتور زیبال",
        base_amount=500000,
    )
    assert zibal_inv.unique_offset == 0

    # A ForApp SMS of 500,000 Rials (50,000 Toman) must NEVER settle the 500,000 Toman Zibal invoice
    underpay_resp = client.post(
        "/api/webhooks/forapp-sms",
        json={
            "id": str(uuid.uuid4()),
            "test": False,
            "sender": "+982000",
            "bank": "ملت",
            "body": "بانک ملت\nواریز: 500,000 ریال",
            "amount": 500000,
            "unit": "rial",
            "is_deposit": True,
        },
        headers={"X-API-Key": secret},
    )
    assert underpay_resp.status_code == 200
    assert underpay_resp.json()["matched"] is False
    db_session.expire_all()
    assert db_session.get(Invoice, zibal_inv.id).status == InvoiceStatus.PENDING.value

    # 2. Switch back to ForApp and create a ForApp invoice
    update_billing_settings(
        db_session,
        default_tuition_amount=500000,
        default_due_days=14,
        payment_provider=PaymentProvider.FORAPP.value,
    )
    forapp_inv = issue_invoice_for_student(
        db_session,
        student_id=student_user.id,
        title="فاکتور فوراپ",
        base_amount=300000,
    )

    # is_deposit: False must NEVER auto-settle even if SMS body contains deposit keyword
    false_dep_resp = client.post(
        "/api/webhooks/forapp-sms",
        json={
            "id": str(uuid.uuid4()),
            "test": False,
            "sender": "+982000",
            "bank": "ملت",
            "body": f"واریز: {forapp_inv.payable_amount:,} ریال",
            "amount": forapp_inv.payable_amount,
            "is_deposit": False,
        },
        headers={"X-API-Key": secret},
    )
    assert false_dep_resp.status_code == 200
    assert false_dep_resp.json()["matched"] is False

    # Negative amount must NEVER settle
    neg_resp = client.post(
        "/api/webhooks/forapp-sms",
        json={
            "id": str(uuid.uuid4()),
            "test": False,
            "sender": "+982000",
            "body": f"واریز: {forapp_inv.payable_amount:,} ریال",
            "amount": -forapp_inv.payable_amount,
            "is_deposit": True,
        },
        headers={"X-API-Key": secret},
    )
    assert neg_resp.status_code == 200
    assert neg_resp.json()["matched"] is False

    # 64-bit integer overflow fails cleanly with 422
    overflow_resp = client.post(
        "/api/webhooks/forapp-sms",
        json={
            "id": str(uuid.uuid4()),
            "body": "واریز",
            "amount": 10**25,
            "is_deposit": True,
        },
        headers={"X-API-Key": secret},
    )
    assert overflow_resp.status_code == 422

    # Non-finite float rejected cleanly without 500
    nan_resp = client.post(
        "/api/webhooks/forapp-sms",
        json={
            "id": str(uuid.uuid4()),
            "body": "واریز",
            "amount": "9999999999999999999999",
        },
        headers={"X-API-Key": secret},
    )
    assert nan_resp.status_code == 422

    db_session.expire_all()
    assert db_session.get(Invoice, forapp_inv.id).status == InvoiceStatus.PENDING.value


# ---------------------------------------------------------------------------
# Batch 3: Telegram Isolation, Safe Redirects, Cookies, 2FA XSS & Downloads
# ---------------------------------------------------------------------------


def test_telegram_notification_log_failure_isolated_from_caller_transaction(
    db_session: Session,
    student_user: User,
):
    # Pre-seed a conflicting idempotency key so a second insert raises IntegrityError
    idem_key = f"iso_test:{uuid.uuid4()}"
    db_session.add(
        TelegramNotificationLog(
            user_id=student_user.id,
            event_type="invoice_issued",
            idempotency_key=idem_key,
            status="sent",
        )
    )
    db_session.commit()

    # Pending caller invoice in outer session before calling _persist_notification_log
    pending_inv = Invoice(
        student_id=student_user.id,
        title="فاکتور تراکنش خارجی",
        base_amount=100000,
        unique_offset=0,
        payable_amount=100000,
        start_date=datetime.now(timezone.utc).date(),
        due_date=datetime.now(timezone.utc).date(),
        status=InvoiceStatus.PENDING.value,
    )
    db_session.add(pending_inv)
    db_session.flush()

    # Updating or encountering DB errors inside _persist_notification_log must preserve outer writes
    _persist_notification_log(
        db_session,
        user_id=student_user.id,
        event_type="invoice_issued",
        idempotency_key=idem_key,
        status_val="failed",
        error_message="403 Forbidden",
    )
    db_session.commit()

    db_session.expire_all()
    assert db_session.get(Invoice, pending_inv.id) is not None


def test_safe_redirect_and_cookie_secure_and_download_headers(
    client: TestClient,
    db_session: Session,
    student_user: User,
    student_session,
    tmp_path: Path,
):
    assert is_safe_redirect_url("/student/billing") is True
    assert is_safe_redirect_url("//evil.com") is False
    assert is_safe_redirect_url("/student\\@evil.com") is False
    assert resolve_safe_prefixed_redirect("/student/sessions?foo=bar", "/student/", "/student/sessions") == "/student/sessions"
    assert resolve_safe_prefixed_redirect("/tutor/settings", "/student/", "/student/sessions") == "/student/sessions"
    assert resolve_safe_prefixed_redirect("/student/billing", "/student/", "/student/sessions") == "/student/billing"

    # ?next= injection blocked on /student/telegram/preferences
    student_token, student_rec = student_session
    client.cookies.set(SESSION_COOKIE_NAME, student_token)
    pref_resp = client.post(
        "/student/telegram/preferences",
        data={
            "csrf_token": student_rec.csrf_token,
            "next_url": "https://evil.example/phish",
        },
        follow_redirects=False,
    )
    assert pref_resp.status_code == 303
    assert pref_resp.headers["location"].startswith("/student/sessions?msg=")

    # Trusted proxy HTTPS header applies Secure attribute to locale cookie
    lang_resp = client.get(
        "/set-language?lang=fa&redirect_url=/student/billing",
        headers={"X-Forwarded-Proto": "https"},
        follow_redirects=False,
    )
    set_cookie_hdr = lang_resp.headers.get("set-cookie", "").lower()
    assert "valhalla_locale=fa" in set_cookie_hdr
    assert "secure" in set_cookie_hdr

    # 2FA pending_qr_svg uses Markup and avoids | safe in templates
    start_two_factor_setup(db_session, student_user)
    ctx = get_two_factor_context(student_user)
    assert isinstance(ctx["pending_qr_svg"], Markup)
    assert "| safe" not in Path("app/templates/partials/two_factor_card.html").read_text(encoding="utf-8")

    # Download response forces attachment & nosniff on active web files like .svg
    svg_file = tmp_path / "payload.svg"
    svg_file.write_text("<svg onload='alert(1)'></svg>", encoding="utf-8")
    resp = build_safe_attachment_response(svg_file, "evil.svg", force_download=False)
    assert resp.media_type == "application/octet-stream"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["content-disposition"].startswith("attachment;")

    assert "api-1.json" in Path(".dockerignore").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Batch 4: Alembic Indexes, Timezone Awareness & Glisse/JS Runtime
# ---------------------------------------------------------------------------


def test_alembic_hardened_billing_indexes_roundtrip_and_uniqueness():
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "alembic_o6_verify.db"
        engine = create_engine(f"sqlite:///{db_path}")
        try:
            cfg = Config("alembic.ini")
            cfg.attributes["connection"] = engine
            command.upgrade(cfg, "head")

            insp = sa_inspect(engine)
            inv_indexes = {idx["name"] for idx in insp.get_indexes("invoices")}
            assert "uq_invoices_zibal_track_id_not_null" in inv_indexes
            assert "ix_invoices_status_due_date" in inv_indexes

            command.downgrade(cfg, "n5c6d7e8f9a0")
            insp_down = sa_inspect(engine)
            inv_indexes_down = {idx["name"] for idx in insp_down.get_indexes("invoices")}
            assert "uq_invoices_zibal_track_id_not_null" not in inv_indexes_down
            assert "ix_invoices_status_due_date" not in inv_indexes_down

            command.upgrade(cfg, "head")
        finally:
            engine.dispose()


def test_format_chat_time_uses_aware_utc_reference():
    ctx = {"request": None}
    ts = datetime.now(timezone.utc)
    rendered = format_chat_time(ctx, ts, tz_name="Asia/Tehran")
    assert rendered


def test_glisse_modals_outside_main_and_js_handlers_present():
    base_html = Path("app/templates/base.html").read_text(encoding="utf-8")
    assert "{% block modals %}{% endblock %}" in base_html
    assert base_html.index("</main>") < base_html.index("{% block modals %}")

    ws_js = Path("app/static/js/ws-chat.js").read_text(encoding="utf-8")
    assert "code === 1008" in ws_js and "4401" in ws_js
    assert "ws = null;" in ws_js

    billing_js = Path("app/static/js/billing.js").read_text(encoding="utf-8")
    assert "initConfirmActions" in billing_js
    assert "[data-confirm]" in billing_js

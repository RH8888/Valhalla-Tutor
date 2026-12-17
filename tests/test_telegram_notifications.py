import tempfile
import uuid
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import Session

from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.timezone import now_utc, today_local
from app.models.billing import Invoice, InvoiceStatus, PaymentMethod, PaymentProvider
from app.models.message import Conversation
from app.models.plan import PlanStatus, StudyPlan
from app.models.practice_exam import PracticeExam, PracticeExamQuestion
from app.models.telegram import TelegramNotificationLog, TelegramNotificationStatus
from app.models.track import AcademicTrack
from app.models.user import User
from app.services.billing_service import (
    get_or_create_billing_settings,
    issue_invoice_for_student,
    update_billing_settings,
)
from app.services.message_service import get_or_create_conversation, send_message
from app.services.plan_service import create_study_plan, publish_study_plan
from app.services.practice_exam_service import (
    assign_practice_exam_to_students,
    create_practice_exam,
)
from app.services.telegram_service import (
    clear_bot_username_cache,
    compute_webhook_header_secret,
    compute_webhook_path_secret,
    notify_invoice_issued,
    notify_invoice_paid,
    notify_offline_student_message,
    notify_offline_tutor_message,
    run_billing_due_reminders_tick,
)
from app.services.user_service import create_student
from app.services.ws_manager import ws_manager


def _install_mock_telegram_httpx(monkeypatch, *, handler=None):
    """Mock httpx.AsyncClient inside telegram_service and capture outgoing Telegram calls."""
    calls: List[Dict[str, Any]] = []

    class MockResp:
        def __init__(self, status_code: int, payload: Dict[str, Any]):
            self.status_code = status_code
            self._payload = payload

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise httpx.HTTPStatusError(
                    f"HTTP {self.status_code}",
                    request=httpx.Request("POST", "https://example.invalid"),
                    response=httpx.Response(self.status_code),
                )

        def json(self) -> Dict[str, Any]:
            return self._payload

    class MockAsyncClient:
        def __init__(self, *args, **kwargs):
            self.timeout = kwargs.get("timeout")

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url: str, **kwargs):
            calls.append({"method": "GET", "url": url, "timeout": self.timeout})
            if handler:
                res = handler("GET", url, {})
                if isinstance(res, Exception):
                    raise res
                return MockResp(*res)
            return MockResp(200, {"ok": True, "result": {"id": 999, "is_bot": True, "username": "ValhallaTutorTestBot"}})

        async def post(self, url: str, json=None, **kwargs):
            body = json or {}
            calls.append({"method": "POST", "url": url, "json": body, "timeout": self.timeout})
            if handler:
                res = handler("POST", url, body)
                if isinstance(res, Exception):
                    raise res
                return MockResp(*res)
            return MockResp(200, {"ok": True, "result": {"message_id": len(calls)}})

    monkeypatch.setattr("app.services.telegram_service.httpx.AsyncClient", MockAsyncClient)
    return calls


@pytest.fixture
def second_student(db_session: Session) -> User:
    return create_student(
        db=db_session,
        username="tg_student_two",
        full_name="دانش‌آموز دوم تلگرام",
        password="StudentPass#123",
    )


def test_telegram_alembic_upgrade_downgrade_head_roundtrip():
    """Verify migration n5c6d7e8f9a0 creates Telegram columns/log table cleanly and reverses."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "alembic_tg_verify.db"
        engine = create_engine(f"sqlite:///{db_path}")
        try:
            cfg = Config("alembic.ini")
            cfg.attributes["connection"] = engine
            command.upgrade(cfg, "head")

            insp = inspect(engine)
            user_cols = {c["name"] for c in insp.get_columns("users")}
            assert {
                "telegram_chat_id",
                "telegram_username",
                "telegram_linked_at",
                "telegram_link_token",
                "telegram_link_token_expires_at",
                "tg_notify_billing",
                "tg_notify_academic",
                "tg_notify_messages",
            }.issubset(user_cols)
            assert "telegram_notification_logs" in insp.get_table_names()

            command.downgrade(cfg, "m4b5c6d7e8f9")
            insp_down = inspect(engine)
            assert "telegram_notification_logs" not in insp_down.get_table_names()
            assert "telegram_chat_id" not in {c["name"] for c in insp_down.get_columns("users")}

            command.upgrade(cfg, "head")
        finally:
            engine.dispose()


def test_one_click_deep_link_binding_expiry_and_relink_transfer(
    client: TestClient,
    db_session: Session,
    student_user: User,
    second_student: User,
    student_session,
    monkeypatch,
):
    clear_bot_username_cache()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TEST_BOT_TOKEN_XYZ")
    monkeypatch.delenv("TELEGRAM_BOT_USERNAME", raising=False)
    calls = _install_mock_telegram_httpx(monkeypatch)

    student_token, student_rec = student_session
    client.cookies.set(SESSION_COOKIE_NAME, student_token)

    # 1. One-click connect redirects cleanly to t.me/<bot>?start=link_<token> (discovered via getMe)
    resp = client.post(
        "/student/telegram/connect",
        data={"csrf_token": student_rec.csrf_token},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    location = resp.headers["location"]
    assert location.startswith("https://t.me/ValhallaTutorTestBot?start=link_")
    token_part = location.split("?start=link_", 1)[1]

    db_session.refresh(student_user)
    assert student_user.telegram_link_token == token_part
    assert student_user.telegram_link_token_expires_at is not None

    # 2. Webhook rejects wrong path secret or mismatched secret header
    path_secret = compute_webhook_path_secret("123456:TEST_BOT_TOKEN_XYZ")
    header_secret = compute_webhook_header_secret("123456:TEST_BOT_TOKEN_XYZ")

    bad_path = client.post("/api/webhooks/telegram/wrongsecret", json={"message": {"text": "/start"}})
    assert bad_path.status_code == 403

    bad_header = client.post(
        f"/api/webhooks/telegram/{path_secret}",
        json={"message": {"text": "/start"}},
        headers={"X-Telegram-Bot-Api-Secret-Token": "wrong-header"},
    )
    assert bad_header.status_code == 403

    # 3. Expired token is rejected safely with Persian instructions
    student_user.telegram_link_token_expires_at = now_utc() - timedelta(minutes=5)
    db_session.commit()
    exp_resp = client.post(
        f"/api/webhooks/telegram/{path_secret}",
        json={
            "message": {
                "chat": {"id": 555001122},
                "from": {"username": "ali_student"},
                "text": f"/start link_{token_part}",
            }
        },
        headers={"X-Telegram-Bot-Api-Secret-Token": header_secret},
    )
    assert exp_resp.status_code == 200
    assert exp_resp.json()["linked"] is False
    assert "نامعتبر یا منقضی شده" in calls[-1]["json"]["text"]

    # 4. Pre-assign chat_id to second_student, issue fresh token for student_user, verify clean transfer
    second_student.telegram_chat_id = 555001122
    second_student.telegram_username = "old_owner"
    db_session.commit()

    resp2 = client.post(
        "/student/telegram/connect",
        data={"csrf_token": student_rec.csrf_token},
        follow_redirects=False,
    )
    fresh_token = resp2.headers["location"].split("?start=link_", 1)[1]

    ok_resp = client.post(
        f"/api/webhooks/telegram/{path_secret}",
        json={
            "message": {
                "chat": {"id": 555001122},
                "from": {"username": "ali_new"},
                "text": f"/start link_{fresh_token}",
            }
        },
        headers={"X-Telegram-Bot-Api-Secret-Token": header_secret},
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["linked"] is True

    db_session.expire_all()
    refreshed_s1 = db_session.get(User, student_user.id)
    refreshed_s2 = db_session.get(User, second_student.id)
    assert refreshed_s1.telegram_chat_id == 555001122
    assert refreshed_s1.telegram_username == "ali_new"
    assert refreshed_s1.telegram_link_token is None
    assert refreshed_s2.telegram_chat_id is None
    assert "با موفقیت به پنل دانش‌آموزی Valhalla Tutor متصل شد" in calls[-1]["json"]["text"]

    # 5. /status and /unlink bot commands work
    status_resp = client.post(
        f"/api/webhooks/telegram/{path_secret}",
        json={"message": {"chat": {"id": 555001122}, "text": "/status"}},
    )
    assert status_resp.status_code == 200
    assert "وضعیت اتصال تلگرام" in calls[-1]["json"]["text"]

    unlink_resp = client.post(
        f"/api/webhooks/telegram/{path_secret}",
        json={"message": {"chat": {"id": 555001122}, "text": "/unlink"}},
    )
    assert unlink_resp.status_code == 200
    db_session.expire_all()
    assert db_session.get(User, student_user.id).telegram_chat_id is None


def test_automated_notifications_for_billing_plans_and_exams(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    student_user: User,
    student_session,
    monkeypatch,
):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "999888:BOT_TOKEN")
    monkeypatch.setenv("TELEGRAM_BOT_USERNAME", "ValhallaTutorBot")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://valhalla.example.ir")
    calls = _install_mock_telegram_httpx(monkeypatch)

    student_user.telegram_chat_id = 777001
    student_user.telegram_username = "linked_s1"
    db_session.commit()

    # 1. ForApp invoice issued -> highlights 3-digit matching code
    update_billing_settings(
        db_session,
        default_tuition_amount=500000,
        default_due_days=14,
        payment_provider=PaymentProvider.FORAPP.value,
    )
    forapp_inv = issue_invoice_for_student(
        db_session,
        student_id=student_user.id,
        title="شهریه تلگرامی فوراپ",
        base_amount=500000,
    )
    assert len(calls) == 1
    assert "صورتحساب جدید شهریه" in calls[-1]["json"]["text"]
    assert "کد تطبیق" in calls[-1]["json"]["text"]
    assert "https://valhalla.example.ir/student/billing" in calls[-1]["json"]["text"]

    # Repeated trigger for same invoice is idempotent
    assert notify_invoice_issued(db_session, forapp_inv) == "already_sent"
    assert len(calls) == 1

    # 2. ForApp payment confirmation triggers invoice_paid receipt
    settings = get_or_create_billing_settings(db_session)
    forapp_rials = forapp_inv.payable_amount
    wh = client.post(
        "/api/webhooks/forapp-sms",
        json={
            "id": str(uuid.uuid4()),
            "test": False,
            "sender": "+982000",
            "bank": "ملت",
            "body": f"بانک ملت\nواریز: {forapp_rials:,} ریال\nمانده: 10,000,000",
            "amount": forapp_rials,
            "unit": "rial",
            "is_deposit": True,
        },
        headers={"X-API-Key": settings.webhook_secret},
    )
    assert wh.status_code == 200
    assert wh.json()["matched"] is True
    assert len(calls) == 2
    assert "رسید پرداخت شهریه" in calls[-1]["json"]["text"]
    assert "کارت‌به‌کارت فوراپ" in calls[-1]["json"]["text"]

    # Repeated notify_invoice_paid is idempotent
    assert notify_invoice_paid(db_session, forapp_inv) == "already_sent"
    assert len(calls) == 2

    # 3. Zibal invoice issued + Zibal callback paid -> sends Zibal receipt with refNumber
    update_billing_settings(
        db_session,
        default_tuition_amount=400000,
        default_due_days=14,
        payment_provider=PaymentProvider.ZIBAL.value,
        zibal_merchant="zibal",
    )
    zibal_inv = issue_invoice_for_student(
        db_session,
        student_id=student_user.id,
        title="شهریه زیبال تلگرام",
        base_amount=400000,
    )
    assert len(calls) == 3
    assert "درگاه زیبال" in calls[-1]["json"]["text"]

    zibal_inv.zibal_track_id = 33445566
    db_session.commit()

    def _combined_handler(method: str, url: str, body: Dict[str, Any]):
        if "gateway.zibal.ir" in url:
            return (
                200,
                {
                    "result": 100,
                    "status": 1,
                    "amount": 4_000_000,
                    "refNumber": 998877,
                    "cardNumber": "6037****1234",
                    "orderId": str(zibal_inv.id),
                },
            )
        return (200, {"ok": True, "result": {"message_id": len(calls)}})

    zibal_and_tg_calls = _install_mock_telegram_httpx(monkeypatch, handler=_combined_handler)
    cb = client.get(
        f"/student/billing/zibal/callback?trackId=33445566&success=1&orderId={zibal_inv.id}",
        follow_redirects=False,
    )
    assert cb.status_code == 303
    assert "err=" not in cb.headers["location"], f"Unexpected callback error: {cb.headers['location']}"
    tg_paid_calls = [c for c in zibal_and_tg_calls if "api.telegram.org" in c["url"]]
    assert len(tg_paid_calls) == 1
    assert "درگاه زیبال" in tg_paid_calls[0]["json"]["text"]
    assert "998877" in tg_paid_calls[0]["json"]["text"]

    # Re-install default Telegram mock for plan & exam checks
    calls = _install_mock_telegram_httpx(monkeypatch)

    # 4. Study plan published triggers notification
    plan = create_study_plan(
        db_session,
        student_id=student_user.id,
        tutor_id=tutor_user.id,
        start_date=date(2026, 12, 1),
        title="برنامه آزمایشی تلگرام",
    )
    publish_study_plan(db_session, plan.id, tutor_id=tutor_user.id)
    assert len(calls) == 1
    assert "برنامه مطالعاتی جدید منتشر شد" in calls[-1]["json"]["text"]

    # 5. Practice exam assigned triggers notification
    track = AcademicTrack(name="ریاضی تلگرام")
    db_session.add(track)
    db_session.commit()
    db_session.refresh(track)

    p_exam = create_practice_exam(
        db_session,
        title="آزمون تمرینی تلگرام",
        grade="11",
        academic_track_id=track.id,
    )
    assign_practice_exam_to_students(db_session, p_exam.id, [student_user.id])
    assert len(calls) == 2
    assert "آزمون جدید برای شما فعال شد" in calls[-1]["json"]["text"]


async def _async_val(val):
    return val


def test_offline_tutor_message_rate_limit_and_online_skip(
    db_session: Session,
    tutor_user: User,
    student_user: User,
    monkeypatch,
):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "777666:MSG_BOT")
    calls = _install_mock_telegram_httpx(monkeypatch)

    student_user.telegram_chat_id = 888002
    db_session.commit()

    conv = get_or_create_conversation(db_session, student_id=student_user.id, tutor_id=tutor_user.id)
    msg1 = send_message(db_session, conv.id, tutor_user, content="سلام دانش‌آموز عزیز!")
    res1 = notify_offline_tutor_message(db_session, message=msg1, student_id=student_user.id, sender=tutor_user)
    assert res1 == "sent"
    assert len(calls) == 1
    assert "سلام دانش‌آموز عزیز!" in calls[0]["json"]["text"]

    # Rapid second message ALSO sends (and repeats of same message remain idempotent)
    msg2 = send_message(db_session, conv.id, tutor_user, content="پیام دوم سریع")
    res2 = notify_offline_tutor_message(db_session, message=msg2, student_id=student_user.id, sender=tutor_user)
    assert res2 == "sent"
    assert len(calls) == 2
    assert (
        notify_offline_tutor_message(db_session, message=msg2, student_id=student_user.id, sender=tutor_user)
        == "already_sent"
    )
    assert len(calls) == 2

    from app.services.auth_service import create_session
    stu_token, _ = create_session(db_session, student_user)

    class FakeWs:
        def __init__(self, tok: str):
            self.cookies = {SESSION_COOKIE_NAME: tok}

    # User on a non-chat page (Dashboard, active_thread_id=None) -> STILL sends Telegram alert
    dash_ws = FakeWs(stu_token)
    with ws_manager._lock:
        ws_manager._connections[str(student_user.id)] = {dash_ws}
    ws_manager.set_presence(dash_ws, visible=True, active_thread_id=None)
    try:
        msg_dash = send_message(db_session, conv.id, tutor_user, content="پیام وقتی در داشبورد است")
        res_dash = notify_offline_tutor_message(db_session, message=msg_dash, student_id=student_user.id, sender=tutor_user)
        assert res_dash == "sent"
        assert len(calls) == 3

        # User on chat tab but tab is minimized/hidden -> STILL sends Telegram alert
        ws_manager.set_presence(dash_ws, visible=False, active_thread_id=str(conv.id))
        msg_hidden = send_message(db_session, conv.id, tutor_user, content="پیام وقتی تب مینیمایز است")
        res_hidden = notify_offline_tutor_message(db_session, message=msg_hidden, student_id=student_user.id, sender=tutor_user)
        assert res_hidden == "sent"
        assert len(calls) == 4

        # User actively viewing this chat thread (visible=True, active_thread_id=conv.id) -> skipped_online
        ws_manager.set_presence(dash_ws, visible=True, active_thread_id=str(conv.id))
        msg_active = send_message(db_session, conv.id, tutor_user, content="پیام آنلاین در چت")
        res_active = notify_offline_tutor_message(db_session, message=msg_active, student_id=student_user.id, sender=tutor_user)
        assert res_active == "skipped_online"
        assert len(calls) == 4
    finally:
        ws_manager.disconnect(student_user.id, dash_ws)


def test_idempotency_due_reminders_opt_out_and_api_403_fail_safe(
    client: TestClient,
    db_session: Session,
    student_user: User,
    second_student: User,
    student_session,
    monkeypatch,
):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "555444:REM_BOT")
    calls = _install_mock_telegram_httpx(monkeypatch)

    student_user.telegram_chat_id = 999001
    second_student.telegram_chat_id = 999002
    db_session.commit()

    today = today_local()
    update_billing_settings(
        db_session,
        default_tuition_amount=300000,
        default_due_days=14,
        payment_provider=PaymentProvider.ZIBAL.value,
        zibal_merchant="zibal",
    )
    due_soon_inv = Invoice(
        student_id=student_user.id,
        title="شهریه در آستانه سررسید",
        base_amount=300000,
        unique_offset=0,
        payable_amount=300000,
        start_date=today - timedelta(days=12),
        due_date=today + timedelta(days=1),
        status=InvoiceStatus.PENDING.value,
    )
    past_due_inv = Invoice(
        student_id=second_student.id,
        title="شهریه سررسید گذشته",
        base_amount=300000,
        unique_offset=0,
        payable_amount=300000,
        start_date=today - timedelta(days=16),
        due_date=today - timedelta(days=2),
        status=InvoiceStatus.PENDING.value,
    )
    db_session.add_all([due_soon_inv, past_due_inv])
    db_session.commit()

    # First hourly tick delivers 48h reminder and transitions/notifies overdue invoice
    res1 = run_billing_due_reminders_tick(db_session)
    assert res1 == {"due_48h_sent": 1, "overdue_sent": 1, "tutor_overdue_sent": 0}
    assert len(calls) == 2

    # Second hourly tick sends zero duplicates
    res2 = run_billing_due_reminders_tick(db_session)
    assert res2 == {"due_48h_sent": 0, "overdue_sent": 0, "tutor_overdue_sent": 0}
    assert len(calls) == 2

    # Opt-out test via student preferences endpoint
    student_token, student_rec = student_session
    client.cookies.set(SESSION_COOKIE_NAME, student_token)
    pref_resp = client.post(
        "/student/telegram/preferences",
        data={
            "csrf_token": student_rec.csrf_token,
            "tg_notify_academic": "1",
            "tg_notify_messages": "1",
            # omit tg_notify_billing -> sets False
        },
        follow_redirects=False,
    )
    assert pref_resp.status_code == 303
    db_session.expire_all()
    assert db_session.get(User, student_user.id).tg_notify_billing is False

    optout_inv = issue_invoice_for_student(
        db_session,
        student_id=student_user.id,
        title="شهریه با اعلان خاموش",
        base_amount=300000,
    )
    assert len(calls) == 2  # NOT sent
    skip_log = db_session.execute(
        select(TelegramNotificationLog).where(
            TelegramNotificationLog.idempotency_key == f"invoice_issued:{optout_inv.id}"
        )
    ).scalar_one()
    assert skip_log.status == TelegramNotificationStatus.SKIPPED.value

    # Telegram 403 Forbidden (bot blocked) logs failed gracefully without crashing invoice creation
    _install_mock_telegram_httpx(
        monkeypatch,
        handler=lambda m, u, b: (403, {"ok": False, "description": "Forbidden: bot was blocked by the user"}),
    )
    blocked_inv = issue_invoice_for_student(
        db_session,
        student_id=second_student.id,
        title="شهریه کاربر مسدودکننده",
        base_amount=300000,
    )
    assert blocked_inv.id is not None
    fail_log = db_session.execute(
        select(TelegramNotificationLog).where(
            TelegramNotificationLog.idempotency_key == f"invoice_issued:{blocked_inv.id}"
        )
    ).scalar_one()
    assert fail_log.status == TelegramNotificationStatus.FAILED.value
    assert "bot was blocked" in (fail_log.error_message or "")


def test_student_and_tutor_telegram_ui_and_manual_reminder(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    student_user: User,
    tutor_session,
    student_session,
    monkeypatch,
):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "222333:UI_BOT")
    calls = _install_mock_telegram_httpx(monkeypatch)

    tutor_token, tutor_rec = tutor_session
    student_token, student_rec = student_session

    # Unlinked student sees prompt banner on dashboard and connect button in settings (English + Persian i18n)
    client.cookies.set(SESSION_COOKIE_NAME, student_token)
    client.cookies.set("valhalla_locale", "en")
    dash_unlinked_en = client.get("/student/dashboard")
    assert dash_unlinked_en.status_code == 200
    assert 'id="vt-tg-connect-banner"' in dash_unlinked_en.text
    assert "Quick Connect to Telegram" in dash_unlinked_en.text

    sess_unlinked_en = client.get("/student/sessions")
    assert sess_unlinked_en.status_code == 200
    assert "Telegram Bot Connection" in sess_unlinked_en.text
    assert "Quick Connect to Telegram" in sess_unlinked_en.text
    assert ">تلگرام<" not in sess_unlinked_en.text

    tg_unlinked_en = client.get("/student/telegram")
    assert tg_unlinked_en.status_code == 200
    assert "Telegram Notifications" in tg_unlinked_en.text
    assert ">تلگرام<" not in tg_unlinked_en.text

    # Switch to Persian locale -> renders Persian strings
    client.cookies.set("valhalla_locale", "fa")
    sess_unlinked_fa = client.get("/student/sessions")
    assert sess_unlinked_fa.status_code == 200
    assert "اتصال به ربات تلگرام" in sess_unlinked_fa.text
    assert "اتصال سریع به تلگرام" in sess_unlinked_fa.text

    # Link student and verify connected UI + test message endpoint
    student_user.telegram_chat_id = 444555666
    student_user.telegram_username = "ui_student"
    db_session.commit()

    dash_linked = client.get("/student/dashboard")
    assert dash_linked.status_code == 200
    assert 'id="vt-tg-connect-banner"' not in dash_linked.text

    tg_page_en = client.get("/student/telegram", cookies={"valhalla_locale": "en"})
    assert tg_page_en.status_code == 200
    assert "@ui_student" in tg_page_en.text
    assert "Send Test Message" in tg_page_en.text

    tg_page = client.get("/student/telegram")
    assert tg_page.status_code == 200
    assert "@ui_student" in tg_page.text
    assert "ارسال پیام آزمایشی" in tg_page.text

    test_msg_resp = client.post(
        "/student/telegram/test",
        data={"csrf_token": student_rec.csrf_token, "next_url": "/student/telegram"},
        follow_redirects=False,
    )
    assert test_msg_resp.status_code == 303
    assert len(calls) == 1

    # Tutor sees badge in /tutor/billing (both English and Persian) and triggers one-click Telegram reminder
    update_billing_settings(
        db_session,
        default_tuition_amount=350000,
        default_due_days=14,
        payment_provider=PaymentProvider.ZIBAL.value,
        zibal_merchant="zibal",
    )
    inv = issue_invoice_for_student(
        db_session,
        student_id=student_user.id,
        title="شهریه یادآوری دستی",
        base_amount=350000,
    )
    assert len(calls) == 2

    client.cookies.set(SESSION_COOKIE_NAME, tutor_token)
    tutor_billing_en = client.get("/tutor/billing?tab=students", cookies={"valhalla_locale": "en"})
    assert tutor_billing_en.status_code == 200
    assert "Telegram Connected" in tutor_billing_en.text

    tutor_billing = client.get("/tutor/billing?tab=students", cookies={"valhalla_locale": "fa"})
    assert tutor_billing.status_code == 200
    assert "تلگرام متصل" in tutor_billing.text

    remind_resp = client.post(
        f"/tutor/billing/invoices/{inv.id}/remind",
        data={"csrf_token": tutor_rec.csrf_token},
        follow_redirects=False,
    )
    assert remind_resp.status_code == 303
    assert len(calls) == 3
    assert "یادآوری پرداخت شهریه" in calls[-1]["json"]["text"]


def test_auto_webhook_registration_from_request_and_bot_mention_command(
    client: TestClient,
    db_session: Session,
    student_user: User,
    student_session,
    monkeypatch,
):
    clear_bot_username_cache()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "333444:AUTO_WH_BOT")
    monkeypatch.delenv("TELEGRAM_BOT_USERNAME", raising=False)
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("APP_BASE_URL", raising=False)
    calls = _install_mock_telegram_httpx(monkeypatch)

    student_token, student_rec = student_session
    client.cookies.set(SESSION_COOKIE_NAME, student_token)

    # Connect via reverse-proxied HTTPS origin even when PUBLIC_BASE_URL is unset
    resp = client.post(
        "/student/telegram/connect",
        data={"csrf_token": student_rec.csrf_token},
        headers={
            "x-forwarded-proto": "https",
            "x-forwarded-host": "valhalla.example.ir",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    location = resp.headers["location"]
    assert location.startswith("https://t.me/ValhallaTutorTestBot?start=link_")
    token_part = location.split("?start=link_", 1)[1]

    set_wh_calls = [c for c in calls if c["url"].endswith("/setWebhook")]
    assert len(set_wh_calls) == 1
    expected_path_secret = compute_webhook_path_secret("333444:AUTO_WH_BOT")
    assert set_wh_calls[0]["json"]["url"] == (
        f"https://valhalla.example.ir/api/webhooks/telegram/{expected_path_secret}"
    )

    # Pending deep link appears on the Telegram page as a clickable fallback
    tg_page = client.get("/student/telegram", cookies={"valhalla_locale": "en"})
    assert tg_page.status_code == 200
    assert location in tg_page.text
    assert "Open Bot in Telegram" in tg_page.text

    # Bot @mention command syntax (/start@ValhallaTutorTestBot link_<token>) also links cleanly
    header_secret = compute_webhook_header_secret("333444:AUTO_WH_BOT")
    wh_resp = client.post(
        f"/api/webhooks/telegram/{expected_path_secret}",
        json={
            "message": {
                "chat": {"id": 666777888},
                "from": {"username": "mention_student"},
                "text": f"/start@ValhallaTutorTestBot link_{token_part}",
            }
        },
        headers={"X-Telegram-Bot-Api-Secret-Token": header_secret},
    )
    assert wh_resp.status_code == 200
    assert wh_resp.json()["linked"] is True
    db_session.expire_all()
    assert db_session.get(User, student_user.id).telegram_chat_id == 666777888


def test_tutor_telegram_connect_webhook_and_notifications(
    client: TestClient,
    db_session: Session,
    tutor_user: User,
    student_user: User,
    tutor_session,
    monkeypatch,
):
    clear_bot_username_cache()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "888777:TUTOR_BOT")
    monkeypatch.delenv("TELEGRAM_BOT_USERNAME", raising=False)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://valhalla.example.ir")
    calls = _install_mock_telegram_httpx(monkeypatch)

    tutor_token, tutor_rec = tutor_session
    client.cookies.set(SESSION_COOKIE_NAME, tutor_token)

    # 1. Tutor Telegram settings tab renders properly in English and Persian
    tab_en = client.get("/tutor/settings/telegram", cookies={"valhalla_locale": "en"})
    assert tab_en.status_code == 200
    assert "Telegram Notifications" in tab_en.text
    assert "Quick Connect to Telegram" in tab_en.text
    assert "Sync Bot Webhook" in tab_en.text

    tab_fa = client.get("/tutor/settings/telegram", cookies={"valhalla_locale": "fa"})
    assert tab_fa.status_code == 200
    assert "اتصال سریع به تلگرام" in tab_fa.text

    # 2. Tutor clicks Quick Connect -> redirects to t.me and links via webhook
    connect_resp = client.post(
        "/tutor/settings/telegram/connect",
        data={"csrf_token": tutor_rec.csrf_token},
        follow_redirects=False,
    )
    assert connect_resp.status_code == 303
    location = connect_resp.headers["location"]
    assert location.startswith("https://t.me/ValhallaTutorTestBot?start=link_")
    tutor_token_part = location.split("?start=link_", 1)[1]

    path_secret = compute_webhook_path_secret("888777:TUTOR_BOT")
    header_secret = compute_webhook_header_secret("888777:TUTOR_BOT")
    wh_resp = client.post(
        f"/api/webhooks/telegram/{path_secret}",
        json={
            "message": {
                "chat": {"id": 111222333},
                "from": {"username": "tutor_kian"},
                "text": f"/start link_{tutor_token_part}",
            }
        },
        headers={"X-Telegram-Bot-Api-Secret-Token": header_secret},
    )
    assert wh_resp.status_code == 200
    assert wh_resp.json()["linked"] is True
    assert "به پنل مدرس Valhalla Tutor متصل شد" in calls[-1]["json"]["text"]

    db_session.expire_all()
    refreshed_tutor = db_session.get(User, tutor_user.id)
    assert refreshed_tutor.telegram_chat_id == 111222333
    assert refreshed_tutor.telegram_username == "tutor_kian"

    # 3. Tutor receives payment receipt when a student invoice is paid
    student_user.telegram_chat_id = 444555666
    db_session.commit()
    update_billing_settings(
        db_session,
        default_tuition_amount=300000,
        default_due_days=14,
        payment_provider=PaymentProvider.FORAPP.value,
    )
    inv = issue_invoice_for_student(
        db_session,
        student_id=student_user.id,
        title="شهریه اطلاع به مدرس",
        base_amount=300000,
    )
    calls.clear()
    inv.payment_method = PaymentMethod.ZIBAL.value
    inv.status = InvoiceStatus.PAID.value
    db_session.commit()

    notify_invoice_paid(db_session, inv)
    tutor_paid_msgs = [c for c in calls if int(c["json"].get("chat_id", 0)) == 111222333]
    assert len(tutor_paid_msgs) == 1
    assert "پرداخت شهریه ثبت شد" in tutor_paid_msgs[0]["json"]["text"]

    # 4. Tutor receives offline student direct-message alerts (and skips when online via WS)
    calls.clear()
    conv = get_or_create_conversation(db_session, student_id=student_user.id, tutor_id=tutor_user.id)
    s_msg1 = send_message(db_session, conv.id, student_user, content="سلام استاد سوال داشتم")
    res1 = notify_offline_student_message(
        db_session, message=s_msg1, tutor_id=tutor_user.id, sender=student_user
    )
    assert res1 == "sent"
    assert len(calls) == 1
    assert "پیام جدید از طرف دانش‌آموز" in calls[0]["json"]["text"]

    class FakeWs:
        def __init__(self, tok: str):
            self.cookies = {SESSION_COOKIE_NAME: tok}

    fake_ws = FakeWs(tutor_token)
    with ws_manager._lock:
        ws_manager._connections[str(tutor_user.id)] = {fake_ws}
    ws_manager.set_presence(fake_ws, visible=True, active_thread_id=str(conv.id))
    try:
        s_msg2 = send_message(db_session, conv.id, student_user, content="آنلاین هستید؟")
        res2 = notify_offline_student_message(
            db_session, message=s_msg2, tutor_id=tutor_user.id, sender=student_user
        )
        assert res2 == "skipped_online"
        assert len(calls) == 1
    finally:
        ws_manager.disconnect(tutor_user.id, fake_ws)

    # 5. Tutor test message & disconnect routes work
    test_resp = client.post(
        "/tutor/settings/telegram/test",
        data={"csrf_token": tutor_rec.csrf_token},
        follow_redirects=False,
    )
    assert test_resp.status_code == 303
    assert len(calls) == 2

    disc_resp = client.post(
        "/tutor/settings/telegram/disconnect",
        data={"csrf_token": tutor_rec.csrf_token},
        follow_redirects=False,
    )
    assert disc_resp.status_code == 303
    db_session.expire_all()
    assert db_session.get(User, tutor_user.id).telegram_chat_id is None


def test_tutor_overdue_delay_alert_panel_and_telegram(
    client, db_session, tutor_user, tutor_session, student_user, monkeypatch
):
    """Overdue delay threshold (default 5d, configurable) triggers tutor panel alert and idempotent Telegram alert."""
    from app.services.billing_service import get_tutor_billing_workspace, update_billing_settings

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "555444:REM_BOT")
    calls = _install_mock_telegram_httpx(monkeypatch)

    tutor_user.telegram_chat_id = 88887777
    tutor_user.tg_notify_billing = True
    db_session.commit()

    tutor_token, tutor_rec = tutor_session
    client.cookies.set(SESSION_COOKIE_NAME, tutor_token)

    # Save configurable overdue_after_days=5 distinct from default_due_days=14
    save_resp = client.post(
        "/tutor/billing/settings",
        data={
            "csrf_token": tutor_rec.csrf_token,
            "default_tuition_amount": "500000",
            "default_due_days": "14",
            "overdue_after_days": "5",
            "payment_provider": "zibal",
            "zibal_merchant": "zibal",
        },
        follow_redirects=False,
    )
    assert save_resp.status_code == 303

    today = today_local()
    # 3 days overdue (< 5d threshold): should NOT alert tutor
    under_threshold_inv = Invoice(
        student_id=student_user.id,
        title="شهریه ۳ روز معوقه",
        base_amount=500000,
        unique_offset=0,
        payable_amount=500000,
        start_date=today - timedelta(days=17),
        due_date=today - timedelta(days=3),
        status=InvoiceStatus.OVERDUE.value,
    )
    # 6 days overdue (>= 5d threshold): SHOULD alert tutor
    over_threshold_inv = Invoice(
        student_id=student_user.id,
        title="شهریه ۶ روز معوقه",
        base_amount=500000,
        unique_offset=0,
        payable_amount=500000,
        start_date=today - timedelta(days=20),
        due_date=today - timedelta(days=6),
        status=InvoiceStatus.OVERDUE.value,
    )
    db_session.add_all([under_threshold_inv, over_threshold_inv])
    db_session.commit()

    ws = get_tutor_billing_workspace(db_session)
    assert ws["overdue_after_days"] == 5
    delayed_ids = [item["invoice"].id for item in ws["delayed_overdue_invoices"]]
    assert over_threshold_inv.id in delayed_ids
    assert under_threshold_inv.id not in delayed_ids

    panel_resp = client.get("/tutor/billing")
    assert panel_resp.status_code == 200
    assert "هشدار تاخیر پرداخت شهریه" in panel_resp.text
    assert "شهریه ۶ روز معوقه" in panel_resp.text

    res1 = run_billing_due_reminders_tick(db_session)
    assert res1["tutor_overdue_sent"] == 1
    assert any(
        "تاخیر در پرداخت شهریه دانش‌آموز" in str(c.get("json", {}).get("text", ""))
        and c.get("json", {}).get("chat_id") == 88887777
        for c in calls
    )

    # Re-running tick must not duplicate tutor Telegram alert
    res2 = run_billing_due_reminders_tick(db_session)
    assert res2["tutor_overdue_sent"] == 0

    # Lowering threshold to 2 days picks up the 3-day overdue invoice as well
    update_billing_settings(
        db_session,
        default_tuition_amount=500000,
        default_due_days=14,
        overdue_after_days=2,
    )
    res3 = run_billing_due_reminders_tick(db_session)
    assert res3["tutor_overdue_sent"] == 1


def test_bulk_assign_occurrences_notifies_student_via_telegram(
    db_session: Session,
    tutor_user: User,
    student_user: User,
    monkeypatch,
):
    from datetime import date
    from app.services.academic_service import assign_student_track, create_subject, create_track, set_track_subjects
    from app.services.exam_service import (
        bulk_assign_occurrences_to_students,
        configure_exam_grade_track,
        create_exam,
        create_exam_session,
    )

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "999888:EXAM_NOTIFY_BOT")
    calls = _install_mock_telegram_httpx(monkeypatch)
    student_user.telegram_chat_id = 777666555
    student_user.grade = "11"
    db_session.commit()

    sub = create_subject(db_session, name="فیزیک اطلاع", grades=["11"])
    track = create_track(db_session, name="ریاضی اطلاع")
    set_track_subjects(db_session, track.id, [sub.id])
    assign_student_track(db_session, student_user.id, track.id)

    exam = create_exam(db_session, title="آزمون اطلاع‌رسانی")
    configure_exam_grade_track(
        db_session,
        exam_id=exam.id,
        grade="11",
        track_id=track.id,
        groups=[{"title": "فیزیک", "subjects": [sub.id], "sequence_order": 1}],
    )
    sess = create_exam_session(
        db_session,
        exam_id=exam.id,
        exam_date=date(2026, 12, 25),
        track_subjects_map={track.id: [sub.id]},
    )

    res = bulk_assign_occurrences_to_students(db_session, [sess.id], [student_user.id], actor_id=tutor_user.id)
    assert res["assigned_count"] == 1
    assert len(calls) == 1
    assert "آزمون اطلاع‌رسانی" in calls[0]["json"]["text"]

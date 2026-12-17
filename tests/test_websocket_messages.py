from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from starlette.websockets import WebSocketDisconnect

from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.rate_limit import message_limiter
from app.core.timezone import now_utc
from app.models.user import User
from app.services.auth_service import create_session
from app.services.message_service import (
    get_or_create_conversation,
    get_student_unread_count,
    get_tutor_unread_count,
    list_messages,
    send_message,
)
from app.services.user_service import create_student
from app.services.ws_manager import ws_manager


@pytest.fixture(autouse=True)
def reset_limiters(monkeypatch):
    monkeypatch.setattr("app.core.config.settings.PUBLIC_BASE_URL", None)
    monkeypatch.setattr("app.services.telegram_service.notify_offline_student_message", lambda *a, **kw: None)
    monkeypatch.setattr("app.services.telegram_service.notify_offline_tutor_message", lambda *a, **kw: None)
    message_limiter.reset()
    yield
    message_limiter.reset()


@pytest.fixture
def student2_session(db_session: Session):
    student2 = create_student(
        db=db_session,
        username="ws_student2",
        full_name="WS Student Two",
        password="StudentTwoPassword123!",
        email="ws_student2@valhalla.local",
    )
    token, s_rec = create_session(db_session, student2)
    return student2, token, s_rec


def _ws_headers(raw_token: str) -> dict[str, str]:
    return {"Cookie": f"{SESSION_COOKIE_NAME}={raw_token}", "Origin": "http://testserver"}


def test_ws_runtime_dependency_and_route_registered():
    """Ensure websockets runtime dependency is importable and /ws/messages is mounted on app."""
    import websockets
    from app.main import app

    assert hasattr(websockets, "__version__")
    route_paths: list[str | None] = []
    for route in app.routes:
        if hasattr(route, "path"):
            route_paths.append(getattr(route, "path", None))
        elif hasattr(route, "original_router"):
            route_paths.extend(
                getattr(sub_route, "path", None)
                for sub_route in route.original_router.routes
            )
    assert "/ws/messages" in route_paths


def test_ws_rejects_unauthenticated_connection(client: TestClient):
    """Unauthenticated WebSocket connection must be closed with code 1008."""
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/messages", headers={"Origin": "http://testserver"}):
            pass
    assert exc_info.value.code == 1008


@pytest.mark.parametrize("origin", [None, "null", "https://testserver", "http://testserver:81", "http://elsewhere.test"])
def test_ws_rejects_untrusted_origin(client, student_session, origin):
    headers = _ws_headers(student_session[0])
    if origin is None:
        headers.pop("Origin")
    else:
        headers["Origin"] = origin
    with pytest.raises(WebSocketDisconnect) as error, client.websocket_connect("/ws/messages", headers=headers):
        pass
    assert error.value.code == 1008


def test_ws_accepts_configured_https_origin_behind_proxy(client, student_session, monkeypatch):
    monkeypatch.setattr("app.core.config.settings.PUBLIC_BASE_URL", "https://tutor.example.test/")
    headers = {**_ws_headers(student_session[0]), "Origin": "https://tutor.example.test"}
    with client.websocket_connect("/ws/messages", headers=headers) as ws:
        assert ws.receive_json()["type"] == "unread_sync"


@pytest.mark.parametrize("invalidate", ["logout", "password", "deactivate", "expired", "deleted"])
def test_invalidated_socket_cannot_send(
    client, db_session, student_user, student_session, tutor_session, invalidate,
):
    token, session = student_session
    conversation = get_or_create_conversation(db_session, student_id=student_user.id)
    with client.websocket_connect("/ws/messages", headers=_ws_headers(token)) as ws:
        assert ws.receive_json()["type"] == "unread_sync"
        if invalidate == "logout":
            response = client.post(
                "/auth/logout", data={"csrf_token": session.csrf_token},
                headers={"Cookie": _ws_headers(token)["Cookie"]}, follow_redirects=False,
            )
            assert response.status_code == 303
        elif invalidate in {"password", "deactivate"}:
            tutor_token, tutor_record = tutor_session
            action = "reset-password" if invalidate == "password" else "toggle-status"
            response = client.post(
                f"/tutor/students/{student_user.id}/{action}",
                data={"csrf_token": tutor_record.csrf_token, "new_password": "NewSynthetic#123"},
                headers={"Cookie": _ws_headers(tutor_token)["Cookie"]}, follow_redirects=False,
            )
            assert response.status_code == 303
        elif invalidate == "expired":
            session.expires_at = now_utc() - timedelta(seconds=1)
            db_session.commit()
        else:
            db_session.delete(session)
            db_session.commit()
        ws.send_json({"type": "send_message", "thread_id": str(conversation.id), "content": "Must not persist"})
        with pytest.raises(WebSocketDisconnect) as error:
            ws.receive_json()
        assert error.value.code == 1008
    assert list_messages(db_session, conversation.id)[0] == []


def test_private_push_skips_revoked_socket_and_reaches_valid_reconnect(
    client, db_session, student_user, student_session, tutor_session,
):
    token, record = student_session
    replacement, _ = create_session(db_session, student_user)
    tutor_token, tutor_record = tutor_session
    conversation = get_or_create_conversation(db_session, student_id=student_user.id)
    path = f"/ws/messages?visible=1&thread_id={conversation.id}"
    with client.websocket_connect(path, headers=_ws_headers(token)) as stale:
        assert stale.receive_json()["type"] == "unread_sync"
        record.is_revoked = True
        db_session.commit()
        assert not ws_manager.is_user_actively_viewing_thread(student_user.id, conversation.id, db=db_session)

        with client.websocket_connect("/ws/messages", headers=_ws_headers(replacement)) as fresh:
            assert fresh.receive_json()["type"] == "unread_sync"
            response = client.post(
                f"/tutor/messages/{conversation.id}/send",
                data={"content": "Private tutor reply", "csrf_token": tutor_record.csrf_token},
                headers={"Cookie": _ws_headers(tutor_token)["Cookie"]},
            )
            assert response.status_code == 200
            assert fresh.receive_json()["message"]["content"] == "Private tutor reply"
            with pytest.raises(WebSocketDisconnect) as error:
                stale.receive_json()
            assert error.value.code == 1008


def test_idle_socket_closes_after_session_revocation(client, db_session, student_session, monkeypatch):
    monkeypatch.setattr("app.routers.ws._SESSION_CHECK_INTERVAL", 0.05)
    token, record = student_session
    with client.websocket_connect("/ws/messages", headers=_ws_headers(token)) as ws:
        assert ws.receive_json()["type"] == "unread_sync"
        record.is_revoked = True
        db_session.commit()
        with pytest.raises(WebSocketDisconnect) as error:
            ws.receive_json()
        assert error.value.code == 1008


def test_ws_rejects_invalid_session_cookie(client: TestClient):
    """Invalid session cookie must be rejected with code 1008."""
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/messages", headers=_ws_headers("invalid-token-123")):
            pass
    assert exc_info.value.code == 1008


def test_ws_ping_pong_and_initial_unread_sync(client: TestClient, student_session):
    """Authenticated WebSocket receives initial unread_sync and replies pong to ping."""
    raw_token, _ = student_session
    with client.websocket_connect("/ws/messages", headers=_ws_headers(raw_token)) as ws:
        initial = ws.receive_json()
        assert initial["type"] == "unread_sync"
        assert initial["unread_count"] == 0
        assert initial["thread_id"] is None

        ws.send_json({"type": "ping"})
        pong = ws.receive_json()
        assert pong == {"type": "pong"}


def test_ws_send_message_and_live_unread_increment(
    client: TestClient,
    db_session: Session,
    student_session,
    tutor_session,
    student_user: User,
    tutor_user: User,
):
    """Sending a message via WS persists it and pushes new_message + exact unread_count to recipient."""
    student_token, _ = student_session
    tutor_token, _ = tutor_session
    conv = get_or_create_conversation(db_session, student_id=student_user.id)

    with client.websocket_connect("/ws/messages", headers=_ws_headers(student_token)) as ws_student:
        assert ws_student.receive_json()["type"] == "unread_sync"

        with client.websocket_connect("/ws/messages", headers=_ws_headers(tutor_token)) as ws_tutor:
            assert ws_tutor.receive_json()["type"] == "unread_sync"

            ws_student.send_json(
                {
                    "type": "send_message",
                    "thread_id": str(conv.id),
                    "content": "Live hello from student!",
                }
            )

            tutor_event = ws_tutor.receive_json()
            assert tutor_event["type"] == "new_message"
            assert tutor_event["thread_id"] == str(conv.id)
            assert tutor_event["unread_count"] == 1
            assert tutor_event["thread_unread_count"] == 1
            assert tutor_event["message"]["content"] == "Live hello from student!"
            assert tutor_event["message"]["sender_id"] == str(student_user.id)

            student_echo = ws_student.receive_json()
            assert student_echo["type"] == "new_message"
            assert student_echo["message"]["content"] == "Live hello from student!"
            assert student_echo["unread_count"] == 0

    db_session.expire_all()
    messages, _ = list_messages(db_session, conv.id)
    assert len(messages) == 1
    assert messages[0].content == "Live hello from student!"
    assert messages[0].is_read is False
    assert get_tutor_unread_count(db_session) == 1


def test_http_send_pushes_to_connected_websocket(
    client: TestClient,
    db_session: Session,
    student_session,
    tutor_session,
    student_user: User,
):
    """HTTP POST send routes also emit live new_message events over WebSocket."""
    student_token, student_rec = student_session
    tutor_token, tutor_rec = tutor_session
    conv = get_or_create_conversation(db_session, student_id=student_user.id)

    with client.websocket_connect("/ws/messages", headers=_ws_headers(tutor_token)) as ws_tutor:
        assert ws_tutor.receive_json()["type"] == "unread_sync"

        client.cookies.set(SESSION_COOKIE_NAME, student_token)
        resp = client.post(
            "/student/chat/send",
            data={"content": "HTTP message to tutor"},
            headers={"X-CSRF-Token": student_rec.csrf_token},
        )
        assert resp.status_code == 200

        tutor_event = ws_tutor.receive_json()
        assert tutor_event["type"] == "new_message"
        assert tutor_event["thread_id"] == str(conv.id)
        assert tutor_event["unread_count"] == 1
        assert tutor_event["thread_unread_count"] == 1
        assert tutor_event["message"]["content"] == "HTTP message to tutor"

    with client.websocket_connect("/ws/messages", headers=_ws_headers(student_token)) as ws_student:
        assert ws_student.receive_json()["type"] == "unread_sync"

        client.cookies.set(SESSION_COOKIE_NAME, tutor_token)
        resp = client.post(
            f"/tutor/messages/{conv.id}/send",
            data={"content": "HTTP reply from tutor"},
            headers={"X-CSRF-Token": tutor_rec.csrf_token},
        )
        assert resp.status_code == 200

        student_event = ws_student.receive_json()
        assert student_event["type"] == "new_message"
        assert student_event["thread_id"] == str(conv.id)
        assert student_event["unread_count"] == 1
        assert student_event["thread_unread_count"] == 1
        assert student_event["message"]["content"] == "HTTP reply from tutor"


def test_ws_mark_read_syncs_across_multiple_tabs_and_notifies_sender(
    client: TestClient,
    db_session: Session,
    student_session,
    tutor_session,
    student_user: User,
    tutor_user: User,
):
    """mark_read marks DB messages read, syncs unread_count=0 across all recipient tabs, and notifies sender."""
    student_token, _ = student_session
    tutor_token, _ = tutor_session
    conv = get_or_create_conversation(db_session, student_id=student_user.id)
    send_message(db_session, conv.id, sender=tutor_user, content="Unread message 1")
    send_message(db_session, conv.id, sender=tutor_user, content="Unread message 2")
    assert get_student_unread_count(db_session, student_user.id) == 2

    with client.websocket_connect("/ws/messages", headers=_ws_headers(student_token)) as ws_tab1:
        init1 = ws_tab1.receive_json()
        assert init1["type"] == "unread_sync"
        assert init1["unread_count"] == 2

        with client.websocket_connect("/ws/messages", headers=_ws_headers(student_token)) as ws_tab2:
            init2 = ws_tab2.receive_json()
            assert init2["type"] == "unread_sync"
            assert init2["unread_count"] == 2

            with client.websocket_connect("/ws/messages", headers=_ws_headers(tutor_token)) as ws_tutor:
                assert ws_tutor.receive_json()["type"] == "unread_sync"

                ws_tab1.send_json({"type": "mark_read", "thread_id": str(conv.id)})

                sync1 = ws_tab1.receive_json()
                sync2 = ws_tab2.receive_json()
                tutor_read_notice = ws_tutor.receive_json()

                assert sync1["type"] == "unread_sync"
                assert sync1["unread_count"] == 0
                assert sync1["thread_unread_count"] == 0
                assert sync1["thread_id"] == str(conv.id)

                assert sync2["type"] == "unread_sync"
                assert sync2["unread_count"] == 0
                assert sync2["thread_unread_count"] == 0
                assert sync2["thread_id"] == str(conv.id)

                assert tutor_read_notice["type"] == "messages_read"
                assert tutor_read_notice["thread_id"] == str(conv.id)
                assert tutor_read_notice["reader_id"] == str(student_user.id)

    db_session.expire_all()
    assert get_student_unread_count(db_session, student_user.id) == 0


def test_http_get_thread_pushes_unread_sync_to_ws(
    client: TestClient,
    db_session: Session,
    student_session,
    tutor_session,
    student_user: User,
    tutor_user: User,
):
    """Opening a thread via HTTP GET emits unread_sync=0 to connected WebSocket tabs."""
    student_token, _ = student_session
    conv = get_or_create_conversation(db_session, student_id=student_user.id)
    send_message(db_session, conv.id, sender=tutor_user, content="Tutor ping")
    assert get_student_unread_count(db_session, student_user.id) == 1

    with client.websocket_connect("/ws/messages", headers=_ws_headers(student_token)) as ws_student:
        init = ws_student.receive_json()
        assert init["unread_count"] == 1

        client.cookies.set(SESSION_COOKIE_NAME, student_token)
        resp = client.get("/student/chat")
        assert resp.status_code == 200

        sync = ws_student.receive_json()
        assert sync["type"] == "unread_sync"
        assert sync["unread_count"] == 0
        assert sync["thread_id"] == str(conv.id)


def test_ws_authorization_isolation_for_other_student(
    client: TestClient,
    db_session: Session,
    student_session,
    student2_session,
    student_user: User,
    tutor_user: User,
):
    """Another student cannot send_message or mark_read on someone else's thread."""
    conv1 = get_or_create_conversation(db_session, student_id=student_user.id)
    send_message(db_session, conv1.id, sender=tutor_user, content="Private tutor note")
    _, token2, _ = student2_session

    with client.websocket_connect("/ws/messages", headers=_ws_headers(token2)) as ws_other:
        assert ws_other.receive_json()["type"] == "unread_sync"

        ws_other.send_json(
            {
                "type": "send_message",
                "thread_id": str(conv1.id),
                "content": "Intruder message",
            }
        )
        err1 = ws_other.receive_json()
        assert err1["type"] == "error"

        ws_other.send_json({"type": "mark_read", "thread_id": str(conv1.id)})
        err2 = ws_other.receive_json()
        assert err2["type"] == "error"

    db_session.expire_all()
    assert get_student_unread_count(db_session, student_user.id) == 1
    msgs, _ = list_messages(db_session, conv1.id)
    assert len(msgs) == 1


def test_templates_include_ws_chat_script_and_unread_badges(
    client: TestClient,
    student_session,
    tutor_session,
):
    """Authenticated pages render ws-chat.js and data-unread-badge attributes without inline scripts."""
    student_token, _ = student_session
    client.cookies.set(SESSION_COOKIE_NAME, student_token)
    for path in ("/student/dashboard", "/student/chat"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert "/static/js/ws-chat.js" in resp.text
        assert 'data-unread-badge="1"' in resp.text

    tutor_token, _ = tutor_session
    client.cookies.set(SESSION_COOKIE_NAME, tutor_token)
    for path in ("/tutor/students", "/tutor/messages"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert "/static/js/ws-chat.js" in resp.text
        assert 'data-unread-badge="1"' in resp.text

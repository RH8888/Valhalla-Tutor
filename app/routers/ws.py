import asyncio
from typing import Any, Optional
import uuid
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.core.database import session_scope
from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.rate_limit import enforce_message_rate_limit
from app.models.message import Message
from app.models.user import User, UserRole
from app.services.auth_service import get_user_and_session_by_token
from app.services.message_service import (
    ConversationNotFoundError,
    MessagePermissionError,
    MessageValidationError,
    get_conversation_by_id,
    get_or_create_conversation,
    mark_messages_as_read,
    send_message,
)
from app.services.ws_manager import (
    build_messages_read_deliveries,
    build_new_message_deliveries,
    get_user_total_unread_count,
    ws_manager,
)

router = APIRouter(tags=["websocket"])


def _notify_offline_ws_message(
    app: Any,
    *,
    message_id: uuid.UUID,
    student_id: uuid.UUID,
    tutor_id: Optional[uuid.UUID],
    sender_id: uuid.UUID,
    sender_role: UserRole,
) -> None:
    try:
        from app.services.telegram_service import (
            notify_offline_student_message,
            notify_offline_tutor_message,
        )

        with session_scope(app) as notify_db:
            msg = notify_db.get(Message, message_id)
            sender = notify_db.get(User, sender_id)
            if msg is None or sender is None:
                return
            if sender_role == UserRole.TUTOR:
                notify_offline_tutor_message(
                    notify_db,
                    message=msg,
                    student_id=student_id,
                    sender=sender,
                )
            elif sender_role == UserRole.STUDENT:
                notify_offline_student_message(
                    notify_db,
                    message=msg,
                    tutor_id=tutor_id,
                    sender=sender,
                )
    except Exception:
        pass


@router.websocket("/ws/messages")
async def websocket_messages(websocket: WebSocket):
    """Authenticated real-time messaging WebSocket endpoint for students and tutors."""
    token = websocket.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        await websocket.close(code=1008)
        return

    user_id: Optional[uuid.UUID] = None
    user_role: Optional[UserRole] = None
    initial_unread = 0
    with session_scope(websocket.app) as db:
        user, session_obj = get_user_and_session_by_token(db, token)
        if user and session_obj and user.is_active:
            user_id = user.id
            user_role = user.role
            initial_unread = get_user_total_unread_count(db, user)

    if user_id is None or user_role is None:
        await websocket.close(code=1008)
        return

    await websocket.accept()
    raw_visible = (websocket.query_params.get("visible") or "").strip().lower()
    raw_thread = (websocket.query_params.get("thread_id") or "").strip() or None
    init_visible = raw_visible in ("1", "true", "yes") if raw_visible else False
    await ws_manager.connect(
        user_id,
        websocket,
        visible=init_visible,
        active_thread_id=raw_thread,
    )

    try:
        # Send initial unread count snapshot upon connect / reconnect
        await websocket.send_json(
            {
                "type": "unread_sync",
                "thread_id": None,
                "unread_count": initial_unread,
                "thread_unread_count": 0,
            }
        )

        while True:
            data = await websocket.receive_json()
            if not isinstance(data, dict):
                continue

            msg_type = data.get("type")
            if msg_type == "ping":
                await websocket.send_json({"type": "pong"})
                continue

            if msg_type == "presence":
                ws_manager.set_presence(
                    websocket,
                    visible=bool(data.get("visible")),
                    active_thread_id=data.get("active_thread_id"),
                )
                continue

            if msg_type == "mark_read":
                raw_thread_id = data.get("thread_id")
                if not raw_thread_id:
                    continue
                try:
                    conv_id = uuid.UUID(str(raw_thread_id))
                except (TypeError, ValueError):
                    await websocket.send_json({"type": "error", "detail": "Invalid thread_id"})
                    continue

                try:
                    with session_scope(websocket.app) as db:
                        user = db.get(User, user_id)
                        if not user or not user.is_active:
                            await websocket.close(code=1008)
                            return
                        mark_messages_as_read(db, conversation_id=conv_id, reader=user)
                        deliveries = build_messages_read_deliveries(db, conv_id, user)
                    for uid, payload in deliveries:
                        await ws_manager.send_to_user(uid, payload)
                except (ConversationNotFoundError, MessagePermissionError) as exc:
                    await websocket.send_json({"type": "error", "detail": str(exc)})
                continue

            if msg_type == "send_message":
                content = data.get("content")
                raw_thread_id = data.get("thread_id")
                raw_student_id = data.get("student_id")

                try:
                    enforce_message_rate_limit(f"user_{user_id}")
                    msg_id: Optional[uuid.UUID] = None
                    conv_student_id: Optional[uuid.UUID] = None
                    conv_tutor_id: Optional[uuid.UUID] = None
                    deliveries = []

                    with session_scope(websocket.app) as db:
                        user = db.get(User, user_id)
                        if not user or not user.is_active:
                            await websocket.close(code=1008)
                            return

                        conv = None
                        if raw_thread_id:
                            conv_id = uuid.UUID(str(raw_thread_id))
                            conv = get_conversation_by_id(db, conv_id, user=user)
                        elif user.role == UserRole.STUDENT:
                            conv = get_or_create_conversation(db, student_id=user.id)
                        elif user.role == UserRole.TUTOR and raw_student_id:
                            st_id = uuid.UUID(str(raw_student_id))
                            conv = get_or_create_conversation(db, student_id=st_id, tutor_id=user.id)

                        if not conv:
                            await websocket.send_json({"type": "error", "detail": "Conversation not found"})
                            continue

                        msg = send_message(
                            db,
                            conversation_id=conv.id,
                            sender=user,
                            content=content,
                        )
                        msg_id = msg.id
                        conv_student_id = conv.student_id
                        conv_tutor_id = conv.tutor_id
                        deliveries = build_new_message_deliveries(db, msg, user)

                    for uid, payload in deliveries:
                        await ws_manager.send_to_user(uid, payload)

                    if msg_id is not None and conv_student_id is not None:
                        await asyncio.to_thread(
                            _notify_offline_ws_message,
                            websocket.app,
                            message_id=msg_id,
                            student_id=conv_student_id,
                            tutor_id=conv_tutor_id,
                            sender_id=user_id,
                            sender_role=user_role,
                        )
                except (ValueError, TypeError):
                    await websocket.send_json({"type": "error", "detail": "Invalid identifier"})
                except (ConversationNotFoundError, MessagePermissionError, MessageValidationError) as exc:
                    await websocket.send_json({"type": "error", "detail": str(exc)})
                except Exception as exc:
                    await websocket.send_json({"type": "error", "detail": str(exc)})
                continue

    except WebSocketDisconnect:
        pass
    finally:
        ws_manager.disconnect(user_id, websocket)

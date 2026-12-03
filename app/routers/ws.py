import asyncio
import uuid
from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import SESSION_COOKIE_NAME
from app.core.rate_limit import enforce_message_rate_limit
from app.models.user import UserRole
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
    get_user_total_unread_count,
    notify_messages_read,
    notify_new_message,
    ws_manager,
)

router = APIRouter(tags=["websocket"])


@router.websocket("/ws/messages")
async def websocket_messages(
    websocket: WebSocket,
    db: Session = Depends(get_db),
):
    """Authenticated real-time messaging WebSocket endpoint for students and tutors."""
    token = websocket.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        await websocket.close(code=1008)
        return

    user, session_obj = get_user_and_session_by_token(db, token)
    if not user or not session_obj or not user.is_active:
        await websocket.close(code=1008)
        return

    await websocket.accept()
    raw_visible = (websocket.query_params.get("visible") or "").strip().lower()
    raw_thread = (websocket.query_params.get("thread_id") or "").strip() or None
    init_visible = raw_visible in ("1", "true", "yes") if raw_visible else False
    await ws_manager.connect(
        user.id,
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
                "unread_count": get_user_total_unread_count(db, user),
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
                    mark_messages_as_read(db, conversation_id=conv_id, reader=user)
                    await notify_messages_read(db, conv_id, user)
                except (ConversationNotFoundError, MessagePermissionError) as exc:
                    await websocket.send_json({"type": "error", "detail": str(exc)})
                continue

            if msg_type == "send_message":
                content = data.get("content")
                raw_thread_id = data.get("thread_id")
                raw_student_id = data.get("student_id")

                try:
                    enforce_message_rate_limit(f"user_{user.id}")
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
                    await notify_new_message(db, msg, user)
                    if user.role == UserRole.TUTOR:
                        try:
                            from app.services.telegram_service import notify_offline_tutor_message

                            await asyncio.to_thread(
                                notify_offline_tutor_message,
                                db,
                                message=msg,
                                student_id=conv.student_id,
                                sender=user,
                            )
                        except Exception:
                            pass
                    elif user.role == UserRole.STUDENT:
                        try:
                            from app.services.telegram_service import notify_offline_student_message

                            await asyncio.to_thread(
                                notify_offline_student_message,
                                db,
                                message=msg,
                                tutor_id=conv.tutor_id,
                                sender=user,
                            )
                        except Exception:
                            pass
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
        ws_manager.disconnect(user.id, websocket)

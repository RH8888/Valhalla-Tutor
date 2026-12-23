import asyncio
import logging
import uuid
from typing import Any, Optional
from urllib.parse import SplitResult, urlsplit

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import session_scope
from app.core.rate_limit import enforce_message_rate_limit
from app.models.message import Message
from app.models.user import User, UserRole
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
    get_websocket_user,
    ws_manager,
)

router = APIRouter(tags=["websocket"])
logger = logging.getLogger(__name__)
_SESSION_CHECK_INTERVAL = 30


def _origin_key(url: SplitResult) -> Optional[tuple[str, str, int]]:
    if url.scheme not in ("http", "https") or not url.hostname or url.username is not None:
        return None
    default_port = 443 if url.scheme == "https" else 80
    return url.scheme, url.hostname, url.port if url.port is not None else default_port


def _has_allowed_origin(websocket: WebSocket) -> bool:
    origins = websocket.headers.getlist("origin")
    if len(origins) != 1 or any(char.isspace() for char in origins[0]):
        return False
    try:
        origin = urlsplit(origins[0])
        if origin.path or "?" in origins[0] or "#" in origins[0] or origin.netloc.endswith(":"):
            return False
        public_url = settings.PUBLIC_BASE_URL
        if not public_url:
            scheme = "https" if websocket.url.scheme == "wss" else "http"
            public_url = f"{scheme}://{websocket.url.netloc}"
        expected = _origin_key(urlsplit(public_url))
        return expected is not None and _origin_key(origin) == expected
    except ValueError:
        return False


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


def _send_chat_message(db: Session, user: User, data: dict):
    enforce_message_rate_limit(f"user_{user.id}")
    thread_id = data.get("thread_id")
    student_id = data.get("student_id")
    if thread_id:
        conversation = get_conversation_by_id(db, uuid.UUID(str(thread_id)), user=user)
    elif user.role == UserRole.STUDENT:
        conversation = get_or_create_conversation(db, student_id=user.id)
    elif user.role == UserRole.TUTOR and student_id:
        conversation = get_or_create_conversation(
            db,
            student_id=uuid.UUID(str(student_id)),
            tutor_id=user.id,
            actor=user,
        )
    else:
        raise ConversationNotFoundError("Conversation not found")

    if conversation is None:
        raise ConversationNotFoundError("Conversation not found")
    message = send_message(db, conversation_id=conversation.id, sender=user, content=data.get("content"))
    deliveries = build_new_message_deliveries(db, message, user)
    return deliveries, {
        "message_id": message.id,
        "student_id": conversation.student_id,
        "tutor_id": conversation.tutor_id,
        "sender_id": user.id,
        "sender_role": user.role,
    }


@router.websocket("/ws/messages")
async def websocket_messages(websocket: WebSocket):
    """Authenticate each action and keep database sessions shorter than the socket lifetime."""
    if not _has_allowed_origin(websocket) or websocket.query_params.get("_pv"):
        await websocket.close(code=1008)
        return
    with session_scope(websocket.app) as db:
        user = get_websocket_user(db, websocket)
        if user is None:
            await websocket.close(code=1008)
            return
        if user.role == UserRole.TUTOR:
            from app.services.rbac_service import user_has_permission

            if not user_has_permission(db, user, "chat.view"):
                await websocket.close(code=1008)
                return
        user_id = user.id
        unread = get_user_total_unread_count(db, user)

    await websocket.accept()
    await ws_manager.connect(
        user_id,
        websocket,
        visible=websocket.query_params.get("visible", "").strip().lower() in ("1", "true", "yes"),
        active_thread_id=websocket.query_params.get("thread_id"),
    )
    try:
        if not await ws_manager.send_authenticated(user_id, websocket, {
            "type": "unread_sync", "thread_id": None, "unread_count": unread, "thread_unread_count": 0,
        }):
            return
        while True:
            try:
                data = await asyncio.wait_for(websocket.receive_json(), timeout=_SESSION_CHECK_INTERVAL)
            except TimeoutError:
                data = None
            except ValueError:
                await ws_manager.close_socket(user_id, websocket, 1003)
                return

            deliveries = []
            notification = None
            response = None
            message_type = data.get("type") if isinstance(data, dict) else None
            try:
                with session_scope(websocket.app) as db:
                    user = get_websocket_user(db, websocket)
                    if user is None or user.id != user_id:
                        await ws_manager.close_socket(user_id, websocket, 1008)
                        return
                    if user.role == UserRole.TUTOR:
                        from app.services.rbac_service import user_has_permission

                        if not user_has_permission(db, user, "chat.view"):
                            await ws_manager.close_socket(user_id, websocket, 1008)
                            return
                    if message_type == "ping":
                        response = {"type": "pong"}
                    elif message_type == "presence":
                        ws_manager.set_presence(
                            websocket, visible=bool(data.get("visible")), active_thread_id=data.get("active_thread_id"),
                        )
                    elif message_type == "mark_read" and data.get("thread_id"):
                        conversation_id = uuid.UUID(str(data["thread_id"]))
                        mark_messages_as_read(db, conversation_id=conversation_id, reader=user)
                        deliveries = build_messages_read_deliveries(db, conversation_id, user)
                    elif message_type == "send_message":
                        deliveries, notification = _send_chat_message(db, user, data)
            except (ConversationNotFoundError, MessagePermissionError, MessageValidationError) as exc:
                response = {"type": "error", "detail": str(exc)}
            except HTTPException as exc:
                response = {"type": "error", "detail": exc.detail}
            except (TypeError, ValueError):
                detail = "Invalid thread_id" if message_type == "mark_read" else "Invalid identifier"
                response = {"type": "error", "detail": detail}

            if response is not None:
                await websocket.send_json(response)
            for recipient_id, payload in deliveries:
                await ws_manager.send_to_user(recipient_id, payload)
            if notification is not None:
                await asyncio.to_thread(_notify_offline_ws_message, websocket.app, **notification)
    except WebSocketDisconnect:
        pass
    except SQLAlchemyError as exc:
        logger.warning("Messaging WebSocket database operation failed.")
        try:
            from app.models.bug_report import ErrorSource
            from app.services.bug_reporting_service import record_automatic_error

            with session_scope(websocket.app) as cap_db:
                record_automatic_error(
                    cap_db,
                    source=ErrorSource.WEBSOCKET.value,
                    exception_type=type(exc).__name__,
                    route_template="/ws/messages",
                    exc=exc,
                    context={"ws_event_type": "database_error"},
                )
        except Exception:
            pass
        await ws_manager.close_socket(user_id, websocket, 1011)
    except Exception as exc:
        logger.warning("Unexpected messaging WebSocket failure (%s).", type(exc).__name__)
        try:
            from app.models.bug_report import ErrorSource
            from app.services.bug_reporting_service import record_automatic_error

            with session_scope(websocket.app) as cap_db:
                record_automatic_error(
                    cap_db,
                    source=ErrorSource.WEBSOCKET.value,
                    exception_type=type(exc).__name__,
                    route_template="/ws/messages",
                    exc=exc,
                    context={"ws_event_type": "unhandled_ws_error"},
                )
        except Exception:
            pass
        await ws_manager.close_socket(user_id, websocket, 1011)
    finally:
        ws_manager.disconnect(user_id, websocket)

import asyncio
import threading
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple

from fastapi import WebSocket, WebSocketDisconnect
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.database import session_scope
from app.core.dependencies import SESSION_COOKIE_NAME
from app.models.message import Conversation, Message
from app.models.user import User, UserRole
from app.services.auth_service import get_user_and_session_by_token
from app.services.message_service import (
    get_conversation_by_id,
    get_student_unread_count,
    get_tutor_unread_count,
)


def get_websocket_user(db: Session, websocket: WebSocket) -> Optional[User]:
    token = websocket.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return None
    user, session = get_user_and_session_by_token(db, token)
    return user if session else None


class ConnectionManager:
    """In-memory WebSocket connection registry supporting multi-tab delivery per user."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._connections: Dict[str, Set[WebSocket]] = {}
        self._presence: Dict[WebSocket, Tuple[bool, Optional[str]]] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        with self._lock:
            self._loop = loop

    async def connect(
        self,
        user_id: Any,
        websocket: WebSocket,
        *,
        visible: Optional[bool] = None,
        active_thread_id: Optional[str] = None,
    ) -> None:
        try:
            self.set_loop(asyncio.get_running_loop())
        except RuntimeError:
            pass
        key = str(user_id)
        with self._lock:
            if key not in self._connections:
                self._connections[key] = set()
            self._connections[key].add(websocket)
            if visible is not None or active_thread_id is not None:
                clean_tid = str(active_thread_id).strip() if active_thread_id else None
                self._presence[websocket] = (
                    True if visible is None else bool(visible),
                    clean_tid or None,
                )

    def set_presence(
        self,
        websocket: WebSocket,
        *,
        visible: bool,
        active_thread_id: Optional[str] = None,
    ) -> None:
        clean_tid = str(active_thread_id).strip() if active_thread_id else None
        with self._lock:
            self._presence[websocket] = (bool(visible), clean_tid or None)

    def disconnect(self, user_id: Any, websocket: WebSocket) -> None:
        key = str(user_id)
        with self._lock:
            self._presence.pop(websocket, None)
            sockets = self._connections.get(key)
            if not sockets:
                return
            sockets.discard(websocket)
            if not sockets:
                self._connections.pop(key, None)

    def get_user_sockets(self, user_id: Any) -> List[WebSocket]:
        key = str(user_id)
        with self._lock:
            return list(self._connections.get(key, set()))

    def is_user_actively_viewing_thread(self, user_id: Any, thread_id: Any, *, db: Session) -> bool:
        """
        Check that a visible tab still belongs to a valid session before suppressing notifications.
        """
        target_tid = str(thread_id) if thread_id is not None else ""
        key = str(user_id)
        with self._lock:
            sockets = self._connections.get(key)
            if not sockets:
                return False
            visible_sockets = [
                ws for ws in sockets if self._presence.get(ws) == (True, target_tid)
            ]
        for ws in visible_sockets:
            user = get_websocket_user(db, ws)
            if user is not None and str(user.id) == key:
                return True
        return False

    def _has_valid_session(self, user_id: Any, websocket: WebSocket) -> bool:
        with session_scope(websocket.app) as db:
            user = get_websocket_user(db, websocket)
            if user is None or str(user.id) != str(user_id):
                return False
            if user.role == UserRole.TUTOR:
                from app.services.rbac_service import user_has_permission

                if not user_has_permission(db, user, "chat.view"):
                    return False
            return True

    async def close_socket(self, user_id: Any, websocket: WebSocket, code: int) -> None:
        self.disconnect(user_id, websocket)
        try:
            await websocket.close(code=code)
        except (RuntimeError, OSError, WebSocketDisconnect):
            pass

    async def send_authenticated(
        self, user_id: Any, websocket: WebSocket, payload: Dict[str, Any],
    ) -> bool:
        try:
            valid = self._has_valid_session(user_id, websocket)
        except SQLAlchemyError:
            await self.close_socket(user_id, websocket, 1011)
            return False
        if not valid:
            await self.close_socket(user_id, websocket, 1008)
            return False
        try:
            await websocket.send_json(payload)
        except Exception:
            self.disconnect(user_id, websocket)
            return False
        return True

    async def send_to_user(self, user_id: Any, payload: Dict[str, Any]) -> None:
        for ws in self.get_user_sockets(user_id):
            await self.send_authenticated(user_id, ws, payload)

    def emit_to_user_sync(self, user_id: Any, payload: Dict[str, Any]) -> None:
        """Schedule a WebSocket JSON push from synchronous HTTP route handlers."""
        with self._lock:
            loop = self._loop
            has_sockets = bool(self._connections.get(str(user_id)))
        if not has_sockets or loop is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None

        if running is loop:
            loop.create_task(self.send_to_user(user_id, payload))
        else:
            try:
                asyncio.run_coroutine_threadsafe(self.send_to_user(user_id, payload), loop)
            except Exception:
                pass


ws_manager = ConnectionManager()


def get_thread_unread_count(
    db: Session,
    conversation_id: uuid.UUID,
    reader_id: uuid.UUID,
) -> int:
    count = db.execute(
        select(func.count(Message.id)).where(
            Message.conversation_id == conversation_id,
            Message.sender_id != reader_id,
            Message.is_read.is_(False),
        )
    ).scalar()
    return int(count or 0)


def get_user_total_unread_count(db: Session, user: User) -> int:
    if user.role == UserRole.STUDENT:
        return int(get_student_unread_count(db, student_id=user.id))
    from app.services.rbac_service import get_accessible_student_ids, user_has_permission

    if not user_has_permission(db, user, "chat.view"):
        return 0
    accessible = get_accessible_student_ids(db, user, permission_key="chat.view")
    return int(get_tutor_unread_count(db, accessible_student_ids=accessible))


def serialize_ws_message(msg: Message, sender: User) -> Dict[str, Any]:
    role_val = sender.role.value if hasattr(sender.role, "value") else str(sender.role)
    return {
        "id": str(msg.id),
        "thread_id": str(msg.conversation_id),
        "sender_id": str(msg.sender_id),
        "sender_name": sender.full_name,
        "sender_role": role_val,
        "content": msg.content or "",
        "attachment_kind": msg.attachment_kind,
        "attachment_name": msg.attachment_name,
        "attachment_size": msg.attachment_size,
        "voice_duration_seconds": msg.voice_duration_seconds,
        "is_read": bool(msg.is_read),
        "created_at": msg.created_at.isoformat(),
    }


def _resolve_recipients_for_conversation(
    db: Session,
    conv: Conversation,
    sender: User,
) -> List[User]:
    """Return recipient User(s) for a conversation message."""
    if sender.id == conv.student_id:
        from app.services.rbac_service import get_staff_users_with_permission

        return get_staff_users_with_permission(db, "chat.view", student_id=conv.student_id)
    student = conv.student or db.get(User, conv.student_id)
    return [student] if student else []


def build_new_message_deliveries(
    db: Session,
    msg: Message,
    sender: User,
) -> List[tuple[uuid.UUID, Dict[str, Any]]]:
    """Build `(target_user_id, payload)` pairs for recipient(s) and sender's other tabs."""
    conv = get_conversation_by_id(db, msg.conversation_id)
    if not conv:
        return []

    msg_dict = serialize_ws_message(msg, sender)
    deliveries: List[tuple[uuid.UUID, Dict[str, Any]]] = []

    recipients = _resolve_recipients_for_conversation(db, conv, sender)
    for rec in recipients:
        total_unread = get_user_total_unread_count(db, rec)
        thread_unread = get_thread_unread_count(db, conv.id, rec.id)
        deliveries.append(
            (
                rec.id,
                {
                    "type": "new_message",
                    "thread_id": str(conv.id),
                    "student_id": str(conv.student_id),
                    "message": msg_dict,
                    "unread_count": total_unread,
                    "thread_unread_count": thread_unread,
                },
            )
        )

    sender_total = get_user_total_unread_count(db, sender)
    sender_thread_unread = get_thread_unread_count(db, conv.id, sender.id)
    deliveries.append(
        (
            sender.id,
            {
                "type": "new_message",
                "thread_id": str(conv.id),
                "student_id": str(conv.student_id),
                "message": msg_dict,
                "unread_count": sender_total,
                "thread_unread_count": sender_thread_unread,
            },
        )
    )
    return deliveries


def build_messages_read_deliveries(
    db: Session,
    conversation_id: uuid.UUID,
    reader: User,
) -> List[tuple[uuid.UUID, Dict[str, Any]]]:
    """Build `unread_sync` payload for reader's tabs and `messages_read` for the other participant."""
    conv = get_conversation_by_id(db, conversation_id)
    if not conv:
        return []

    total_unread = get_user_total_unread_count(db, reader)
    deliveries: List[tuple[uuid.UUID, Dict[str, Any]]] = [
        (
            reader.id,
            {
                "type": "unread_sync",
                "thread_id": str(conv.id),
                "student_id": str(conv.student_id),
                "unread_count": total_unread,
                "thread_unread_count": 0,
            },
        )
    ]

    others = _resolve_recipients_for_conversation(db, conv, reader)
    for other in others:
        deliveries.append(
            (
                other.id,
                {
                    "type": "messages_read",
                    "thread_id": str(conv.id),
                    "student_id": str(conv.student_id),
                    "reader_id": str(reader.id),
                },
            )
        )
    return deliveries


async def notify_new_message(db: Session, msg: Message, sender: User) -> None:
    for uid, payload in build_new_message_deliveries(db, msg, sender):
        await ws_manager.send_to_user(uid, payload)


def notify_new_message_sync(db: Session, msg: Message, sender: User) -> None:
    for uid, payload in build_new_message_deliveries(db, msg, sender):
        ws_manager.emit_to_user_sync(uid, payload)


async def notify_messages_read(db: Session, conversation_id: uuid.UUID, reader: User) -> None:
    for uid, payload in build_messages_read_deliveries(db, conversation_id, reader):
        await ws_manager.send_to_user(uid, payload)


def notify_messages_read_sync(db: Session, conversation_id: uuid.UUID, reader: User) -> None:
    for uid, payload in build_messages_read_deliveries(db, conversation_id, reader):
        ws_manager.emit_to_user_sync(uid, payload)

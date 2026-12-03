import asyncio
import threading
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple

from fastapi import WebSocket
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.message import Conversation, Message
from app.models.user import User, UserRole
from app.services.message_service import (
    get_conversation_by_id,
    get_student_unread_count,
    get_tutor_unread_count,
)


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

    def is_user_actively_viewing_thread(self, user_id: Any, thread_id: Any) -> bool:
        """
        Return True only when the user has at least one visible tab actively open on `thread_id`
        (or a legacy test socket without presence metadata).
        """
        target_tid = str(thread_id) if thread_id is not None else ""
        key = str(user_id)
        with self._lock:
            sockets = self._connections.get(key)
            if not sockets:
                return False
            for ws in sockets:
                info = self._presence.get(ws)
                if info is None:
                    return True
                is_visible, active_tid = info
                if is_visible and active_tid and active_tid == target_tid:
                    return True
            return False

    async def send_to_user(self, user_id: Any, payload: Dict[str, Any]) -> None:
        sockets = self.get_user_sockets(user_id)
        if not sockets:
            return
        dead: List[WebSocket] = []
        for ws in sockets:
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(user_id, ws)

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
    return int(get_tutor_unread_count(db, tutor_id=user.id))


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
        if conv.tutor is not None:
            return [conv.tutor]
        if conv.tutor_id is not None:
            t = db.get(User, conv.tutor_id)
            return [t] if t else []
        tutors = list(
            db.execute(
                select(User).where(User.role == UserRole.TUTOR, User.is_active.is_(True))
            ).scalars().all()
        )
        return tutors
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

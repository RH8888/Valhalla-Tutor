import uuid
from datetime import datetime
from typing import List, Optional, Tuple
from sqlalchemy import func, select, or_
from sqlalchemy.orm import Session, joinedload

from app.core.storage import delete_stored_file
from app.core.timezone import now_utc
from app.models.message import Conversation, Message
from app.models.user import User, UserRole


class MessageError(Exception):
    """Base exception for messaging errors."""
    pass


class ConversationNotFoundError(MessageError):
    pass


class MessageValidationError(MessageError):
    pass


class MessagePermissionError(MessageError):
    pass


class MessageNotFoundError(MessageError):
    pass


def _staff_can_access_conversation(
    db: Session,
    staff: User,
    student_id: uuid.UUID,
    permission_key: str,
) -> bool:
    from app.services.rbac_service import can_access_student

    return can_access_student(db, staff, student_id, permission_key=permission_key)


def get_or_create_conversation(
    db: Session,
    student_id: uuid.UUID,
    tutor_id: Optional[uuid.UUID] = None,
    commit: bool = True,
    actor: Optional[User] = None,
) -> Conversation:
    """Retrieve existing conversation for student, or create a new one."""
    if actor is not None and actor.role == UserRole.TUTOR:
        if not _staff_can_access_conversation(db, actor, student_id, "chat.view"):
            raise MessagePermissionError("Access denied to this student's conversation.")

    conv = db.execute(
        select(Conversation)
        .where(Conversation.student_id == student_id)
        .options(joinedload(Conversation.student), joinedload(Conversation.tutor))
    ).scalar_one_or_none()

    if conv:
        if actor is None and tutor_id and conv.tutor_id and conv.tutor_id != tutor_id:
            raise MessagePermissionError("Conversation is owned by another tutor.")
        if tutor_id and not conv.tutor_id:
            conv.tutor_id = tutor_id
            if commit:
                db.commit()
                db.refresh(conv)
            else:
                db.flush()
        return conv

    # Verify student exists
    student = db.get(User, student_id)
    if not student or student.role != UserRole.STUDENT:
        raise ConversationNotFoundError("Student not found or invalid role")

    conv = Conversation(
        student_id=student_id,
        tutor_id=tutor_id,
        created_at=now_utc(),
        updated_at=now_utc(),
    )
    db.add(conv)
    if commit:
        db.commit()
        db.refresh(conv)
    else:
        db.flush()
    return conv


def get_conversation_by_id(
    db: Session,
    conversation_id: uuid.UUID,
    user: Optional[User] = None,
) -> Optional[Conversation]:
    """Retrieve conversation by ID with student and tutor loaded, optionally scoped to user."""
    query = (
        select(Conversation)
        .where(Conversation.id == conversation_id)
        .options(joinedload(Conversation.student), joinedload(Conversation.tutor))
    )
    if user is not None:
        if user.role == UserRole.STUDENT:
            query = query.where(Conversation.student_id == user.id)
        elif user.role == UserRole.TUTOR:
            from app.services.rbac_service import get_accessible_student_ids, user_has_permission

            if not user_has_permission(db, user, "chat.view"):
                return None
            accessible = get_accessible_student_ids(db, user, permission_key="chat.view")
            if accessible is not None:
                if not accessible:
                    return None
                query = query.where(Conversation.student_id.in_(list(accessible)))
    return db.execute(query).scalar_one_or_none()


def get_conversation_by_student_id(
    db: Session,
    student_id: uuid.UUID,
    user: Optional[User] = None,
    tutor_id: Optional[uuid.UUID] = None,
) -> Optional[Conversation]:
    """Retrieve conversation by student ID with student and tutor loaded, optionally scoped to user/tutor."""
    query = (
        select(Conversation)
        .where(Conversation.student_id == student_id)
        .options(joinedload(Conversation.student), joinedload(Conversation.tutor))
    )
    effective_tutor_id = tutor_id or (user.id if user and user.role == UserRole.TUTOR else None)
    if user and user.role == UserRole.STUDENT and user.id != student_id:
        return None
    if effective_tutor_id is not None:
        query = query.where(or_(Conversation.tutor_id == effective_tutor_id, Conversation.tutor_id.is_(None)))
    return db.execute(query).scalar_one_or_none()


def send_message(
    db: Session,
    conversation_id: uuid.UUID,
    sender: User,
    content: Optional[str] = None,
    attachment_path: Optional[str] = None,
    attachment_name: Optional[str] = None,
    attachment_mime: Optional[str] = None,
    attachment_size: Optional[int] = None,
    attachment_kind: Optional[str] = None,
    voice_duration_seconds: Optional[int] = None,
    commit: bool = True,
) -> Message:
    """Validate and send a text, file, image, or voice message in the conversation."""
    content_stripped = (content or "").strip()
    if not content_stripped and not attachment_path:
        raise MessageValidationError("Message content cannot be empty.")
    if len(content_stripped) > 5000:
        raise MessageValidationError("Message cannot exceed 5,000 characters.")

    conv = get_conversation_by_id(db, conversation_id)
    if not conv:
        raise ConversationNotFoundError("Conversation does not exist.")

    # Authorization check
    if sender.role == UserRole.STUDENT and sender.id != conv.student_id:
        raise MessagePermissionError("Students cannot send messages to other conversations.")

    if sender.role == UserRole.TUTOR:
        if not _staff_can_access_conversation(db, sender, conv.student_id, "chat.send"):
            raise MessagePermissionError("Permission denied or student is outside your assigned scope.")

    # If tutor sends message and conversation has no tutor assigned yet, assign them
    if sender.role == UserRole.TUTOR and not conv.tutor_id:
        conv.tutor_id = sender.id

    msg_now = now_utc()
    message = Message(
        conversation_id=conversation_id,
        sender_id=sender.id,
        content=content_stripped,
        attachment_path=attachment_path,
        attachment_name=attachment_name,
        attachment_mime=attachment_mime,
        attachment_size=attachment_size,
        attachment_kind=attachment_kind,
        voice_duration_seconds=voice_duration_seconds,
        is_read=False,
        created_at=msg_now,
    )
    conv.last_message_at = msg_now
    conv.updated_at = msg_now

    db.add(message)
    if commit:
        db.commit()
        db.refresh(message)
    else:
        db.flush()
    return message


def get_message_for_user(
    db: Session,
    message_id: uuid.UUID,
    user: User,
) -> Message:
    """Retrieve a message while enforcing conversation access permissions."""
    msg = db.execute(
        select(Message)
        .options(joinedload(Message.conversation), joinedload(Message.sender))
        .where(Message.id == message_id)
    ).scalar_one_or_none()
    if not msg or not msg.conversation:
        raise MessageNotFoundError("Message not found.")
    conv = msg.conversation
    if user.role == UserRole.STUDENT and conv.student_id != user.id:
        raise MessagePermissionError("Access denied to message.")
    if user.role == UserRole.TUTOR:
        required_perm = "chat.attachments" if msg.attachment_path else "chat.view"
        if not _staff_can_access_conversation(db, user, conv.student_id, required_perm) and not (
            msg.attachment_path and _staff_can_access_conversation(db, user, conv.student_id, "chat.send") and msg.sender_id == user.id
        ):
            raise MessagePermissionError("Access denied to message.")
    return msg


def edit_message(
    db: Session,
    message_id: uuid.UUID,
    editor: User,
    content: Optional[str],
    commit: bool = True,
) -> Message:
    """Edit a message's text/caption if owned by editor."""
    msg = get_message_for_user(db, message_id, editor)
    if editor.role == UserRole.TUTOR and not _staff_can_access_conversation(db, editor, msg.conversation.student_id, "chat.send"):
        raise MessagePermissionError("Permission to modify messages for this student is required.")
    if msg.sender_id != editor.id:
        raise MessagePermissionError("You can only edit your own messages.")

    content_stripped = (content or "").strip()
    if not content_stripped and not msg.attachment_path:
        raise MessageValidationError("Message content cannot be empty.")
    if len(content_stripped) > 5000:
        raise MessageValidationError("Message cannot exceed 5,000 characters.")

    edit_now = now_utc()
    msg.content = content_stripped
    msg.edited_at = edit_now
    msg.conversation.updated_at = edit_now

    if commit:
        db.commit()
        db.refresh(msg)
    else:
        db.flush()
    return msg


def delete_message(
    db: Session,
    message_id: uuid.UUID,
    actor: User,
    commit: bool = True,
) -> uuid.UUID:
    """Delete a message (and any attachment on disk) if owned by actor. Returns conversation_id."""
    msg = get_message_for_user(db, message_id, actor)
    if actor.role == UserRole.TUTOR and not _staff_can_access_conversation(db, actor, msg.conversation.student_id, "chat.send"):
        raise MessagePermissionError("Permission to modify messages for this student is required.")
    if msg.sender_id != actor.id:
        raise MessagePermissionError("You can only delete your own messages.")

    conv = msg.conversation
    conv_id = conv.id
    attachment_path = msg.attachment_path

    db.delete(msg)
    db.flush()

    latest_ts = db.execute(
        select(func.max(Message.created_at)).where(Message.conversation_id == conv_id)
    ).scalar()
    conv.last_message_at = latest_ts
    conv.updated_at = now_utc()

    if commit:
        db.commit()

    delete_stored_file(attachment_path)
    return conv_id


def get_conversation_sync_state(
    db: Session,
    conversation_id: uuid.UUID,
    user: User,
    message_ids: List[uuid.UUID],
) -> dict:
    """Return read receipts, edits, and surviving IDs for currently visible messages."""
    conv = get_conversation_by_id(db, conversation_id, user=user)
    if not conv:
        raise ConversationNotFoundError("Conversation does not exist.")
    if not message_ids:
        return {"read_ids": [], "existing_ids": [], "edited": {}}

    rows = db.execute(
        select(Message.id, Message.sender_id, Message.is_read, Message.content, Message.edited_at)
        .where(
            Message.conversation_id == conversation_id,
            Message.id.in_(message_ids[:100]),
        )
    ).all()

    read_ids = [str(mid) for mid, s_id, is_r, _, _ in rows if s_id == user.id and is_r]
    existing_ids = [str(mid) for mid, _, _, _, _ in rows]
    edited = {
        str(mid): {"content": content, "edited_at": ed_at.isoformat()}
        for mid, _, _, content, ed_at in rows
        if ed_at is not None
    }
    return {"read_ids": read_ids, "existing_ids": existing_ids, "edited": edited}


def list_messages(
    db: Session,
    conversation_id: uuid.UUID,
    limit: int = 50,
    before: Optional[datetime] = None,
    after: Optional[datetime] = None,
    user: Optional[User] = None,
) -> Tuple[List[Message], bool]:
    """
    List messages in chronological order.
    Returns (messages, has_older_messages).
    """
    if user is not None:
        conv = get_conversation_by_id(db, conversation_id)
        if not conv:
            raise ConversationNotFoundError("Conversation does not exist.")
        if user.role == UserRole.STUDENT and conv.student_id != user.id:
            raise MessagePermissionError("Access denied to conversation.")
        if user.role == UserRole.TUTOR and not _staff_can_access_conversation(db, user, conv.student_id, "chat.view"):
            raise MessagePermissionError("Access denied to conversation.")

    query = (
        select(Message)
        .where(Message.conversation_id == conversation_id)
        .options(joinedload(Message.sender))
    )

    if after:
        # Polling new messages: strictly after timestamp, chronological asc
        query = query.where(Message.created_at > after).order_by(Message.created_at.asc())
        messages = list(db.execute(query).scalars().all())
        return messages, False

    if before:
        # Paginating backwards: messages strictly before timestamp
        query = query.where(Message.created_at < before).order_by(Message.created_at.desc()).limit(limit + 1)
        res = list(db.execute(query).scalars().all())
        has_older = len(res) > limit
        messages = res[:limit]
        messages.reverse()
        return messages, has_older

    # Default initial load: get latest 'limit' messages
    query = query.order_by(Message.created_at.desc()).limit(limit + 1)
    res = list(db.execute(query).scalars().all())
    has_older = len(res) > limit
    messages = res[:limit]
    messages.reverse()
    return messages, has_older


def mark_messages_as_read(
    db: Session,
    conversation_id: uuid.UUID,
    reader: User,
) -> int:
    """Mark incoming messages in the conversation as read by the reader."""
    conv = get_conversation_by_id(db, conversation_id)
    if not conv:
        raise ConversationNotFoundError("Conversation does not exist.")
    if reader.role == UserRole.STUDENT and conv.student_id != reader.id:
        raise MessagePermissionError("Access denied to conversation.")
    if reader.role == UserRole.TUTOR and not _staff_can_access_conversation(db, reader, conv.student_id, "chat.view"):
        raise MessagePermissionError("Access denied to conversation.")

    read_now = now_utc()
    stmt = (
        select(Message)
        .where(
            Message.conversation_id == conversation_id,
            Message.sender_id != reader.id,
            Message.is_read.is_(False),
        )
    )
    unread_messages = list(db.execute(stmt).scalars().all())
    count = 0
    for m in unread_messages:
        m.is_read = True
        m.read_at = read_now
        count += 1
    if count > 0:
        db.commit()
    return count


def get_student_unread_count(db: Session, student_id: uuid.UUID) -> int:
    """Return count of unread tutor messages for this student."""
    conv = db.execute(
        select(Conversation.id).where(Conversation.student_id == student_id)
    ).scalar_one_or_none()
    if not conv:
        return 0

    count = db.execute(
        select(func.count(Message.id))
        .where(
            Message.conversation_id == conv,
            Message.sender_id != student_id,
            Message.is_read.is_(False),
        )
    ).scalar()
    return count or 0


def get_tutor_unread_count(
    db: Session,
    tutor_id: Optional[uuid.UUID] = None,
    accessible_student_ids: Optional[set[uuid.UUID]] = None,
) -> int:
    """Return total count of unread student messages across authorized conversations."""
    if accessible_student_ids is not None and len(accessible_student_ids) == 0:
        return 0
    stmt = (
        select(func.count(Message.id))
        .join(Conversation, Message.conversation_id == Conversation.id)
        .where(
            Message.sender_id == Conversation.student_id,
            Message.is_read.is_(False),
        )
    )
    if accessible_student_ids is not None:
        stmt = stmt.where(Conversation.student_id.in_(list(accessible_student_ids)))
    elif tutor_id is not None:
        stmt = stmt.where(or_(Conversation.tutor_id == tutor_id, Conversation.tutor_id.is_(None)))
    count = db.execute(stmt).scalar()
    return count or 0


def list_tutor_conversations(
    db: Session,
    tutor_id: Optional[uuid.UUID] = None,
    search_query: Optional[str] = None,
    accessible_student_ids: Optional[set[uuid.UUID]] = None,
) -> List[dict]:
    """
    List authorized student conversations for staff inbox with latest message preview and unread count.
    Sorted by last_message_at DESC NULLS LAST, updated_at DESC.
    """
    if accessible_student_ids is not None and len(accessible_student_ids) == 0:
        return []
    query = (
        select(Conversation)
        .join(User, Conversation.student_id == User.id)
        .options(joinedload(Conversation.student))
    )
    if accessible_student_ids is not None:
        query = query.where(Conversation.student_id.in_(list(accessible_student_ids)))
    elif tutor_id is not None:
        query = query.where(or_(Conversation.tutor_id == tutor_id, Conversation.tutor_id.is_(None)))

    if search_query and search_query.strip():
        q_term = f"%{search_query.strip()}%"
        query = query.where(
            or_(
                User.full_name.ilike(q_term),
                User.username.ilike(q_term),
            )
        )

    query = query.order_by(
        Conversation.last_message_at.desc().nullslast(),
        Conversation.updated_at.desc(),
    )

    conversations = list(db.execute(query).scalars().all())
    if not conversations:
        return []

    conv_ids = [conv.id for conv in conversations]

    unread_rows = db.execute(
        select(Message.conversation_id, func.count(Message.id))
        .join(Conversation, Message.conversation_id == Conversation.id)
        .where(
            Message.conversation_id.in_(conv_ids),
            Message.sender_id == Conversation.student_id,
            Message.is_read.is_(False),
        )
        .group_by(Message.conversation_id)
    ).all()
    unread_by_conv = {conv_id: int(count) for conv_id, count in unread_rows}

    ranked_messages = (
        select(
            Message.id.label("msg_id"),
            func.row_number()
            .over(
                partition_by=Message.conversation_id,
                order_by=(Message.created_at.desc(), Message.id.desc()),
            )
            .label("rn"),
        )
        .where(Message.conversation_id.in_(conv_ids))
        .subquery()
    )
    latest_messages = db.execute(
        select(Message)
        .join(ranked_messages, Message.id == ranked_messages.c.msg_id)
        .where(ranked_messages.c.rn == 1)
    ).scalars().all()
    latest_by_conv = {msg.conversation_id: msg for msg in latest_messages}

    return [
        {
            "conversation": conv,
            "student": conv.student,
            "latest_message": latest_by_conv.get(conv.id),
            "unread_count": unread_by_conv.get(conv.id, 0),
        }
        for conv in conversations
    ]

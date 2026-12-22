"""Shared helpers for student and tutor messaging routers (attachments, voice, sync)."""
from __future__ import annotations

import uuid
from typing import List, Optional

from fastapi import HTTPException, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.core.storage import (
    FilePathTraversalError,
    build_safe_attachment_response,
    delete_stored_file,
    get_absolute_file_path,
    safe_ascii_download_filename,
    save_chat_attachment,
)
from app.models.user import User
from app.services.message_service import (
    ConversationNotFoundError,
    MessageNotFoundError,
    MessagePermissionError,
    MessageValidationError,
    get_message_for_user,
    send_message,
)
from app.services.ws_manager import notify_new_message_sync


def handle_chat_send(
    db: Session,
    conversation_id: uuid.UUID,
    sender: User,
    content: Optional[str],
    attachment: Optional[UploadFile] = None,
    attachment_kind: Optional[str] = None,
    voice_duration_seconds: Optional[int] = None,
):
    """Save optional uploaded attachment/voice and persist a new message."""
    att_path = None
    att_name = None
    att_mime = None
    att_size = None
    att_kind = None
    clean_duration = None

    has_upload = bool(attachment is not None and getattr(attachment, "filename", None))
    if has_upload:
        from app.models.user import UserRole
        from app.services.rbac_service import user_has_permission

        if sender.role == UserRole.TUTOR and not user_has_permission(db, sender, "chat.attachments"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Permission denied: 'chat.attachments' required.",
            )
        assert attachment is not None
        att_path, att_name, att_mime, att_size, att_kind = save_chat_attachment(
            attachment,
            preferred_kind=attachment_kind,
        )
        if att_kind == "voice" and voice_duration_seconds is not None:
            try:
                clean_duration = max(0, min(3600, int(voice_duration_seconds)))
            except (TypeError, ValueError):
                clean_duration = None

    try:
        msg = send_message(
            db,
            conversation_id=conversation_id,
            sender=sender,
            content=content,
            attachment_path=att_path,
            attachment_name=att_name,
            attachment_mime=att_mime,
            attachment_size=att_size,
            attachment_kind=att_kind,
            voice_duration_seconds=clean_duration,
        )
        notify_new_message_sync(db, msg, sender)
        try:
            from app.models.user import UserRole
            from app.services.message_service import get_conversation_by_id
            from app.services.telegram_service import (
                notify_offline_student_message,
                notify_offline_tutor_message,
            )

            conv = get_conversation_by_id(db, conversation_id)
            if conv is not None:
                if sender.role == UserRole.TUTOR:
                    notify_offline_tutor_message(
                        db,
                        message=msg,
                        student_id=conv.student_id,
                        sender=sender,
                    )
                elif sender.role == UserRole.STUDENT:
                    notify_offline_student_message(
                        db,
                        message=msg,
                        tutor_id=conv.tutor_id,
                        sender=sender,
                    )
        except Exception:
            pass
        return msg
    except MessageValidationError as exc:
        delete_stored_file(att_path)
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    except MessagePermissionError as exc:
        delete_stored_file(att_path)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ConversationNotFoundError as exc:
        delete_stored_file(att_path)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except Exception:
        delete_stored_file(att_path)
        raise


def _safe_ascii_filename(filename: str) -> str:
    """Return an ASCII-safe fallback filename preserving extension for RFC 6266 headers."""
    return safe_ascii_download_filename(filename)


def build_attachment_download_response(
    db: Session,
    message_id: uuid.UUID,
    current_user: User,
    force_download: bool = False,
) -> FileResponse:
    """Authorize and stream a chat message attachment."""
    try:
        msg = get_message_for_user(db, message_id, current_user)
    except MessageNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except MessagePermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))

    if not msg.attachment_path:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attachment not found.")

    try:
        file_path = get_absolute_file_path(msg.attachment_path)
    except FilePathTraversalError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attachment file missing on disk.")

    should_attach = bool(force_download or msg.attachment_kind not in ("image", "voice"))
    return build_safe_attachment_response(
        file_path,
        msg.attachment_name or file_path.name,
        media_type=msg.attachment_mime or "application/octet-stream",
        force_download=should_attach,
        cache_control="private, max-age=3600",
    )


def parse_uuid_list(ids_csv: Optional[str]) -> List[uuid.UUID]:
    """Parse a comma-separated list of UUID strings, ignoring invalid entries."""
    if not ids_csv:
        return []
    out: List[uuid.UUID] = []
    for raw in ids_csv.split(","):
        s = raw.strip()
        if not s:
            continue
        try:
            out.append(uuid.UUID(s))
        except ValueError:
            continue
        if len(out) >= 100:
            break
    return out

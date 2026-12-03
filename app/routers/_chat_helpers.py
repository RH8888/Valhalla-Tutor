"""Shared helpers for student and tutor messaging routers (attachments, voice, sync)."""
from __future__ import annotations

import uuid
from typing import List, Optional
from urllib.parse import quote

from fastapi import HTTPException, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.core.storage import (
    FilePathTraversalError,
    delete_stored_file,
    get_absolute_file_path,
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
    except (ConversationNotFoundError, MessagePermissionError) as exc:
        delete_stored_file(att_path)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except Exception:
        delete_stored_file(att_path)
        raise


def _safe_ascii_filename(filename: str) -> str:
    """Return an ASCII-safe fallback filename preserving extension for RFC 6266 headers."""
    cleaned = "".join(
        ch if (32 <= ord(ch) < 127 and ch not in ('"', "\\", "/", "\r", "\n")) else "_"
        for ch in (filename or "attachment")
    ).strip(" .")
    if not cleaned:
        return "attachment"
    return cleaned[:150]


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

    if force_download or msg.attachment_kind not in ("image", "voice"):
        disp_type = "attachment"
    else:
        disp_type = "inline"

    orig_name = msg.attachment_name or file_path.name
    ascii_name = _safe_ascii_filename(orig_name)
    encoded_name = quote(orig_name, safe="")
    headers = {
        "Content-Disposition": f'{disp_type}; filename="{ascii_name}"; filename*=UTF-8\'\'{encoded_name}',
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, max-age=3600",
    }
    return FileResponse(
        path=str(file_path),
        media_type=msg.attachment_mime or "application/octet-stream",
        headers=headers,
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

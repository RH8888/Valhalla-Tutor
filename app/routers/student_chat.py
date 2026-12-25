import uuid
from datetime import datetime
from typing import Optional
from urllib.parse import quote
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile, status
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_session, get_current_user, require_student, verify_csrf_token
from app.core.i18n import get_locale_from_request, translate
from app.core.rate_limit import enforce_message_rate_limit
from app.core.templates import templates
from app.models.session import UserSession
from app.models.user import User
from app.routers._chat_helpers import (
    build_attachment_download_response,
    handle_chat_send,
    parse_uuid_list,
)
from app.services.message_service import (
    ConversationNotFoundError,
    MessageNotFoundError,
    MessagePermissionError,
    MessageValidationError,
    delete_message,
    edit_message,
    get_conversation_sync_state,
    get_or_create_conversation,
    get_student_unread_count,
    list_messages,
    mark_messages_as_read,
)
from app.services.ws_manager import notify_messages_read_sync

router = APIRouter(
    prefix="/student/chat",
    tags=["student-chat"],
    dependencies=[Depends(require_student), Depends(verify_csrf_token)],
)


@router.get("", response_class=HTMLResponse)
def get_student_chat(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    """Open the student's 1-to-1 conversation with the tutor and mark incoming messages as read."""
    conversation = get_or_create_conversation(db, student_id=current_user.id)
    # Mark messages from tutor as read (never during read-only student preview)
    from app.services.student_preview_service import is_student_preview_request

    if not is_student_preview_request(request):
        if mark_messages_as_read(db, conversation.id, reader=current_user) > 0:
            notify_messages_read_sync(db, conversation.id, current_user)

    messages, has_older = list_messages(db, conversation.id, limit=50, user=current_user)

    return templates.TemplateResponse(
        request=request,
        name="student/chat.html",
        context={
            "conversation": conversation,
            "messages": messages,
            "has_older": has_older,
            "current_user": current_user,
            "current_session": current_session,
            "show_sender_name": False,
        },
    )


@router.post("/send", response_class=HTMLResponse)
def send_student_message(
    request: Request,
    content: Optional[str] = Form(None),
    attachment: Optional[UploadFile] = File(None),
    attachment_kind: Optional[str] = Form(None),
    voice_duration_seconds: Optional[int] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    """Send a new text, file, image, or voice message to the tutor from the authenticated student."""
    enforce_message_rate_limit(f"user_{current_user.id}")

    conversation = get_or_create_conversation(db, student_id=current_user.id)
    msg = handle_chat_send(
        db=db,
        conversation_id=conversation.id,
        sender=current_user,
        content=content,
        attachment=attachment,
        attachment_kind=attachment_kind,
        voice_duration_seconds=voice_duration_seconds,
    )

    return templates.TemplateResponse(
        request=request,
        name="messaging/message_bubble.html",
        context={
            "msg": msg,
            "current_user": current_user,
            "current_session": current_session,
            "show_sender_name": False,
        },
    )


@router.post("/messages/{message_id}/edit", response_class=HTMLResponse)
def edit_student_message(
    message_id: uuid.UUID,
    request: Request,
    content: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    """Edit an existing message sent by this student."""
    try:
        msg = edit_message(db, message_id=message_id, editor=current_user, content=content)
    except MessageNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except MessagePermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except MessageValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))

    return templates.TemplateResponse(
        request=request,
        name="messaging/message_bubble.html",
        context={
            "msg": msg,
            "current_user": current_user,
            "current_session": current_session,
            "show_sender_name": False,
        },
    )


@router.post("/messages/{message_id}/delete", response_class=HTMLResponse)
def delete_student_message(
    message_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Delete an existing message sent by this student."""
    try:
        delete_message(db, message_id=message_id, actor=current_user)
    except MessageNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except MessagePermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    return HTMLResponse("")


@router.get("/attachments/{message_id}")
def download_student_chat_attachment(
    message_id: uuid.UUID,
    download: bool = False,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Securely stream a file, image, or voice attachment belonging to the student's conversation."""
    return build_attachment_download_response(
        db,
        message_id,
        current_user,
        force_download=download,
    )


@router.get("/sync")
def sync_student_chat_state(
    ids: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return JSON read-receipt, edit, and deletion state for visible chat messages."""
    conversation = get_or_create_conversation(db, student_id=current_user.id)
    msg_ids = parse_uuid_list(ids)
    try:
        state = get_conversation_sync_state(db, conversation.id, current_user, msg_ids)
    except (ConversationNotFoundError, MessagePermissionError):
        return JSONResponse({"read_ids": [], "existing_ids": [], "edited": {}})
    return JSONResponse(state)


@router.get("/poll")
def poll_student_messages(
    request: Request,
    after: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    """HTMX poll for new incoming messages after a specific timestamp."""
    if not after:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    try:
        dt_after = datetime.fromisoformat(after)
    except Exception:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    conversation = get_or_create_conversation(db, student_id=current_user.id)
    new_messages, _ = list_messages(db, conversation_id=conversation.id, after=dt_after, user=current_user)

    if not new_messages:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    # Active viewer marks incoming messages as read (never during read-only student preview)
    from app.services.student_preview_service import is_student_preview_request

    if not is_student_preview_request(request):
        mark_messages_as_read(db, conversation_id=conversation.id, reader=current_user)

    return templates.TemplateResponse(
        request=request,
        name="messaging/messages_batch.html",
        context={
            "messages": new_messages,
            "current_user": current_user,
            "current_session": current_session,
            "show_sender_name": False,
        },
    )


@router.get("/older", response_class=HTMLResponse)
def load_older_student_messages(
    request: Request,
    before: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    current_session: UserSession = Depends(get_current_session),
):
    """Load older messages prior to a given timestamp."""
    try:
        dt_before = datetime.fromisoformat(before)
    except Exception:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid before timestamp")

    conversation = get_or_create_conversation(db, student_id=current_user.id)
    older_messages, has_older = list_messages(db, conversation_id=conversation.id, limit=30, before=dt_before, user=current_user)

    locale = get_locale_from_request(request)
    # Build response: next load-older button (if any) followed by older messages
    btn_html = ""
    if has_older and older_messages:
        next_before = quote(older_messages[0].created_at.isoformat(), safe="")
        older_label = translate("load_older_messages", locale=locale)
        btn_html = f'''<div class="chat-load-older-wrap" id="load-older-wrapper">
            <button type="button"
                    hx-get="/student/chat/older?before={next_before}"
                    hx-target="#older-messages-slot"
                    hx-swap="outerHTML"
                    class="chat-load-older-btn">
                {older_label}
            </button>
        </div>'''

    rendered_messages = templates.get_template("messaging/messages_batch.html").render({
        "request": request,
        "messages": older_messages,
        "current_user": current_user,
        "current_session": current_session,
        "show_sender_name": False,
    })

    return HTMLResponse(f'<div id="older-messages-slot">{btn_html}{rendered_messages}</div>')


@router.get("/unread-count", response_class=HTMLResponse)
def get_unread_count(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return lightweight navbar badge for unread tutor messages."""
    count = get_student_unread_count(db, student_id=current_user.id)
    if count > 0:
        return HTMLResponse(
            f'<span id="student-unread-badge" data-unread-badge="1" hx-get="/student/chat/unread-count" hx-trigger="every 15s" hx-swap="outerHTML">'
            f'<span data-unread-pill="1" class="ml-1.5 inline-flex items-center px-1.5 py-0.5 rounded-full text-xs font-semibold bg-red-500 text-white">{count}</span>'
            f'</span>'
        )
    return HTMLResponse(
        '<span id="student-unread-badge" data-unread-badge="1" hx-get="/student/chat/unread-count" hx-trigger="every 15s" hx-swap="outerHTML"></span>'
    )

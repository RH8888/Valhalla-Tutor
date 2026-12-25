import uuid
from datetime import datetime
from typing import Optional
from urllib.parse import quote
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile, status
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import (
    enforce_student_scope,
    get_current_session,
    get_current_user,
    require_permission,
    require_tutor,
    verify_csrf_token,
)
from app.core.i18n import get_locale_from_request, translate
from app.services.rbac_service import can_access_student, get_accessible_student_ids
from app.core.rate_limit import enforce_message_rate_limit
from app.core.templates import templates
from app.models.session import UserSession
from app.models.user import User, UserRole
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
    get_tutor_unread_count,
    list_messages,
    list_tutor_conversations,
    mark_messages_as_read,
)
from app.services.ws_manager import notify_messages_read_sync
from app.services.user_service import list_students

router = APIRouter(
    prefix="/tutor/messages",
    tags=["tutor-messages"],
    dependencies=[Depends(require_tutor), Depends(verify_csrf_token)],
)


@router.get("", response_class=HTMLResponse)
def get_tutor_inbox(
    request: Request,
    student_id: Optional[uuid.UUID] = None,
    q: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("chat.view")),
    current_session: UserSession = Depends(get_current_session),
):
    """Tutor messaging inbox view with conversations list and active chat pane."""
    accessible_ids = get_accessible_student_ids(db, current_user, permission_key="chat.view")
    conversations = list_tutor_conversations(db, search_query=q, accessible_student_ids=accessible_ids)
    all_students = list_students(db, include_inactive=False, student_ids=accessible_ids)

    active_conv = None
    active_student = None
    messages = []
    has_older = False

    explicit_thread = student_id is not None
    target_student_id = student_id
    if not target_student_id and conversations:
        target_student_id = conversations[0]["student"].id

    if target_student_id:
        active_student = db.get(User, target_student_id)
        if active_student and active_student.role == UserRole.STUDENT:
            if not can_access_student(db, current_user, target_student_id, permission_key="chat.view"):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Access denied: student is outside your assigned scope.",
                )
            try:
                active_conv = get_or_create_conversation(
                    db, student_id=target_student_id, tutor_id=current_user.id, actor=current_user
                )
                if mark_messages_as_read(db, conversation_id=active_conv.id, reader=current_user) > 0:
                    notify_messages_read_sync(db, active_conv.id, current_user)
                messages, has_older = list_messages(db, conversation_id=active_conv.id, limit=50, user=current_user)
            except MessagePermissionError:
                active_conv = None
                messages = []

    return templates.TemplateResponse(
        request=request,
        name="tutor/messages/inbox.html",
        context={
            "conversations": conversations,
            "all_students": all_students,
            "conversation": active_conv,
            "student": active_student,
            "active_student_id": target_student_id,
            "explicit_thread": explicit_thread,
            "messages": messages,
            "has_older": has_older,
            "search_query": q,
            "current_user": current_user,
            "current_session": current_session,
            "show_sender_name": False,
        },
    )


@router.get("/conversations", response_class=HTMLResponse)
def get_conversations_partial(
    request: Request,
    q: Optional[str] = None,
    active_student_id: Optional[uuid.UUID] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("chat.view")),
):
    """Return HTMX partial for conversations list (used by search and auto-refresh)."""
    accessible_ids = get_accessible_student_ids(db, current_user, permission_key="chat.view")
    conversations = list_tutor_conversations(db, search_query=q, accessible_student_ids=accessible_ids)
    return templates.TemplateResponse(
        request=request,
        name="tutor/messages/partials/conversation_list.html",
        context={
            "conversations": conversations,
            "current_user": current_user,
            "active_student_id": active_student_id,
        },
    )


@router.get("/student/{student_id}", response_class=HTMLResponse)
def get_student_conversation_pane(
    student_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("chat.view")),
    current_session: UserSession = Depends(get_current_session),
):
    """Load conversation thread pane for a specific student."""
    student = enforce_student_scope(db, current_user, student_id, permission_key="chat.view")

    try:
        conv = get_or_create_conversation(db, student_id=student_id, tutor_id=current_user.id, actor=current_user)
    except MessagePermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))

    if mark_messages_as_read(db, conversation_id=conv.id, reader=current_user) > 0:
        notify_messages_read_sync(db, conv.id, current_user)
    messages, has_older = list_messages(db, conversation_id=conv.id, limit=50, user=current_user)

    return templates.TemplateResponse(
        request=request,
        name="tutor/messages/partials/conversation_pane.html",
        context={
            "conversation": conv,
            "student": student,
            "messages": messages,
            "has_older": has_older,
            "current_user": current_user,
            "current_session": current_session,
            "show_sender_name": False,
        },
    )


@router.post("/{conversation_id}/send", response_class=HTMLResponse)
def send_tutor_message(
    conversation_id: uuid.UUID,
    request: Request,
    content: Optional[str] = Form(None),
    attachment: Optional[UploadFile] = File(None),
    attachment_kind: Optional[str] = Form(None),
    voice_duration_seconds: Optional[int] = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("chat.send")),
    current_session: UserSession = Depends(get_current_session),
):
    """Send a text, file, image, or voice reply to the student in this conversation."""
    enforce_message_rate_limit(f"user_{current_user.id}")

    msg = handle_chat_send(
        db=db,
        conversation_id=conversation_id,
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
def edit_tutor_message(
    message_id: uuid.UUID,
    request: Request,
    content: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("chat.send")),
    current_session: UserSession = Depends(get_current_session),
):
    """Edit an existing message sent by this tutor."""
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
def delete_tutor_message(
    message_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("chat.send")),
):
    """Delete an existing message sent by this tutor."""
    try:
        delete_message(db, message_id=message_id, actor=current_user)
    except MessageNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except MessagePermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    return HTMLResponse("")


@router.get("/attachments/{message_id}")
def download_tutor_chat_attachment(
    message_id: uuid.UUID,
    download: bool = False,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("chat.attachments")),
):
    """Securely stream a file, image, or voice attachment from a student conversation."""
    return build_attachment_download_response(
        db,
        message_id,
        current_user,
        force_download=download,
    )


@router.get("/{conversation_id}/sync")
def sync_tutor_chat_state(
    conversation_id: uuid.UUID,
    ids: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("chat.view")),
):
    """Return JSON read-receipt, edit, and deletion state for visible messages in conversation."""
    msg_ids = parse_uuid_list(ids)
    try:
        state = get_conversation_sync_state(db, conversation_id, current_user, msg_ids)
    except (ConversationNotFoundError, MessagePermissionError):
        return JSONResponse({"read_ids": [], "existing_ids": [], "edited": {}})
    return JSONResponse(state)


@router.get("/{conversation_id}/poll")
def poll_tutor_messages(
    conversation_id: uuid.UUID,
    request: Request,
    after: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("chat.view")),
    current_session: UserSession = Depends(get_current_session),
):
    """HTMX poll for incoming messages in this conversation."""
    if not after:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    try:
        dt_after = datetime.fromisoformat(after)
    except Exception:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    try:
        new_messages, _ = list_messages(db, conversation_id=conversation_id, after=dt_after, user=current_user)
    except (ConversationNotFoundError, MessagePermissionError):
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    if not new_messages:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    mark_messages_as_read(db, conversation_id=conversation_id, reader=current_user)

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


@router.get("/{conversation_id}/older", response_class=HTMLResponse)
def load_older_tutor_messages(
    conversation_id: uuid.UUID,
    request: Request,
    before: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("chat.view")),
    current_session: UserSession = Depends(get_current_session),
):
    """Load older messages prior to a given timestamp."""
    try:
        dt_before = datetime.fromisoformat(before)
    except Exception:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid before timestamp")

    try:
        older_messages, has_older = list_messages(db, conversation_id=conversation_id, limit=30, before=dt_before, user=current_user)
    except (ConversationNotFoundError, MessagePermissionError) as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))

    locale = get_locale_from_request(request)
    btn_html = ""
    if has_older and older_messages:
        next_before = quote(older_messages[0].created_at.isoformat(), safe="")
        older_label = translate("load_older_messages", locale=locale)
        btn_html = f'''<div class="chat-load-older-wrap" id="load-older-wrapper">
            <button type="button"
                    hx-get="/tutor/messages/{conversation_id}/older?before={next_before}"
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
def get_tutor_unread_badge(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("chat.view")),
):
    """Return total unread message count badge for tutor navbar."""
    accessible_ids = get_accessible_student_ids(db, current_user, permission_key="chat.view")
    count = get_tutor_unread_count(db, accessible_student_ids=accessible_ids)
    if count > 0:
        return HTMLResponse(
            f'<span id="tutor-unread-badge" data-unread-badge="1" hx-get="/tutor/messages/unread-count" hx-trigger="every 15s" hx-swap="outerHTML">'
            f'<span data-unread-pill="1" class="ml-1.5 inline-flex items-center px-1.5 py-0.5 rounded-full text-xs font-semibold bg-red-500 text-white">{count}</span>'
            f'</span>'
        )
    return HTMLResponse(
        '<span id="tutor-unread-badge" data-unread-badge="1" hx-get="/tutor/messages/unread-count" hx-trigger="every 15s" hx-swap="outerHTML"></span>'
    )

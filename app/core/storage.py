import mimetypes
import os
import re
import uuid
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote
from fastapi import HTTPException, UploadFile, status
from fastapi.responses import FileResponse

from app.core.config import settings

BOOKLET_ALLOWED_EXTENSIONS = {".pdf"}
BOOKLET_ALLOWED_MIMES = {"application/pdf"}
BOOKLET_MAX_SIZE_BYTES = 25 * 1024 * 1024  # 25 MB

REPORT_CARD_ALLOWED_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".webp"}
REPORT_CARD_ALLOWED_MIMES = {
    "application/pdf",
    "image/png",
    "image/jpeg",
    "image/webp",
}
REPORT_CARD_MAX_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB

CHAT_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
CHAT_VOICE_EXTENSIONS = {".webm", ".ogg", ".oga", ".opus", ".mp3", ".wav", ".m4a", ".mp4", ".aac"}
CHAT_DOC_EXTENSIONS = {".pdf", ".txt", ".csv", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".zip", ".rar"}
CHAT_ALLOWED_EXTENSIONS = CHAT_IMAGE_EXTENSIONS | CHAT_VOICE_EXTENSIONS | CHAT_DOC_EXTENSIONS
CHAT_MAX_SIZE_BYTES = 15 * 1024 * 1024  # 15 MB


def get_upload_base_path() -> Path:
    base = Path(settings.UPLOAD_DIR)
    base.mkdir(parents=True, exist_ok=True)
    return base


def validate_magic_bytes(header: bytes, ext: str) -> bool:
    """Verify file header magic bytes match the declared extension."""
    if not header:
        return False
    ext = ext.lower()
    if ext == ".pdf":
        return header.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"%PDF-")
    if ext == ".png":
        return header.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in {".jpg", ".jpeg"}:
        return header.startswith(b"\xff\xd8\xff")
    if ext == ".webp":
        return len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP"
    return False


def save_uploaded_file(
    file: UploadFile,
    subfolder: str,
    allowed_exts: set[str],
    allowed_mimes: set[str],
    max_size: int,
) -> Tuple[str, str]:
    """
    Validate and save uploaded file using a safe UUID filename.
    Returns (relative_storage_path, original_filename).
    """
    original_filename = file.filename or "uploaded_file"
    ext = os.path.splitext(original_filename)[1].lower()

    if ext not in allowed_exts:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"File extension '{ext}' is not permitted. Allowed: {', '.join(sorted(allowed_exts))}",
        )

    content_type = (file.content_type or "").lower()
    if content_type and content_type not in allowed_mimes and "application/octet-stream" not in content_type:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"File content type '{content_type}' is not allowed.",
        )

    folder_path = get_upload_base_path() / subfolder
    folder_path.mkdir(parents=True, exist_ok=True)

    safe_filename = f"{uuid.uuid4().hex}{ext}"
    target_path = folder_path / safe_filename

    # Stream chunks, verify magic bytes on first chunk, and enforce max size incrementally
    chunk_size = 64 * 1024
    total_bytes = 0
    checked_magic = False

    try:
        with open(target_path, "wb") as f:
            while True:
                chunk = file.file.read(chunk_size)
                if not chunk:
                    break
                if not checked_magic:
                    if not validate_magic_bytes(chunk[:1024], ext):
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"File content does not match the '{ext}' file signature.",
                        )
                    checked_magic = True
                total_bytes += len(chunk)
                if total_bytes > max_size:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"File exceeds maximum allowed size of {max_size // (1024 * 1024)} MB.",
                    )
                f.write(chunk)
        if total_bytes == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Uploaded file is empty.",
            )
    except Exception:
        if target_path.exists():
            try:
                target_path.unlink()
            except OSError:
                pass
        raise

    relative_path = f"{subfolder}/{safe_filename}"
    return relative_path, original_filename


class FilePathTraversalError(HTTPException, ValueError):
    def __init__(self, detail: str = "Path traversal or absolute paths are not permitted."):
        super().__init__(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


def get_absolute_file_path(relative_path: str) -> Path:
    if not relative_path or not isinstance(relative_path, str) or not relative_path.strip():
        raise FilePathTraversalError("Invalid file path.")

    if "\x00" in relative_path:
        raise FilePathTraversalError("Invalid file path.")

    rel_p = Path(relative_path.strip())

    if rel_p.is_absolute() or rel_p.anchor or rel_p.drive or rel_p.root:
        raise FilePathTraversalError("Path traversal or absolute paths are not permitted.")

    if ".." in rel_p.parts:
        raise FilePathTraversalError("Path traversal or absolute paths are not permitted.")

    base = get_upload_base_path().resolve()
    target = (base / rel_p).resolve()

    if target == base or not target.is_relative_to(base):
        raise FilePathTraversalError("Path traversal or absolute paths are not permitted.")

    return target


def validate_chat_magic_bytes(header: bytes, ext: str) -> bool:
    """Verify file signature matches allowed chat image, audio/voice, or document formats."""
    if not header:
        return False
    ext = ext.lower()
    if ext in {".pdf", ".png", ".jpg", ".jpeg", ".webp"}:
        return validate_magic_bytes(header, ext)
    if ext == ".gif":
        return header.startswith(b"GIF87a") or header.startswith(b"GIF89a")
    if ext in {".zip", ".docx", ".xlsx", ".pptx"}:
        return header.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"))
    if ext in {".doc", ".xls", ".ppt"}:
        return header.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
    if ext == ".rar":
        return header.startswith(b"Rar!\x1a\x07")
    if ext in {".txt", ".csv"}:
        if b"\x00" in header:
            return False
        try:
            header.decode("utf-8", errors="strict")
            return True
        except UnicodeDecodeError:
            # Allow multi-byte char split at end of 1KB header
            try:
                header[:-4].decode("utf-8", errors="strict")
                return True
            except UnicodeDecodeError:
                return False
    if ext == ".webm":
        return header.startswith(b"\x1a\x45\xdf\xa3")
    if ext in {".ogg", ".oga", ".opus"}:
        return header.startswith(b"OggS")
    if ext == ".wav":
        return len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WAVE"
    if ext in {".m4a", ".mp4"}:
        return len(header) >= 12 and header[4:8] == b"ftyp"
    if ext == ".mp3":
        return header.startswith(b"ID3") or (len(header) >= 2 and header[0] == 0xFF and (header[1] & 0xE0) == 0xE0)
    if ext == ".aac":
        return header.startswith(b"ADIF") or (len(header) >= 2 and header[0] == 0xFF and (header[1] & 0xF0) == 0xF0)
    return False


_EXT_MIME_FALLBACK = {
    ".webm": "audio/webm",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/opus",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".aac": "audio/aac",
    ".webp": "image/webp",
    ".pdf": "application/pdf",
}


def save_chat_attachment(
    file: UploadFile,
    preferred_kind: Optional[str] = None,
) -> Tuple[str, str, str, int, str]:
    """
    Validate and store a chat attachment (image, voice message, or document).
    Returns (relative_storage_path, original_filename, mime_type, size_bytes, attachment_kind).
    """
    raw_name = os.path.basename(file.filename or "attachment")
    safe_orig = re.sub(r"[\r\n\x00/\\]+", "_", raw_name).strip() or "attachment"
    ext = os.path.splitext(safe_orig)[1].lower()

    if ext not in CHAT_ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"File extension '{ext}' is not permitted in chat.",
        )

    raw_ct = (file.content_type or "").split(";")[0].strip().lower()
    if raw_ct in {"text/html", "image/svg+xml", "application/javascript", "text/javascript"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Active web scripts or HTML files are not permitted.",
        )

    if ext in CHAT_IMAGE_EXTENSIONS:
        kind = "image"
    elif ext in CHAT_VOICE_EXTENSIONS or (preferred_kind == "voice" and ext in CHAT_VOICE_EXTENSIONS):
        kind = "voice"
    else:
        kind = "file"

    guessed_mime = raw_ct if (raw_ct and raw_ct != "application/octet-stream") else (
        _EXT_MIME_FALLBACK.get(ext) or mimetypes.guess_type(safe_orig)[0] or "application/octet-stream"
    )
    if kind == "voice" and guessed_mime.startswith("video/"):
        guessed_mime = guessed_mime.replace("video/", "audio/", 1)

    subfolder = "chat_attachments"
    folder_path = get_upload_base_path() / subfolder
    folder_path.mkdir(parents=True, exist_ok=True)

    safe_filename = f"{uuid.uuid4().hex}{ext}"
    target_path = folder_path / safe_filename

    chunk_size = 64 * 1024
    total_bytes = 0
    checked_magic = False

    try:
        file.file.seek(0)
        with open(target_path, "wb") as f:
            while True:
                chunk = file.file.read(chunk_size)
                if not chunk:
                    break
                if not checked_magic:
                    if not validate_chat_magic_bytes(chunk[:1024], ext):
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"File content does not match the '{ext}' file signature.",
                        )
                    checked_magic = True
                total_bytes += len(chunk)
                if total_bytes > CHAT_MAX_SIZE_BYTES:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"File exceeds maximum allowed size of {CHAT_MAX_SIZE_BYTES // (1024 * 1024)} MB.",
                    )
                f.write(chunk)
        if total_bytes == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Uploaded file is empty.",
            )
    except Exception:
        if target_path.exists():
            try:
                target_path.unlink()
            except OSError:
                pass
        raise

    return f"{subfolder}/{safe_filename}", safe_orig[:255], guessed_mime[:120], total_bytes, kind


def delete_stored_file(relative_path: Optional[str]) -> None:
    """Safely delete an uploaded file relative to upload root if it exists."""
    if not relative_path:
        return
    try:
        target = get_absolute_file_path(relative_path)
        if target.exists() and target.is_file():
            target.unlink()
    except (OSError, ValueError, FilePathTraversalError):
        pass


_ACTIVE_SCRIPT_EXTENSIONS = {".svg", ".html", ".htm", ".xhtml", ".js", ".mjs", ".xml"}


def safe_ascii_download_filename(filename: Optional[str]) -> str:
    """Return an ASCII-safe fallback filename preserving extension for RFC 6266 headers."""
    cleaned = "".join(
        ch if (32 <= ord(ch) < 127 and ch not in ('"', "\\", "/", "\r", "\n")) else "_"
        for ch in (filename or "attachment")
    ).strip(" .")
    if not cleaned:
        return "attachment"
    return cleaned[:150]


def build_safe_attachment_response(
    file_path: Path,
    download_name: Optional[str],
    *,
    media_type: Optional[str] = None,
    force_download: bool = True,
    cache_control: Optional[str] = "private, no-store",
    background: Any = None,
) -> FileResponse:
    """
    Build a hardened FileResponse with Content-Disposition and X-Content-Type-Options: nosniff,
    forcing attachment download and opaque MIME type for active script/SVG extensions.
    """
    orig_name = (download_name or file_path.name or "attachment").strip() or "attachment"
    ascii_name = safe_ascii_download_filename(orig_name)
    encoded_name = quote(orig_name, safe="")
    ext = os.path.splitext(orig_name)[1].lower() or os.path.splitext(file_path.name)[1].lower()

    is_active_web = ext in _ACTIVE_SCRIPT_EXTENSIONS
    disp_type = "attachment" if (force_download or is_active_web) else "inline"
    resolved_mime = (
        "application/octet-stream"
        if is_active_web
        else (media_type or mimetypes.guess_type(str(file_path))[0] or "application/octet-stream")
    )

    headers: Dict[str, str] = {
        "Content-Disposition": f'{disp_type}; filename="{ascii_name}"; filename*=UTF-8\'\'{encoded_name}',
        "X-Content-Type-Options": "nosniff",
    }
    if cache_control:
        headers["Cache-Control"] = cache_control

    return FileResponse(
        path=str(file_path),
        media_type=resolved_mime,
        headers=headers,
        background=background,
    )


TEACHER_AVATAR_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
TEACHER_AVATAR_MIMES = {"image/png", "image/jpeg", "image/webp"}
TEACHER_AVATAR_MAX_BYTES = 3 * 1024 * 1024  # 3 MB

QA_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
QA_PDF_EXTENSIONS = {".pdf"}
QA_VOICE_EXTENSIONS = {".webm", ".ogg", ".oga", ".opus", ".mp3", ".wav", ".m4a", ".mp4", ".aac"}


def save_teacher_avatar(file: UploadFile) -> Tuple[str, str]:
    """Validate and save a teacher profile picture under `teacher_avatars/`.

    Returns `(relative_storage_path, mime_type)`.
    """
    raw_name = os.path.basename(file.filename or "avatar")
    ext = os.path.splitext(raw_name)[1].lower()
    raw_ct = (file.content_type or "").split(";")[0].strip().lower()
    if raw_ct in {"text/html", "image/svg+xml", "application/javascript", "text/javascript"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Active web scripts or SVG files are not permitted as profile pictures.",
        )
    rel_path, _orig = save_uploaded_file(
        file,
        subfolder="teacher_avatars",
        allowed_exts=TEACHER_AVATAR_EXTENSIONS,
        allowed_mimes=TEACHER_AVATAR_MIMES,
        max_size=TEACHER_AVATAR_MAX_BYTES,
    )
    mime = _EXT_MIME_FALLBACK.get(ext) or mimetypes.guess_type(raw_name)[0] or "image/jpeg"
    if ext in {".jpg", ".jpeg"}:
        mime = "image/jpeg"
    elif ext == ".png":
        mime = "image/png"
    elif ext == ".webp":
        mime = "image/webp"
    return rel_path, mime


def save_qa_attachment(
    file: UploadFile,
    *,
    max_size_mb: int = 10,
    allowed_types: Optional[list[str]] = None,
    preferred_kind: Optional[str] = None,
) -> Tuple[str, str, str, int, str]:
    """Validate and store a Q&A attachment (image, PDF, or voice note) under `qa_attachments/`.

    Enforces configured size and type restrictions and verifies magic bytes.
    Returns `(relative_storage_path, original_name, mime_type, size_bytes, kind)`.
    """
    types_set = {str(t).strip().lower() for t in (allowed_types or ["image", "pdf", "voice"])}
    max_mb = max(1, min(25, int(max_size_mb or 10)))
    max_bytes = max_mb * 1024 * 1024

    allowed_exts: set[str] = set()
    if "image" in types_set:
        allowed_exts |= QA_IMAGE_EXTENSIONS
    if "pdf" in types_set:
        allowed_exts |= QA_PDF_EXTENSIONS
    if "voice" in types_set:
        allowed_exts |= QA_VOICE_EXTENSIONS

    raw_name = os.path.basename(file.filename or "attachment")
    safe_orig = re.sub(r"[\r\n\x00/\\]+", "_", raw_name).strip() or "attachment"
    ext = os.path.splitext(safe_orig)[1].lower()

    raw_ct = (file.content_type or "").split(";")[0].strip().lower()
    if raw_ct in {"text/html", "image/svg+xml", "application/javascript", "text/javascript"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Active web scripts, HTML, or SVG files are not permitted in Q&A.",
        )

    if ext not in allowed_exts:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"File type '{ext}' is not allowed by Q&A attachment policy.",
        )

    if ext in QA_IMAGE_EXTENSIONS:
        kind = "image"
    elif ext in QA_PDF_EXTENSIONS:
        kind = "pdf"
    elif ext in QA_VOICE_EXTENSIONS or preferred_kind == "voice":
        kind = "voice"
    else:
        kind = "file"

    guessed_mime = (
        raw_ct
        if (raw_ct and raw_ct != "application/octet-stream")
        else (_EXT_MIME_FALLBACK.get(ext) or mimetypes.guess_type(safe_orig)[0] or "application/octet-stream")
    )
    if kind == "voice" and guessed_mime.startswith("video/"):
        guessed_mime = guessed_mime.replace("video/", "audio/", 1)

    subfolder = "qa_attachments"
    folder_path = get_upload_base_path() / subfolder
    folder_path.mkdir(parents=True, exist_ok=True)

    safe_filename = f"{uuid.uuid4().hex}{ext}"
    target_path = folder_path / safe_filename

    chunk_size = 64 * 1024
    total_bytes = 0
    checked_magic = False

    try:
        file.file.seek(0)
        with open(target_path, "wb") as f:
            while True:
                chunk = file.file.read(chunk_size)
                if not chunk:
                    break
                if not checked_magic:
                    if not validate_chat_magic_bytes(chunk[:1024], ext):
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"File content does not match the '{ext}' file signature.",
                        )
                    checked_magic = True
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"File exceeds maximum allowed size of {max_mb} MB.",
                    )
                f.write(chunk)
        if total_bytes == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Uploaded file is empty.",
            )
    except Exception:
        if target_path.exists():
            try:
                target_path.unlink()
            except OSError:
                pass
        raise

    return f"{subfolder}/{safe_filename}", safe_orig[:255], guessed_mime[:120], total_bytes, kind


BUG_SCREENSHOT_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
BUG_SCREENSHOT_MIMES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


def save_bug_screenshot(
    file: UploadFile,
    max_size_mb: int = 5,
) -> Tuple[str, str, str, int]:
    """Validate and save a raster screenshot for a manual bug report (rejects SVG/HTML/JS)."""
    max_mb = max(1, min(15, int(max_size_mb or 5)))
    max_bytes = max_mb * 1024 * 1024

    raw_name = os.path.basename(file.filename or "screenshot.png")
    safe_orig = re.sub(r"[\r\n\x00/\\]+", "_", raw_name).strip() or "screenshot.png"
    ext = os.path.splitext(safe_orig)[1].lower()
    raw_ct = (file.content_type or "").split(";")[0].strip().lower()

    if raw_ct in {"text/html", "image/svg+xml", "application/javascript", "text/javascript"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only PNG, JPEG, or WebP screenshots are permitted.",
        )
    if ext not in BUG_SCREENSHOT_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only PNG, JPEG, or WebP screenshots are permitted.",
        )

    subfolder = "bug_attachments"
    folder_path = get_upload_base_path() / subfolder
    folder_path.mkdir(parents=True, exist_ok=True)
    safe_filename = f"{uuid.uuid4().hex}{ext}"
    target_path = folder_path / safe_filename

    chunk_size = 64 * 1024
    total_bytes = 0
    checked_magic = False
    try:
        file.file.seek(0)
        with open(target_path, "wb") as f:
            while True:
                chunk = file.file.read(chunk_size)
                if not chunk:
                    break
                if not checked_magic:
                    if not validate_magic_bytes(chunk[:1024], ext):
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Uploaded file does not match a valid image signature.",
                        )
                    checked_magic = True
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Screenshot exceeds maximum allowed size of {max_mb} MB.",
                    )
                f.write(chunk)
        if total_bytes == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Uploaded screenshot is empty.",
            )
    except Exception:
        if target_path.exists():
            try:
                target_path.unlink()
            except OSError:
                pass
        raise

    return f"{subfolder}/{safe_filename}", safe_orig[:255], BUG_SCREENSHOT_MIMES[ext], total_bytes


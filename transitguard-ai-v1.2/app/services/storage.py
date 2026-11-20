"""Encrypted-at-rest storage for incident images and audio."""
from __future__ import annotations

import base64
import hashlib
import secrets

from cryptography.fernet import Fernet
from fastapi import HTTPException, UploadFile

from ..config import get_settings

settings = get_settings()

ALLOWED = {
    "image/jpeg": ("image", [b"\xff\xd8\xff"]),
    "image/png": ("image", [b"\x89PNG"]),
    "image/webp": ("image", [b"RIFF"]),
    "audio/webm": ("audio", [b"\x1a\x45\xdf\xa3"]),
    "audio/ogg": ("audio", [b"OggS"]),
    "audio/mpeg": ("audio", [b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"]),
    "audio/wav": ("audio", [b"RIFF"]),
    "audio/x-wav": ("audio", [b"RIFF"]),
    "audio/mp4": ("audio", [b"\x00\x00\x00"]),
}


def _fernet() -> Fernet:
    key = settings.attachment_encryption_key
    if not key:
        key = base64.urlsafe_b64encode(hashlib.sha256(("attachments:" + settings.secret_key).encode()).digest()).decode()
    return Fernet(key)


async def read_validated(upload: UploadFile) -> tuple[bytes, str, str]:
    """Returns (data, normalised content type, kind). Raises 422 for unsupported files."""
    ctype = (upload.content_type or "").split(";")[0].strip().lower()
    if ctype not in ALLOWED:
        raise HTTPException(422, f"Unsupported file type '{ctype}'. Allowed: JPEG, PNG, WebP images; WebM, OGG, MP3, WAV, MP4 audio.")
    data = await upload.read(settings.max_upload_mb * 1024 * 1024 + 1)
    if len(data) > settings.max_upload_mb * 1024 * 1024:
        raise HTTPException(413, f"File too large (max {settings.max_upload_mb} MB).")
    if not data:
        raise HTTPException(422, "Empty file.")
    kind, magics = ALLOWED[ctype]
    head = data[:12]
    if not any(head.startswith(m) or (ctype == "audio/mp4" and b"ftyp" in data[:12]) for m in magics):
        raise HTTPException(422, "File content does not match its declared type.")
    return data, ctype, kind


def save_encrypted(data: bytes) -> str:
    """Encrypt and store an attachment; returns its storage key (local folder or S3, per STORAGE_BACKEND)."""
    from datetime import datetime, timezone
    from .objectstore import get_store
    now = datetime.now(timezone.utc)
    key = f"attachments/{now:%Y/%m}/{secrets.token_hex(20)}.bin"
    get_store().put(key, _fernet().encrypt(data), "application/octet-stream")
    return key


def load_decrypted(stored_name: str) -> bytes:
    from .objectstore import StorageError, get_store
    if ".." in stored_name or stored_name.startswith("/"):
        raise HTTPException(404, "Attachment not found")
    try:
        return _fernet().decrypt(get_store().get(stored_name))
    except StorageError:
        raise HTTPException(404, "Attachment not found")

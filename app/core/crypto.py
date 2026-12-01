import base64
import hashlib
import hmac
import os
from typing import Optional, Tuple

from app.core.config import settings

_TOKEN_PREFIX = "v1:"


def _derive_keys(secret: str) -> Tuple[bytes, bytes]:
    raw = secret.encode("utf-8")
    enc_key = hmac.new(raw, b"valhalla-telegram-token-enc-v1", hashlib.sha256).digest()
    mac_key = hmac.new(raw, b"valhalla-telegram-token-mac-v1", hashlib.sha256).digest()
    return enc_key, mac_key


def _keystream_block(enc_key: bytes, nonce: bytes, counter: int) -> bytes:
    return hmac.new(enc_key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()


def _xor_stream(enc_key: bytes, nonce: bytes, data: bytes) -> bytes:
    out = bytearray(len(data))
    offset = 0
    counter = 0
    while offset < len(data):
        block = _keystream_block(enc_key, nonce, counter)
        chunk_len = min(len(block), len(data) - offset)
        for i in range(chunk_len):
            out[offset + i] = data[offset + i] ^ block[i]
        offset += chunk_len
        counter += 1
    return bytes(out)


def encrypt_secret(plaintext: str, secret_key: Optional[str] = None) -> str:
    """Encrypt a secret string using HMAC-SHA256 CTR + Encrypt-then-MAC."""
    if not plaintext:
        raise ValueError("Cannot encrypt empty secret")
    effective_key = secret_key or settings.SECRET_KEY or settings.BACKUP_ENCRYPTION_KEY
    if not effective_key:
        raise ValueError("Encryption key is not configured")
    enc_key, mac_key = _derive_keys(effective_key)
    nonce = os.urandom(16)
    ciphertext = _xor_stream(enc_key, nonce, plaintext.encode("utf-8"))
    tag = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
    payload = base64.urlsafe_b64encode(nonce + ciphertext + tag).decode("ascii")
    return f"{_TOKEN_PREFIX}{payload}"


def decrypt_secret(token_blob: str, secret_key: Optional[str] = None) -> str:
    """Verify MAC and decrypt a secret encrypted with encrypt_secret."""
    if not token_blob or not token_blob.startswith(_TOKEN_PREFIX):
        raise ValueError("Unsupported encrypted secret format")
    raw = base64.urlsafe_b64decode(token_blob[len(_TOKEN_PREFIX):].encode("ascii"))
    if len(raw) < 16 + 32 + 1:
        raise ValueError("Corrupted encrypted secret")
    nonce = raw[:16]
    tag = raw[-32:]
    ciphertext = raw[16:-32]
    effective_key = secret_key or settings.SECRET_KEY or settings.BACKUP_ENCRYPTION_KEY
    if not effective_key:
        raise ValueError("Encryption key is not configured")
    enc_key, mac_key = _derive_keys(effective_key)
    expected_tag = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected_tag):
        raise ValueError("Encrypted secret integrity check failed")
    plaintext_bytes = _xor_stream(enc_key, nonce, ciphertext)
    return plaintext_bytes.decode("utf-8")


def mask_bot_token(token: Optional[str]) -> Optional[str]:
    """Return a safe masked representation of a secret token."""
    if not token:
        return None
    stripped = token.strip()
    if not stripped:
        return None
    if len(stripped) < 8:
        return "••••••••"
    return f"••••{stripped[-4:]}"

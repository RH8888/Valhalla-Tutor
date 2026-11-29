import base64
import hashlib
import hmac
import json
import secrets
import uuid
from typing import Dict, Tuple

from argon2.low_level import Type, hash_secret_raw

SEAL_MIN_PASSKEY_LEN = 8
_SEAL_VERSION = 1
_SEAL_ALG = "ARGON2ID-SHA256CTR-HMAC"
_AAD_PREFIX = b"VALHALLA_SEAL_V1|"


class ExamSealError(Exception):
    """Raised when sealing or unsealing encrypted exam answer keys fails."""


def _derive_keys(passkey: str, salt: bytes) -> Tuple[bytes, bytes]:
    dk = hash_secret_raw(
        secret=passkey.encode("utf-8"),
        salt=salt,
        time_cost=3,
        memory_cost=65536,
        parallelism=2,
        hash_len=64,
        type=Type.ID,
    )
    return dk[:32], dk[32:]


def _xor_ctr_stream(enc_key: bytes, nonce: bytes, data: bytes) -> bytes:
    if not data:
        return b""
    out = bytearray(len(data))
    for block_idx, offset in enumerate(range(0, len(data), 32)):
        block_key = hashlib.sha256(enc_key + nonce + block_idx.to_bytes(4, "big")).digest()
        chunk = data[offset : offset + 32]
        for i, byte_val in enumerate(chunk):
            out[offset + i] = byte_val ^ block_key[i]
    return bytes(out)


def seal_answer_keys(exam_id: uuid.UUID, answers: Dict[int, int], passkey: str) -> str:
    """Encrypt {question_number: correct_choice} using Argon2id + SHA256-CTR + HMAC-SHA256."""
    clean_passkey = (passkey or "").strip()
    if len(clean_passkey) < SEAL_MIN_PASSKEY_LEN:
        raise ExamSealError(
            f"Passkey must be at least {SEAL_MIN_PASSKEY_LEN} characters long."
        )
    if not answers:
        raise ExamSealError("Cannot seal an empty answer key.")

    canonical = {str(int(k)): int(v) for k, v in sorted(answers.items())}
    for q_num, ch in canonical.items():
        if ch not in (1, 2, 3, 4):
            raise ExamSealError(f"Invalid choice '{ch}' for question #{q_num}.")

    plaintext = json.dumps(canonical, separators=(",", ":"), sort_keys=True).encode("utf-8")
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(16)
    enc_key, mac_key = _derive_keys(clean_passkey, salt)
    ciphertext = _xor_ctr_stream(enc_key, nonce, plaintext)

    aad = _AAD_PREFIX + exam_id.bytes
    tag = hmac.new(mac_key, aad + salt + nonce + ciphertext, hashlib.sha256).digest()

    payload = {
        "v": _SEAL_VERSION,
        "alg": _SEAL_ALG,
        "salt": base64.b64encode(salt).decode("ascii"),
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ct": base64.b64encode(ciphertext).decode("ascii"),
        "tag": base64.b64encode(tag).decode("ascii"),
    }
    return json.dumps(payload, separators=(",", ":"))


def unseal_answer_keys(exam_id: uuid.UUID, sealed_payload: str, passkey: str) -> Dict[int, int]:
    """Authenticate passkey and decrypt {question_number: correct_choice} for exam_id."""
    if not sealed_payload:
        raise ExamSealError("No sealed answer key is stored for this exam.")
    clean_passkey = (passkey or "").strip()
    if not clean_passkey:
        raise ExamSealError("Passkey is required to unlock exam results.")

    try:
        payload = json.loads(sealed_payload)
        if not isinstance(payload, dict) or payload.get("v") != _SEAL_VERSION:
            raise ExamSealError("Unsupported sealed answer key format.")
        salt = base64.b64decode(payload["salt"], validate=True)
        nonce = base64.b64decode(payload["nonce"], validate=True)
        ciphertext = base64.b64decode(payload["ct"], validate=True)
        tag = base64.b64decode(payload["tag"], validate=True)
    except ExamSealError:
        raise
    except Exception as exc:
        raise ExamSealError("Corrupted sealed answer key payload.") from exc

    enc_key, mac_key = _derive_keys(clean_passkey, salt)
    aad = _AAD_PREFIX + exam_id.bytes
    expected_tag = hmac.new(mac_key, aad + salt + nonce + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected_tag):
        raise ExamSealError("Invalid passkey.")

    try:
        plaintext = _xor_ctr_stream(enc_key, nonce, ciphertext)
        raw_map = json.loads(plaintext.decode("utf-8"))
        return {int(k): int(v) for k, v in raw_map.items()}
    except Exception as exc:
        raise ExamSealError("Failed to decode decrypted answer key.") from exc

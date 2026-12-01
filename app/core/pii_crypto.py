"""Field-level encryption for BVN/NIN and a blind index for lookups.

Token format: ``"<key_id>:<base64(nonce || ciphertext_and_tag)>"`` using
AES-256-GCM with a random 12-byte nonce. The key id is bound as AES-GCM
associated data, so a token cannot be re-labelled to a different key id.

Key ring (``PII_ENCRYPTION_KEYS``): ``k1:<base64>,k2:<base64>`` where each key
decodes to exactly 32 bytes. ``PII_ACTIVE_KEY_ID`` selects the key used for new
encryptions; older keys stay in the ring so existing tokens still decrypt.

Nothing here logs, and no exception message contains key material or
plaintext. An unknown key id is named in the error (the id is not secret).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import settings

_NONCE_BYTES = 12
_KEY_BYTES = 32
_MIN_TOKEN_BYTES = _NONCE_BYTES + 16  # nonce + GCM tag


class PiiCryptoNotConfigured(RuntimeError):
    """PII keys are missing or malformed. Never carries key material."""


def _key_ring() -> dict[str, bytes]:
    raw = settings.PII_ENCRYPTION_KEYS
    if not raw or not raw.strip():
        raise PiiCryptoNotConfigured("PII_ENCRYPTION_KEYS is not set")
    ring: dict[str, bytes] = {}
    for entry in raw.split(","):
        key_id, sep, b64 = entry.strip().partition(":")
        if not sep or not key_id or not b64:
            raise PiiCryptoNotConfigured("PII_ENCRYPTION_KEYS entry is malformed")
        try:
            key = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError):
            raise PiiCryptoNotConfigured(f"PII key {key_id!r} is not valid base64") from None
        if len(key) != _KEY_BYTES:
            raise PiiCryptoNotConfigured(f"PII key {key_id!r} must be 32 bytes")
        ring[key_id] = key
    return ring


def encrypt_pii(plaintext: str) -> str:
    ring = _key_ring()
    key_id = settings.PII_ACTIVE_KEY_ID
    key = ring.get(key_id)
    if key is None:
        raise PiiCryptoNotConfigured(f"PII_ACTIVE_KEY_ID {key_id!r} is not in the key ring")
    nonce = os.urandom(_NONCE_BYTES)
    ct = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), key_id.encode())
    return f"{key_id}:{base64.b64encode(nonce + ct).decode()}"


def decrypt_pii(token: str) -> str:
    key_id, sep, b64 = token.partition(":")
    if not sep or not key_id or not b64:
        raise ValueError("malformed PII token")
    key = _key_ring().get(key_id)
    if key is None:
        raise ValueError(f"unknown PII key id {key_id!r}")
    try:
        blob = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("malformed PII token") from None
    if len(blob) < _MIN_TOKEN_BYTES:
        raise ValueError("malformed PII token")
    nonce, ct = blob[:_NONCE_BYTES], blob[_NONCE_BYTES:]
    try:
        return AESGCM(key).decrypt(nonce, ct, key_id.encode()).decode("utf-8")
    except (InvalidTag, UnicodeDecodeError):
        raise ValueError("PII token failed authentication") from None


def blind_index(value: str) -> str:
    """Keyed HMAC-SHA256 hex of the stripped value, for equality lookups."""
    key = settings.PII_BLIND_INDEX_KEY
    if not key:
        raise PiiCryptoNotConfigured("PII_BLIND_INDEX_KEY is not set")
    return hmac.new(key.encode("utf-8"), value.strip().encode("utf-8"), hashlib.sha256).hexdigest()

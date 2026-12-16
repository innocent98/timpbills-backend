"""Encryption at rest for delivered items (PINs, vouchers, gift-card codes).

Same construction as ``pii_crypto`` (AES-256-GCM, random 12-byte nonce, token
``"<key_id>:<base64(nonce || ciphertext_and_tag)>"``, key id bound as
associated data) but with its **own key ring**, so a leak of the BVN/NIN keys
does not expose purchased codes, and the reverse.

Key ring (``ITEM_ENCRYPTION_KEYS``): ``k1:<base64>,k2:<base64>``, each key
exactly 32 bytes (``openssl rand -base64 32``). ``ITEM_ACTIVE_KEY_ID`` picks
the key for new encryptions; older keys stay in the ring so old tokens still
decrypt (rotation = add k2, flip the active id, re-run the migration script).

Nothing here logs, and no exception message echoes a token or plaintext.
"""

from __future__ import annotations

import base64
import binascii
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import settings
from app.core.item_keyring import ItemCryptoNotConfigured, parse_ring

_NONCE_BYTES = 12
_MIN_TOKEN_BYTES = _NONCE_BYTES + 16  # nonce + GCM tag


def is_configured() -> bool:
    """True when a usable ring and active key are set (used to decide dev passthrough)."""
    try:
        _active()
    except ItemCryptoNotConfigured:
        return False
    return True


def _ring() -> dict[str, bytes]:
    raw = settings.ITEM_ENCRYPTION_KEYS
    if not raw or not raw.strip():
        raise ItemCryptoNotConfigured("ITEM_ENCRYPTION_KEYS is not set")
    return parse_ring(raw)


def _active() -> tuple[str, bytes]:
    key_id = settings.ITEM_ACTIVE_KEY_ID
    key = _ring().get(key_id)
    if key is None:
        raise ItemCryptoNotConfigured(f"ITEM_ACTIVE_KEY_ID {key_id!r} is not in the key ring")
    return key_id, key


def encrypt_text(plaintext: str) -> str:
    key_id, key = _active()
    nonce = os.urandom(_NONCE_BYTES)
    ct = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), key_id.encode())
    return f"{key_id}:{base64.b64encode(nonce + ct).decode()}"


def decrypt_text(token: str) -> str:
    key_id, sep, b64 = token.partition(":")
    if not sep or not key_id or not b64:
        raise ValueError("malformed item token")
    key = _ring().get(key_id)
    if key is None:
        raise ValueError("unknown item key id")
    try:
        blob = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("malformed item token") from None
    if len(blob) < _MIN_TOKEN_BYTES:
        raise ValueError("malformed item token")
    nonce, ct = blob[:_NONCE_BYTES], blob[_NONCE_BYTES:]
    try:
        return AESGCM(key).decrypt(nonce, ct, key_id.encode()).decode("utf-8")
    except (InvalidTag, UnicodeDecodeError):
        raise ValueError("item token failed authentication") from None

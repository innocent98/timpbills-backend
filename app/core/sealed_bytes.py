"""Encryption at rest for binary secrets (ePIN pack images).

Same primitive as ``item_crypto`` (AES-256-GCM, 12-byte random nonce, the
**item key ring** ``ITEM_ENCRYPTION_KEYS`` and active id ``ITEM_ACTIVE_KEY_ID``)
but over raw bytes, with the owner (the transaction reference) bound in as
associated data: a ciphertext copied onto another transaction's row fails to
open.

Blob layout: ``b"v1|" + key_id + b"|" + nonce(12) + ciphertext_and_tag``.
Dev-like environments with no key store ``b"plain|" + data`` so local work needs
no setup; anywhere else a missing key raises ``ItemCryptoNotConfigured`` rather
than storing an image in the clear. Nothing here logs; errors never echo bytes.
"""

from __future__ import annotations

import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core import item_crypto
from app.core.config import FAKE_ELIGIBLE_ENVS, settings
from app.core.item_keyring import ItemCryptoNotConfigured

_NONCE_BYTES = 12
_V1 = b"v1|"
_PLAIN = b"plain|"


def _aad(key_id: str, owner: str) -> bytes:
    return f"{key_id}|{owner}".encode()


def seal_bytes(data: bytes, *, owner: str) -> bytes:
    if not item_crypto.is_configured():
        if settings.ENVIRONMENT.strip().lower() in FAKE_ELIGIBLE_ENVS:
            return _PLAIN + data
        raise ItemCryptoNotConfigured("ITEM_ENCRYPTION_KEYS is not set")
    key_id, key = item_crypto._active()
    nonce = os.urandom(_NONCE_BYTES)
    ct = AESGCM(key).encrypt(nonce, data, _aad(key_id, owner))
    return _V1 + key_id.encode() + b"|" + nonce + ct


def open_bytes(blob: bytes, *, owner: str) -> bytes:
    """Plaintext of a sealed blob. ``ValueError`` (no detail) when it is
    malformed, was sealed for another owner, or its key is unavailable."""
    blob = bytes(blob)
    if blob.startswith(_PLAIN):
        if settings.ENVIRONMENT.strip().lower() not in FAKE_ELIGIBLE_ENVS:
            raise ValueError("plain blob outside dev")
        return blob[len(_PLAIN) :]
    if not blob.startswith(_V1):
        raise ValueError("malformed sealed blob")
    key_id_raw, sep, rest = blob[len(_V1) :].partition(b"|")
    if not sep or len(rest) < _NONCE_BYTES + 16:
        raise ValueError("malformed sealed blob")
    try:
        key_id = key_id_raw.decode()
        key = item_crypto._ring().get(key_id)
    except (UnicodeDecodeError, ItemCryptoNotConfigured):
        raise ValueError("sealed blob key unavailable") from None
    if key is None:
        raise ValueError("sealed blob key unavailable")
    nonce, ct = rest[:_NONCE_BYTES], rest[_NONCE_BYTES:]
    try:
        return AESGCM(key).decrypt(nonce, ct, _aad(key_id, owner))
    except InvalidTag:
        raise ValueError("sealed blob failed authentication") from None

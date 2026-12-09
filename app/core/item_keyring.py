"""Pure parser for the delivered-item key ring (no settings import, so the
config validator can use it while ``Settings`` is still being built)."""

from __future__ import annotations

import base64
import binascii
import functools

KEY_BYTES = 32


class ItemCryptoNotConfigured(RuntimeError):
    """Item keys are missing or malformed. Never carries key material."""


@functools.lru_cache(maxsize=8)
def parse_ring(raw: str) -> dict[str, bytes]:
    """``"k1:<b64>,k2:<b64>"`` -> ``{"k1": key, ...}``; every key is 32 bytes."""
    ring: dict[str, bytes] = {}
    for entry in raw.split(","):
        key_id, sep, b64 = entry.strip().partition(":")
        if not sep or not key_id or not b64:
            raise ItemCryptoNotConfigured("ITEM_ENCRYPTION_KEYS entry is malformed")
        try:
            key = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError):
            raise ItemCryptoNotConfigured(f"item key {key_id!r} is not valid base64") from None
        if len(key) != KEY_BYTES:
            raise ItemCryptoNotConfigured(f"item key {key_id!r} must be 32 bytes")
        if key_id in ring:
            raise ItemCryptoNotConfigured(f"item key id {key_id!r} is duplicated")
        ring[key_id] = key
    return ring

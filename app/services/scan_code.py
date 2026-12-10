"""Scan to pay codes: seal and open (pure, no database).

A code is ``base64url_nopad(version || AES-SIV(key_v, plaintext, ad))``. AES-SIV
(RFC 5297) is authenticated and deterministic: a changed byte fails to open,
the payee's user id inside is not readable, and a person's static code is the
same every time. Request codes carry a random nonce so no two look alike.

Plaintext v1:
    kind (1: ``S`` static, ``R`` request) | user id (16) | epoch (1, always 0)
    request only: amount in kobo (8, big endian) | expires_at unix (4) | nonce (4)

The epoch is reserved for a future "reset my code"; any other value is invalid
today. See docs/superpowers/plans/2026-12-10-scan-to-pay.md.
"""

import base64
import re
import secrets
import struct
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESSIV
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.core.config import settings

VERSION_1 = 1
_AD_LABEL = b"timpbills-scan"
_KDF_INFO = b"timpbills/scan-to-pay/v1"
KIND_STATIC = "static"
KIND_REQUEST = "request"
_KIND_BYTES = {KIND_STATIC: b"S", KIND_REQUEST: b"R"}
_KIND_NAMES = {v: k for k, v in _KIND_BYTES.items()}
_EPOCH = 0
_TAG = 16
_HEAD = struct.Struct(">c16sB")  # kind, user id, epoch: 18 bytes
_TAIL = struct.Struct(">QII")  # amount kobo, expires_at, nonce: 16 bytes
_STATIC_LEN = 1 + _TAG + _HEAD.size  # 35
_REQUEST_LEN = _STATIC_LEN + _TAIL.size  # 51
MAX_CODE_CHARS = 512  # a bound on input before any decoding
_B64URL = re.compile(r"[A-Za-z0-9_-]+")
PAY_PATH = "/pay/"


class ScanCodeInvalid(Exception):
    """Not a code we issued: bad encoding, wrong length or version, or the tag
    did not verify (tampered, or sealed with another key)."""


class ScanCodeExpired(Exception):
    """A genuine request code past its expiry."""


@dataclass(frozen=True)
class ScanCode:
    kind: str
    user_id: UUID
    amount: Decimal | None
    expires_at: datetime | None


def _key(version: int) -> bytes:
    if version != VERSION_1:
        raise ScanCodeInvalid()
    return HKDF(algorithm=hashes.SHA256(), length=64, salt=None, info=_KDF_INFO).derive(
        settings.SECRET_KEY.encode()
    )


def _ad(version: int) -> list[bytes]:
    return [_AD_LABEL, bytes([version])]


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _seal(plaintext: bytes) -> str:
    sealed = AESSIV(_key(VERSION_1)).encrypt(plaintext, _ad(VERSION_1))
    return _b64(bytes([VERSION_1]) + sealed)


def seal_static(user_id: UUID) -> str:
    return _seal(_HEAD.pack(_KIND_BYTES[KIND_STATIC], user_id.bytes, _EPOCH))


def seal_request(user_id: UUID, amount: Decimal, expires_at: datetime) -> str:
    kobo = int((Decimal(amount).quantize(Decimal("0.01")) * 100).to_integral_value())
    if kobo <= 0:
        raise ValueError("amount must be positive")
    head = _HEAD.pack(_KIND_BYTES[KIND_REQUEST], user_id.bytes, _EPOCH)
    tail = _TAIL.pack(kobo, int(expires_at.timestamp()), secrets.randbits(32))
    return _seal(head + tail)


def qr_text(code: str) -> str:
    """What the QR holds: the marketing site's pay link (S2)."""
    return settings.MARKETING_BASE_URL.rstrip("/") + PAY_PATH + code


def extract_code(text: str) -> str:
    """The code from either the bare code or the full QR text (last path
    segment, query and fragment dropped)."""
    text = text.strip()
    text = text.split("#", 1)[0].split("?", 1)[0].rstrip("/")
    return text.rsplit("/", 1)[-1]


def _decode(code: str) -> bytes:
    if not code or len(code) > MAX_CODE_CHARS or not _B64URL.fullmatch(code):
        raise ScanCodeInvalid()
    try:
        raw = base64.urlsafe_b64decode(code + "=" * (-len(code) % 4))
    except (ValueError, TypeError):
        raise ScanCodeInvalid() from None
    if _b64(raw) != code:  # one canonical spelling per code
        raise ScanCodeInvalid()
    return raw


def open_code(text: str, *, now: datetime) -> ScanCode:
    """Open a scanned code. Raises ``ScanCodeInvalid`` or ``ScanCodeExpired``.
    The expiry is checked only after the tag verifies."""
    raw = _decode(extract_code(text))
    if len(raw) not in (_STATIC_LEN, _REQUEST_LEN):
        raise ScanCodeInvalid()
    version = raw[0]
    try:
        plain = AESSIV(_key(version)).decrypt(raw[1:], _ad(version))
    except InvalidTag:
        raise ScanCodeInvalid() from None
    kind_byte, uid, epoch = _HEAD.unpack(plain[: _HEAD.size])
    kind = _KIND_NAMES.get(kind_byte)
    if kind is None or epoch != _EPOCH:
        raise ScanCodeInvalid()
    rest = plain[_HEAD.size :]
    if kind == KIND_STATIC:
        if rest:
            raise ScanCodeInvalid()
        return ScanCode(kind=kind, user_id=UUID(bytes=uid), amount=None, expires_at=None)
    if len(rest) != _TAIL.size:
        raise ScanCodeInvalid()
    kobo, exp, _nonce = _TAIL.unpack(rest)
    if kobo <= 0:
        raise ScanCodeInvalid()
    expires_at = datetime.fromtimestamp(exp, tz=UTC)
    if now >= expires_at:
        raise ScanCodeExpired()
    amount = (Decimal(kobo) / 100).quantize(Decimal("0.01"))
    return ScanCode(kind=kind, user_id=UUID(bytes=uid), amount=amount, expires_at=expires_at)

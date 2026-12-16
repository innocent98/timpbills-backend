"""Timpbills QR codes: seal and open (pure, no database).

A code is ``base64url_nopad(version || AES-SIV(key, plaintext, ad))``. AES-SIV
(RFC 5297) is authenticated and deterministic: a changed byte fails to open,
the user or request id inside is not readable, and a personal or business code
stays the same until it is reset.

Plaintext v1:
    ``S`` personal, ``B`` business: kind (1) | user id (16) | epoch (2, big endian)
    ``M`` merchant:                 kind (1) | business id (16) | epoch (2, big endian)
    ``R`` request:                  kind (1) | request id (16)

A request's amount, expiry and status live in ``qr_payment_requests``; an
epoch is compared with ``qr_profiles`` (``businesses.merchant_epoch`` for a
merchant code). Both checks are the caller's.
Key: ``QR_SIGNING_KEY`` (see config). Plan:
docs/superpowers/plans/2026-12-10-scan-to-pay.md.
"""

import base64
import re
import struct
from dataclasses import dataclass
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESSIV
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.core.config import FAKE_ELIGIBLE_ENVS, settings
from app.core.logger import log

VERSION_1 = 1
_AD_LABEL = b"timpbills-qr"
_DEV_KDF_INFO = b"timpbills/qr/dev-fallback/v1"
KIND_PERSONAL = "personal"
KIND_BUSINESS = "business"
KIND_REQUEST = "request"
# A verified business's own code (business plan 4.6): the subject is the
# business id, never a user id, so it can only ever pay the business account.
KIND_MERCHANT = "merchant"
_KIND_BYTES = {
    KIND_PERSONAL: b"S",
    KIND_BUSINESS: b"B",
    KIND_REQUEST: b"R",
    KIND_MERCHANT: b"M",
}
_STATIC_KINDS = (KIND_PERSONAL, KIND_BUSINESS, KIND_MERCHANT)
_KIND_NAMES = {v: k for k, v in _KIND_BYTES.items()}
_TAG = 16
_STATIC = struct.Struct(">c16sH")  # kind, user id, epoch: 19 bytes
_REQUEST = struct.Struct(">c16s")  # kind, request id: 17 bytes
_LENGTHS = {1 + _TAG + _STATIC.size, 1 + _TAG + _REQUEST.size}  # 36, 34
MAX_EPOCH = 65535
MAX_CODE_CHARS = 512  # a bound on input before any decoding
_B64URL = re.compile(r"[A-Za-z0-9_-]+")
PAY_PATH = "/pay/"


class ScanCodeInvalid(Exception):
    """Not a code we issued: bad encoding, wrong length, version or kind, or
    the tag did not verify (tampered, or sealed with another key)."""


class ScanCodeExpired(Exception):
    """A genuine request code past its expiry."""


class QrUnavailable(Exception):
    """No QR key outside dev/test: QR routes fail closed (503)."""


@dataclass(frozen=True)
class ScanCode:
    kind: str
    subject_id: UUID  # user id (personal, business), business id (merchant) or request id
    epoch: int | None  # None for a request


def _key(version: int) -> bytes:
    if version != VERSION_1:
        raise ScanCodeInvalid()
    raw = settings.QR_SIGNING_KEY
    if raw:
        return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    if settings.ENVIRONMENT.strip().lower() in FAKE_ELIGIBLE_ENVS:
        return HKDF(algorithm=hashes.SHA256(), length=64, salt=None, info=_DEV_KDF_INFO).derive(
            settings.SECRET_KEY.encode()
        )
    log.error("QR_SIGNING_KEY is not set: QR routes are unavailable")
    raise QrUnavailable()


def _ad(version: int) -> list[bytes]:
    return [_AD_LABEL, bytes([version])]


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _seal(plaintext: bytes) -> str:
    sealed = AESSIV(_key(VERSION_1)).encrypt(plaintext, _ad(VERSION_1))
    return _b64(bytes([VERSION_1]) + sealed)


def seal_static(kind: str, subject_id: UUID, epoch: int) -> str:
    """A personal or seller code (user id) or a merchant code (business id)."""
    if kind not in _STATIC_KINDS or not 0 <= epoch <= MAX_EPOCH:
        raise ValueError("bad static code")
    return _seal(_STATIC.pack(_KIND_BYTES[kind], subject_id.bytes, epoch))


def seal_request(request_id: UUID) -> str:
    return _seal(_REQUEST.pack(_KIND_BYTES[KIND_REQUEST], request_id.bytes))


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


def open_code(text: str) -> ScanCode:
    """Open a scanned code. Raises ``ScanCodeInvalid`` (or ``QrUnavailable``)."""
    raw = _decode(extract_code(text))
    if len(raw) not in _LENGTHS:
        raise ScanCodeInvalid()
    version = raw[0]
    try:
        plain = AESSIV(_key(version)).decrypt(raw[1:], _ad(version))
    except InvalidTag:
        raise ScanCodeInvalid() from None
    kind = _KIND_NAMES.get(plain[:1])
    if kind == KIND_REQUEST and len(plain) == _REQUEST.size:
        _, rid = _REQUEST.unpack(plain)
        return ScanCode(kind=kind, subject_id=UUID(bytes=rid), epoch=None)
    if kind in _STATIC_KINDS and len(plain) == _STATIC.size:
        _, uid, epoch = _STATIC.unpack(plain)
        return ScanCode(kind=kind, subject_id=UUID(bytes=uid), epoch=epoch)
    raise ScanCodeInvalid()

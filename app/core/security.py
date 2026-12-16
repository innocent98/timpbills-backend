import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import jwt
from jwt import PyJWTError
from passlib.context import CryptContext

from app.core.config import settings

# argon2id is the primary scheme; bcrypt is kept on the list so legacy
# hashes still verify. ``deprecated="auto"`` means ``needs_update`` returns
# True for any non-argon2 hash, letting us transparently rehash on the
# next successful verify.
_pwd_ctx = CryptContext(
    schemes=["argon2", "bcrypt"],
    deprecated="auto",
)
_pin_ctx = CryptContext(
    schemes=["argon2", "bcrypt"],
    deprecated="auto",
)


# ── Sync API (kept for tests + non-async callers) ─────────────────────

def hash_password(pw: str) -> str:
    return _pwd_ctx.hash(pw)


def verify_password(pw: str, hashed: str) -> bool:
    return _pwd_ctx.verify(pw, hashed)


def password_needs_rehash(hashed: str) -> bool:
    return _pwd_ctx.needs_update(hashed)


def hash_pin(pin: str) -> str:
    return _pin_ctx.hash(pin)


def verify_pin(pin: str, hashed: str) -> bool:
    return _pin_ctx.verify(pin, hashed)


def pin_needs_rehash(hashed: str) -> bool:
    return _pin_ctx.needs_update(hashed)


# ── Async API (offloads CPU work to a threadpool so the event loop
# isn't blocked on hashing under concurrent requests) ─────────────────

async def hash_password_async(pw: str) -> str:
    return await asyncio.to_thread(_pwd_ctx.hash, pw)


async def verify_password_async(pw: str, hashed: str) -> bool:
    return await asyncio.to_thread(_pwd_ctx.verify, pw, hashed)


async def hash_pin_async(pin: str) -> str:
    return await asyncio.to_thread(_pin_ctx.hash, pin)


async def verify_pin_async(pin: str, hashed: str) -> bool:
    return await asyncio.to_thread(_pin_ctx.verify, pin, hashed)


# ── JWT ───────────────────────────────────────────────────────────────

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _epoch_ms(value: datetime | int | float) -> int:
    """Whole milliseconds since the epoch, floored. Naive datetimes count as UTC.

    Integer arithmetic on purpose: ``timestamp() * 1000`` can land one ms off."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return (value - _EPOCH) // timedelta(milliseconds=1)
    return int(value * 1000)


def token_issued_at_or_before(payload: dict[str, Any], revoked_at: datetime | None) -> bool:
    """True when a token must be treated as revoked by a ``tokens_revoked_at`` stamp.

    ``<=`` on purpose: a token minted in the same instant as the stamp is revoked.
    Tokens carry ``iat_ms`` (ms since the epoch, from their own ``iat``), so a token
    minted after the stamp inside the same wall-clock second is accepted. Tokens
    minted before ``iat_ms`` existed fall back to integer-second ``<=``. A token with
    no ``iat`` has no provenance and is rejected."""
    if revoked_at is None:
        return False
    iat = payload.get("iat")
    if iat is None:
        return True
    iat_ms = payload.get("iat_ms")
    if isinstance(iat_ms, int) and not isinstance(iat_ms, bool):
        return iat_ms <= _epoch_ms(revoked_at)
    if isinstance(iat, datetime):
        iat_s = int(iat.timestamp())
    else:
        iat_s = int(iat)
    return iat_s <= _epoch_ms(revoked_at) // 1000


def create_access_token(*, subject: str, extra: dict[str, Any] | None = None, expires_in: timedelta = timedelta(minutes=20)) -> str:
    """Issue an access token with a unique ``jti`` claim.

    The ``jti`` is what the Sprint 5c logout blocklist keys off
    (see ``TokenRevocationService``). Every access token gets a fresh
    UUID — pin tokens included, since they also flow through
    ``create_access_token``. ``extra`` may override ``jti`` for callers
    that want to control it (none in tree today, but the door stays
    open for tests that need a deterministic value).
    """
    to_encode: dict[str, Any] = {
        "sub": subject,
        "jti": uuid4().hex,
        "iat": datetime.now(tz=UTC),
        "exp": datetime.now(tz=UTC) + expires_in,
    }
    if extra:
        to_encode.update(extra)
    to_encode["iat_ms"] = _epoch_ms(to_encode["iat"])
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm="HS256")


def create_refresh_token(
    *,
    subject: str,
    jti: str,
    expires_in: timedelta = timedelta(days=30),
    issued_at: datetime | None = None,
    bsid: str | None = None,
) -> str:
    """``bsid`` marks a biometric sign-in session and is copied on every rotation.

    ``issued_at`` lets a caller date the token explicitly (used when a
    session is re-minted in the same second as a revocation stamp)."""
    iat = issued_at or datetime.now(tz=UTC)
    to_encode = {
        "sub": subject,
        "jti": jti,
        "typ": "refresh",
        "iat": iat,
        "exp": iat + expires_in,
    }
    to_encode["iat_ms"] = _epoch_ms(iat)
    if bsid:
        to_encode["bsid"] = bsid
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm="HS256")


# ``verify_iat`` is off on purpose: python-jose never checked it, and PyJWT's check
# (reject a token whose ``iat`` is ahead of this node's clock) would sign users out
# when replicas' clocks differ by a second or when a session is re-minted with an
# explicit ``issued_at``. Expiry and signature are still enforced.
_DECODE_OPTIONS = {"verify_iat": False}


def decode_token(token: str) -> dict[str, Any]:
    return jwt.decode(token, settings.SECRET_KEY, algorithms=["HS256"], options=_DECODE_OPTIONS)


class InvalidPinSetupToken(ValueError):
    """Raised when a pin_setup token fails validation."""


def create_pin_setup_token(
    *,
    user_id: str,
    expires_in: timedelta = timedelta(minutes=10),
) -> str:
    """Issue a short-lived scoped JWT that only /auth/pin/set will accept.

    Carries claim ``scope: pin_setup`` plus a fresh ``jti`` for one-time
    use (the endpoint blocklists the jti on consumption).
    """
    to_encode = {
        "sub": user_id,
        "scope": "pin_setup",
        "jti": uuid4().hex,
        "iat": datetime.now(tz=UTC),
        "exp": datetime.now(tz=UTC) + expires_in,
    }
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm="HS256")


def verify_pin_setup_token(token: str) -> dict[str, Any]:
    """Decode + validate a pin_setup token. Raises InvalidPinSetupToken
    on any failure (signature, expiry, wrong scope)."""
    try:
        claims = jwt.decode(token, settings.SECRET_KEY, algorithms=["HS256"], options=_DECODE_OPTIONS)
    except PyJWTError as exc:
        raise InvalidPinSetupToken(f"invalid token: {exc}") from exc
    if claims.get("scope") != "pin_setup":
        raise InvalidPinSetupToken("wrong scope")
    return claims


class InvalidBioNotMeToken(ValueError):
    """Raised when a bio-not-me token fails validation."""


_BIO_NOT_ME_SCOPE = "bio-not-me"


def create_bio_not_me_token(
    *,
    user_id: str,
    expires_in: timedelta = timedelta(days=7),
) -> str:
    """Single-use signed token for the "This was not me" email link.

    Scope ``bio-not-me`` makes ``get_current_user`` reject it as a bearer;
    the ``jti`` is claimed in Redis (SET NX) when the endpoint consumes it.
    """
    now = datetime.now(tz=UTC)
    to_encode = {
        "sub": user_id,
        "scope": _BIO_NOT_ME_SCOPE,
        "jti": uuid4().hex,
        "iat": now,
        "exp": now + expires_in,
    }
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm="HS256")


def verify_bio_not_me_token(token: str) -> dict[str, Any]:
    """Decode + validate a bio-not-me token. Raises InvalidBioNotMeToken on
    any failure (signature, expiry, wrong scope, missing claims)."""
    try:
        claims = jwt.decode(token, settings.SECRET_KEY, algorithms=["HS256"], options=_DECODE_OPTIONS)
    except PyJWTError as exc:
        raise InvalidBioNotMeToken(f"invalid token: {exc}") from exc
    if claims.get("scope") != _BIO_NOT_ME_SCOPE:
        raise InvalidBioNotMeToken("wrong scope")
    if not claims.get("sub") or not claims.get("jti"):
        raise InvalidBioNotMeToken("missing claims")
    return claims

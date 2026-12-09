import jwt
from fastapi import Request
from slowapi import Limiter
from slowapi.util import get_remote_address

from app.core.config import settings
from app.core.security import decode_token
from app.schemas.auth import PinLoginRequest


def per_user_or_ip(request: Request) -> str:
    """Rate-limit key: the JWT subject if the request is authenticated,
    otherwise the client IP.

    PRD §9.3 requires money endpoints to be limited per-user, not per-IP,
    so that a shared NAT (carrier network, office) doesn't share the quota.
    We decode the Authorization header to extract the user id and fall back
    to the IP for unauthenticated hits (which shouldn't normally reach the
    money endpoints — they're gated by get_current_user — but we still
    need a key to return a 401 quickly under flood).
    """
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        token = auth[7:]
        try:
            payload = jwt.decode(
                token,
                settings.SECRET_KEY,
                algorithms=[settings.ALGORITHM],
                options={"verify_exp": False, "verify_iat": False},  # key derivation only
            )
            sub = payload.get("sub")
            if sub:
                return f"user:{sub}"
        except jwt.PyJWTError:
            pass
    return get_remote_address(request)


def pin_login_key(request: Request) -> str:
    """Rate-limit key for /auth/pin-login: the refresh token's ``sub``.

    The ``pin_login_bucket`` dependency verifies the body's refresh token
    (signature, expiry, typ=refresh) and stashes the subject on
    ``request.state``. Only a VERIFIED subject is trusted: an unsigned or
    forged token carrying a victim's ``sub`` must not be able to burn that
    victim's bucket. Anything that fails verification falls back to the
    client IP.
    """
    sub = getattr(request.state, "pin_login_sub", None)
    if sub:
        return f"pin-login:{sub}"
    return get_remote_address(request)


def set_refresh_sub(request: Request, refresh_token: str | None) -> None:
    """Stash a VERIFIED refresh-token subject for ``pin_login_key``."""
    if not refresh_token:
        return
    try:
        payload = decode_token(refresh_token)
    except Exception:  # noqa: BLE001 - any verification failure means "use IP"
        return
    sub = payload.get("sub")
    if payload.get("typ") == "refresh" and isinstance(sub, str) and sub:
        request.state.pin_login_sub = sub[:64]


async def pin_login_bucket(request: Request, req: PinLoginRequest) -> None:
    set_refresh_sub(request, req.refresh_token)


def bio_login_key(request: Request) -> str:
    """Rate-limit key for biometric login: the owner of a DB-CONFIRMED
    ``key_id`` + ``device_id`` pair, else the client IP.

    ``bio_login_bucket`` stashes ``bio_login_sub`` only after the pair matched
    a stored key. Someone who knows just a ``key_id`` never reaches the
    victim's per-user bucket: an unconfirmed pair falls back to their own IP.
    """
    sub = getattr(request.state, "bio_login_sub", None)
    if sub:
        return f"bio-login:{sub}"
    return get_remote_address(request)


def bio_login_unverified(request: Request) -> bool:
    """``exempt_when`` for the per-user bucket: an unconfirmed pair has no user
    bucket at all and is limited only by the 30/min IP bucket."""
    return not getattr(request.state, "bio_login_sub", None)


def build_limiter(storage_uri: str | None = None, key_prefix: str = "") -> Limiter:
    """Build the app limiter. Counters live in ``storage_uri`` (default: the
    shared Redis) rather than per-process memory, so N gunicorn workers
    enforce one limit instead of N times the limit."""
    return Limiter(
        key_func=get_remote_address,
        storage_uri=storage_uri or settings.RATELIMIT_STORAGE_URI or settings.REDIS_URL,
        key_prefix=key_prefix,
    )


limiter = build_limiter()

"""Redis-backed refresh token store.

Stores one key per issued refresh token JTI:
    refresh:{user_id}:{jti}  →  "1"   (TTL = token lifetime)

Operations:
    save(user_id, jti, ttl) — called on login / verify_otp / refresh
    is_valid(user_id, jti)  — called during /refresh to check liveness
    revoke(user_id, jti)    — called when refresh succeeds (rotate old jti out)
    revoke_all(user_id)     — called on password reset (logout all devices);
                              also drops every reuse-interval grace entry

Reuse interval (grace): when a refresh token is rotated, the NEW pair is
cached for a short window under ``refresh_grace:{user_id}:{old_jti}`` so a
retry of the same old token (lost response, double tap) is answered with the
same pair instead of being treated as a replay attack.
"""
import json
from typing import Any, Protocol

from jwt import PyJWTError
from redis.asyncio import Redis

from app.core.logger import log


class TokenStore(Protocol):
    async def save(self, *, user_id: str, jti: str, ttl_seconds: int) -> None: ...
    async def is_valid(self, *, user_id: str, jti: str) -> bool: ...
    async def revoke(self, *, user_id: str, jti: str) -> None: ...
    async def revoke_all(self, *, user_id: str) -> None: ...
    async def claim_grace(
        self, *, user_id: str, old_jti: str, payload: str, ttl_seconds: int
    ) -> bool: ...
    async def get_grace(self, *, user_id: str, old_jti: str) -> str | None: ...


class NullTokenStore:
    """No-op token store — skips all Redis calls.

    Used as the default when no token_store is injected (e.g., existing unit tests
    that do not need revocation semantics).  All tokens are considered valid.
    """

    async def save(self, *, user_id: str, jti: str, ttl_seconds: int) -> None:
        pass

    async def is_valid(self, *, user_id: str, jti: str) -> bool:
        return True

    async def revoke(self, *, user_id: str, jti: str) -> None:
        pass

    async def revoke_all(self, *, user_id: str) -> None:
        pass

    async def claim_grace(
        self, *, user_id: str, old_jti: str, payload: str, ttl_seconds: int
    ) -> bool:
        return True

    async def get_grace(self, *, user_id: str, old_jti: str) -> str | None:
        return None


class RedisTokenStore:
    def __init__(self, *, redis: Redis) -> None:
        self._r = redis

    def _key(self, user_id: str, jti: str) -> str:
        return f"refresh:{user_id}:{jti}"

    async def save(self, *, user_id: str, jti: str, ttl_seconds: int) -> None:
        await self._r.set(self._key(user_id, jti), "1", ex=ttl_seconds)

    async def revoke(self, *, user_id: str, jti: str) -> None:
        await self._r.delete(self._key(user_id, jti))

    def _grace_key(self, user_id: str, old_jti: str) -> str:
        return f"refresh_grace:{user_id}:{old_jti}"

    async def revoke_all(self, *, user_id: str) -> None:
        # SCAN to avoid blocking on large keyspaces. Grace entries go too, so
        # a replay after "log out everywhere" cannot be answered from cache.
        for pattern in (f"refresh:{user_id}:*", f"refresh_grace:{user_id}:*"):
            async for key in self._r.scan_iter(match=pattern):
                await self._r.delete(key)

    async def claim_grace(
        self, *, user_id: str, old_jti: str, payload: str, ttl_seconds: int
    ) -> bool:
        """SET NX: first rotation wins; a concurrent duplicate gets False."""
        return bool(
            await self._r.set(
                self._grace_key(user_id, old_jti), payload, ex=ttl_seconds, nx=True
            )
        )

    async def get_grace(self, *, user_id: str, old_jti: str) -> str | None:
        val = await self._r.get(self._grace_key(user_id, old_jti))
        if val is None:
            return None
        return val.decode() if isinstance(val, bytes) else val

    async def is_valid(self, *, user_id: str, jti: str) -> bool:
        return bool(await self._r.exists(self._key(user_id, jti)))


async def commit_rotation(
    store: TokenStore,
    *,
    user_id: str,
    old_jti: str,
    new_jti: str,
    pair: dict[str, Any],
    refresh_ttl_seconds: int,
    grace_seconds: int,
) -> dict[str, Any]:
    """Persist a freshly minted pair, then retire the old jti.

    Order matters: the new jti is saved BEFORE the old one is revoked so a
    failure part-way cannot burn the caller's only valid token. If a
    concurrent duplicate already claimed the grace slot, our pair is
    discarded and the winner's is returned so both callers converge on one
    live refresh jti.
    """
    await store.save(user_id=user_id, jti=new_jti, ttl_seconds=refresh_ttl_seconds)
    if grace_seconds > 0:
        won = await store.claim_grace(
            user_id=user_id,
            old_jti=old_jti,
            payload=json.dumps(pair),
            ttl_seconds=grace_seconds,
        )
        if not won:
            winner = await store.get_grace(user_id=user_id, old_jti=old_jti)
            if winner is not None:
                await store.revoke(user_id=user_id, jti=new_jti)
                won_pair: dict[str, Any] = json.loads(winner)
                return won_pair
    await store.revoke(user_id=user_id, jti=old_jti)
    return pair


async def load_grace_pair(
    store: TokenStore, *, user_id: str, old_jti: str, decode: Any
) -> dict[str, Any] | None:
    """Return the cached pair for a rotated-out jti, only if its refresh
    token is still live (never hand out an already-superseded token)."""
    raw = await store.get_grace(user_id=user_id, old_jti=old_jti)
    if raw is None:
        return None
    try:
        pair: dict[str, Any] = json.loads(raw)
        new_jti = decode(pair["refresh_token"])["jti"]
    except (ValueError, KeyError, TypeError, PyJWTError):
        log.warning("Corrupt refresh grace entry for user_id=%s; ignoring", user_id)
        return None
    if not await store.is_valid(user_id=user_id, jti=new_jti):
        return None
    return pair


async def revoked_since_rotation(
    db, user, revoked_before, token_store: TokenStore, *, new_jti: str
) -> bool:
    """Re-read ``user.tokens_revoked_at`` after a rotation was saved.

    A revoke stamps the user row (commit) before it clears the refresh keyspace.
    If the stamp moved while this rotation was validating and saving, the new pair
    may postdate the stamp and sit in the keyspace after ``revoke_all``: retire its
    jti and return True so the caller refuses to hand the pair out. If the re-read
    still shows the old stamp, any later stamp committed after the save, so the pair
    was minted first and the millisecond compare revokes it."""
    db.refresh(user)  # fresh SELECT, never the identity-map value
    if user.tokens_revoked_at == revoked_before:
        return False
    await token_store.revoke(user_id=str(user.id), jti=new_jti)
    return True


def stamp_tokens_revoked(db, user_id) -> bool:
    """Stamp ``users.tokens_revoked_at = now`` (no commit) so every access
    token issued before now is refused at the gate. Refresh replay detection
    clears the refresh keyspace, but access tokens live on until their expiry
    unless the user row carries this stamp too. False when the user does not
    exist (a malformed or stale ``sub``)."""
    from datetime import UTC, datetime

    from app.db.models.user import User

    user = db.query(User).filter(User.id == user_id).first()
    if user is None:
        return False
    user.tokens_revoked_at = datetime.now(UTC)
    return True

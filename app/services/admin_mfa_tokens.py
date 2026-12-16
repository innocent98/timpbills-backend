"""Short-lived, single-use tokens between the password step and the second step
of an admin sign-in: a ``challenge`` (enrolled admin, send a code) or an
``enrol`` token (not enrolled yet, may only set up 2FA). Only a hash of the
token is stored in Redis, so a Redis read cannot be replayed."""
import hashlib
import secrets

from redis.asyncio import Redis

CHALLENGE = "challenge"
ENROL = "enrol"


class AdminMfaTokens:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    @staticmethod
    def _key(kind: str, token: str) -> str:
        return f"admin_mfa:{kind}:{hashlib.sha256(token.encode()).hexdigest()}"

    async def issue(self, kind: str, admin_id: str, ttl_seconds: int) -> str:
        token = secrets.token_urlsafe(32)
        await self._redis.set(self._key(kind, token), admin_id, ex=ttl_seconds)
        return token

    async def peek(self, kind: str, token: str) -> str | None:
        return await self._redis.get(self._key(kind, token))

    async def consume(self, kind: str, token: str) -> None:
        await self._redis.delete(self._key(kind, token))

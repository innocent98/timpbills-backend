"""Opaque server-side admin sessions in Redis.

Admin auth deliberately does NOT use JWT: an opaque session id in an
httpOnly cookie keeps the token out of browser JS (XSS-safe) and lets us
revoke instantly by deleting one key.

Limits (AML plan 4.8, enforced in ``get`` against an injectable clock so tests
never sleep): idle timeout (default 30 min, slid by ``refresh``), absolute
lifetime (default 12 h, never extended) and at most ``max_sessions`` live
sessions per admin (the oldest is evicted when a new one is created). Each
session carries its own CSRF secret (the double-submit cookie must match it) and
``mfa_at``, the moment the admin last proved a second factor, which
``require_step_up`` checks for high-risk actions.
"""
import json
import secrets
import time
from collections.abc import Callable
from datetime import UTC, datetime

from redis.asyncio import Redis


class AdminSessionStore:
    def __init__(
        self,
        *,
        redis: Redis,
        ttl_seconds: int,
        absolute_seconds: int = 12 * 3600,
        max_sessions: int = 3,
        clock: Callable[[], float] = time.time,
    ) -> None:
        # ``ttl_seconds`` is the IDLE timeout (the name is kept for callers).
        self._redis = redis
        self._ttl = ttl_seconds
        self._absolute = absolute_seconds
        self._max = max_sessions
        self._clock = clock

    def now(self) -> float:
        return self._clock()

    @staticmethod
    def _key(sid: str) -> str:
        return f"admin_session:{sid}"

    @staticmethod
    def _index(admin_id: str) -> str:
        return f"admin_sessions:{admin_id}"

    async def create(
        self, *, admin_id: str, role: str, mfa_at: float | None = None, csrf: str | None = None
    ) -> str:
        now = self._clock()
        sid = secrets.token_urlsafe(32)
        payload = json.dumps({
            "admin_id": admin_id,
            "role": role,
            "created_at": datetime.fromtimestamp(now, UTC).isoformat(),
            "created_ts": now,
            "last_seen_ts": now,
            "mfa_at": mfa_at,
            "csrf": csrf or secrets.token_urlsafe(32),
        })
        await self._redis.set(self._key(sid), payload, ex=self._redis_ttl(now, now))
        index = self._index(admin_id)
        await self._redis.zadd(index, {sid: now})
        await self._redis.expire(index, self._absolute)
        await self._enforce_cap(admin_id)
        return sid

    def _redis_ttl(self, created_ts: float, now: float) -> int:
        remaining = int(created_ts + self._absolute - now)
        return max(1, min(self._ttl, remaining))

    async def _enforce_cap(self, admin_id: str) -> None:
        index = self._index(admin_id)
        members = await self._redis.zrange(index, 0, -1)  # oldest first
        live: list[str] = []
        for sid in members:
            if await self._redis.exists(self._key(sid)):
                live.append(sid)
            else:
                await self._redis.zrem(index, sid)  # expired: drop from the index
        for sid in live[: max(0, len(live) - self._max)]:
            await self._redis.delete(self._key(sid))
            await self._redis.zrem(index, sid)

    async def get(self, sid: str) -> dict | None:
        raw = await self._redis.get(self._key(sid))
        if raw is None:
            return None
        data = json.loads(raw)
        created = data.get("created_ts")
        last_seen = data.get("last_seen_ts")
        if created is None or last_seen is None:
            # A session minted before limits and 2FA existed: end it, so the
            # admin signs in again and goes through the new flow.
            await self.delete(sid)
            return None
        now = self._clock()
        if now - last_seen >= self._ttl or now - created >= self._absolute:
            await self.delete(sid)
            return None
        return data

    async def refresh(self, sid: str) -> None:
        """Slide the idle timeout (never past the absolute lifetime)."""
        raw = await self._redis.get(self._key(sid))
        if raw is None:
            return
        data = json.loads(raw)
        now = self._clock()
        data["last_seen_ts"] = now
        # xx: only if the key still exists. A revoke (revoke_all, delete) that lands
        # between our read and this write must not be undone by writing it back.
        await self._redis.set(
            self._key(sid), json.dumps(data), ex=self._redis_ttl(data["created_ts"], now), xx=True
        )

    async def set_mfa_at(self, sid: str, when: float) -> None:
        raw = await self._redis.get(self._key(sid))
        if raw is None:
            return
        data = json.loads(raw)
        data["mfa_at"] = when
        ttl = await self._redis.ttl(self._key(sid))
        await self._redis.set(self._key(sid), json.dumps(data), ex=max(1, ttl), xx=True)

    async def delete(self, sid: str) -> None:
        raw = await self._redis.get(self._key(sid))
        await self._redis.delete(self._key(sid))
        if raw is not None:
            try:
                await self._redis.zrem(self._index(json.loads(raw)["admin_id"]), sid)
            except (KeyError, ValueError):
                pass

    async def revoke_all(self, admin_id: str) -> int:
        """End every session of one admin (deactivation, 2FA reset). Returns how
        many live sessions were removed."""
        index = self._index(admin_id)
        removed = 0
        for sid in await self._redis.zrange(index, 0, -1):
            removed += int(await self._redis.delete(self._key(sid)))
        await self._redis.delete(index)
        return removed

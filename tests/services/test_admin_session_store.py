import pytest
from fakeredis.aioredis import FakeRedis

from app.services.admin_session_store import AdminSessionStore


@pytest.mark.asyncio
async def test_create_get_refresh_delete():
    redis = FakeRedis(decode_responses=True)
    store = AdminSessionStore(redis=redis, ttl_seconds=100)

    sid = await store.create(admin_id="abc", role="superadmin")
    assert isinstance(sid, str) and len(sid) > 20

    data = await store.get(sid)
    assert data["admin_id"] == "abc"
    assert data["role"] == "superadmin"

    # refresh extends TTL (still present)
    await store.refresh(sid)
    assert await store.get(sid) is not None

    await store.delete(sid)
    assert await store.get(sid) is None
    await redis.aclose()


@pytest.mark.asyncio
async def test_get_unknown_returns_none():
    redis = FakeRedis(decode_responses=True)
    store = AdminSessionStore(redis=redis, ttl_seconds=100)
    assert await store.get("nope") is None
    await redis.aclose()


class _Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _store(redis, clock, **kw):
    return AdminSessionStore(redis=redis, ttl_seconds=1800, absolute_seconds=43200, clock=clock, **kw)


@pytest.mark.asyncio
async def test_idle_timeout():
    redis, clock = FakeRedis(decode_responses=True), _Clock()
    store = _store(redis, clock)
    sid = await store.create(admin_id="a1", role="support", mfa_at=clock())
    clock.t += 1799
    assert await store.get(sid) is not None
    clock.t += 2  # 1801 s since the session was last seen
    assert await store.get(sid) is None
    assert await redis.exists(f"admin_session:{sid}") == 0  # and it is gone, not just hidden
    await redis.aclose()


@pytest.mark.asyncio
async def test_refresh_slides_idle_but_not_absolute():
    redis, clock = FakeRedis(decode_responses=True), _Clock()
    store = _store(redis, clock)
    sid = await store.create(admin_id="a1", role="support", mfa_at=clock())
    for _ in range(20):  # active every 20 minutes for ~6.7 hours: never idle
        clock.t += 1200
        assert await store.get(sid) is not None
        await store.refresh(sid)
    clock.t += 43200  # long past 12 h since creation, even though just refreshed
    assert await store.get(sid) is None
    await redis.aclose()


@pytest.mark.asyncio
async def test_absolute_timeout():
    redis, clock = FakeRedis(decode_responses=True), _Clock()
    store = _store(redis, clock)
    sid = await store.create(admin_id="a1", role="support", mfa_at=clock())
    for _ in range(24):  # keep it busy so only the absolute limit can end it
        clock.t += 1790
        assert await store.get(sid) is not None
        await store.refresh(sid)
    clock.t += 1790  # 12 h 0 m 0 s +: 25 * 1790 = 44750 s
    assert await store.get(sid) is None
    await redis.aclose()


@pytest.mark.asyncio
async def test_fourth_session_evicts_oldest():
    redis, clock = FakeRedis(decode_responses=True), _Clock()
    store = _store(redis, clock, max_sessions=3)
    sids = []
    for _ in range(4):
        clock.t += 1
        sids.append(await store.create(admin_id="a1", role="support", mfa_at=clock()))
    assert await store.get(sids[0]) is None  # the oldest was evicted
    for sid in sids[1:]:
        assert await store.get(sid) is not None
    other = await store.create(admin_id="a2", role="support", mfa_at=clock())
    assert await store.get(other) is not None  # another admin's sessions are untouched
    await redis.aclose()


@pytest.mark.asyncio
async def test_revoke_all_ends_every_session_of_one_admin_only():
    redis, clock = FakeRedis(decode_responses=True), _Clock()
    store = _store(redis, clock)
    mine = [await store.create(admin_id="a1", role="support", mfa_at=clock()) for _ in range(2)]
    theirs = await store.create(admin_id="a2", role="support", mfa_at=clock())
    assert await store.revoke_all("a1") == 2
    assert [await store.get(s) for s in mine] == [None, None]
    assert await store.get(theirs) is not None
    await redis.aclose()


@pytest.mark.asyncio
async def test_session_minted_before_limits_existed_is_ended():
    redis = FakeRedis(decode_responses=True)
    await redis.set("admin_session:old", '{"admin_id": "a1", "role": "support"}', ex=100)
    store = _store(redis, _Clock())
    assert await store.get("old") is None
    assert await redis.exists("admin_session:old") == 0
    await redis.aclose()


@pytest.mark.asyncio
async def test_each_session_has_its_own_csrf_secret():
    redis, clock = FakeRedis(decode_responses=True), _Clock()
    store = _store(redis, clock)
    a = await store.get(await store.create(admin_id="a1", role="support", mfa_at=clock()))
    b = await store.get(await store.create(admin_id="a1", role="support", mfa_at=clock()))
    assert a["csrf"] and b["csrf"] and a["csrf"] != b["csrf"]
    await redis.aclose()


class _RevokeAfterRead:
    """Wraps Redis so the session is revoked right after a read: the exact
    interleaving of a request refreshing while another call revokes."""

    def __init__(self, redis, sid_key):
        self._redis, self._sid_key, self.armed = redis, sid_key, False

    async def get(self, key):
        value = await self._redis.get(key)
        if self.armed and key == self._sid_key:
            await self._redis.delete(key)
        return value

    def __getattr__(self, name):
        return getattr(self._redis, name)


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["refresh", "set_mfa_at"])
async def test_a_revoked_session_is_not_revived_by_a_concurrent_write(op):
    redis, clock = FakeRedis(decode_responses=True), _Clock()
    store = _store(redis, clock)
    sid = await store.create(admin_id="a1", role="support", mfa_at=clock())
    racing = _RevokeAfterRead(redis, f"admin_session:{sid}")
    store._redis = racing
    racing.armed = True
    if op == "refresh":
        await store.refresh(sid)
    else:
        await store.set_mfa_at(sid, clock())
    assert await redis.exists(f"admin_session:{sid}") == 0
    await redis.aclose()

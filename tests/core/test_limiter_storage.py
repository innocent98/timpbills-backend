"""Rate-limit counters must live in shared storage, not per-worker memory."""

from uuid import uuid4

import pytest
import redis as redis_lib
from limits import parse
from limits.storage import MemoryStorage, RedisStorage

from app.core.config import settings
from app.core.limiter import build_limiter, limiter


def test_default_limiter_uses_configured_storage_uri():
    # Test runs pin RATELIMIT_STORAGE_URI=memory:// in tests/conftest.py so
    # counts stay isolated; the app limiter must honour that setting.
    assert settings.RATELIMIT_STORAGE_URI == "memory://"
    assert isinstance(limiter._storage, MemoryStorage)


def test_storage_falls_back_to_redis_url(monkeypatch):
    monkeypatch.setattr(settings, "RATELIMIT_STORAGE_URI", None)
    monkeypatch.setattr(settings, "REDIS_URL", "redis://localhost:6379/0")
    built = build_limiter()
    assert isinstance(built._storage, RedisStorage)


def _redis_up() -> bool:
    try:
        return bool(redis_lib.Redis.from_url(settings.REDIS_URL, socket_connect_timeout=1).ping())
    except Exception:  # noqa: BLE001 - any failure means "no Redis here"
        return False


@pytest.mark.skipif(not _redis_up(), reason="needs a reachable Redis (CI service)")
def test_two_workers_share_one_counter():
    # Two limiter instances stand in for two gunicorn workers. The random key
    # isolates this test from any other counter in the shared Redis; it
    # expires with its 1-minute window.
    worker_a = build_limiter(storage_uri=settings.REDIS_URL)
    worker_b = build_limiter(storage_uri=settings.REDIS_URL)
    rate = parse("2/minute")
    key = f"k-{uuid4().hex}"
    assert worker_a.limiter.hit(rate, key)
    assert worker_b.limiter.hit(rate, key)
    assert not worker_a.limiter.hit(rate, key)

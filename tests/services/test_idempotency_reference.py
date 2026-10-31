"""The in-flight sentinel can carry the transaction reference."""
import pytest

from app.services.idempotency_service import IdempotencyService


@pytest.mark.asyncio
async def test_reference_roundtrip_keeps_in_flight_semantics_and_ttl(fake_redis):
    svc = IdempotencyService(redis=fake_redis)
    assert (await svc.lookup_or_acquire(user_id="u", key="k", request_hash="h"))[0] == "acquired"
    assert await svc.in_flight_reference(user_id="u", key="k") is None

    await svc.set_reference(user_id="u", key="k", reference="TMP-REF-1")

    assert await svc.in_flight_reference(user_id="u", key="k") == "TMP-REF-1"
    state, cached = await svc.lookup_or_acquire(user_id="u", key="k", request_hash="h")
    assert (state, cached) == ("in_flight", None)
    assert await fake_redis.ttl("idempotency:u:k") > 23 * 60 * 60


@pytest.mark.asyncio
async def test_set_reference_never_overwrites_a_final_entry_or_missing_slot(fake_redis):
    svc = IdempotencyService(redis=fake_redis)
    await svc.set_reference(user_id="u", key="gone", reference="R")
    assert await fake_redis.get("idempotency:u:gone") is None

    await svc.lookup_or_acquire(user_id="u", key="k", request_hash="h")
    await svc.store(user_id="u", key="k", request_hash="h", response_status=200, response_body={"a": 1})
    await svc.set_reference(user_id="u", key="k", reference="R")
    state, cached = await svc.lookup_or_acquire(user_id="u", key="k", request_hash="h")
    assert state == "hit" and cached == (200, {"a": 1})
    assert await svc.in_flight_reference(user_id="u", key="k") is None


@pytest.mark.asyncio
async def test_release_in_flight_still_clears_a_sentinel_with_reference(fake_redis):
    svc = IdempotencyService(redis=fake_redis)
    await svc.lookup_or_acquire(user_id="u", key="k", request_hash="h")
    await svc.set_reference(user_id="u", key="k", reference="R")
    await svc.release_in_flight(user_id="u", key="k")
    assert await fake_redis.get("idempotency:u:k") is None

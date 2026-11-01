"""API tests for the international airtime catalog: countries and
operators (GET only, no purchase)."""

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient

from app.api.deps import (
    get_db,
    get_email_provider,
    get_redis,
    get_token_store,
    reset_fake_email,
    reset_fake_paystack,
    reset_fake_push,
    reset_fake_sms,
    reset_fake_vtpass,
)
from app.core.config import settings
from app.core.limiter import limiter
from app.integrations.email.fake import FakeEmailClient
from app.integrations.vtpass import factory as _vtpass_factory
from app.integrations.vtpass.base import ProviderTemporaryFailure
from app.main import app
from app.services.token_store import RedisTokenStore

import tests.e2e.test_auth_full_flows as _e2e_mod
from tests.e2e.test_auth_full_flows import _seed_logged_in_user

_test_email_client = FakeEmailClient()


@pytest_asyncio.fixture
async def client(db_session):
    def _get_db():
        try:
            yield db_session
        finally:
            pass

    fake_redis = FakeRedis(decode_responses=True)

    async def _get_redis():
        return fake_redis

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_token_store] = lambda: RedisTokenStore(redis=fake_redis)
    app.dependency_overrides[get_email_provider] = lambda: _test_email_client
    app.dependency_overrides[get_redis] = _get_redis
    reset_fake_sms()
    reset_fake_email()
    reset_fake_paystack()
    reset_fake_vtpass()
    reset_fake_push()
    _test_email_client.sent.clear()
    _orig = _e2e_mod._e2e_email_client
    _e2e_mod._e2e_email_client = _test_email_client

    limiter.enabled = False
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        c.fake_redis = fake_redis  # for idempotency-cache assertions
        yield c
    limiter.enabled = True
    _e2e_mod._e2e_email_client = _orig
    await fake_redis.aclose()
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _intl_on(monkeypatch):
    monkeypatch.setattr(settings, "BILL_INTL_AIRTIME_ENABLED", True)


COUNTRIES = "/api/v1/bills/airtime/international/countries"
OPERATORS = "/api/v1/bills/airtime/international/operators"


@pytest.mark.asyncio
async def test_countries_exclude_ng_and_sorted_by_name(client):
    _, headers = await _seed_logged_in_user(client)
    r = await client.get(COUNTRIES, headers=headers)
    assert r.status_code == 200, r.text
    countries = r.json()["data"]["countries"]
    codes = [c["code"] for c in countries]
    assert "NG" not in codes
    assert {"GH", "GB"} <= set(codes)
    names = [c["name"] for c in countries]
    assert names == sorted(names)
    gh = next(c for c in countries if c["code"] == "GH")
    assert set(gh) == {"code", "name", "currency", "dial_prefix", "flag_url"}
    assert gh["name"] == "Ghana"
    assert gh["dial_prefix"] == "+233"


@pytest.mark.asyncio
async def test_operators_for_ghana(client):
    _, headers = await _seed_logged_in_user(client)
    r = await client.get(OPERATORS, params={"code": "GH"}, headers=headers)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["country_code"] == "GH"
    ops = {o["operator_id"]: o["name"] for o in data["operators"]}
    assert ops == {
        "5": "Ghana MTN",
        "537": "Ghana AirtelTigo",
        "278": "Ghana Telecel (Vodafone)",
    }
    assert set(data["operators"][0]) == {"operator_id", "name", "image_url"}


@pytest.mark.asyncio
async def test_flag_off_is_503_on_both_routes(client, monkeypatch):
    _, headers = await _seed_logged_in_user(client)
    monkeypatch.setattr(settings, "BILL_INTL_AIRTIME_ENABLED", False)
    g1 = await client.get(COUNTRIES, headers=headers)
    g2 = await client.get(OPERATORS, params={"code": "GH"}, headers=headers)
    for r in (g1, g2):
        assert r.status_code == 503, r.text
        assert r.json()["error"]["code"] == "SERVICE_UNAVAILABLE"


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["gh", "GHA", "G", "G1", "", "NG "])
async def test_operators_code_must_be_two_uppercase_letters(client, code):
    _, headers = await _seed_logged_in_user(client)
    r = await client.get(OPERATORS, params={"code": code}, headers=headers)
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_operators_code_is_required(client):
    _, headers = await _seed_logged_in_user(client)
    r = await client.get(OPERATORS, headers=headers)
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_countries_cached_24h_under_documented_key(client):
    _, headers = await _seed_logged_in_user(client)
    fake = _vtpass_factory.get_fake_singleton()
    real = fake.list_intl_countries
    calls = []

    async def _counted(**kw):
        calls.append(1)
        return await real(**kw)

    fake.list_intl_countries = _counted
    r1 = await client.get(COUNTRIES, headers=headers)
    r2 = await client.get(COUNTRIES, headers=headers)
    assert r1.status_code == r2.status_code == 200
    assert r1.json()["data"] == r2.json()["data"]
    assert len(calls) == 1
    ttl = await client.fake_redis.ttl("vtpass:intl:countries")
    assert 86000 < ttl <= 86400


@pytest.mark.asyncio
async def test_operators_cached_per_country(client):
    _, headers = await _seed_logged_in_user(client)
    fake = _vtpass_factory.get_fake_singleton()
    real = fake.list_intl_operators
    calls = []

    async def _counted(**kw):
        calls.append(kw["country_code"])
        return await real(**kw)

    fake.list_intl_operators = _counted
    await client.get(OPERATORS, params={"code": "GH"}, headers=headers)
    await client.get(OPERATORS, params={"code": "GH"}, headers=headers)
    await client.get(OPERATORS, params={"code": "GB"}, headers=headers)
    await client.get(OPERATORS, params={"code": "GB"}, headers=headers)
    assert calls == ["GH", "GB", "GB"]
    ttl = await client.fake_redis.ttl("vtpass:intl:operators:GH")
    assert 86000 < ttl <= 86400
    assert await client.fake_redis.exists("vtpass:intl:operators:GB") == 0


@pytest.mark.asyncio
async def test_empty_country_list_is_503_and_never_cached(client):
    _, headers = await _seed_logged_in_user(client)
    fake = _vtpass_factory.get_fake_singleton()
    real = fake.list_intl_countries

    async def _empty(**kw):
        return []

    fake.list_intl_countries = _empty
    r = await client.get(COUNTRIES, headers=headers)
    assert r.status_code == 503, r.text
    assert r.json()["error"]["code"] == "VTPASS_UNAVAILABLE"
    assert await client.fake_redis.exists("vtpass:intl:countries") == 0

    fake.list_intl_countries = real  # recovery is immediate: nothing was cached
    r2 = await client.get(COUNTRIES, headers=headers)
    assert r2.status_code == 200
    assert r2.json()["data"]["countries"]


@pytest.mark.asyncio
async def test_country_list_of_only_ng_is_also_a_provider_fault(client):
    _, headers = await _seed_logged_in_user(client)
    fake = _vtpass_factory.get_fake_singleton()
    real = fake.list_intl_countries

    async def _only_ng(**kw):
        return [c for c in await real(**kw) if c.code == "NG"]

    fake.list_intl_countries = _only_ng
    r = await client.get(COUNTRIES, headers=headers)
    assert r.status_code == 503, r.text
    assert await client.fake_redis.exists("vtpass:intl:countries") == 0


@pytest.mark.asyncio
async def test_country_without_topup_is_200_empty_and_not_cached(client):
    _, headers = await _seed_logged_in_user(client)
    fake = _vtpass_factory.get_fake_singleton()
    real = fake.list_intl_operators
    calls = []

    async def _none(**kw):
        calls.append(1)
        return []

    fake.list_intl_operators = _none
    r1 = await client.get(OPERATORS, params={"code": "GB"}, headers=headers)
    r2 = await client.get(OPERATORS, params={"code": "GB"}, headers=headers)
    assert r1.status_code == r2.status_code == 200, r1.text
    assert r1.json()["data"] == {"country_code": "GB", "operators": []}
    assert len(calls) == 2
    assert await client.fake_redis.exists("vtpass:intl:operators:GB") == 0
    fake.list_intl_operators = real


@pytest.mark.asyncio
async def test_provider_down_is_503_vtpass_unavailable(client):
    _, headers = await _seed_logged_in_user(client)
    fake = _vtpass_factory.get_fake_singleton()

    async def _down(**kw):
        raise ProviderTemporaryFailure("vtpass network error: ConnectTimeout")

    fake.list_intl_countries = _down
    fake.list_intl_operators = _down
    g1 = await client.get(COUNTRIES, headers=headers)
    g2 = await client.get(OPERATORS, params={"code": "GH"}, headers=headers)
    for r in (g1, g2):
        assert r.status_code == 503, r.text
        assert r.json()["error"]["code"] == "VTPASS_UNAVAILABLE"


@pytest.mark.asyncio
async def test_redis_failure_does_not_break_the_catalog(client, monkeypatch):
    from redis.exceptions import RedisError

    _, headers = await _seed_logged_in_user(client)

    async def _boom(*a, **kw):
        raise RedisError("redis down")

    # Only the bill service's reads and writes fail; auth keeps its own store.
    monkeypatch.setattr(client.fake_redis, "get", _boom)
    monkeypatch.setattr(client.fake_redis, "set", _boom)
    g1 = await client.get(COUNTRIES, headers=headers)
    g2 = await client.get(OPERATORS, params={"code": "GH"}, headers=headers)
    assert g1.status_code == 200, g1.text
    assert g2.status_code == 200, g2.text

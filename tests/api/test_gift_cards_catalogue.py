"""API tests for /bills/gift-cards catalogue, pricing and quote."""

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient

from app.api.deps import (
    _fake_email_singleton,  # noqa: F401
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
from app.integrations.sogo.errors import SogoTemporaryError
from app.integrations.sogo.factory import get_fake_sogo, reset_fake_sogo
from app.main import app
from app.services.token_store import RedisTokenStore

import tests.e2e.test_auth_full_flows as _e2e_mod
from tests.e2e.test_auth_full_flows import _seed_logged_in_user

_test_email_client = FakeEmailClient()
BASE = "/api/v1/bills/gift-cards"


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
    reset_fake_sogo()
    _test_email_client.sent.clear()
    _orig = _e2e_mod._e2e_email_client
    _e2e_mod._e2e_email_client = _test_email_client

    limiter.enabled = False
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        c.fake_redis = fake_redis
        yield c
    limiter.enabled = True
    _e2e_mod._e2e_email_client = _orig
    await fake_redis.aclose()
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _gift_cards_on(monkeypatch):
    monkeypatch.setattr(settings, "BILL_GIFT_CARDS_ENABLED", True)
    monkeypatch.setattr(settings, "GIFT_CARD_ALLOWED_COUNTRIES", "")
    monkeypatch.setattr(settings, "GIFT_CARD_ALLOWED_PRODUCT_IDS", "")
    monkeypatch.setattr(settings, "GIFT_CARD_MARKUP_PERCENT", __import__("decimal").Decimal("0"))


def _quote_body(**over) -> dict:
    return {
        "product_id": 18270,
        "country_code": "US",
        "amount": "25.00",
        "quantity": 1,
        **over,
    }


@pytest.mark.asyncio
async def test_countries_listed(client):
    _, headers = await _seed_logged_in_user(client)
    r = await client.get(f"{BASE}/countries", headers=headers)
    assert r.status_code == 200, r.text
    codes = [c["code"] for c in r.json()["data"]["countries"]]
    assert codes == ["US", "GB"]
    assert set(r.json()["data"]["countries"][0]) == {"code", "name", "flag_url"}


@pytest.mark.asyncio
async def test_countries_filtered_by_allow_list(client, monkeypatch):
    monkeypatch.setattr(settings, "GIFT_CARD_ALLOWED_COUNTRIES", "US")
    _, headers = await _seed_logged_in_user(client)
    r = await client.get(f"{BASE}/countries", headers=headers)
    assert [c["code"] for c in r.json()["data"]["countries"]] == ["US"]


@pytest.mark.asyncio
async def test_products_shape_and_search(client):
    _, headers = await _seed_logged_in_user(client)
    r = await client.get(f"{BASE}/products?country_code=US&search=ama", headers=headers)
    assert r.status_code == 200, r.text
    products = r.json()["data"]["products"]
    assert [p["id"] for p in products] == [18270]
    p = products[0]
    assert p["fixed_amounts"] == ["10.00", "25.00", "50.00", "100.00"]
    assert p["denomination_type"] == "fixed"
    assert p["min_amount"] is None
    assert set(p) == {
        "id",
        "name",
        "brand",
        "country_code",
        "currency",
        "logo_url",
        "denomination_type",
        "fixed_amounts",
        "min_amount",
        "max_amount",
        "redeem_instructions",
    }
    r2 = await client.get(f"{BASE}/products?country_code=US&search=steam", headers=headers)
    steam = r2.json()["data"]["products"][0]
    assert steam["min_amount"] == "5.00"
    assert steam["max_amount"] == "500.00"


@pytest.mark.asyncio
async def test_products_filtered_by_allowed_ids(client, monkeypatch):
    monkeypatch.setattr(settings, "GIFT_CARD_ALLOWED_PRODUCT_IDS", "18271")
    _, headers = await _seed_logged_in_user(client)
    r = await client.get(f"{BASE}/products?country_code=US", headers=headers)
    assert [p["id"] for p in r.json()["data"]["products"]] == [18271]


@pytest.mark.asyncio
async def test_products_cached(client, monkeypatch):
    _, headers = await _seed_logged_in_user(client)
    fake = get_fake_sogo()
    calls = {"n": 0}
    real = fake.list_products

    async def _counting(**kw):
        calls["n"] += 1
        return await real(**kw)

    monkeypatch.setattr(fake, "list_products", _counting)
    r1 = await client.get(f"{BASE}/products?country_code=US", headers=headers)
    r2 = await client.get(f"{BASE}/products?country_code=US", headers=headers)
    assert r1.status_code == r2.status_code == 200
    assert r1.json()["data"] == r2.json()["data"]
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_quote_ok_with_markup(client, monkeypatch):
    from decimal import Decimal

    monkeypatch.setattr(settings, "GIFT_CARD_MARKUP_PERCENT", Decimal("2.5"))
    _, headers = await _seed_logged_in_user(client)
    r = await client.post(f"{BASE}/quote", json=_quote_body(), headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["data"] == {
        "unit_price_ngn": "40850.00",
        "cost_ngn": "40850.00",
        "fee": "1021.25",
        "total": "41871.25",
        "quantity": 1,
        "amount": "25.00",
        "currency": "USD",
    }


@pytest.mark.asyncio
async def test_quote_rejects_amount_not_in_fixed_list(client):
    _, headers = await _seed_logged_in_user(client)
    r = await client.post(f"{BASE}/quote", json=_quote_body(amount="30"), headers=headers)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "INVALID_GIFT_CARD_AMOUNT"


@pytest.mark.asyncio
async def test_quote_range_bounds(client):
    _, headers = await _seed_logged_in_user(client)
    low = await client.post(
        f"{BASE}/quote", json=_quote_body(product_id=18271, amount="4"), headers=headers
    )
    assert low.status_code == 422
    assert low.json()["error"]["code"] == "INVALID_GIFT_CARD_AMOUNT"
    ok = await client.post(
        f"{BASE}/quote", json=_quote_body(product_id=18271, amount="500"), headers=headers
    )
    assert ok.status_code == 200, ok.text
    high = await client.post(
        f"{BASE}/quote", json=_quote_body(product_id=18271, amount="500.01"), headers=headers
    )
    assert high.status_code == 422


@pytest.mark.asyncio
async def test_quote_unknown_product_400(client, monkeypatch):
    _, headers = await _seed_logged_in_user(client)
    r = await client.post(f"{BASE}/quote", json=_quote_body(product_id=99999), headers=headers)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "UNKNOWN_GIFT_CARD_PRODUCT"
    monkeypatch.setattr(settings, "GIFT_CARD_ALLOWED_PRODUCT_IDS", "18271")
    r2 = await client.post(f"{BASE}/quote", json=_quote_body(), headers=headers)
    assert r2.status_code == 400
    assert r2.json()["error"]["code"] == "UNKNOWN_GIFT_CARD_PRODUCT"


@pytest.mark.asyncio
async def test_quote_quantity_6_rejected(client):
    _, headers = await _seed_logged_in_user(client)
    for q in (6, 0):
        r = await client.post(f"{BASE}/quote", json=_quote_body(quantity=q), headers=headers)
        assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_catalogue_503_when_flag_off(client, monkeypatch):
    monkeypatch.setattr(settings, "BILL_GIFT_CARDS_ENABLED", False)
    _, headers = await _seed_logged_in_user(client)
    for method, path, kw in (
        ("get", "/countries", {}),
        ("get", "/products?country_code=US", {}),
        ("post", "/quote", {"json": _quote_body()}),
    ):
        r = await getattr(client, method)(f"{BASE}{path}", headers=headers, **kw)
        assert r.status_code == 503, (path, r.text)
        assert r.json()["error"]["code"] == "SERVICE_UNAVAILABLE"


@pytest.mark.asyncio
async def test_catalogue_provider_down_503(client, monkeypatch):
    _, headers = await _seed_logged_in_user(client)
    fake = get_fake_sogo()

    async def _boom(*a, **k):
        raise SogoTemporaryError("boom", 503)

    monkeypatch.setattr(fake, "list_countries", _boom)
    monkeypatch.setattr(fake, "list_products", _boom)
    monkeypatch.setattr(fake, "calculate", _boom)
    r = await client.get(f"{BASE}/countries", headers=headers)
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "GIFT_CARD_PROVIDER_UNAVAILABLE"
    r = await client.get(f"{BASE}/products?country_code=US", headers=headers)
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "GIFT_CARD_PROVIDER_UNAVAILABLE"
    r = await client.post(f"{BASE}/quote", json=_quote_body(), headers=headers)
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "GIFT_CARD_PROVIDER_UNAVAILABLE"


@pytest.mark.asyncio
async def test_quote_rejects_more_than_two_decimal_places(client):
    _, headers = await _seed_logged_in_user(client)
    r = await client.post(
        f"{BASE}/quote", json=_quote_body(product_id=18271, amount="10.001"), headers=headers
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "INVALID_GIFT_CARD_AMOUNT"


@pytest.mark.asyncio
async def test_unreadable_cache_is_a_miss(client):
    _, headers = await _seed_logged_in_user(client)
    await client.fake_redis.set("sogo:countries", "{not json")
    await client.fake_redis.set("sogo:products:US", '["bad"]')
    r = await client.get(f"{BASE}/countries", headers=headers)
    assert r.status_code == 200, r.text
    assert [c["code"] for c in r.json()["data"]["countries"]] == ["US", "GB"]
    r = await client.get(f"{BASE}/products?country_code=US", headers=headers)
    assert r.status_code == 200, r.text
    assert len(r.json()["data"]["products"]) == 2


@pytest.mark.asyncio
async def test_quote_live_calls_sogo_despite_cached_quote(client, monkeypatch):
    from decimal import Decimal

    from app.integrations.sogo.factory import get_fake_sogo as _fake
    from app.services.gift_card_service import GiftCardService

    redis = client.fake_redis
    fake = _fake()
    calls = {"n": 0}
    real = fake.calculate

    async def _counting(**kw):
        calls["n"] += 1
        return await real(**kw)

    monkeypatch.setattr(fake, "calculate", _counting)
    svc = GiftCardService(db=None, redis=redis, sogo=fake)
    await svc.quote(18270, "US", Decimal("25"), 1, live=False)
    await svc.quote(18270, "US", Decimal("25"), 1, live=False)
    assert calls["n"] == 1
    await svc.quote(18270, "US", Decimal("25"), 1, live=True)
    assert calls["n"] == 2

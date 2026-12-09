"""GET /transfers/banks and POST /transfers/bank/resolve: gating, no PIN, shapes."""

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient

import tests.e2e.test_auth_full_flows as _e2e_mod
from app.api.deps import get_db, get_email_provider, get_redis, get_token_store
from app.core.config import settings
from app.core.limiter import limiter
from app.db.models._enums import WalletProvider
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.app_setting import AppSetting
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.anchor.factory import get_fake_anchor, reset_fake_anchor
from app.integrations.email.fake import FakeEmailClient
from app.main import app
from app.services.token_store import RedisTokenStore
from tests.e2e.test_auth_full_flows import _seed_logged_in_user
from tests.services.test_p2p_recipient_service import make_user

BANKS_URL = "/api/v1/transfers/banks"
RESOLVE_URL = "/api/v1/transfers/bank/resolve"
NUBAN = "0123456789"
_email_client = FakeEmailClient()


@pytest.fixture(autouse=True)
def _anchor_on(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    reset_fake_anchor()


@pytest_asyncio.fixture
async def client(db_session):
    def _get_db():
        yield db_session

    fake_redis = FakeRedis(decode_responses=True)

    async def _get_redis():
        return fake_redis

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_token_store] = lambda: RedisTokenStore(redis=fake_redis)
    app.dependency_overrides[get_email_provider] = lambda: _email_client
    app.dependency_overrides[get_redis] = _get_redis
    orig = _e2e_mod._e2e_email_client
    _e2e_mod._e2e_email_client = _email_client
    limiter.enabled = False
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        c.fake_redis = fake_redis
        yield c
    limiter.enabled = True
    _e2e_mod._e2e_email_client = orig
    await fake_redis.aclose()
    app.dependency_overrides.clear()


def _switch(db, value: str | None):
    if value is not None:
        db.add(AppSetting(key="anchor_bank_out_enabled", value=value))
        db.commit()


async def _caller(client, db, *, switch="true", ready=True, provider=WalletProvider.anchor):
    _, headers = await _seed_logged_in_user(client)
    user = db.query(User).filter(User.email == "e@e.co").one()
    wallet = db.query(Wallet).filter(Wallet.user_id == user.id).first()
    if wallet is None:
        wallet = Wallet(user_id=user.id)
        db.add(wallet)
    wallet.provider = provider
    if ready:
        db.add(
            AnchorAccount(
                user_id=user.id, status=AnchorAccountStatus.active, account_number="8000000001"
            )
        )
    db.commit()
    _switch(db, switch)
    return user, headers


async def test_resolve_no_pin_token_needed(client, db_session):
    _, headers = await _caller(client, db_session)
    get_fake_anchor().set_account_name("000014", NUBAN, "TEST PERSON")
    assert "X-Pin-Token" not in headers and "x-pin-token" not in headers
    r = await client.post(
        RESOLVE_URL, json={"bank_code": "000014", "account_number": NUBAN}, headers=headers
    )
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["route"] == "bank"
    assert data["account_name"] == "TEST PERSON" and data["bank_name"] == "ACCESS BANK"
    assert data["beneficiary_ref"] and data["expires_in"] == 600
    assert NUBAN not in data["beneficiary_ref"]


async def test_resolve_timpbills_route_shape(client, db_session):
    _, headers = await _caller(client, db_session)
    target = make_user(db_session, first="ada", last="obi")
    r = await client.post(
        RESOLVE_URL,
        json={"bank_code": "000023", "account_number": target.anchor_account.account_number},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["route"] == "timpbills" and data["name"] == "Ada Obi"
    assert data["recipient_ref"] and data["expires_in"] == 600
    assert "beneficiary_ref" not in data


async def test_resolve_error_bodies_exact_copy(client, db_session):
    _, headers = await _caller(client, db_session)
    get_fake_anchor().miss_account("000014", NUBAN)
    r = await client.post(
        RESOLVE_URL, json={"bank_code": "000014", "account_number": NUBAN}, headers=headers
    )
    assert r.status_code == 404
    err = r.json()["error"]
    assert err["code"] == "BANK_ACCOUNT_NOT_FOUND"
    assert err["message"] == "We could not verify this account. Check the account number and bank."
    r = await client.post(
        RESOLVE_URL,
        json={"bank_code": "000023", "account_number": "8000000001"},
        headers=headers,
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "CANNOT_SEND_TO_SELF"
    r = await client.post(
        RESOLVE_URL, json={"bank_code": "999998", "account_number": NUBAN}, headers=headers
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "BANK_NOT_SUPPORTED"
    r = await client.post(
        RESOLVE_URL, json={"bank_code": "000014", "account_number": "12345"}, headers=headers
    )
    assert r.status_code == 422


async def test_gating_switch_off_or_absent_is_503(client, db_session):
    _, headers = await _caller(client, db_session, switch=None)  # absent defaults FALSE
    for method, url, body in (
        ("get", BANKS_URL, None),
        ("post", RESOLVE_URL, {"bank_code": "000014", "account_number": NUBAN}),
    ):
        r = await client.request(method, url, json=body, headers=headers)
        assert r.status_code == 503, url
        assert r.json()["error"]["code"] == "PAYMENTS_UNAVAILABLE"
    db_session.add(AppSetting(key="anchor_bank_out_enabled", value="false"))
    db_session.commit()
    r = await client.get(BANKS_URL, headers=headers)
    assert r.status_code == 503


async def test_gating_anchor_disabled_and_not_ready(client, db_session, monkeypatch):
    _, headers = await _caller(client, db_session, ready=False)
    r = await client.get(BANKS_URL, headers=headers)
    assert r.status_code == 409 and r.json()["error"]["code"] == "ACCOUNT_NOT_READY"
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", False)
    r = await client.get(BANKS_URL, headers=headers)
    assert r.status_code == 503


async def test_banks_endpoint_sorted_list(client, db_session):
    _, headers = await _caller(client, db_session)
    r = await client.get(BANKS_URL, headers=headers)
    assert r.status_code == 200, r.text
    banks = r.json()["data"]
    assert banks == sorted(banks, key=lambda b: b["name"])
    providus = next(b for b in banks if b["code"] == "000023")
    assert providus["name"] == "PROVIDUS BANK"
    assert set(banks[0]) == {"code", "name", "logo_url"}


async def test_requires_auth(client):
    assert (await client.get(BANKS_URL)).status_code in (401, 403)


async def test_malformed_account_number_422_does_not_echo_it(client, db_session):
    _, headers = await _caller(client, db_session)
    bad = "12345abcde99"
    r = await client.post(
        RESOLVE_URL, json={"bank_code": "000014", "account_number": bad}, headers=headers
    )
    assert r.status_code == 422, r.text
    assert bad not in r.text


def test_scrub_pii_inputs_covers_bank_fields():
    from app.middleware.error_handler import _scrub_pii_inputs

    errs = [
        {"loc": ("body", f), "input": "secret", "msg": "m", "type": "t"}
        for f in ("account_number", "beneficiary_ref")
    ]
    assert all("input" not in e for e in _scrub_pii_inputs(errs))

"""POST /transfers/p2p/lookup: privacy, byte-identical 404, gates, throttles, logs."""

import json
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient
from loguru import logger

import tests.e2e.test_auth_full_flows as _e2e_mod
from app.api.deps import get_db, get_email_provider, get_redis, get_token_store
from app.core.config import settings
from app.core.limiter import limiter
from app.db.models._enums import WalletProvider
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.email.fake import FakeEmailClient
from app.main import app
from app.services.p2p_recipient_service import P2PRecipientService
from app.services.token_store import RedisTokenStore
from tests.e2e.test_auth_full_flows import _seed_logged_in_user
from tests.services.test_p2p_recipient_service import make_user

URL = "/api/v1/transfers/p2p/lookup"
_email_client = FakeEmailClient()
NOT_FOUND_MSG = "We could not find a Timpbills account that can receive money with these details."


@pytest.fixture(autouse=True)
def _anchor_on(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)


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
    _email_client.sent.clear()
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


async def _caller(client, db, *, ready=True, provider=WalletProvider.anchor):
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
                user_id=user.id,
                status=AnchorAccountStatus.active,
                account_number="9000000001",
            )
        )
    db.commit()
    return user, headers


async def _lookup(client, headers, type_, value):
    return await client.post(URL, json={"type": type_, "value": value}, headers=headers)


@pytest.mark.asyncio
async def test_lookup_by_phone_returns_full_name_and_ref(client, db_session):
    _, headers = await _caller(client, db_session)
    target = make_user(db_session, first="ada", middle="chinwe", last="obi")
    r = await _lookup(client, headers, "phone", target.phone)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["name"] == "Ada Chinwe Obi"
    assert data["expires_in"] == 600
    assert data["recipient_ref"]


@pytest.mark.asyncio
async def test_lookup_by_account_number(client, db_session):
    _, headers = await _caller(client, db_session)
    target = make_user(db_session)
    r = await _lookup(client, headers, "account_number", target.anchor_account.account_number)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["name"] == "Ada Obi"


@pytest.mark.asyncio
async def test_response_has_no_phone_account_or_ids(client, db_session):
    _, headers = await _caller(client, db_session)
    target = make_user(db_session)
    r = await _lookup(client, headers, "phone", target.phone)
    assert set(r.json()["data"]) == {"recipient_ref", "name", "expires_in"}
    body = r.text
    for secret in (
        target.phone,
        target.phone[-10:],
        target.anchor_account.account_number,
        str(target.id),
        target.id.hex,
        target.email,
    ):
        assert secret not in body


@pytest.mark.asyncio
async def test_all_not_reachable_cases_identical_404(client, db_session):
    user, headers = await _caller(client, db_session)
    targets = [
        make_user(db_session, deleted_at=datetime.now(UTC)),
        make_user(db_session, is_active=False),
        make_user(db_session, with_account=False),
        make_user(db_session, status=AnchorAccountStatus.account_pending),
        make_user(db_session, provider=WalletProvider.paystack),
    ]
    phones = [t.phone for t in targets] + ["+2348099999999", user.phone]
    seen = set()
    for phone in phones:
        # reset the throttles so the 7 misses do not trip the minute counter
        await client.fake_redis.flushall()
        r = await _lookup(client, headers, "phone", phone)
        assert r.status_code == 404, phone
        body = r.json()
        body.pop("request_id", None)
        seen.add((r.status_code, json.dumps(body, sort_keys=True)))
    assert len(seen) == 1
    only = json.loads(next(iter(seen))[1])
    assert only["error"]["code"] == "RECIPIENT_NOT_FOUND"
    assert only["error"]["message"] == NOT_FOUND_MSG
    # Same for account numbers, including the caller's own.
    await client.fake_redis.flushall()
    r = await _lookup(client, headers, "account_number", "9000000001")
    assert r.status_code == 404 and r.json()["error"]["message"] == NOT_FOUND_MSG
    await client.fake_redis.flushall()
    r = await _lookup(client, headers, "account_number", "1234567890")
    assert r.status_code == 404 and r.json()["error"]["message"] == NOT_FOUND_MSG


@pytest.mark.asyncio
async def test_recipient_over_cap_or_spend_locked_still_found(client, db_session):
    _, headers = await _caller(client, db_session)
    plain = make_user(db_session)
    locked = make_user(db_session)
    w = db_session.query(Wallet).filter(Wallet.user_id == locked.id).one()
    w.spend_locked = True
    w.balance = w.balance_cap * 10
    db_session.commit()
    a = await _lookup(client, headers, "phone", plain.phone)
    b = await _lookup(client, headers, "phone", locked.phone)
    assert a.status_code == b.status_code == 200
    assert set(a.json()["data"]) == set(b.json()["data"])


@pytest.mark.asyncio
async def test_phone_normalisation_variants_same_user(client, db_session):
    _, headers = await _caller(client, db_session)
    target = make_user(db_session)
    local = "0" + target.phone[4:]
    intl = target.phone[1:]
    spaced = f" {local[:4]} {local[4:]} "
    for variant in (target.phone, local, intl, spaced):
        r = await _lookup(client, headers, "phone", variant)
        assert r.status_code == 200, variant
        assert r.json()["data"]["name"] == "Ada Obi"


@pytest.mark.asyncio
async def test_invalid_input_is_validation_error(client, db_session):
    _, headers = await _caller(client, db_session)
    assert (await _lookup(client, headers, "phone", "12345")).status_code == 422
    assert (await _lookup(client, headers, "account_number", "12345")).status_code == 422
    assert (await _lookup(client, headers, "account_number", "12345abcde")).status_code == 422
    assert (
        await _lookup(
            client,
            headers,
            "account_number",
            "\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669\u0660",
        )
    ).status_code == 422
    assert (await _lookup(client, headers, "tag", "x")).status_code == 422


@pytest.mark.asyncio
async def test_lookup_rate_limits_per_minute(client, db_session):
    _, headers = await _caller(client, db_session)
    target = make_user(db_session)
    for _ in range(20):
        assert (await _lookup(client, headers, "phone", target.phone)).status_code == 200
    r = await _lookup(client, headers, "phone", target.phone)
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "LOOKUP_LIMIT"
    assert r.json()["error"]["message"] == "Too many searches. Please try again later."


@pytest.mark.asyncio
async def test_ten_misses_lock_then_429(client, db_session):
    _, headers = await _caller(client, db_session)
    target = make_user(db_session)
    for _ in range(10):
        await client.fake_redis.delete("p2p:lookup:min:" + str(_uid(db_session)))
        assert (await _lookup(client, headers, "phone", "+2348099999999")).status_code == 404
    await client.fake_redis.delete("p2p:lookup:min:" + str(_uid(db_session)))
    r = await _lookup(client, headers, "phone", target.phone)  # a hit, still refused
    assert r.status_code == 429 and r.json()["error"]["code"] == "LOOKUP_LIMIT"


def _uid(db):
    return db.query(User).filter(User.email == "e@e.co").one().id


@pytest.mark.asyncio
async def test_redis_down_fails_closed(client, db_session, monkeypatch):
    _, headers = await _caller(client, db_session)
    target = make_user(db_session)
    from redis.exceptions import RedisError

    async def boom(self, *a, **k):
        raise RedisError("down")

    monkeypatch.setattr(P2PRecipientService, "check_throttles", boom)
    r = await _lookup(client, headers, "phone", target.phone)
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "PAYMENTS_UNAVAILABLE"


@pytest.mark.asyncio
async def test_lookup_never_logs_value_name_or_recipient(client, db_session):
    _, headers = await _caller(client, db_session)
    target = make_user(db_session, first="Zephyrina", last="Quillfeather")
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="DEBUG")
    try:
        await _lookup(client, headers, "phone", target.phone)
        await _lookup(client, headers, "account_number", target.anchor_account.account_number)
        await _lookup(client, headers, "phone", "+2348099999999")
    finally:
        logger.remove(sink)
    joined = "\n".join(lines)
    assert "p2p lookup outcome=hit" in joined and "p2p lookup outcome=miss" in joined
    for secret in (
        target.phone,
        target.phone[-10:],
        target.anchor_account.account_number,
        "Zephyrina",
        "Quillfeather",
        str(target.id),
        "8099999999",
    ):
        assert secret not in joined


@pytest.mark.asyncio
async def test_lookup_requires_full_auth_gates(client, db_session):
    r = await client.post(URL, json={"type": "phone", "value": "08000000000"})
    assert r.status_code in (401, 403)
    _, headers = await _caller(client, db_session)
    user = db_session.query(User).filter(User.email == "e@e.co").one()
    user.pin_hash = None
    db_session.commit()
    monkey = settings.AUTH_STRICT_GATES
    settings.AUTH_STRICT_GATES = True
    try:
        r = await _lookup(client, headers, "phone", "08000000000")
    finally:
        settings.AUTH_STRICT_GATES = monkey
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "VERIFICATION_REQUIRED"


@pytest.mark.asyncio
async def test_paystack_caller_in_public_mode_is_403_bvn_required(client, db_session):
    _, headers = await _caller(client, db_session, provider=WalletProvider.paystack, ready=False)
    target = make_user(db_session)
    r = await _lookup(client, headers, "phone", target.phone)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "BVN_REQUIRED"
    assert r.json()["error"]["message"] == "Verify your BVN to use your balance. Your money is safe."


@pytest.mark.asyncio
async def test_caller_account_not_active_is_409(client, db_session):
    user, headers = await _caller(client, db_session)
    acct = db_session.query(AnchorAccount).filter(AnchorAccount.user_id == user.id).one()
    acct.status = AnchorAccountStatus.frozen
    db_session.commit()
    target = make_user(db_session)
    r = await _lookup(client, headers, "phone", target.phone)
    assert r.status_code == 409 and r.json()["error"]["code"] == "ACCOUNT_NOT_READY"


@pytest.mark.asyncio
async def test_anchor_disabled_is_503(client, db_session, monkeypatch):
    _, headers = await _caller(client, db_session)
    target = make_user(db_session)
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", False)
    r = await _lookup(client, headers, "phone", target.phone)
    assert r.status_code == 503 and r.json()["error"]["code"] == "PAYMENTS_UNAVAILABLE"


@pytest.mark.asyncio
async def test_no_pin_token_needed(client, db_session):
    _, headers = await _caller(client, db_session)
    target = make_user(db_session)
    assert "X-Pin-Token" not in headers and "x-pin-token" not in headers
    r = await _lookup(client, headers, "phone", target.phone)
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_ref_cannot_be_used_as_bearer(client, db_session):
    user, headers = await _caller(client, db_session)
    target = make_user(db_session)
    ref = (await _lookup(client, headers, "phone", target.phone)).json()["data"]["recipient_ref"]
    r = await client.post(
        URL,
        json={"type": "phone", "value": target.phone},
        headers={"Authorization": f"Bearer {ref}"},
    )
    assert r.status_code in (401, 403)

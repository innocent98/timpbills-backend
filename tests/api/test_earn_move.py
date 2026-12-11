"""POST /earn/move (C3): the pot is paid into the wallet as one reward
transaction; replay, empty pot and missing key."""

from decimal import Decimal
from uuid import uuid4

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
    reset_fake_sms,
    reset_fake_vtpass,
)
from app.core.limiter import limiter
from app.db.models._enums import TransactionType
from app.db.models.earning import Earning
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.email.fake import FakeEmailClient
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

    def _get_token_store():
        return RedisTokenStore(redis=fake_redis)

    def _get_email():
        return _test_email_client

    async def _get_redis():
        return fake_redis

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_token_store] = _get_token_store
    app.dependency_overrides[get_email_provider] = _get_email
    app.dependency_overrides[get_redis] = _get_redis
    reset_fake_sms()
    reset_fake_email()
    reset_fake_paystack()
    reset_fake_vtpass()
    _test_email_client.sent.clear()

    _orig = _e2e_mod._e2e_email_client
    _e2e_mod._e2e_email_client = _test_email_client

    limiter.enabled = False
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    limiter.enabled = True

    _e2e_mod._e2e_email_client = _orig
    await fake_redis.aclose()
    app.dependency_overrides.clear()


def _wallet_and_pot(db, *, email="e@e.co") -> User:
    user = db.query(User).filter(User.email == email).one()
    if db.query(Wallet).filter(Wallet.user_id == user.id).first() is None:
        db.add(Wallet(user_id=user.id, balance=Decimal("100.00"), balance_cap=Decimal("50000")))
    for kind, amount in (("cashback", "12.50"), ("task", "100.00")):
        db.add(
            Earning(
                user_id=user.id,
                kind=kind,
                amount=Decimal(amount),
                status="accrued",
                source_reference=uuid4().hex[:20],
                period_key="",
            )
        )
    db.commit()
    return user


@pytest.mark.asyncio
async def test_move_pays_the_pot_and_a_replay_returns_the_same_answer(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    user = _wallet_and_pot(db_session)
    h = {**headers, "Idempotency-Key": "move-1"}
    r = await client.post("/api/v1/earn/move", headers=h)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["status"] == "success" and data["amount"] == "112.50" and data["count"] == 2
    assert data["moved"] == {"cashback": "12.50", "referral": "0.00", "bonus": "100.00"}
    again = await client.post("/api/v1/earn/move", headers=h)
    assert again.status_code == 200 and again.json()["data"] == data
    rewards = (
        db_session.query(Transaction)
        .filter(Transaction.user_id == user.id, Transaction.type == TransactionType.reward)
        .all()
    )
    assert len(rewards) == 1 and rewards[0].reference == data["reference"]
    db_session.expire_all()
    assert db_session.query(Wallet).filter(Wallet.user_id == user.id).one().balance == Decimal(
        "212.50"
    )


@pytest.mark.asyncio
async def test_empty_pot_is_a_409_with_a_plain_message(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    r = await client.post("/api/v1/earn/move", headers={**headers, "Idempotency-Key": "k"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "EARN_NOTHING_TO_MOVE"


@pytest.mark.asyncio
async def test_move_needs_an_idempotency_key(client):
    _, headers = await _seed_logged_in_user(client)
    r = await client.post("/api/v1/earn/move", headers=headers)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"

"""Fixtures for the spend summary tests: an async client with fake redis and a
funded Anchor caller, plus a transaction seeder."""

from datetime import datetime
from decimal import Decimal
from itertools import count
from uuid import uuid4

import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient

import tests.e2e.test_auth_full_flows as _e2e_mod
from app.api.deps import get_db, get_email_provider, get_redis, get_token_store
from app.core.config import settings
from app.core.limiter import limiter
from app.db.models._enums import TransactionStatus, TransactionType, WalletProvider
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.integrations.anchor.factory import reset_fake_anchor
from app.integrations.email.fake import FakeEmailClient
from app.main import app
from app.services.token_store import RedisTokenStore
from tests.e2e.test_auth_full_flows import _seed_logged_in_user

_email_client = FakeEmailClient()
_seq = count(1)


@pytest_asyncio.fixture
async def client(db_session, monkeypatch):
    def _get_db():
        yield db_session

    fake_redis = FakeRedis(decode_responses=True)

    async def _get_redis():
        return fake_redis

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_token_store] = lambda: RedisTokenStore(redis=fake_redis)
    app.dependency_overrides[get_email_provider] = lambda: _email_client
    app.dependency_overrides[get_redis] = _get_redis
    reset_fake_anchor()
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    from app.workers.tasks import anchor_tasks

    monkeypatch.setattr(anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: None)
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


async def login_caller(client, db, *, kyc=KycLevel.tier_2) -> tuple[User, dict]:
    _, headers = await _seed_logged_in_user(client)
    user = db.query(User).filter(User.email == "e@e.co").one()
    user.kyc_level = kyc
    wallet = db.query(Wallet).filter(Wallet.user_id == user.id).first()
    if wallet is None:
        wallet = Wallet(user_id=user.id)
        db.add(wallet)
    wallet.provider = WalletProvider.anchor
    db.add(
        AnchorAccount(
            user_id=user.id, status=AnchorAccountStatus.active, account_number="9000000001"
        )
    )
    db.commit()
    return user, headers


def seed_tx(
    db,
    user: User,
    type_: TransactionType,
    amount: str,
    *,
    status=TransactionStatus.success,
    at: datetime | None = None,
    category: str | None = None,
    meta: dict | None = None,
) -> Transaction:
    tx = Transaction(
        user_id=user.id,
        reference=f"SEED{next(_seq):08d}{uuid4().hex[:6]}",
        type=type_,
        status=status,
        amount=Decimal(amount),
        category=category,
        meta=meta or {},
    )
    if at is not None:
        tx.created_at = at
    db.add(tx)
    db.commit()
    return tx

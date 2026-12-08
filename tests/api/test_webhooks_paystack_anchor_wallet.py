"""L2: a Paystack card charge for an Anchor wallet is flagged, never credited.

Covers the three card-funding credit sites: webhook charge.success, the
reconcile verify sweep, and the admin requery."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport

from loguru import logger

from app.db.models._enums import TransactionStatus, TransactionType, WalletProvider
from app.db.models.payment import Payment, PaymentStatus
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.paystack.schemas import PaystackAuthorization, VerifyResponse
from app.main import app
from app.api.deps import (
    get_db,
    get_redis,
    get_token_store,
    get_email_provider,
    reset_fake_sms,
    reset_fake_email,
    reset_fake_paystack,
)
from app.integrations.email.fake import FakeEmailClient
from app.core.limiter import limiter
from fakeredis.aioredis import FakeRedis
from app.services.token_store import RedisTokenStore

import tests.e2e.test_auth_full_flows as _e2e_mod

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
    _test_email_client.sent.clear()

    # Patch the e2e module's email client so _seed_logged_in_user reads our emails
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


async def _pin_token(client, headers) -> str:
    r = await client.post("/api/v1/auth/pin/verify", json={"pin": "8527"}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["data"]["pin_token"]


class _Verifying:
    async def verify(self, *, reference: str) -> VerifyResponse:
        return VerifyResponse(
            reference=reference,
            status="success",
            amount=Decimal("5000.00"),
            paid_at="2026-12-03T12:00:00Z",
            authorization=PaystackAuthorization(channel="card", last4="4081", bank=None),
        )


@pytest.fixture
def log_lines():
    records: list[tuple[str, str]] = []
    sink = logger.add(
        lambda m: records.append((m.record["level"].name, m.record["message"])), level="DEBUG"
    )
    yield records
    logger.remove(sink)


def _seed_funding(db, provider, *, age_minutes=0):
    """User + wallet (given provider) + pending card funding tx and payment."""
    user = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Ada Obi",
        password_hash="x",
    )
    db.add(user)
    db.flush()
    db.add(
        Wallet(
            user_id=user.id,
            balance=Decimal("0.00"),
            balance_cap=Decimal("50000.00"),
            provider=provider,
        )
    )
    tx = Transaction(
        user_id=user.id,
        reference=f"TMP-{uuid4().hex[:12]}",
        type=TransactionType.wallet_funding,
        status=TransactionStatus.processing,
        amount=Decimal("5000.00"),
        fee=Decimal("0.00"),
        meta={},
    )
    db.add(tx)
    db.flush()
    pay = Payment(
        transaction_id=tx.id,
        provider="paystack",
        provider_reference=f"ps_{uuid4().hex[:12]}",
        status=PaymentStatus.pending,
    )
    db.add(pay)
    db.commit()
    if age_minutes:
        pay.created_at = datetime.now(UTC) - timedelta(minutes=age_minutes)
        db.commit()
    return user, tx, pay


def _assert_flagged_not_credited(db, user, tx, pay, log_lines):
    db.expire_all()
    wallet = db.query(Wallet).filter(Wallet.user_id == user.id).one()
    assert wallet.balance == Decimal("0.00")
    fresh = db.get(Transaction, tx.id)
    assert fresh.meta["needs_ops_review"] is True
    assert fresh.status == TransactionStatus.failed
    assert db.get(Payment, pay.id).status == PaymentStatus.success
    errs = [m for lvl, m in log_lines if lvl == "ERROR" and "card_funding_on_anchor_wallet" in m]
    assert len(errs) == 1
    assert str(tx.id) in errs[0] and "amount_kobo=500000" in errs[0]
    assert "@" not in errs[0]


@pytest.mark.asyncio
async def test_charge_success_on_anchor_wallet_flagged_not_credited(client, db_session, log_lines):
    from app.api.deps import _fake_paystack_singleton as fps

    user, tx, pay = _seed_funding(db_session, WalletProvider.anchor)
    fps.will_succeed(pay.provider_reference)
    body = {
        "event": "charge.success",
        "data": {"id": "evt_a1", "reference": pay.provider_reference},
    }
    r = await client.post(
        "/api/v1/webhooks/paystack",
        content=json.dumps(body).encode(),
        headers={"x-paystack-signature": "FAKE_SIG"},
    )
    assert r.status_code == 200, r.text
    _assert_flagged_not_credited(db_session, user, tx, pay, log_lines)


@pytest.mark.asyncio
async def test_charge_success_on_paystack_wallet_still_credits(client, db_session, log_lines):
    from app.api.deps import _fake_paystack_singleton as fps

    user, tx, pay = _seed_funding(db_session, WalletProvider.paystack)
    fps.will_succeed(pay.provider_reference)
    body = {
        "event": "charge.success",
        "data": {"id": "evt_p1", "reference": pay.provider_reference},
    }
    r = await client.post(
        "/api/v1/webhooks/paystack",
        content=json.dumps(body).encode(),
        headers={"x-paystack-signature": "FAKE_SIG"},
    )
    assert r.status_code == 200, r.text
    db_session.expire_all()
    assert db_session.query(Wallet).filter_by(user_id=user.id).one().balance == Decimal("5000.00")
    assert db_session.get(Transaction, tx.id).status == TransactionStatus.success
    assert not [m for lvl, m in log_lines if "card_funding_on_anchor_wallet" in m]


def _run_reconcile(db):
    from app.workers.tasks import reconcile_tasks as rt

    with (
        patch.object(rt, "SessionLocal", lambda: db),
        patch.object(rt, "select_paystack_client", lambda: _Verifying()),
    ):
        original_close = db.close
        db.close = lambda: None
        try:
            return rt.reconcile_pending_payments()
        finally:
            db.close = original_close


def test_reconcile_verify_on_anchor_wallet_flagged_not_credited(db_session, log_lines):
    user, tx, pay = _seed_funding(db_session, WalletProvider.anchor, age_minutes=5)
    _run_reconcile(db_session)
    _assert_flagged_not_credited(db_session, user, tx, pay, log_lines)
    # A second sweep finds nothing pending and does not re-alarm.
    _run_reconcile(db_session)
    assert len([m for lvl, m in log_lines if "card_funding_on_anchor_wallet" in m]) == 1


def test_reconcile_verify_on_paystack_wallet_still_credits(db_session):
    user, tx, pay = _seed_funding(db_session, WalletProvider.paystack, age_minutes=5)
    result = _run_reconcile(db_session)
    assert result["settled"] == 1
    db_session.expire_all()
    assert db_session.query(Wallet).filter_by(user_id=user.id).one().balance == Decimal("5000.00")


@pytest.mark.asyncio
async def test_admin_requery_on_anchor_wallet_flagged_not_credited(
    admin_ctx, login_admin, log_lines
):
    from app.api.deps import get_paystack_provider

    ac, db, _ = admin_ctx
    csrf = await login_admin()
    user, tx, pay = _seed_funding(db, WalletProvider.anchor)
    app.dependency_overrides[get_paystack_provider] = lambda: _Verifying()
    try:
        r = await ac.post(
            f"/api/v1/admin/transactions/{tx.reference}/requery",
            headers={"X-CSRF-Token": csrf},
        )
    finally:
        app.dependency_overrides.pop(get_paystack_provider, None)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "failed"
    _assert_flagged_not_credited(db, user, tx, pay, log_lines)


# ── provider flips between the check and the wallet row lock ────────────────


@pytest.mark.asyncio
async def test_webhook_flip_after_check_is_flagged_not_credited(
    client, db_session, log_lines, monkeypatch
):
    """The wallet read as paystack, then moved to Anchor before the credit's row
    lock: the credit refuses and the L2 flag path runs."""
    from app.api.deps import _fake_paystack_singleton as fps

    user, tx, pay = _seed_funding(db_session, WalletProvider.anchor)
    monkeypatch.setattr(
        "app.api.v1.endpoints.webhooks.is_card_funding_on_anchor", lambda db, t: False
    )
    fps.will_succeed(pay.provider_reference)
    body = {
        "event": "charge.success",
        "data": {"id": "evt_flip1", "reference": pay.provider_reference},
    }
    r = await client.post(
        "/api/v1/webhooks/paystack",
        content=json.dumps(body).encode(),
        headers={"x-paystack-signature": "FAKE_SIG"},
    )
    assert r.status_code == 200, r.text
    _assert_flagged_not_credited(db_session, user, tx, pay, log_lines)


def test_reconcile_flip_after_check_is_flagged_not_credited(db_session, log_lines, monkeypatch):
    from app.workers.tasks import reconcile_tasks as rt

    user, tx, pay = _seed_funding(db_session, WalletProvider.anchor, age_minutes=5)
    monkeypatch.setattr(rt, "is_card_funding_on_anchor", lambda db, t: False)
    _run_reconcile(db_session)
    _assert_flagged_not_credited(db_session, user, tx, pay, log_lines)

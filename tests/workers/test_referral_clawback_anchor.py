"""Referral clawbacks for Anchor wallets (L10, M12): ``reward_clawback`` tx +
staged user -> Master debit, sent through the same per-user lock a purchase
takes. Anchor INSUFFICIENT_BALANCE fails the tx and the referral stays
``clawback_pending``; a Paystack wallet is clawed back as before."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from fakeredis.aioredis import FakeRedis

from app.core.config import settings
from app.db.models._enums import (
    BookDirection,
    BookPurpose,
    BookStatus,
    TransactionStatus,
    TransactionType,
    WalletProvider,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.app_setting import AppSetting
from app.db.models.referral import Referral, ReferralStatus
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.integrations.anchor.fake import FakeAnchorClient
from app.services.anchor_money_service import AnchorMoneyService, SettleOutcome
from app.workers.tasks.referral_tasks import sweep_referrals_impl

MASTER = "master-acct-0001"
_SETTINGS = {
    "REFERRAL_ENABLED": "true",
    "REFERRAL_REWARD_REFERRER_NAIRA": "100",
    "REFERRAL_REWARD_REFEREE_NAIRA": "50",
    "REFERRAL_DAILY_CAP": "5",
    "REFERRAL_LIFETIME_CAP_NAIRA": "50000",
    "REFERRAL_MIN_TX_AMOUNT_NAIRA": "1000",
    "REFERRAL_CLAWBACK_WINDOW_DAYS": "7",
}


@pytest.fixture(autouse=True)
def _enabled(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    from app.workers.tasks import anchor_tasks

    monkeypatch.setattr(anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: None)


def _user(db, *, provider=WalletProvider.anchor, balance="100.00") -> User:
    u = User(
        email=f"{uuid4().hex[:10]}@t.co",
        phone=f"+23480{uuid4().int % 10**9:09d}",
        full_name="T U",
        password_hash="x",
        kyc_level=KycLevel.tier_1,
        email_verified=True,
        is_active=True,
    )
    db.add(u)
    db.commit()
    db.add(
        Wallet(
            user_id=u.id,
            balance=Decimal(balance),
            balance_cap=Decimal("500000.00"),
            provider=provider,
        )
    )
    if provider == WalletProvider.anchor:
        db.add(
            AnchorAccount(
                user_id=u.id,
                status=AnchorAccountStatus.active,
                deposit_account_id=f"dep-{u.id}",
                account_number=f"55{uuid4().int % 10**8:08d}",
            )
        )
    db.commit()
    return u


def _pending_clawback(db, referrer, referee) -> Referral:
    for k, v in _SETTINGS.items():
        if db.query(AppSetting).filter_by(key=k).first() is None:
            db.add(AppSetting(key=k, value=v))
    tx = Transaction(
        user_id=referee.id,
        reference=f"tx-{uuid4().hex[:12]}",
        type=TransactionType.airtime,
        status=TransactionStatus.refunded,
        amount=Decimal("1000"),
    )
    db.add(tx)
    db.commit()
    r = Referral(
        referrer_user_id=referrer.id,
        referee_user_id=referee.id,
        code_used=referrer.referral_code,
        status=ReferralStatus.clawback_pending,
        qualifying_tx_id=tx.id,
    )
    db.add(r)
    db.commit()
    r.created_at = datetime.now(UTC) - timedelta(days=8)
    db.commit()
    return r


def _env(db, users):
    fake = FakeAnchorClient()
    fake.add_org_account(MASTER, "MASTER")
    fake.set_balance(MASTER, 1_000_000)
    for u in users:
        fake.set_balance(f"dep-{u.id}", 100_000)
    redis = FakeRedis(decode_responses=True)
    return AnchorMoneyService(db, fake, redis), fake, redis


def _balance(db, user) -> Decimal:
    db.expire_all()
    return db.query(Wallet).filter_by(user_id=user.id).one().balance


def _rows(db):
    db.expire_all()
    return (
        db.query(AnchorBookTransfer)
        .filter_by(direction=BookDirection.debit, purpose=BookPurpose.clawback)
        .all()
    )


@pytest.mark.asyncio
async def test_clawback_stages_then_completes_over_two_sweeps(db_session):
    referrer, referee = _user(db_session, balance="100.00"), _user(db_session, balance="50.00")
    referral = _pending_clawback(db_session, referrer, referee)
    money, _fake, _ = _env(db_session, [referrer, referee])

    report = sweep_referrals_impl(db=db_session)
    assert report["clawback_staged"] == 2 and report["clawed_back"] == 0
    db_session.refresh(referral)
    assert referral.status is ReferralStatus.clawback_pending
    rows = _rows(db_session)
    assert sorted(r.amount_kobo for r in rows) == [5_000, 10_000]
    txs = db_session.query(Transaction).filter_by(type=TransactionType.reward_clawback).all()
    assert len(txs) == 2 and all(t.status is TransactionStatus.processing for t in txs)
    assert _balance(db_session, referrer) == Decimal("100.00")  # nothing moved yet

    # a second sweep while in flight stages nothing new
    report = sweep_referrals_impl(db=db_session)
    assert report["clawback_staged"] == 0 and report["clawback_deferred"] == 1
    assert len(_rows(db_session)) == 2

    for r in rows:
        assert await money.settle(r.id) is SettleOutcome.completed
    assert _balance(db_session, referrer) == Decimal("0.00")
    assert _balance(db_session, referee) == Decimal("0.00")

    report = sweep_referrals_impl(db=db_session)
    assert report["clawed_back"] == 1
    db_session.refresh(referral)
    assert referral.status is ReferralStatus.clawed_back
    assert len(_rows(db_session)) == 2


@pytest.mark.asyncio
async def test_clawback_insufficient_defers(db_session):
    referrer, referee = _user(db_session, balance="100.00"), _user(db_session, balance="50.00")
    referral = _pending_clawback(db_session, referrer, referee)
    money, fake, _ = _env(db_session, [referrer, referee])
    fake.set_balance(f"dep-{referee.id}", 0)  # Anchor says insufficient, the mirror says enough

    sweep_referrals_impl(db=db_session)
    outcomes = {}
    for r in _rows(db_session):
        outcomes[r.user_id] = await money.settle(r.id)
    assert outcomes[referrer.id] is SettleOutcome.completed
    assert outcomes[referee.id] is SettleOutcome.failed
    failed = (
        db_session.query(Transaction)
        .filter_by(user_id=referee.id, type=TransactionType.reward_clawback)
        .one()
    )
    db_session.refresh(failed)
    assert failed.status is TransactionStatus.failed
    assert _balance(db_session, referee) == Decimal("50.00")

    report = sweep_referrals_impl(db=db_session)
    db_session.refresh(referral)
    assert referral.status is ReferralStatus.clawback_pending  # stays pending, as today
    assert report["clawed_back"] == 0 and report["clawback_deferred"] == 1
    # referrer side is done and is not clawed again; the referee side is retried with a new tx
    assert (
        db_session.query(Transaction)
        .filter_by(user_id=referrer.id, type=TransactionType.reward_clawback)
        .count()
        == 1
    )
    assert (
        db_session.query(Transaction)
        .filter_by(user_id=referee.id, type=TransactionType.reward_clawback)
        .count()
        == 2
    )

    fake.set_balance(f"dep-{referee.id}", 100_000)  # funds arrive
    retry = [r for r in _rows(db_session) if r.status is BookStatus.queued]
    assert len(retry) == 1
    assert await money.settle(retry[0].id) is SettleOutcome.completed
    assert sweep_referrals_impl(db=db_session)["clawed_back"] == 1


def test_clawback_mirror_short_defers_without_staging(db_session):
    referrer, referee = _user(db_session, balance="100.00"), _user(db_session, balance="10.00")
    referral = _pending_clawback(db_session, referrer, referee)
    report = sweep_referrals_impl(db=db_session)
    db_session.refresh(referral)
    assert referral.status is ReferralStatus.clawback_pending
    assert report["clawback_deferred"] == 1
    assert [r.user_id for r in _rows(db_session)] == [referrer.id]


@pytest.mark.asyncio
async def test_clawback_send_takes_the_purchase_lock(db_session):
    """M12: while a purchase holds the per-user lock the clawback is not sent;
    it goes out on the next pass once the lock is free."""
    referrer, referee = _user(db_session, balance="100.00"), _user(db_session, balance="50.00")
    _pending_clawback(db_session, referrer, referee)
    money, fake, redis = _env(db_session, [referrer, referee])
    sweep_referrals_impl(db=db_session)
    row = next(r for r in _rows(db_session) if r.user_id == referrer.id)
    await redis.set(f"anchor:money:{referrer.id}", "purchase", nx=True, ex=180)

    assert await money.settle(row.id) is SettleOutcome.pending
    assert fake._transfers == {}
    assert _balance(db_session, referrer) == Decimal("100.00")

    await redis.delete(f"anchor:money:{referrer.id}")
    db_session.expire_all()
    r = db_session.get(AnchorBookTransfer, row.id)
    r.next_attempt_at = None
    db_session.commit()
    assert await money.settle(row.id) is SettleOutcome.completed
    assert await redis.get(f"anchor:money:{referrer.id}") is None  # released


def test_paystack_wallets_clawed_back_as_before(db_session):
    referrer = _user(db_session, provider=WalletProvider.paystack, balance="100.00")
    referee = _user(db_session, provider=WalletProvider.paystack, balance="50.00")
    referral = _pending_clawback(db_session, referrer, referee)
    report = sweep_referrals_impl(db=db_session)
    db_session.refresh(referral)
    assert referral.status is ReferralStatus.clawed_back
    assert report["clawed_back"] == 1
    assert _balance(db_session, referrer) == Decimal("0.00")
    assert db_session.query(AnchorBookTransfer).count() == 0


@pytest.mark.asyncio
async def test_clawback_lock_busy_never_counts_as_stuck(db_session):
    from loguru import logger as log

    seen: list[str] = []
    hid = log.add(lambda m: seen.append(str(m)), level="ERROR")
    try:
        referrer, referee = _user(db_session, balance="100.00"), _user(db_session, balance="50.00")
        _pending_clawback(db_session, referrer, referee)
        money, _fake, redis = _env(db_session, [referrer, referee])
        sweep_referrals_impl(db=db_session)
        row = next(r for r in _rows(db_session) if r.user_id == referrer.id)
        await redis.set(f"anchor:money:{referrer.id}", "purchase", nx=True, ex=180)
        for _ in range(7):
            assert await money.settle(row.id) is SettleOutcome.pending
            db_session.expire_all()
            db_session.get(AnchorBookTransfer, row.id).next_attempt_at = None
            db_session.commit()
        db_session.expire_all()
        assert "#" not in (db_session.get(AnchorBookTransfer, row.id).last_error or "")
        assert not any("anchor_book_debit_stuck" in m for m in seen)
    finally:
        log.remove(hid)


@pytest.mark.asyncio
async def test_failed_clawback_with_mirror_above_anchor_logs_drift(db_session):
    from loguru import logger as log

    seen: list[str] = []
    hid = log.add(lambda m: seen.append(str(m)), level="ERROR")
    try:
        referrer, referee = _user(db_session, balance="100.00"), _user(db_session, balance="50.00")
        _pending_clawback(db_session, referrer, referee)
        money, fake, _ = _env(db_session, [referrer, referee])
        fake.set_balance(f"dep-{referee.id}", 0)
        sweep_referrals_impl(db=db_session)
        for r in _rows(db_session):
            await money.settle(r.id)
        assert any("anchor_mirror_above_available" in m for m in seen)
    finally:
        log.remove(hid)

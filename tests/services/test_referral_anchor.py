"""Referral rewards for Anchor wallets (L9, L10): a ``reward`` tx in
``processing`` plus a staged Master -> user book transfer; the referral row is
``credited`` once staged; the mirror credit and the reward push happen in
``settle``. Paystack wallets are unchanged."""

from __future__ import annotations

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
from app.services.app_setting_service import AppSettingService
from app.services.notification_service import NotificationEvent, _push_copy
from app.services.referral_service import ReferralCreditOutcome, ReferralService
from app.services.transaction_service import TransactionService
from app.services.wallet_service import WalletService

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


@pytest.fixture
def pushes(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(
        "app.workers.tasks.notification_tasks.dispatch_delay", lambda **kw: calls.append(kw)
    )
    return calls


def _seed_settings(db):
    for k, v in _SETTINGS.items():
        db.add(AppSetting(key=k, value=v))
    db.commit()


def _user(db, *, provider=WalletProvider.anchor, kyc=KycLevel.tier_1, balance="0.00") -> User:
    u = User(
        email=f"{uuid4().hex[:10]}@t.co",
        phone=f"+23480{uuid4().int % 10**9:09d}",
        full_name="Test User",
        password_hash="x",
        kyc_level=kyc,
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


def _referral(db, referrer, referee) -> Referral:
    r = Referral(
        referrer_user_id=referrer.id,
        referee_user_id=referee.id,
        code_used=referrer.referral_code,
        status=ReferralStatus.pending,
    )
    db.add(r)
    db.commit()
    return r


def _svc(db, push=None) -> ReferralService:
    return ReferralService(
        db=db,
        wallet_svc=WalletService(db=db),
        settings_svc=AppSettingService(db=db, ttl_seconds=0),
        push=push,
    )


def _balance(db, user) -> Decimal:
    db.expire_all()
    return db.query(Wallet).filter_by(user_id=user.id).one().balance


def _money(db) -> tuple[AnchorMoneyService, FakeAnchorClient]:
    fake = FakeAnchorClient()
    fake.add_org_account(MASTER, "MASTER")
    fake.set_balance(MASTER, 10_000_000)
    return AnchorMoneyService(db, fake, FakeRedis(decode_responses=True)), fake


def test_reward_creates_tx_and_stages(db_session):
    _seed_settings(db_session)
    referrer, referee = _user(db_session), _user(db_session)
    referral = _referral(db_session, referrer, referee)
    sent: list = []

    result = _svc(db_session, push=lambda **kw: sent.append(kw)).attempt_credit(
        referee_user_id=referee.id, qualifying_tx_id=uuid4()
    )

    assert result.outcome is ReferralCreditOutcome.credited
    db_session.refresh(referral)
    assert referral.status is ReferralStatus.credited and referral.credited_at is not None
    txs = db_session.query(Transaction).filter_by(type=TransactionType.reward).all()
    assert sorted(t.amount for t in txs) == [Decimal("50.00"), Decimal("100.00")]
    assert all(t.status is TransactionStatus.processing for t in txs)
    rows = db_session.query(AnchorBookTransfer).all()
    assert len(rows) == 2
    assert all(
        r.direction is BookDirection.credit
        and r.purpose is BookPurpose.reward
        and r.status is BookStatus.queued
        for r in rows
    )
    # money has not moved and the early "added to your wallet" pushes are not sent
    assert _balance(db_session, referrer) == Decimal("0.00")
    assert _balance(db_session, referee) == Decimal("0.00")
    assert sent == []


@pytest.mark.asyncio
async def test_reward_lands_in_settle_with_push(db_session, pushes):
    _seed_settings(db_session)
    referrer, referee = _user(db_session), _user(db_session)
    _referral(db_session, referrer, referee)
    _svc(db_session).attempt_credit(referee_user_id=referee.id, qualifying_tx_id=uuid4())
    money, _fake = _money(db_session)
    for row in db_session.query(AnchorBookTransfer).all():
        assert await money.settle(row.id) is SettleOutcome.completed
    assert _balance(db_session, referrer) == Decimal("100.00")
    assert _balance(db_session, referee) == Decimal("50.00")
    txs = db_session.query(Transaction).filter_by(type=TransactionType.reward).all()
    assert all(t.status is TransactionStatus.success for t in txs)
    events = [p["event"] for p in pushes]
    assert events == [NotificationEvent.referral_reward_credited] * 2
    bodies = sorted(
        _push_copy(p["event"], p["context"]).body
        for p in pushes  # type: ignore[union-attr]
    )
    assert bodies == [
        "₦100.00 referral reward is in your account.",
        "₦50.00 referral reward is in your account.",
    ]
    assert _push_copy(events[0], pushes[0]["context"]).title == "Referral reward"  # type: ignore[union-attr]


def test_reward_cap_precheck_counts_queued_credits(db_session):
    """Balance alone leaves room (₦200 under a ₦300,000 cap) but a refund
    credit still queued for the user would use it up, so the reward is voided
    before any money moves."""
    _seed_settings(db_session)
    referee = _user(db_session)
    referrer = _user(db_session, balance="299800.00")  # tier_1 cap 300,000
    referral = _referral(db_session, referrer, referee)
    # a queued (not yet landed) refund credit of ₦150 for the referrer
    anchor = AnchorMoneyService(db_session, None, None)
    txs = TransactionService(db=db_session)
    orig = txs.create(user_id=referrer.id, type=TransactionType.airtime, amount=Decimal("150"))
    refund, _ = txs.create_refund(
        original_tx=orig,
        amount=Decimal("150.00"),
        reason="t",
        status=TransactionStatus.processing,
    )
    anchor.stage_credit(
        user_id=referrer.id, tx=refund, purpose=BookPurpose.refund, amount=Decimal("150.00")
    )
    db_session.commit()

    result = _svc(db_session).attempt_credit(referee_user_id=referee.id, qualifying_tx_id=uuid4())

    assert result.outcome is ReferralCreditOutcome.voided_referrer_cap
    db_session.refresh(referral)
    assert referral.status is ReferralStatus.voided
    assert referral.void_reason == "referrer_wallet_cap_exceeded"
    assert (
        db_session.query(Transaction)
        .filter_by(user_id=referrer.id, type=TransactionType.reward)
        .count()
        == 0
    )


def test_reward_cap_precheck_passes_without_queued_credits(db_session):
    _seed_settings(db_session)
    referee = _user(db_session)
    referrer = _user(db_session, balance="199800.00")
    _referral(db_session, referrer, referee)
    result = _svc(db_session).attempt_credit(referee_user_id=referee.id, qualifying_tx_id=uuid4())
    assert result.outcome is ReferralCreditOutcome.credited


def test_reward_retry_never_stages_twice(db_session):
    """A crash after staging but before the referral row committed must not
    pay the same side twice on the sweeper's retry."""
    from app.services.referral_service import pay_reward

    _seed_settings(db_session)
    referrer, referee = _user(db_session), _user(db_session)
    referral = _referral(db_session, referrer, referee)
    wallet = WalletService(db=db_session)
    for _ in range(2):
        assert pay_reward(
            db=db_session,
            wallet_svc=wallet,
            user_id=referee.id,
            amount=Decimal("50"),
            referral_id=referral.id,
            role="referee",
        )
        db_session.commit()
    assert db_session.query(AnchorBookTransfer).count() == 1


def test_paystack_wallet_referral_unchanged(db_session):
    _seed_settings(db_session)
    referrer = _user(db_session, provider=WalletProvider.paystack)
    referee = _user(db_session, provider=WalletProvider.paystack)
    referral = _referral(db_session, referrer, referee)
    sent: list = []

    result = _svc(db_session, push=lambda **kw: sent.append(kw["event"])).attempt_credit(
        referee_user_id=referee.id, qualifying_tx_id=uuid4()
    )

    assert result.outcome is ReferralCreditOutcome.credited
    assert _balance(db_session, referrer) == Decimal("100.00")
    assert _balance(db_session, referee) == Decimal("50.00")
    assert db_session.query(AnchorBookTransfer).count() == 0
    assert db_session.query(Transaction).filter_by(type=TransactionType.reward).count() == 0
    assert set(sent) == {"referral_credited", "welcome_bonus"}
    db_session.refresh(referral)
    assert referral.status is ReferralStatus.credited


def test_mixed_wallets_pay_each_by_its_own_route(db_session):
    _seed_settings(db_session)
    referrer = _user(db_session, provider=WalletProvider.paystack)
    referee = _user(db_session)  # anchor
    _referral(db_session, referrer, referee)
    result = _svc(db_session).attempt_credit(referee_user_id=referee.id, qualifying_tx_id=uuid4())
    assert result.outcome is ReferralCreditOutcome.credited
    assert _balance(db_session, referrer) == Decimal("100.00")  # direct credit
    assert _balance(db_session, referee) == Decimal("0.00")  # owed, staged
    assert db_session.query(AnchorBookTransfer).count() == 1


def test_referee_retry_failure_never_commits_half_staged_reward(db_session, monkeypatch):
    """pay_reward stages a processing tx, then something raises: the sweep must
    roll back so the next row's commit cannot persist a reward without its
    outbox row."""
    from app.workers.tasks import referral_tasks

    _seed_settings(db_session)
    referee_a, referee_b = _user(db_session), _user(db_session)
    referrer = _user(db_session)
    ra = _referral(db_session, referrer, referee_a)
    rb = _referral(db_session, referrer, referee_b)
    for r in (ra, rb):
        r.status = ReferralStatus.referee_cap_pending
    db_session.commit()
    real = referral_tasks.pay_reward
    calls = {"n": 0}

    def _flaky(**kw):
        calls["n"] += 1
        if calls["n"] == 1:
            tx = TransactionService(db=db_session).create(
                user_id=kw["user_id"],
                type=TransactionType.reward,
                amount=kw["amount"],
                commit=False,
            )
            assert tx is not None
            raise RuntimeError("boom after staging the tx")
        return real(**kw)

    monkeypatch.setattr(referral_tasks, "pay_reward", _flaky)
    referral_tasks.sweep_referrals_impl(db=db_session)
    txs = db_session.query(Transaction).filter_by(type=TransactionType.reward).all()
    rows = db_session.query(AnchorBookTransfer).all()
    assert len(txs) == len(rows) == 1  # only the second referee's, with its outbox row

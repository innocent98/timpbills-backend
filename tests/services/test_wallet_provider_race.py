"""A caller that chose the Paystack rail before the wallet row lock must not
credit or debit the mirror of a wallet a migration moved to Anchor in between.
Covers WalletService, refund routing, referral rewards and the clawback sweep."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from app.core.config import settings
from app.db.models._enums import (
    BookDirection,
    BookPurpose,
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
from app.services.anchor_money_service import AnchorMoneyService
from app.services.refund_router import credit_refund_ex
from app.services.transaction_service import TransactionService
from app.services.wallet_service import WalletProviderChanged, WalletService


@pytest.fixture(autouse=True)
def _enabled(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    from app.workers.tasks import anchor_tasks

    monkeypatch.setattr(anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: None)


@pytest.fixture
def error_lines():
    from loguru import logger

    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="ERROR")
    yield lines
    logger.remove(sink)


def _user(db, *, provider=WalletProvider.paystack, balance="100.00") -> User:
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


def _flip(db, user):
    db.execute(
        Wallet.__table__.update()
        .where(Wallet.user_id == user.id)
        .values(provider=WalletProvider.anchor)
    )
    db.commit()  # a migration commits its flip


def _wallet(db, user) -> Wallet:
    db.expire_all()
    return db.query(Wallet).filter_by(user_id=user.id).one()


def _books(db, user, direction):
    db.expire_all()
    return db.query(AnchorBookTransfer).filter_by(user_id=user.id, direction=direction).all()


# ── WalletService ───────────────────────────────────────────────────────────


def test_credit_expected_provider_mismatch_raises_and_writes_nothing(db_session):
    u = _user(db_session, provider=WalletProvider.anchor)
    with pytest.raises(WalletProviderChanged):
        WalletService(db=db_session).credit(
            user_id=u.id, amount=Decimal("5.00"), expected_provider=WalletProvider.paystack
        )
    assert _wallet(db_session, u).balance == Decimal("100.00")


def test_credit_expected_provider_match_credits(db_session):
    u = _user(db_session)
    WalletService(db=db_session).credit(
        user_id=u.id, amount=Decimal("5.00"), expected_provider=WalletProvider.paystack
    )
    assert _wallet(db_session, u).balance == Decimal("105.00")


def test_debit_expected_provider_ignores_spend_lock_checks_provider_only(db_session):
    u = _user(db_session)
    w = _wallet(db_session, u)
    w.spend_locked = True  # a clawback is not blocked by a spend lock
    db_session.commit()
    WalletService(db=db_session).debit(
        user_id=u.id, amount=Decimal("5.00"), expected_provider=WalletProvider.paystack
    )
    assert _wallet(db_session, u).balance == Decimal("95.00")
    _flip(db_session, u)
    db_session.commit()
    with pytest.raises(WalletProviderChanged):
        WalletService(db=db_session).debit(
            user_id=u.id, amount=Decimal("5.00"), expected_provider=WalletProvider.paystack
        )
    assert _wallet(db_session, u).balance == Decimal("95.00")


# ── refund routing ──────────────────────────────────────────────────────────


def test_refund_flip_before_the_lock_stages_an_anchor_refund(db_session, monkeypatch):
    u = _user(db_session)
    txs = TransactionService(db=db_session)
    orig = txs.create(user_id=u.id, type=TransactionType.airtime, amount=Decimal("30.00"))
    txs.transition(orig, to_status=TransactionStatus.processing, reason="t")
    txs.transition(orig, to_status=TransactionStatus.failed, reason="t")

    real_lock = WalletService.lock_wallets

    def _lock_after_flip(self, ids):
        _flip(db_session, u)  # the migration commits just before our lock
        return real_lock(self, ids)

    monkeypatch.setattr(WalletService, "lock_wallets", _lock_after_flip)
    out = credit_refund_ex(db_session, original_tx=orig, amount=Decimal("30.00"), reason="r")
    assert out.deferred and out.refund.status is TransactionStatus.processing
    assert _wallet(db_session, u).balance == Decimal("100.00")  # no bare mirror credit
    (row,) = _books(db_session, u, BookDirection.credit)
    assert row.purpose is BookPurpose.refund and row.amount_kobo == 3_000


# ── referral reward ─────────────────────────────────────────────────────────


def test_reward_flip_after_read_pays_on_anchor_path(db_session, monkeypatch):
    from app.services.referral_service import pay_reward

    u = _user(db_session, provider=WalletProvider.anchor)  # truly anchor now
    real = AnchorMoneyService.uses_anchor
    calls = {"n": 0}

    def _stale_once(self, user_id):
        calls["n"] += 1
        return False if calls["n"] == 1 else real(self, user_id)

    monkeypatch.setattr(AnchorMoneyService, "uses_anchor", _stale_once)
    deferred = pay_reward(
        db=db_session,
        wallet_svc=WalletService(db=db_session),
        user_id=u.id,
        amount=Decimal("50"),
        referral_id=uuid4(),
        role="referee",
    )
    db_session.commit()
    assert deferred is True
    assert _wallet(db_session, u).balance == Decimal("100.00")
    (row,) = _books(db_session, u, BookDirection.credit)
    assert row.purpose is BookPurpose.reward and row.amount_kobo == 5_000


# ── clawback sweep ──────────────────────────────────────────────────────────

_SETTINGS = {
    "REFERRAL_ENABLED": "true",
    "REFERRAL_REWARD_REFERRER_NAIRA": "100",
    "REFERRAL_REWARD_REFEREE_NAIRA": "50",
    "REFERRAL_CLAWBACK_WINDOW_DAYS": "7",
}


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


def test_clawback_flip_after_read_never_debits_the_mirror_alone(db_session, monkeypatch):
    from app.workers.tasks.referral_tasks import sweep_referrals_impl

    referrer, referee = _user(db_session), _user(db_session, balance="50.00")
    referral = _pending_clawback(db_session, referrer, referee)
    # The sweep read both wallets as paystack; the referee moves before its lock.
    real_debit = WalletService.debit

    def _debit_after_flip(self, **kw):
        if kw["user_id"] == referee.id:
            _flip(db_session, referee)
        return real_debit(self, **kw)

    monkeypatch.setattr(WalletService, "debit", _debit_after_flip)
    report = sweep_referrals_impl(db=db_session)
    assert report["clawback_deferred"] == 1 and report["clawed_back"] == 0
    db_session.refresh(referral)
    assert referral.status is ReferralStatus.clawback_pending
    # nothing silently lost: the referrer debited before it is put back, the
    # flipped referee's mirror is untouched
    assert _wallet(db_session, referee).balance == Decimal("50.00")
    assert _wallet(db_session, referrer).balance == Decimal("100.00")

    # the next pass routes the Anchor side through the staged clawback
    monkeypatch.setattr(WalletService, "debit", real_debit)
    report = sweep_referrals_impl(db=db_session)
    assert report["clawback_staged"] == 1
    rows = _books(db_session, referee, BookDirection.debit)
    assert len(rows) == 1 and rows[0].purpose is BookPurpose.clawback


def test_clawback_recredit_after_flip_is_loud_not_silent(db_session, monkeypatch, error_lines):
    from app.workers.tasks.referral_tasks import sweep_referrals_impl

    referrer, referee = _user(db_session), _user(db_session, balance="50.00")
    _pending_clawback(db_session, referrer, referee)
    real_debit = WalletService.debit

    def _debit(self, **kw):
        if kw["user_id"] == referee.id:
            _flip(db_session, referee)
            _flip(db_session, referrer)  # the debited side moves too
        return real_debit(self, **kw)

    monkeypatch.setattr(WalletService, "debit", _debit)
    sweep_referrals_impl(db=db_session)
    assert any("referral_clawback_recredit_provider_changed" in ln for ln in error_lines)

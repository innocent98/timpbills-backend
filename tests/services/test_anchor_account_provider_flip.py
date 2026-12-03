"""L6: the wallet flips to Anchor on `active` only when it is safe to."""

import asyncio
import base64
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from app.core.config import settings
from app.core.pii_crypto import encrypt_pii
from app.db.models._enums import VirtualAccountStatus, WalletProvider
from app.db.models.anchor_account import AnchorAccountStatus as S
from app.db.models.user import KycLevel, User
from app.db.models.virtual_account import VirtualAccount
from app.db.models.wallet import Wallet
from app.integrations.anchor.fake import FakeAnchorClient
from app.schemas.anchor_account import AddressIn
from app.services.anchor_account_service import AnchorAccountService
from scripts.backfill_wallet_provider import backfill


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(
        settings, "PII_ENCRYPTION_KEYS", "k1:" + base64.b64encode(b"\x01" * 32).decode()
    )
    monkeypatch.setattr(settings, "PII_ACTIVE_KEY_ID", "k1")
    monkeypatch.setattr("app.workers.tasks.notification_tasks.dispatch_delay", lambda **kw: None)


ADDR = AddressIn(line1="12 Marina Road", city="Ikeja", state="Lagos")


def _user(db):
    u = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Ada Grace Obi",
        password_hash="x",
        gender="female",
        kyc_level=KycLevel.tier_1,
        date_of_birth=date(1995, 3, 4),
        bvn_ciphertext=encrypt_pii(f"{uuid4().int % 10**11:011d}"),
    )
    db.add(u)
    db.commit()
    return u


_FAKE = {}


def _open(db, user):
    svc = AnchorAccountService(db, _FAKE.setdefault(id(db), FakeAnchorClient()))
    svc.ensure_row(user, address=ADDR, gender=None)
    acct = asyncio.run(svc.advance(user.id))
    assert acct.status == S.active
    db.expire_all()
    return db.query(Wallet).filter_by(user_id=user.id).first()


def _dva(db, user, status):
    db.add(
        VirtualAccount(
            user_id=user.id,
            paystack_customer_code=f"CUS_{uuid4().hex[:8]}",
            status=status,
        )
    )
    db.commit()


def test_flip_to_anchor_only_when_zero_balance_and_no_active_dva(db_session, dispatched=None):
    # 1. zero balance, no DVA -> flips
    u1 = _user(db_session)
    db_session.add(Wallet(user_id=u1.id, balance=Decimal("0.00"), balance_cap=Decimal("50000")))
    db_session.commit()
    assert _open(db_session, u1).provider is WalletProvider.anchor

    # 2. money in the wallet -> stays on Paystack
    u2 = _user(db_session)
    db_session.add(Wallet(user_id=u2.id, balance=Decimal("10.00"), balance_cap=Decimal("50000")))
    db_session.commit()
    assert _open(db_session, u2).provider is WalletProvider.paystack

    # 3. active Paystack DVA -> stays on Paystack
    u3 = _user(db_session)
    db_session.add(Wallet(user_id=u3.id, balance=Decimal("0.00"), balance_cap=Decimal("50000")))
    _dva(db_session, u3, VirtualAccountStatus.active)
    assert _open(db_session, u3).provider is WalletProvider.paystack

    # A DVA that is still pending can turn active later: it blocks too.
    for status in (VirtualAccountStatus.pending_assign, VirtualAccountStatus.pending_identity):
        up = _user(db_session)
        db_session.add(Wallet(user_id=up.id, balance=Decimal("0.00"), balance_cap=Decimal("50000")))
        _dva(db_session, up, status)
        assert _open(db_session, up).provider is WalletProvider.paystack

    # A failed or deactivated DVA does not block the flip.
    u4 = _user(db_session)
    db_session.add(Wallet(user_id=u4.id, balance=Decimal("0.00"), balance_cap=Decimal("50000")))
    _dva(db_session, u4, VirtualAccountStatus.failed)
    assert _open(db_session, u4).provider is WalletProvider.anchor
    u5 = _user(db_session)
    db_session.add(Wallet(user_id=u5.id, balance=Decimal("0.00"), balance_cap=Decimal("50000")))
    _dva(db_session, u5, VirtualAccountStatus.deactivated)
    assert _open(db_session, u5).provider is WalletProvider.anchor


def test_backfill_respects_pending_dva(db_session):
    pend, failed = _user(db_session), _user(db_session)
    for u, st in (
        (pend, VirtualAccountStatus.pending_assign),
        (failed, VirtualAccountStatus.failed),
    ):
        db_session.add(Wallet(user_id=u.id, balance=Decimal("0.00"), balance_cap=Decimal("50000")))
        _dva(db_session, u, st)
        _open(db_session, u)
    for w in db_session.query(Wallet).all():
        w.provider = WalletProvider.paystack
    db_session.commit()
    counts = backfill(db_session, apply=True)
    assert counts["eligible"] == 1 and counts["skipped_dva"] == 1
    db_session.expire_all()
    assert (
        db_session.query(Wallet).filter_by(user_id=pend.id).one().provider
        is WalletProvider.paystack
    )
    assert (
        db_session.query(Wallet).filter_by(user_id=failed.id).one().provider
        is WalletProvider.anchor
    )


def test_flip_creates_the_wallet_on_anchor_when_none_exists(db_session):
    u = _user(db_session)
    w = _open(db_session, u)
    assert w is not None and w.provider is WalletProvider.anchor and w.balance == 0


def test_backfill_dry_run_writes_nothing(db_session):
    ok = _user(db_session)
    rich = _user(db_session)
    for u, bal in ((ok, "0.00"), (rich, "5.00")):
        db_session.add(Wallet(user_id=u.id, balance=Decimal(bal), balance_cap=Decimal("50000")))
        db_session.commit()
        _open(db_session, u)
    # _open flipped `ok`; reset to simulate a row that was active before the flip shipped.
    for w in db_session.query(Wallet).all():
        w.provider = WalletProvider.paystack
    db_session.commit()

    counts = backfill(db_session, apply=False)
    assert counts["eligible"] == 1 and counts["skipped_balance"] == 1
    db_session.expire_all()
    assert {w.provider for w in db_session.query(Wallet).all()} == {WalletProvider.paystack}

    counts = backfill(db_session, apply=True)
    assert counts["eligible"] == 1
    db_session.expire_all()
    assert db_session.query(Wallet).filter_by(user_id=ok.id).one().provider is WalletProvider.anchor
    assert (
        db_session.query(Wallet).filter_by(user_id=rich.id).one().provider
        is WalletProvider.paystack
    )
    # Idempotent.
    assert backfill(db_session, apply=True)["eligible"] == 0

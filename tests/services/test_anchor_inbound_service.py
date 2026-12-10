"""AnchorInboundService: confirm an inbound transfer with Anchor, credit once."""

import asyncio
import re
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import event

from app.core.config import settings
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.payment import Payment, PaymentStatus
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.models.wallet_credit_key import WalletCreditKey
from app.integrations.anchor.fake import FakeAnchorClient
from app.services.anchor_inbound_service import (
    AnchorInboundService,
    InboundOutcome,
)

DEP = "dep-acct-0001"


@pytest.fixture(autouse=True)
def _sqlite_real_savepoints(db_session):
    """pysqlite's legacy transaction handling does not BEGIN before SAVEPOINT,
    so RELEASE would commit. Emit BEGIN ourselves (SQLAlchemy's documented
    recipe) so savepoints and rollbacks behave as they do on Postgres."""
    engine = db_session.get_bind()
    raw = engine.raw_connection()
    raw.driver_connection.isolation_level = None
    raw.close()

    @event.listens_for(engine, "begin")
    def _begin(conn):
        conn.exec_driver_sql("BEGIN")

    yield
    event.remove(engine, "begin", _begin)


def _setup(db, *, kyc=KycLevel.tier_1, balance="0.00", wallet=True):
    user = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Ada Grace Obi",
        password_hash="x",
        kyc_level=kyc,
    )
    db.add(user)
    db.commit()
    db.add(
        AnchorAccount(
            user_id=user.id,
            status=AnchorAccountStatus.active,
            deposit_account_id=DEP,
            account_number="5500000001",
        )
    )
    if wallet:
        db.add(Wallet(user_id=user.id, balance=Decimal(balance), balance_cap=Decimal("300000.00")))
    db.commit()
    return user


def _apply(db, fake, inbound_id, source="webhook"):
    return asyncio.run(AnchorInboundService(db, fake).apply(inbound_id, source=source))


def _bal(db, user):
    db.expire_all()
    return db.query(Wallet).filter_by(user_id=user.id).one().balance


def test_completed_inbound_credits_once_with_meta(db_session):
    user = _setup(db_session)
    fake = FakeAnchorClient()
    iid = fake.add_inbound(DEP, 100000, sender_account="8166666666")
    res = _apply(db_session, fake, iid)
    db_session.commit()
    assert res.outcome is InboundOutcome.credited
    assert res.amount == Decimal("1000.00")
    assert res.new_balance == Decimal("1000.00")
    assert res.user_id == user.id
    assert _bal(db_session, user) == Decimal("1000.00")
    tx = db_session.query(Transaction).one()
    assert tx.status is TransactionStatus.success
    assert tx.type is TransactionType.wallet_funding
    assert tx.amount == Decimal("1000.00")
    assert res.tx_reference == tx.reference
    m = tx.meta
    assert m["funding_channel"] == "anchor_nip"
    assert m["sender_name"] == "James Doe Smith"
    assert m["sender_bank"] == "Paycom(opay)"
    assert m["sender_account_masked"] == "****6666"
    assert m["anchor_inbound_id"] == iid
    assert m["credit_source"] == "webhook"
    assert "session_id" in m and "narration" in m  # session_id is Anchor's NIP id, not an account
    assert not re.search(r"\d{10}", str({k: v for k, v in m.items() if k != "session_id"}))
    pay = db_session.query(Payment).one()
    assert pay.provider == "anchor"
    assert pay.provider_reference == f"anchor:{iid}"
    assert pay.status is PaymentStatus.success
    assert pay.transaction_id == tx.id


def test_second_apply_same_transfer_is_already_applied(db_session):
    user = _setup(db_session)
    fake = FakeAnchorClient()
    iid = fake.add_inbound(DEP, 100000)
    _apply(db_session, fake, iid)
    db_session.commit()
    res = _apply(db_session, fake, iid, source="replay")
    db_session.commit()
    assert res.outcome is InboundOutcome.already_applied
    assert _bal(db_session, user) == Decimal("1000.00")


def test_two_events_same_transfer_credit_once(db_session):
    user = _setup(db_session)
    fake = FakeAnchorClient()
    iid = fake.add_inbound(DEP, 250000)
    a = _apply(db_session, fake, iid)
    b = _apply(db_session, fake, iid, source="reconcile")  # same session, uncommitted
    db_session.commit()
    assert [a.outcome, b.outcome] == [InboundOutcome.credited, InboundOutcome.already_applied]
    assert db_session.query(Transaction).count() == 1
    assert db_session.query(Payment).count() == 1
    assert _bal(db_session, user) == Decimal("2500.00")


def test_pending_inbound_not_credited(db_session):
    user = _setup(db_session)
    fake = FakeAnchorClient()
    iid = fake.add_inbound(DEP, 100000, status="PENDING")
    res = _apply(db_session, fake, iid)
    assert res.outcome is InboundOutcome.not_completed
    assert db_session.query(Transaction).count() == 0
    assert _bal(db_session, user) == Decimal("0.00")


def test_unknown_account_not_credited(db_session):
    from loguru import logger

    records: list[tuple[str, str]] = []
    sink = logger.add(lambda m: records.append((m.record["level"].name, m.record["message"])))
    user = _setup(db_session)
    fake = FakeAnchorClient()
    iid = fake.add_inbound("some-other-account", 100000)
    try:
        res = _apply(db_session, fake, iid)
    finally:
        logger.remove(sink)
    assert any(lvl == "ERROR" and "anchor_inbound_unmapped" in msg for lvl, msg in records)
    assert res.outcome is InboundOutcome.unknown_account
    assert db_session.query(Transaction).count() == 0
    assert _bal(db_session, user) == Decimal("0.00")


def test_not_found_412_not_credited(db_session):
    _setup(db_session)
    res = _apply(db_session, FakeAnchorClient(), "does-not-exist")
    assert res.outcome is InboundOutcome.not_found
    assert db_session.query(Transaction).count() == 0


def test_sandbox_funding_type_only_on_sandbox_host(db_session, monkeypatch):
    user = _setup(db_session)
    fake = FakeAnchorClient()
    iid = fake.add_inbound(DEP, 100000, type="SandboxFundingTransfer")
    monkeypatch.setattr(settings, "ANCHOR_BASE_URL", "https://api.getanchor.co")
    res = _apply(db_session, fake, iid)
    assert res.outcome is InboundOutcome.rejected_type
    assert _bal(db_session, user) == Decimal("0.00")
    monkeypatch.setattr(settings, "ANCHOR_BASE_URL", "https://api.sandbox.getanchor.co")
    res = _apply(db_session, fake, iid)
    db_session.commit()
    assert res.outcome is InboundOutcome.credited


def test_empty_or_unknown_type_rejected(db_session):
    _setup(db_session)
    fake = FakeAnchorClient()
    assert _apply(db_session, fake, fake.add_inbound(DEP, 100, type="")).outcome is (
        InboundOutcome.rejected_type
    )
    assert _apply(db_session, fake, fake.add_inbound(DEP, 100, type="Weird")).outcome is (
        InboundOutcome.rejected_type
    )


@pytest.mark.parametrize("kobo", [0, -500])
def test_non_positive_amount_not_credited(db_session, kobo):
    user = _setup(db_session)
    fake = FakeAnchorClient()
    iid = fake.add_inbound(DEP, kobo)
    res = _apply(db_session, fake, iid)
    assert res.outcome is InboundOutcome.rejected_type
    assert db_session.query(Transaction).count() == 0
    assert _bal(db_session, user) == Decimal("0.00")


def test_payload_amount_is_ignored(db_session):
    """The service takes only an id; the amount comes from Anchor's record."""
    user = _setup(db_session)
    fake = FakeAnchorClient()
    iid = fake.add_inbound(DEP, 123456)
    res = _apply(db_session, fake, iid)
    db_session.commit()
    assert res.amount == Decimal("1234.56")
    assert _bal(db_session, user) == Decimal("1234.56")


def test_over_cap_credits_and_locks(db_session):
    user = _setup(db_session, balance="299000.00")
    fake = FakeAnchorClient()
    iid = fake.add_inbound(DEP, 500000)  # 5,000 naira, past the 300,000 cap
    res = _apply(db_session, fake, iid)
    db_session.commit()
    assert res.outcome is InboundOutcome.credited
    assert _bal(db_session, user) == Decimal("304000.00")
    w = db_session.query(Wallet).filter_by(user_id=user.id).one()
    assert w.spend_locked is True


def test_apply_does_not_commit(db_session):
    user = _setup(db_session)
    fake = FakeAnchorClient()
    iid = fake.add_inbound(DEP, 100000)
    res = _apply(db_session, fake, iid)
    assert res.outcome is InboundOutcome.credited
    db_session.rollback()
    assert db_session.query(Transaction).count() == 0
    assert db_session.query(Payment).count() == 0
    assert db_session.query(WalletCreditKey).count() == 0
    assert _bal(db_session, user) == Decimal("0.00")


def test_credit_key_collision_cannot_double_credit(db_session):
    user = _setup(db_session)
    fake = FakeAnchorClient()
    iid = fake.add_inbound(DEP, 100000)
    db_session.add(
        WalletCreditKey(key=f"anchor_in:{iid}", user_id=user.id, amount=Decimal("1000.00"))
    )
    db_session.commit()
    res = _apply(db_session, fake, iid)
    db_session.commit()
    assert res.outcome is InboundOutcome.already_applied
    assert db_session.query(Transaction).count() == 0
    assert _bal(db_session, user) == Decimal("0.00")


def test_race_on_credit_key_rolls_back_and_raises(db_session, monkeypatch):
    """If the key collision still fires inside WalletService.credit (a race),
    the whole session was rolled back; the service must raise, not continue."""
    from app.services.anchor_inbound_service import InboundRaceLost

    user = _setup(db_session)
    fake = FakeAnchorClient()
    iid = fake.add_inbound(DEP, 100000)
    real_credit = __import__("app.services.wallet_service", fromlist=["x"]).WalletService.credit

    def racing_credit(self, **kw):
        # Simulate the concurrent winner having reserved the key just before us
        # (flush only: a real winner's row is invisible to us until we collide).
        db_session.add(
            WalletCreditKey(key=kw["idempotency_key"], user_id=user.id, amount=Decimal("1"))
        )
        db_session.flush()
        return real_credit(self, **kw)

    monkeypatch.setattr("app.services.wallet_service.WalletService.credit", racing_credit)
    with pytest.raises(InboundRaceLost):
        _apply(db_session, fake, iid)
    assert db_session.query(Transaction).count() == 0
    assert db_session.query(Payment).count() == 0


def test_apply_does_not_commit_when_user_has_no_wallet(db_session):
    """get_or_create commits; the service must create the wallet flush-only so
    a caller rollback leaves no payment row behind (else the credit is lost)."""
    user = _setup(db_session, wallet=False)
    fake = FakeAnchorClient()
    iid = fake.add_inbound(DEP, 100000)
    res = _apply(db_session, fake, iid)
    assert res.outcome is InboundOutcome.credited
    db_session.rollback()
    assert db_session.query(Transaction).count() == 0
    assert db_session.query(Payment).count() == 0
    assert db_session.query(Wallet).count() == 0
    res = _apply(db_session, fake, iid, source="replay")
    db_session.commit()
    assert res.outcome is InboundOutcome.credited
    assert _bal(db_session, user) == Decimal("1000.00")
    assert db_session.query(Wallet).filter_by(user_id=user.id).one().balance_cap == Decimal(
        "200000.00"
    )


def test_unrelated_integrity_error_is_not_swallowed(db_session, monkeypatch):
    from sqlalchemy.exc import IntegrityError

    user = _setup(db_session)
    fake = FakeAnchorClient()
    iid = fake.add_inbound(DEP, 100000)

    def boom(self, **kw):
        raise IntegrityError("insert", {}, Exception("reference collision"))

    monkeypatch.setattr("app.services.transaction_service.TransactionService.create", boom)
    with pytest.raises(IntegrityError):
        _apply(db_session, fake, iid)
    db_session.rollback()
    assert db_session.query(Payment).count() == 0
    assert _bal(db_session, user) == Decimal("0.00")


def test_sandbox_host_match_is_exact(db_session, monkeypatch):
    _setup(db_session)
    fake = FakeAnchorClient()
    iid = fake.add_inbound(DEP, 100000, type="SandboxFundingTransfer")
    monkeypatch.setattr(settings, "ANCHOR_BASE_URL", "https://api.sandbox.getanchor.co.evil.com")
    assert _apply(db_session, fake, iid).outcome is InboundOutcome.rejected_type


def test_inbound_writes_in_fact_with_hashed_sender_account(db_session):
    """AML Task 6a: the sender's account is keyed (hashed), never stored."""
    from app.db.models.transaction_fact import TransactionFact
    from app.services import transaction_facts_service as facts

    _setup(db_session)
    fake = FakeAnchorClient()
    iid = fake.add_inbound(DEP, 100000, sender_account="8166666666")
    _apply(db_session, fake, iid)
    db_session.commit()
    tx = db_session.query(Transaction).one()
    f = db_session.query(TransactionFact).filter_by(transaction_id=tx.id).one()
    assert f.direction == "in"
    assert f.counterparty_key == facts.bank_key("8166666666")
    assert f.counterparty_name == "James Doe Smith"
    assert f.counterparty_mask.endswith("6666")
    assert "8166666666" not in str(f.counterparty_key) + str(f.counterparty_mask)

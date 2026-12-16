"""AnchorInboundService payments path: a bank transfer into a virtual NUBAN
arrives as a Payment, settles through a NIPTransaction, and is credited once."""

import asyncio
from decimal import Decimal
from uuid import uuid4

import pytest
from loguru import logger
from sqlalchemy import event

from app.db.models._enums import TransactionStatus, TransactionType, WalletProvider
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
    InboundRaceLost,
)

DEP = "dep-acct-0001"
SENDER = "PLACEHOLDER SENDER"
SENDER_ACCT = "8166666666"


@pytest.fixture(autouse=True)
def _sqlite_real_savepoints(db_session):
    engine = db_session.get_bind()
    raw = engine.raw_connection()
    raw.driver_connection.isolation_level = None
    raw.close()

    @event.listens_for(engine, "begin")
    def _begin(conn):
        conn.exec_driver_sql("BEGIN")

    yield
    event.remove(engine, "begin", _begin)


@pytest.fixture
def log_lines():
    records: list[tuple[str, str]] = []
    sink = logger.add(
        lambda m: records.append((m.record["level"].name, m.record["message"])), level="DEBUG"
    )
    yield records
    logger.remove(sink)


def _setup(db, *, provider=WalletProvider.anchor):
    user = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Ada Grace Obi",
        password_hash="x",
        kyc_level=KycLevel.tier_1,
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
    db.add(
        Wallet(
            user_id=user.id,
            balance=Decimal("0.00"),
            balance_cap=Decimal("300000.00"),
            provider=provider,
        )
    )
    db.commit()
    return user


def _txn(db, fake, txn_id, source="webhook"):
    return asyncio.run(AnchorInboundService(db, fake).apply_transaction(txn_id, source=source))


def _pay(db, fake, payment_id, source="reconcile"):
    return asyncio.run(AnchorInboundService(db, fake).apply_payment(payment_id, source=source))


def _bal(db, user):
    db.expire_all()
    return db.query(Wallet).filter_by(user_id=user.id).one().balance


def test_settled_payment_credits_once_with_meta(db_session):
    user = _setup(db_session)
    fake = FakeAnchorClient()
    pid = fake.add_payment(DEP, 10000, sender_name=SENDER, sender_account=SENDER_ACCT)
    res = _txn(db_session, fake, fake.transaction_id_for(pid))
    db_session.commit()
    assert res.outcome is InboundOutcome.credited
    assert res.amount == Decimal("100.00")
    assert res.new_balance == Decimal("100.00")
    assert res.user_id == user.id
    assert res.sender_name == SENDER
    assert _bal(db_session, user) == Decimal("100.00")
    tx = db_session.query(Transaction).one()
    assert tx.status is TransactionStatus.success
    assert tx.type is TransactionType.wallet_funding
    assert tx.amount == Decimal("100.00")
    m = tx.meta
    assert m["funding_channel"] == "anchor_nip"
    assert m["sender_name"] == SENDER
    assert m["sender_bank"] == "Paycom(opay)"
    assert m["sender_account_masked"] == "****6666"
    assert m["session_id"] is None
    assert m["credit_source"] == "webhook"
    assert m["anchor_payment_id"] == pid
    assert m["payment_reference"].startswith("fake-py-ref-")
    assert "narration" in m
    assert SENDER_ACCT not in str(m)
    pay = db_session.query(Payment).one()
    assert pay.provider == "anchor"
    assert pay.provider_reference == f"anchor_py:{pid}"
    assert pay.status is PaymentStatus.success
    assert pay.transaction_id == tx.id
    key = db_session.query(WalletCreditKey).filter_by(key=f"anchor_py:{pid}").one()
    assert key.user_id == user.id


def test_net_of_fee_is_credited(db_session):
    user = _setup(db_session)
    fake = FakeAnchorClient()
    pid = fake.add_payment(DEP, 10000, fee_kobo=100)
    res = _pay(db_session, fake, pid)
    db_session.commit()
    assert res.outcome is InboundOutcome.credited
    assert _bal(db_session, user) == Decimal("99.00")


def test_duplicate_event_and_second_transaction_credit_once(db_session):
    user = _setup(db_session)
    fake = FakeAnchorClient()
    pid = fake.add_payment(DEP, 10000)
    txn_id = fake.transaction_id_for(pid)
    other_txn = fake.add_transaction(
        DEP, 10000, payment_id=pid
    )  # a different pointer, same payment
    a = _txn(db_session, fake, txn_id)
    b = _txn(db_session, fake, txn_id, source="replay")
    c = _txn(db_session, fake, other_txn, source="replay")
    db_session.commit()
    assert [a.outcome, b.outcome, c.outcome] == [
        InboundOutcome.credited,
        InboundOutcome.already_applied,
        InboundOutcome.already_applied,
    ]
    assert db_session.query(Transaction).count() == 1
    assert db_session.query(Payment).count() == 1
    assert _bal(db_session, user) == Decimal("100.00")


def test_committed_credit_then_backstop_apply_is_already_applied(db_session):
    user = _setup(db_session)
    fake = FakeAnchorClient()
    pid = fake.add_payment(DEP, 10000)
    _txn(db_session, fake, fake.transaction_id_for(pid))
    db_session.commit()
    res = _pay(db_session, fake, pid)
    db_session.commit()
    assert res.outcome is InboundOutcome.already_applied
    assert _bal(db_session, user) == Decimal("100.00")


def test_credit_key_collision_cannot_double_credit(db_session):
    user = _setup(db_session)
    fake = FakeAnchorClient()
    pid = fake.add_payment(DEP, 10000)
    db_session.add(WalletCreditKey(key=f"anchor_py:{pid}", user_id=user.id, amount=Decimal("100")))
    db_session.commit()
    res = _pay(db_session, fake, pid)
    db_session.commit()
    assert res.outcome is InboundOutcome.already_applied
    assert db_session.query(Transaction).count() == 0
    assert _bal(db_session, user) == Decimal("0.00")


def test_race_on_credit_key_rolls_back_and_raises(db_session, monkeypatch):
    """The webhook path reserved the key just before the backstop's credit."""
    user = _setup(db_session)
    fake = FakeAnchorClient()
    pid = fake.add_payment(DEP, 10000)
    real_credit = __import__("app.services.wallet_service", fromlist=["x"]).WalletService.credit

    def racing_credit(self, **kw):
        db_session.add(
            WalletCreditKey(key=kw["idempotency_key"], user_id=user.id, amount=Decimal("1"))
        )
        db_session.flush()
        return real_credit(self, **kw)

    monkeypatch.setattr("app.services.wallet_service.WalletService.credit", racing_credit)
    with pytest.raises(InboundRaceLost):
        _pay(db_session, fake, pid)
    assert db_session.query(Transaction).count() == 0
    assert db_session.query(Payment).count() == 0


def test_unsettled_payment_not_credited_then_credited_once_settled(db_session):
    user = _setup(db_session)
    fake = FakeAnchorClient()
    pid = fake.add_payment(DEP, 10000, settled=False)
    res = _pay(db_session, fake, pid)
    assert res.outcome is InboundOutcome.not_completed
    assert db_session.query(Transaction).count() == 0
    assert _bal(db_session, user) == Decimal("0.00")
    fake.settle_payment(pid)
    res = _pay(db_session, fake, pid, source="replay")
    db_session.commit()
    assert res.outcome is InboundOutcome.credited
    assert _bal(db_session, user) == Decimal("100.00")


def test_a_settlement_not_completed_is_not_ready(db_session):
    user = _setup(db_session)
    fake = FakeAnchorClient()
    pid = fake.add_payment(DEP, 10000)
    fake._payments[pid].settlements[0].status = "PENDING"
    assert _pay(db_session, fake, pid).outcome is InboundOutcome.not_completed
    assert _bal(db_session, user) == Decimal("0.00")


def test_unknown_account_ignored_with_warning_no_credit(db_session, log_lines):
    user = _setup(db_session)
    fake = FakeAnchorClient()
    pid = fake.add_payment("probe-acct-anc_acc", 10000)
    res = _txn(db_session, fake, fake.transaction_id_for(pid))
    assert res.outcome is InboundOutcome.unknown_account
    assert [lvl for lvl, m in log_lines if "anchor_payment_unknown_account" in m] == ["WARNING"]
    assert not [m for lvl, m in log_lines if lvl == "ERROR"]
    assert db_session.query(Transaction).count() == 0
    assert _bal(db_session, user) == Decimal("0.00")


def test_inactive_mapped_account_is_still_credited_once(db_session):
    """Money that landed is ledger truth; a freeze is a spend control."""
    user = _setup(db_session)
    db_session.query(AnchorAccount).filter_by(
        user_id=user.id
    ).one().status = AnchorAccountStatus.account_pending
    db_session.commit()
    fake = FakeAnchorClient()
    pid = fake.add_payment(DEP, 10000)
    assert _pay(db_session, fake, pid).outcome is InboundOutcome.credited
    db_session.commit()
    assert _pay(db_session, fake, pid, source="replay").outcome is InboundOutcome.already_applied
    assert _bal(db_session, user) == Decimal("100.00")


def test_transaction_account_differs_from_payment_account_not_credited(db_session, log_lines):
    user = _setup(db_session)
    fake = FakeAnchorClient()
    pid = fake.add_payment(DEP, 10000)
    tid = fake.add_transaction(DEP, 10000, payment_id=pid)
    fake._transactions[tid].account_id = "other-anc_acc"
    res = _txn(db_session, fake, tid)
    assert res.outcome is InboundOutcome.amount_mismatch
    assert any(lvl == "ERROR" and "anchor_payment_account_mismatch" in m for lvl, m in log_lines)
    assert db_session.query(Transaction).count() == 0
    assert _bal(db_session, user) == Decimal("0.00")


def test_non_ngn_currency_not_credited(db_session, log_lines):
    user = _setup(db_session)
    fake = FakeAnchorClient()
    pid = fake.add_payment(DEP, 10000)
    fake._payments[pid].currency = "USD"
    res = _pay(db_session, fake, pid)
    assert res.outcome is InboundOutcome.amount_mismatch
    assert any(
        lvl == "ERROR" and "anchor_payment_currency_unsupported" in m for lvl, m in log_lines
    )
    assert _bal(db_session, user) == Decimal("0.00")


def test_amount_mismatch_not_credited_and_errors(db_session, log_lines):
    user = _setup(db_session)
    fake = FakeAnchorClient()
    pid = fake.add_payment(DEP, 10000)
    fake._payments[pid].settlements[0].settled_amount_kobo = 9000
    res = _pay(db_session, fake, pid)
    assert res.outcome is InboundOutcome.amount_mismatch
    errs = [m for lvl, m in log_lines if lvl == "ERROR" and "anchor_payment_amount_mismatch" in m]
    assert len(errs) == 1
    assert pid in errs[0] and "9000" in errs[0] and "10000" in errs[0]
    assert db_session.query(Transaction).count() == 0
    assert _bal(db_session, user) == Decimal("0.00")


def test_fee_mismatch_is_not_credited(db_session):
    """settled equals the gross amount but a fee was charged: not amount - fee."""
    _setup(db_session)
    fake = FakeAnchorClient()
    pid = fake.add_payment(DEP, 10000, fee_kobo=100)
    fake._payments[pid].settlements[0].settled_amount_kobo = 10000
    assert _pay(db_session, fake, pid).outcome is InboundOutcome.amount_mismatch


@pytest.mark.parametrize(
    "kwargs",
    [
        {"type": "BookTransaction", "transaction_type": "Transfer", "direction": "Credit"},
        {"direction": "Debit"},
        {"transaction_type": "Fee"},
    ],
)
def test_non_settlement_credit_transactions_are_ignored(db_session, kwargs):
    user = _setup(db_session)
    fake = FakeAnchorClient()
    pid = fake.add_payment(DEP, 10000, settled=False)
    tid = fake.add_transaction(DEP, 10000, payment_id=pid, **kwargs)
    assert _txn(db_session, fake, tid).outcome is InboundOutcome.not_payment_settlement
    assert db_session.query(Transaction).count() == 0
    assert _bal(db_session, user) == Decimal("0.00")


def test_transaction_without_payment_is_ignored(db_session):
    _setup(db_session)
    fake = FakeAnchorClient()
    tid = fake.add_transaction(DEP, 10000)
    assert _txn(db_session, fake, tid).outcome is InboundOutcome.not_payment_settlement


def test_missing_transaction_or_payment_is_not_found_with_warning(db_session, log_lines):
    _setup(db_session)
    fake = FakeAnchorClient()
    assert _txn(db_session, fake, "nope-anc_txn").outcome is InboundOutcome.not_found
    assert _pay(db_session, fake, "nope-anc_py").outcome is InboundOutcome.not_found
    tid = fake.add_transaction(DEP, 10000, payment_id="gone-anc_py")
    assert _txn(db_session, fake, tid).outcome is InboundOutcome.not_found
    assert [lvl for lvl, m in log_lines if "anchor_payment_not_found" in m] == ["WARNING"] * 3
    assert not [m for lvl, m in log_lines if lvl == "ERROR"]


def test_paystack_provider_wallet_with_active_anchor_account_is_credited(db_session):
    user = _setup(db_session, provider=WalletProvider.paystack)
    fake = FakeAnchorClient()
    pid = fake.add_payment(DEP, 10000)
    res = _pay(db_session, fake, pid)
    db_session.commit()
    assert res.outcome is InboundOutcome.credited
    assert _bal(db_session, user) == Decimal("100.00")


def test_over_cap_credits_and_locks(db_session):
    user = _setup(db_session)
    fake = FakeAnchorClient()
    pid = fake.add_payment(DEP, 40_000_000)  # N400,000 against a N300,000 cap
    res = _pay(db_session, fake, pid)
    db_session.commit()
    assert res.outcome is InboundOutcome.credited
    assert _bal(db_session, user) == Decimal("400000.00")


def test_logs_never_contain_counterparty_name_or_account(db_session, log_lines):
    _setup(db_session)
    fake = FakeAnchorClient()
    ok = fake.add_payment(DEP, 10000, sender_name=SENDER, sender_account=SENDER_ACCT)
    mismatch = fake.add_payment(DEP, 10000, sender_name=SENDER, sender_account=SENDER_ACCT)
    fake._payments[mismatch].settlements[0].settled_amount_kobo = 1
    stray = fake.add_payment("probe-anc_acc", 10000, sender_name=SENDER, sender_account=SENDER_ACCT)
    _pay(db_session, fake, ok)
    db_session.commit()
    _pay(db_session, fake, mismatch)
    _pay(db_session, fake, stray)
    _txn(db_session, fake, fake.transaction_id_for(ok))
    blob = "\n".join(m for _, m in log_lines)
    assert SENDER not in blob and SENDER_ACCT not in blob


def test_settled_payment_writes_in_fact_with_hashed_sender_account(db_session):
    """AML Task 6a: same key as the transfer path for the same sender account."""
    from app.db.models.transaction_fact import TransactionFact
    from app.services import transaction_facts_service as facts

    _setup(db_session)
    fake = FakeAnchorClient()
    pid = fake.add_payment(DEP, 10000, sender_name=SENDER, sender_account=SENDER_ACCT)
    _txn(db_session, fake, fake.transaction_id_for(pid))
    db_session.commit()
    tx = db_session.query(Transaction).one()
    f = db_session.query(TransactionFact).filter_by(transaction_id=tx.id).one()
    assert f.direction == "in"
    assert f.counterparty_key == facts.bank_key(SENDER_ACCT)
    assert f.counterparty_name == SENDER
    assert SENDER_ACCT not in str(f.counterparty_key) + str(f.counterparty_mask)

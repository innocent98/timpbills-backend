"""R5-p6: the credit Anchor returns for a failed or reversed NIP transfer is
settle_nip's money and must never also be credited as inbound money. The
return payload shape is UNVERIFIED (the sandbox cannot produce one), so the
guard matches on transfer ids and references."""
# ruff: noqa: F811 (shared fixtures are imported from the bank service tests)

from decimal import Decimal

import pytest
from sqlalchemy import event

from app.db.models._enums import TransactionType
from app.db.models.transaction import Transaction
from app.services.anchor_inbound_service import (
    IGNORED_OUTCOMES,
    AnchorInboundService,
    InboundOutcome,
)
from tests.services.test_anchor_money_service_bank import (  # noqa: F401
    DEP_A,
    _bal,
    _enabled,
    _nip,
    _send,
    env,
    logs,
)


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


def _funding_txs(env):
    env.db.expire_all()
    return env.db.query(Transaction).filter_by(type=TransactionType.wallet_funding).count()


async def test_nip_return_credit_not_treated_as_inbound(env, logs):  # noqa: F811
    await _send(env, "10000.00")
    row = _nip(env)
    base = row.base_reference
    before = _bal(env)
    svc = AnchorInboundService(env.db, env.fake)
    assert InboundOutcome.nip_return_ignored in IGNORED_OUTCOMES

    # inbound path: an inbound transfer whose reference is ours
    inbound = env.fake.add_inbound(DEP_A, 1_000_000)
    env.fake._inbound[inbound].reference = f"{base}-a1"
    res = await svc.apply(inbound, source="webhook")
    assert res.outcome is InboundOutcome.nip_return_ignored

    # transaction.created path: a settlement credit that points at our transfer
    txn = env.fake.add_transaction(DEP_A, 1_000_000, payment_id="py-x")
    env.fake._transactions[txn].transfer_id = row.anchor_transfer_id
    res = await svc.apply_transaction(txn, source="webhook")
    assert res.outcome is InboundOutcome.nip_return_ignored

    # payment backstop path: a payment whose reference is ours
    pay = env.fake.add_payment(DEP_A, 1_000_000)
    env.fake._payments[pay].reference = f"{base}-a1"
    res = await svc.apply_payment(pay, source="reconcile")
    assert res.outcome is InboundOutcome.nip_return_ignored

    assert _bal(env) == before and _funding_txs(env) == 0
    assert logs.text.count("anchor_nip_return_ignored") == 3


async def test_unrelated_credits_are_still_applied(env):  # noqa: F811
    await _send(env, "100.00")
    svc = AnchorInboundService(env.db, env.fake)
    pay = env.fake.add_payment(DEP_A, 500_000)
    res = await svc.apply_payment(pay, source="webhook")
    assert res.outcome is InboundOutcome.credited


async def test_non_settlement_nip_transaction_stays_ignored(env):  # noqa: F811
    svc = AnchorInboundService(env.db, env.fake)
    txn = env.fake.add_transaction(
        DEP_A, 1_000_000, transaction_type="Reversal", payment_id="py-y"
    )
    res = await svc.apply_transaction(txn, source="webhook")
    assert res.outcome is InboundOutcome.not_payment_settlement
    assert _funding_txs(env) == 0 and _bal(env) == Decimal("50000.00")


async def test_return_carrying_our_session_id_is_ignored(env):
    env.fake.set_nip_outcome("COMPLETED")
    await _send(env, "100.00")
    row = _nip(env)
    assert row.session_id
    inbound = env.fake.add_inbound(DEP_A, 1_000_000)
    env.fake._inbound[inbound].session_id = row.session_id
    res = await AnchorInboundService(env.db, env.fake).apply(inbound, source="webhook")
    assert res.outcome is InboundOutcome.nip_return_ignored
    txn = env.fake.add_transaction(DEP_A, 1_000_000, payment_id="py-z")
    env.fake._transactions[txn].session_id = row.session_id
    res = await AnchorInboundService(env.db, env.fake).apply_transaction(txn, source="webhook")
    assert res.outcome is InboundOutcome.nip_return_ignored


async def test_same_session_id_on_another_account_is_not_suppressed(env):  # noqa: F811
    """A Timpbills user can NIP-pay another Timpbills NUBAN: that recipient's
    credit carries the same session id (and may echo our reference) and must
    still be credited. Only a credit to the transfer's own sender account is a
    return."""
    env.fake.set_nip_outcome("COMPLETED")
    await _send(env, "100.00")
    row = _nip(env)
    svc = AnchorInboundService(env.db, env.fake)
    other = "17000000000000-anc_acc"
    assert not svc._is_nip_return(
        other, [row.anchor_transfer_id], [f"{row.base_reference}-a1"], [row.session_id]
    )
    assert not svc._is_nip_return(None, [row.anchor_transfer_id], [], [row.session_id])
    assert svc._is_nip_return(DEP_A, [], [], [row.session_id])
    inbound = env.fake.add_inbound(other, 1_000_000)
    env.fake._inbound[inbound].session_id = row.session_id
    res = await svc.apply(inbound, source="webhook")
    assert res.outcome is not InboundOutcome.nip_return_ignored

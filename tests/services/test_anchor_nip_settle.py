"""settle_nip: the one idempotent settle path for a NIP transfer (phase 6, Task 4, L16)."""
# ruff: noqa: F811 (shared fixtures are imported from the bank service tests)

from datetime import timedelta
from decimal import Decimal

import pytest

from app.db.models._enums import (
    BookDirection,
    BookStatus,
    NipStatus,
    TransactionStatus,
    TransactionType,
)
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.wallet_credit_key import WalletCreditKey
from app.db.models.wallet import Wallet
from app.services.anchor_bank_transfer_service import NipSettleOutcome
from app.services.anchor_money_service import AnchorMoneyService
from app.services.wallet_service import _KYC_CAPS
from tests.services.test_anchor_money_service_bank import (  # noqa: F401
    DEP_A,
    _bal,
    _enabled,
    _land_credits,
    _nip,
    _prior_bank_transfers,
    _send,
    _txs,
    env,
    logs,
)


@pytest.fixture(autouse=True)
def _capture_notifications(monkeypatch):
    sent: list[tuple] = []
    from app.services import notification_service

    monkeypatch.setattr(
        notification_service,
        "_dispatch_safely",
        lambda uid, email, event, ctx: sent.append((uid, event, ctx)),
    )
    return sent


async def _accepted(env, amount="10000.00", fee="0.00"):
    res = await _send(env, amount, fee=fee)
    assert res.outcome.value == "processing"
    row = _nip(env)
    return row, res


def _anchor(env, row, status, reason=None):
    return env.fake.settle_nip(row.anchor_transfer_id, status, reason)


async def test_successful_marks_tx_and_levy_success_no_mirror_change(env):
    _prior_bank_transfers(env, 3)
    row, _ = await _accepted(env, "10000.00", fee="10.00")
    before = _bal(env)
    out = env.svc.settle_nip(row.id, _anchor(env, row, "COMPLETED"))
    assert out is NipSettleOutcome.successful
    assert _bal(env) == before
    tx = _txs(env, TransactionType.bank_transfer)[-1]
    assert tx.status == TransactionStatus.success
    assert _txs(env, TransactionType.levy)[0].status == TransactionStatus.success
    assert _txs(env, TransactionType.transfer_fee)[0].status == TransactionStatus.success
    row = _nip(env)
    assert row.status == NipStatus.successful and row.settled_at is not None
    assert row.next_check_at is None
    # a replay moves nothing
    assert env.svc.settle_nip(row.id, _anchor(env, row, "COMPLETED")) is NipSettleOutcome.noop
    assert _bal(env) == before


async def test_completed_at_create_settles_through_the_hook(env):
    env.fake.set_nip_outcome("COMPLETED")
    res = await _send(env, "100.00")
    assert res.outcome.value == "processing"
    assert _nip(env).status == NipStatus.successful
    assert _txs(env, TransactionType.bank_transfer)[0].status == TransactionStatus.success


async def test_failed_refunds_amount_levy_and_fee_once(env):
    _prior_bank_transfers(env, 3)
    row, _ = await _accepted(env, "10000.00", fee="10.00")
    assert _bal(env) == Decimal("39940.00")
    failed = _anchor(env, row, "FAILED", "SYSTEM_UNAVAILABLE")
    assert env.svc.settle_nip(row.id, failed) is NipSettleOutcome.failed
    # the amount is back at once; the fee and duty are staged Master credits
    assert _bal(env) == Decimal("49940.00")
    await _land_credits(env)
    assert _bal(env) == Decimal("50000.00")
    assert env.fake._balances[DEP_A] == 5_000_000
    tx = _txs(env, TransactionType.bank_transfer)[-1]
    assert tx.status == TransactionStatus.refunded
    assert _txs(env, TransactionType.levy)[0].status == TransactionStatus.refunded
    assert _txs(env, TransactionType.transfer_fee)[0].status == TransactionStatus.failed
    refunds = _txs(env, TransactionType.refund)
    assert len(refunds) == 2 and all(r.status == TransactionStatus.success for r in refunds)
    row = _nip(env)
    assert row.status == NipStatus.failed and row.failure_reason == "SYSTEM_UNAVAILABLE"
    # a replay, and the same thing from the sweep, move nothing
    assert env.svc.settle_nip(row.id, failed) is NipSettleOutcome.noop
    await _land_credits(env)
    assert _bal(env) == Decimal("50000.00")
    credits = env.db.query(AnchorBookTransfer).filter_by(direction=BookDirection.credit).all()
    assert len(credits) == 2 and all(c.status == BookStatus.completed for c in credits)


async def test_replay_failed_twice_moves_once(env):
    row, _ = await _accepted(env, "100.00")
    failed = _anchor(env, row, "FAILED", "SYSTEM_UNAVAILABLE")
    for _ in range(3):
        env.svc.settle_nip(row.id, failed)
    assert _bal(env) == Decimal("50000.00")
    keys = [
        k.key
        for k in env.db.query(WalletCreditKey).all()
        if k.key.endswith(":refund")
    ]
    assert keys == [f"anchor_nip:{row.id}:refund"]


async def test_reversed_after_success_refunds_once_and_notifies(env, _capture_notifications):
    _prior_bank_transfers(env, 3)
    row, _ = await _accepted(env, "10000.00", fee="10.00")
    env.svc.settle_nip(row.id, _anchor(env, row, "COMPLETED"))
    assert [e.value for _, e, _ in _capture_notifications] == ["bank_transfer_successful"]
    rev = _anchor(env, row, "REVERSED")
    assert env.svc.settle_nip(row.id, rev) is NipSettleOutcome.reversed
    await _land_credits(env)
    assert _bal(env) == Decimal("50000.00")
    assert env.fake._balances[DEP_A] == 5_000_000
    assert _nip(env).status == NipStatus.reversed
    assert _txs(env, TransactionType.bank_transfer)[-1].status == TransactionStatus.refunded
    assert _txs(env, TransactionType.levy)[0].status == TransactionStatus.refunded
    # replay moves nothing and notifies nothing more
    assert env.svc.settle_nip(row.id, rev) is NipSettleOutcome.noop
    await _land_credits(env)
    assert _bal(env) == Decimal("50000.00")
    events = [e.value for _, e, _ in _capture_notifications]
    assert events == ["bank_transfer_successful", "bank_transfer_reversed"]
    ctx = _capture_notifications[-1][2]
    assert ctx["refund"] == "10,060.00" and ctx["amount"] == "10,000.00"


async def test_reversed_after_pending_refunds_without_a_success_step(env):
    row, _ = await _accepted(env, "100.00")
    assert env.svc.settle_nip(row.id, _anchor(env, row, "REVERSED")) is NipSettleOutcome.reversed
    assert _bal(env) == Decimal("50000.00")
    assert _nip(env).status == NipStatus.reversed


async def test_reversed_after_failed_is_noop_conflict_logged(env, logs):
    row, _ = await _accepted(env, "100.00")
    env.svc.settle_nip(row.id, _anchor(env, row, "FAILED", "SYSTEM_UNAVAILABLE"))
    balance = _bal(env)
    rev = env.fake._transfers_by_id[row.anchor_transfer_id].model_copy(
        update={"status": "REVERSED"}
    )
    assert env.svc.settle_nip(row.id, rev) is NipSettleOutcome.conflict
    assert "anchor_nip_state_conflict" in logs.text
    assert _bal(env) == balance
    assert _nip(env).status == NipStatus.failed


async def test_completed_after_failed_is_a_conflict_no_money(env, logs):
    row, _ = await _accepted(env, "100.00")
    env.svc.settle_nip(row.id, _anchor(env, row, "FAILED", "SYSTEM_UNAVAILABLE"))
    done = env.fake._transfers_by_id[row.anchor_transfer_id].model_copy(
        update={"status": "COMPLETED"}
    )
    assert env.svc.settle_nip(row.id, done) is NipSettleOutcome.conflict
    assert "anchor_nip_state_conflict" in logs.text
    assert _nip(env).status == NipStatus.failed


async def test_pending_result_changes_nothing(env):
    row, _ = await _accepted(env, "100.00")
    pending = env.fake._transfers_by_id[row.anchor_transfer_id]
    assert env.svc.settle_nip(row.id, pending) is NipSettleOutcome.pending
    assert _nip(env).status == NipStatus.pending and _bal(env) == Decimal("49900.00")


async def test_refund_lands_even_over_cap(env):
    row, _ = await _accepted(env, "10000.00")
    from app.db.models.user import User

    user = env.db.get(User, env.a)
    cap = _KYC_CAPS[user.kyc_level]
    if cap is None:
        pytest.skip("unlimited tier")
    env.db.query(Wallet).filter_by(user_id=env.a).update({"balance": cap - Decimal("100.00")})
    env.db.commit()
    assert env.svc.settle_nip(
        row.id, _anchor(env, row, "FAILED", "SYSTEM_UNAVAILABLE")
    ) is NipSettleOutcome.failed
    env.db.expire_all()
    w = env.db.query(Wallet).filter_by(user_id=env.a).one()
    assert w.balance == cap - Decimal("100.00") + Decimal("10000.00")
    assert w.spend_locked is True
    await _land_credits(env)  # the duty comes back over the cap too
    env.db.expire_all()
    w = env.db.query(Wallet).filter_by(user_id=env.a).one()
    assert w.balance == cap - Decimal("100.00") + Decimal("10050.00")


async def test_sending_row_failed_at_anchor_fails_and_refunds_fee(env, _capture_notifications):
    _prior_bank_transfers(env, 3)
    env.fake.fail_next_nip_create(503)
    res = await _send(env, "100.00", fee="10.00")
    assert res.outcome.value == "pending"
    row = _nip(env)
    assert row.status == NipStatus.sending
    from app.integrations.anchor.schemas import TransferResult

    result = TransferResult(
        id="t-1",
        reference=f"{row.base_reference}-a1",
        status="FAILED",
        amount_kobo=10_000,
        failure_reason="INVALID_ACCOUNT",
        kind="NIP",
    )
    # younger than the purchase grace: the request path owns it
    assert env.svc.settle_nip(row.id, result) is NipSettleOutcome.too_young
    assert _nip(env).status == NipStatus.sending
    env.clock["now"] += timedelta(minutes=3)
    assert env.svc.settle_nip(row.id, result) is NipSettleOutcome.failed
    await _land_credits(env)
    assert _bal(env) == Decimal("50000.00")
    assert _nip(env).status == NipStatus.failed
    assert [e.value for _, e, _ in _capture_notifications] == ["bank_transfer_failed"]
    # a late sync failure on the same row refunds nothing more (I2)
    assert env.svc._nip()._fail_nip(row.id, row.transaction_id, "x", "anchor_nip_failed") is False
    assert len(_txs(env, TransactionType.refund)) == 1


def test_settle_nip_is_a_sync_method():
    import inspect

    assert not inspect.iscoroutinefunction(AnchorMoneyService.settle_nip)


async def _unbooked(env, fee="0.00"):
    """Anchor holds the transfer, the mirror was short: row sending with an id."""
    env.fake.fail_next_nip_create(503)
    res = await _send(env, "100.00", fee=fee)
    assert res.outcome.value == "pending"
    row = _nip(env)
    t = await env.fake.create_nip_transfer(
        source_account_id=DEP_A,
        counterparty_id="cp-1",
        amount_kobo=row.amount_kobo,
        reference=f"{row.base_reference}-a1",
        reason="x",
    )
    env.db.query(Wallet).filter_by(user_id=env.a).update({"balance": Decimal("0.00")})
    env.db.commit()
    env.clock["now"] += timedelta(minutes=3)
    assert env.svc.settle_nip(row.id, t) is NipSettleOutcome.unbooked
    assert _nip(env).anchor_transfer_id == t.id
    return row


async def test_unbooked_free_failed_says_no_money_left(env, _capture_notifications):
    from app.services.notification_service import _push_copy

    row = await _unbooked(env)
    failed = env.fake.settle_nip(_nip(env).anchor_transfer_id, "FAILED", "SYSTEM_UNAVAILABLE")
    assert env.svc.settle_nip(row.id, failed) is NipSettleOutcome.failed
    (_, ev, ctx) = _capture_notifications[-1]
    assert ev.value == "bank_transfer_failed" and ctx["refund"] is None
    assert _push_copy(ev, ctx).body == (
        "Your transfer of ₦100.00 to ZZTESTNAME ZZSURNAME did not go through. "
        "No money left your account."
    )


async def test_unbooked_with_fee_failed_says_fee_back(env, _capture_notifications):
    _prior_bank_transfers(env, 3)
    row = await _unbooked(env, fee="10.00")
    failed = env.fake.settle_nip(_nip(env).anchor_transfer_id, "FAILED", "SYSTEM_UNAVAILABLE")
    env.svc.settle_nip(row.id, failed)
    (_, _ev, ctx) = _capture_notifications[-1]
    assert ctx["refund"] == "10.00"


async def test_pending_failed_notifies_amount_fee_and_levy(env, _capture_notifications):
    _prior_bank_transfers(env, 3)
    row, _ = await _accepted(env, "10000.00", fee="10.00")
    env.svc.settle_nip(row.id, _anchor(env, row, "FAILED", "SYSTEM_UNAVAILABLE"))
    assert _capture_notifications[-1][2]["refund"] == "10,060.00"


async def test_settle_sending_with_tx_not_pending_is_conflict_not_recursion(env, logs):
    env.fake.fail_next_nip_create(503)
    await _send(env, "100.00")
    row = _nip(env)
    t = await env.fake.create_nip_transfer(
        source_account_id=DEP_A, counterparty_id="cp-1", amount_kobo=row.amount_kobo,
        reference=f"{row.base_reference}-a1", reason="x",
    )
    tx = _txs(env, TransactionType.bank_transfer)[0]
    tx.status = TransactionStatus.failed
    env.db.commit()
    env.clock["now"] += timedelta(minutes=3)
    assert env.svc.settle_nip(row.id, t) is NipSettleOutcome.conflict
    assert "anchor_nip_state_conflict" in logs.text


async def test_settle_rejects_a_result_that_does_not_match_the_row(env, logs):
    row, _ = await _accepted(env, "100.00")
    good = env.fake._transfers_by_id[row.anchor_transfer_id]
    for bad in (
        good.model_copy(update={"kind": "BOOK"}),
        good.model_copy(update={"amount_kobo": good.amount_kobo + 1, "status": "FAILED"}),
        good.model_copy(update={"id": "other-id", "status": "FAILED"}),
    ):
        assert env.svc.settle_nip(row.id, bad) is NipSettleOutcome.conflict
    assert _nip(env).status == NipStatus.pending and _bal(env) == Decimal("49900.00")
    assert logs.text.count("anchor_nip_state_conflict") == 3


async def test_session_id_stored_at_accept_and_settle(env):
    env.fake.set_nip_outcome("COMPLETED")
    await _send(env, "100.00")
    assert _nip(env).session_id == "1232323232323232323"

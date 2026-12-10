"""Wallet holds and the gate on the real money paths (AML plan Task 6b)."""
# ruff: noqa: F811  (pytest fixtures imported from the P2P test module)

from datetime import timedelta
from decimal import Decimal

import pytest

from app.core.security import hash_password
from app.db.models._enums import BookDirection, BookPurpose, BookStatus, TransactionType
from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.transaction import Transaction
from app.db.models.transaction_hold import TransactionHold
from app.db.models.wallet import Wallet
from app.services import transaction_gate as gate_mod
from app.services.anchor_money_service import CODE_INSUFFICIENT, DebitOutcome
from app.services.payment_hold_service import PaymentHoldService
from app.services.transaction_gate import TransferUnderReview
from app.services.transaction_service import TransactionService
from app.services.wallet_hold_service import unmirrored_outbound, WalletHoldError, WalletHoldService
from app.services.wallet_service import InsufficientBalance, WalletService
from tests.services.test_anchor_money_service_p2p import (  # noqa: F401 (fixtures)
    _bal,
    _enabled,
    _send,
    _txs,
    env,
    notified,
)


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr(gate_mod, "_alert", lambda *a, **k: None)
    monkeypatch.setattr(gate_mod, "_notify_user", lambda *a, **k: None)


@pytest.fixture
def comp(env):
    a = AdminUser(
        email="comp@example.com",
        password_hash=hash_password("pw"),
        full_name="Comp",
        role=AdminRole.compliance,
    )
    env.db.add(a)
    env.db.commit()
    return a


def _hold(env, comp, amount, **kw):
    h = WalletHoldService.place(
        env.db,
        actor=comp,
        user_id=env.a,
        amount=amount,
        reason_code="transfer_recall",
        note="disputed",
        **kw,
    )
    env.db.commit()
    return h


# ── a held payment leaves nothing behind ────────────────────────────────────


async def test_hold_creates_no_transaction_and_no_debit(env, comp):
    PaymentHoldService.place_review(
        env.db, actor=comp, user_id=env.a, min_amount=None, reason_code="fraud_suspected", note=None
    )
    env.db.commit()
    with pytest.raises(TransferUnderReview) as exc:
        await _send(env, "100.00")
    assert exc.value.details["reference"].startswith("HLD")
    assert _txs(env, TransactionType.p2p_sent) == []
    assert _txs(env, TransactionType.p2p_received) == []
    assert env.db.query(AnchorBookTransfer).count() == 0
    assert _bal(env, env.a) == Decimal("5000.00")
    assert env.db.query(TransactionHold).count() == 1


async def test_released_p2p_goes_through_once(env, comp):
    PaymentHoldService.place_review(
        env.db, actor=comp, user_id=env.a, min_amount=None, reason_code="fraud_suspected", note=None
    )
    env.db.commit()
    with pytest.raises(TransferUnderReview) as exc:
        await _send(env, "100.00")
    PaymentHoldService.release(
        env.db, actor=comp, ref=exc.value.details["reference"], reason="customer confirmed"
    )
    env.db.commit()
    await _send(env, "100.00")
    assert len(_txs(env, TransactionType.p2p_sent)) == 1
    assert _bal(env, env.a) == Decimal("4900.00")
    with pytest.raises(TransferUnderReview):  # the release was single use
        await env.svc.send_p2p(
            sender_id=env.a,
            recipient_id=env.b,
            amount=Decimal("100.00"),
            narration=None,
            idem_key="k2",
        )


# ── wallet holds ────────────────────────────────────────────────────────────


async def test_partial_hold_leaves_rest_spendable(env, comp):
    _hold(env, comp, "3000.00")
    ws = WalletService(db=env.db)
    assert ws.available_balance(user_id=env.a) == Decimal("2000.00")
    with pytest.raises(InsufficientBalance):
        await _send(env, "2000.01")
    await _send(env, "2000.00")
    assert _bal(env, env.a) == Decimal("3000.00")
    assert ws.available_balance(user_id=env.a) == Decimal("0.00")


async def test_wallet_hold_reduces_available_balance_on_every_rail(env, comp):
    """P2P and the Anchor purchase pre-check read available balance; the
    Paystack-path debit checks it under the row lock; the bank send's pre-check
    is the same helper (``test_bank_send_refused_by_wallet_hold``)."""
    _hold(env, comp, "4950.00")
    with pytest.raises(InsufficientBalance):
        await _send(env, "100.00")
    tx = TransactionService(db=env.db).create(
        user_id=env.a, type=TransactionType.airtime, amount=Decimal("100.00"), meta={}
    )
    result = await env.svc.debit_for_purchase(tx)
    assert (result.outcome, result.code) == (DebitOutcome.failed, CODE_INSUFFICIENT)
    ws = WalletService(db=env.db)
    with pytest.raises(InsufficientBalance):
        ws.debit(user_id=env.a, amount=Decimal("100.00"), respect_holds=True)
    # money that already left at Anchor is still mirrored (never hidden)
    ws.debit(user_id=env.a, amount=Decimal("100.00"))
    assert _bal(env, env.a) == Decimal("4900.00")


def test_hold_cannot_exceed_balance(env, comp):
    with pytest.raises(WalletHoldError) as exc:
        _hold(env, comp, "5000.01")
    assert exc.value.code == "HOLD_EXCEEDS_BALANCE"
    assert exc.value.details == {"holdable": "5000.00"}
    _hold(env, comp, "3000.00")
    with pytest.raises(WalletHoldError) as exc:
        _hold(env, comp, "2000.01")
    assert exc.value.details == {"holdable": "2000.00"}


def test_hold_counts_anchor_money_already_leaving(env, comp):
    tx = TransactionService(db=env.db).create(
        user_id=env.a, type=TransactionType.airtime, amount=Decimal("1500.00"), meta={}
    )
    env.db.add(
        AnchorBookTransfer(
            user_id=env.a,
            transaction_id=tx.id,
            direction=BookDirection.debit,
            purpose=BookPurpose.purchase,
            status=BookStatus.sending,
            amount_kobo=150_000,
            base_reference="r1",
            last_attempt=1,
        )
    )
    env.db.commit()
    with pytest.raises(WalletHoldError) as exc:
        _hold(env, comp, "4000.00")
    assert exc.value.details == {"holdable": "3500.00"}


@pytest.mark.parametrize("status", [BookStatus.queued, BookStatus.sending])
def test_hold_counts_a_p2p_still_in_flight(env, comp, status):
    """Lead 11 / pockets-build finding: a P2P (direction ``transfer``, row
    owned by the sender) debits the sender's mirror only on completion, so
    while it is queued or sending a hold must not cover that money."""
    tx = TransactionService(db=env.db).create(
        user_id=env.a, type=TransactionType.p2p_sent, amount=Decimal("1500.00"), meta={}
    )
    env.db.add(
        AnchorBookTransfer(
            user_id=env.a,
            counterparty_user_id=env.b,
            transaction_id=tx.id,
            direction=BookDirection.transfer,
            purpose=BookPurpose.p2p,
            status=status,
            amount_kobo=150_000,
            base_reference="p2p1",
            last_attempt=1,
        )
    )
    env.db.commit()
    with pytest.raises(WalletHoldError) as exc:
        _hold(env, comp, "4000.00")
    assert exc.value.details == {"holdable": "3500.00"}
    # the recipient's incoming money is not counted against them
    assert unmirrored_outbound(env.db, env.b) == Decimal("0")


def test_release_and_expiry_give_the_money_back(env, comp):
    ws = WalletService(db=env.db)
    h = _hold(env, comp, "1000.00")
    WalletHoldService.release(env.db, actor=comp, hold_id=h.id, reason="resolved")
    env.db.commit()
    assert ws.available_balance(user_id=env.a) == Decimal("5000.00")
    with pytest.raises(WalletHoldError) as exc:
        WalletHoldService.release(env.db, actor=comp, hold_id=h.id, reason="again")
    assert exc.value.code == "HOLD_NOT_ACTIVE"
    now = env.clock["now"]
    _hold(env, comp, "1000.00", expires_at=now + timedelta(hours=1))
    assert ws.available_balance(user_id=env.a, now=now) == Decimal("4000.00")
    assert ws.available_balance(user_id=env.a, now=now + timedelta(hours=2)) == Decimal("5000.00")


def test_wallet_hold_validation_and_audit(env, comp):
    for amount in ("0", "-1", "1.001", "NaN", "Infinity"):
        with pytest.raises(WalletHoldError) as exc:
            _hold(env, comp, amount)
        assert exc.value.code == "HOLD_AMOUNT_INVALID"
    with pytest.raises(WalletHoldError) as exc:
        WalletHoldService.place(
            env.db, actor=comp, user_id=env.a, amount="10", reason_code="because", note=None
        )
    assert exc.value.code == "HOLD_REASON_INVALID"
    with pytest.raises(WalletHoldError) as exc:
        _hold(env, comp, "10", notify=False)
    assert exc.value.code == "NOTIFY_OFF_REASON_REQUIRED"
    h = _hold(env, comp, "10", notify=False, notify_off_reason="recipient under police order")
    assert h.notify is False
    row = (
        env.db.query(AdminAuditLog)
        .filter_by(action="funds.hold")
        .order_by(AdminAuditLog.id.desc())
        .first()
    )
    assert row.after["amount"] == "10.00" and row.after["notify"] is False


def test_available_balance_ignores_other_users(env, comp):
    _hold(env, comp, "1000.00")
    assert WalletService(db=env.db).available_balance(user_id=env.b) == Decimal("100.00")
    env.db.expire_all()
    assert env.db.query(Wallet).filter_by(user_id=env.a).one().balance == Decimal("5000.00")
    assert env.db.query(Transaction).count() == 0

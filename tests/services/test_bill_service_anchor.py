"""BillService on Anchor wallets: book transfer debit first, provider after."""

import re
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fakeredis.aioredis import FakeRedis

from app.core.config import settings
from app.db.models._enums import (
    BookDirection,
    BookStatus,
    TransactionStatus,
    TransactionType,
    WalletProvider,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.app_setting import AppSetting
from app.db.models.payment import Payment
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.anchor.fake import FakeAnchorClient
from app.integrations.vtpass.fake import FakeVTPassClient
from app.services.anchor_money_service import AnchorMoneyService, SettleOutcome
from app.services.bill_service import BillService
from app.services.transaction_service import TransactionService
from app.services.wallet_service import (
    InsufficientBalance,
    WalletService,
    WalletSpendLocked,
)
from app.services.anchor_money_errors import (
    AccountFrozen,
    PaymentsUnavailable,
    PurchaseInFlight,
)

DEP = "dep-acct-0001"
MASTER = "master-acct-0001"


class CountingVTPass(FakeVTPassClient):
    def __init__(self):
        super().__init__()
        self.airtime_calls = 0

    async def purchase_airtime(self, **kw):  # type: ignore[override]
        self.airtime_calls += 1
        return await super().purchase_airtime(**kw)


@pytest.fixture(autouse=True)
def _enabled(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    from app.workers.tasks import anchor_tasks

    monkeypatch.setattr(anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: None)


def _user(db, *, provider=WalletProvider.anchor, balance="5000.00") -> User:
    user = User(
        id=uuid.uuid4(),
        email=f"a-{uuid.uuid4().hex[:6]}@t.co",
        phone=f"+234{uuid.uuid4().int % 10**10:010d}",
        full_name="Ada Obi",
        password_hash="x",
        is_active=True,
    )
    db.add(user)
    db.flush()
    db.add(
        Wallet(
            id=uuid.uuid4(),
            user_id=user.id,
            balance=Decimal(balance),
            balance_cap=Decimal("300000.00"),
            provider=provider,
        )
    )
    if provider == WalletProvider.anchor:
        db.add(
            AnchorAccount(
                user_id=user.id,
                status=AnchorAccountStatus.active,
                deposit_account_id=DEP,
                account_number="5500000001",
            )
        )
    db.commit()
    return user


class Env:
    pass


def _env(db, *, provider=WalletProvider.anchor) -> Env:
    e = Env()
    e.db = db
    e.user = _user(db, provider=provider)
    e.fake = FakeAnchorClient()
    e.fake.add_org_account(MASTER, "MASTER")
    e.fake.set_balance(DEP, 500_000)
    e.fake.set_balance(MASTER, 10_000_000)
    e.redis = FakeRedis(decode_responses=True)
    e.vt = CountingVTPass()
    e.money = AnchorMoneyService(db, e.fake, e.redis)
    e.svc = BillService(
        db=db,
        tx_svc=TransactionService(db=db),
        wallet_svc=WalletService(db=db),
        provider=e.vt,
        redis=e.redis,
        anchor_money=e.money,
    )
    return e


def _mirror(e) -> Decimal:
    e.db.expire_all()
    return e.db.query(Wallet).filter_by(user_id=e.user.id).one().balance


async def _airtime(e, amount="1000.00"):
    return await e.svc.purchase_airtime(
        user_id=e.user.id, network="MTN", phone="08012345678", amount_ngn=Decimal(amount)
    )


@pytest.mark.asyncio
async def test_anchor_airtime_success_moves_money_then_calls_vtpass(db_session):
    e = _env(db_session)
    result = await _airtime(e, "1000.00")
    assert result.tx.status == TransactionStatus.success
    assert e.vt.airtime_calls == 1
    assert e.fake._balances[DEP] == 500_000 - 100_000
    assert e.fake._balances[MASTER] == 10_000_000 + 100_000
    assert _mirror(e) == Decimal("4000.00")
    pay = e.db.query(Payment).filter_by(transaction_id=result.tx.id).one()
    assert pay.provider == "anchor" and pay.provider_reference.startswith("anchor_bk:")
    assert result.tx.meta["paid_from"] == "anchor"
    row = e.db.query(AnchorBookTransfer).filter_by(transaction_id=result.tx.id).one()
    assert row.status == BookStatus.completed and row.direction == BookDirection.debit


@pytest.mark.asyncio
async def test_anchor_debit_failed_provider_never_called(db_session):
    e = _env(db_session)
    e.fake.set_balance(DEP, 0)  # Anchor says insufficient while the mirror says enough
    with pytest.raises(InsufficientBalance):
        await _airtime(e)
    assert e.vt.airtime_calls == 0
    assert _mirror(e) == Decimal("5000.00")
    txs = e.db.query(Transaction).filter_by(user_id=e.user.id).all()
    assert len(txs) == 1 and txs[0].status == TransactionStatus.failed


@pytest.mark.asyncio
async def test_anchor_frozen_and_declined_map_to_errors(db_session):
    e = _env(db_session)
    e.fake.freeze(DEP)
    with pytest.raises(AccountFrozen):
        await _airtime(e)
    assert e.vt.airtime_calls == 0


@pytest.mark.asyncio
async def test_anchor_mirror_precheck_insufficient_no_anchor_call(db_session):
    e = _env(db_session)
    with pytest.raises(InsufficientBalance):
        await _airtime(e, "9000.00")
    assert e.fake._transfers == {}
    assert e.vt.airtime_calls == 0


@pytest.mark.asyncio
async def test_anchor_spend_locked_fails_tx_once(db_session):
    e = _env(db_session)
    w = db_session.query(Wallet).filter_by(user_id=e.user.id).one()
    w.spend_locked = True
    db_session.commit()
    with pytest.raises(WalletSpendLocked):
        await _airtime(e)
    txs = db_session.query(Transaction).filter_by(user_id=e.user.id).all()
    assert len(txs) == 1 and txs[0].status == TransactionStatus.failed
    assert e.vt.airtime_calls == 0


@pytest.mark.asyncio
async def test_anchor_lock_busy_is_in_flight(db_session):
    e = _env(db_session)
    await e.redis.set(f"anchor:money:{e.user.id}", "other", nx=True, ex=90)
    with pytest.raises(PurchaseInFlight):
        await _airtime(e)
    assert e.vt.airtime_calls == 0
    assert len(db_session.query(Transaction).filter_by(user_id=e.user.id).all()) == 1


@pytest.mark.asyncio
async def test_anchor_unknown_provider_never_called_pending_returned(db_session):
    e = _env(db_session)
    # a genuinely unknown outcome: create times out and the lookup cannot see it
    from app.integrations.anchor.errors import AnchorSendUnknown

    async def _unknown(*a, **k):
        raise AnchorSendUnknown("timeout")

    import app.services.anchor_money_service as ams

    orig = ams.send_book_transfer_safely
    ams.send_book_transfer_safely = _unknown
    try:
        result = await _airtime(e)
    finally:
        ams.send_book_transfer_safely = orig
    assert e.vt.airtime_calls == 0
    assert result.tx.status == TransactionStatus.pending
    assert result.response.status.value == "pending"
    assert _mirror(e) == Decimal("5000.00")


@pytest.mark.asyncio
async def test_crash_after_anchor_completed_settles_once(db_session, monkeypatch):
    e = _env(db_session)
    e.fake.fail_next(503, after_record=True)  # create timed out AFTER Anchor recorded it

    def _crash(*a, **k):
        raise RuntimeError("process died before the mirror commit")

    monkeypatch.setattr(AnchorMoneyService, "_complete_purchase_debit", _crash)
    with pytest.raises(RuntimeError):
        await _airtime(e)
    db_session.rollback()
    assert e.vt.airtime_calls == 0
    assert e.fake._balances[DEP] == 400_000  # money did leave Anchor
    assert _mirror(e) == Decimal("5000.00")
    monkeypatch.undo()
    from app.workers.tasks import anchor_tasks

    monkeypatch.setattr(anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: None)
    row = db_session.query(AnchorBookTransfer).filter_by(direction=BookDirection.debit).one()
    assert row.status == BookStatus.sending
    row.created_at = datetime.now(UTC) - timedelta(minutes=5)
    db_session.commit()
    assert await e.money.settle(row.id) is SettleOutcome.late_completed
    assert _mirror(e) == Decimal("4000.00")  # mirror debited exactly once
    tx = db_session.get(Transaction, row.transaction_id)
    assert tx.status == TransactionStatus.failed
    credit = db_session.query(AnchorBookTransfer).filter_by(direction=BookDirection.credit).one()
    assert credit.amount_kobo == 100_000  # refund staged, delivered by the credit outbox
    assert await e.money.settle(credit.id) is SettleOutcome.completed
    assert _mirror(e) == Decimal("5000.00")
    assert await e.money.settle(row.id) is SettleOutcome.already_applied
    assert e.vt.airtime_calls == 0


@pytest.mark.asyncio
async def test_intl_airtime_fee_included_in_debit(db_session):
    e = _env(db_session)

    async def _ok(ref):
        from app.integrations.vtpass.schemas import BillDeliveryStatus, BillPurchaseResponse

        return BillPurchaseResponse(
            request_id=ref,
            transaction_id="t1",
            status=BillDeliveryStatus.delivered,
            code="000",
            requested_amount_ngn=Decimal("1000.00"),
            delivered_amount_ngn=Decimal("1000.00"),
            description="ok",
            raw={},
        )

    r = await e.svc._execute_bill(
        user_id=e.user.id,
        tx_type=TransactionType.international_airtime,
        amount=Decimal("1200.00"),
        fee=Decimal("200.00"),
        meta={"service_id": "foreign-airtime"},
        provider_fn=_ok,
    )
    assert r.tx.status == TransactionStatus.success
    assert e.fake._balances[DEP] == 500_000 - 120_000
    assert e.fake._balances[MASTER] == 10_000_000 + 120_000
    assert _mirror(e) == Decimal("3800.00")


@pytest.fixture
def _no_public_switch(monkeypatch):
    """These pin the Paystack rail itself, not the post-switch freeze."""
    monkeypatch.setattr("app.services.bill_service.public_switch_on", lambda db: False)


@pytest.mark.asyncio
async def test_paystack_wallet_path_unchanged(db_session, _no_public_switch):
    e = _env(db_session, provider=WalletProvider.paystack)
    result = await _airtime(e, "500.00")
    assert result.tx.status == TransactionStatus.success
    assert e.fake._transfers == {}
    assert db_session.query(AnchorBookTransfer).count() == 0
    pay = db_session.query(Payment).filter_by(transaction_id=result.tx.id).one()
    assert pay.provider == "wallet" and pay.provider_reference == result.tx.reference
    assert _mirror(e) == Decimal("4500.00")
    assert "paid_from" not in (result.tx.meta or {})


@pytest.mark.asyncio
async def test_kill_switch_503_no_tx_debit(db_session):
    e = _env(db_session)
    db_session.add(AppSetting(key="anchor_money_out_enabled", value="false"))
    db_session.commit()
    with pytest.raises(PaymentsUnavailable):
        await _airtime(e)
    assert db_session.query(Transaction).filter_by(user_id=e.user.id).count() == 0
    assert e.fake._transfers == {}
    assert e.vt.airtime_calls == 0


@pytest.mark.asyncio
async def test_anchor_gift_card_path_debit_before_sogo(db_session, monkeypatch):
    from app.integrations.sogo.factory import get_fake_sogo, reset_fake_sogo

    reset_fake_sogo()
    monkeypatch.setattr(settings, "BILL_GIFT_CARDS_ENABLED", True)
    monkeypatch.setattr(settings, "GIFT_CARD_ALLOWED_COUNTRIES", "")
    monkeypatch.setattr(settings, "GIFT_CARD_ALLOWED_PRODUCT_IDS", "")
    monkeypatch.setattr(settings, "GIFT_CARD_MARKUP_PERCENT", Decimal("0"))
    monkeypatch.setattr(settings, "GIFT_CARD_MIN_ACCOUNT_AGE_HOURS", 0)
    e = _env(db_session)
    w = db_session.query(Wallet).filter_by(user_id=e.user.id).one()
    w.balance = Decimal("100000.00")
    db_session.commit()
    e.fake.set_balance(DEP, 10_000_000)
    sogo = get_fake_sogo()
    seen: dict = {}
    orig_buy = sogo.buy

    async def _buy(**kw):
        seen["dep"] = e.fake._balances[DEP]
        return await orig_buy(**kw)

    sogo.buy = _buy
    svc = BillService(
        db=db_session,
        tx_svc=TransactionService(db=db_session),
        wallet_svc=WalletService(db=db_session),
        provider=e.vt,
        redis=e.redis,
        sogo=sogo,
        anchor_money=e.money,
    )
    r = await svc.purchase_gift_card(
        user=e.user,
        product_id=18270,
        country_code="US",
        amount=Decimal("25.00"),
        quantity=1,
        expected_amount=Decimal("40850.00"),
    )
    assert r.tx.status == TransactionStatus.processing
    assert seen["dep"] == 10_000_000 - 4_085_000  # already debited when Sogo was called
    assert len(sogo.buy_calls) == 1
    assert r.tx.meta["paid_from"] == "anchor"
    assert _mirror(e) == Decimal("100000.00") - Decimal("40850.00")


def test_no_dashes_in_new_copy():
    root = Path(__file__).parents[2]
    for rel in ("app/api/v1/endpoints/bills.py", "app/api/v1/endpoints/gift_cards.py"):
        src = (root / rel).read_text()
        for m in re.finditer(r'"message":\s*"([^"]*)"', src):
            msg = m.group(1)
            if msg.startswith(
                ("Payments are paused", "Your account is on hold", "This payment could not")
            ):
                assert "—" not in msg and "–" not in msg
    from app.api.v1.endpoints import bills

    for text in (
        bills.PAYMENTS_UNAVAILABLE_MESSAGE,
        bills.ACCOUNT_FROZEN_MESSAGE,
        bills.PAYMENT_DECLINED_MESSAGE,
    ):
        assert "—" not in text and "–" not in text and " - " not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("flip", ["provider", "lock"])
async def test_paystack_path_refuses_debit_when_migration_flips_between_read_and_debit(
    db_session, monkeypatch, flip, _no_public_switch
):
    """The purchase read ``uses_anchor=False`` and passed the spend-lock gate;
    the migration then commits before the debit takes the row lock. The debit
    must refuse: no mirror-only debit, no provider call, tx failed."""
    e = _env(db_session, provider=WalletProvider.paystack)
    real_gate = e.svc._wallet.raise_if_spend_locked

    def gate_then_flip(*, user_id):
        real_gate(user_id=user_id)  # passes: the wallet is still a Paystack wallet
        w = db_session.query(Wallet).filter_by(user_id=user_id).one()
        if flip == "provider":
            w.provider = WalletProvider.anchor
        else:
            w.spend_locked = True
        db_session.commit()

    monkeypatch.setattr(e.svc._wallet, "raise_if_spend_locked", gate_then_flip)
    monkeypatch.setattr(AnchorMoneyService, "uses_anchor", lambda self, uid: False)
    with pytest.raises(WalletSpendLocked):
        await _airtime(e, "500.00")
    assert _mirror(e) == Decimal("5000.00")
    assert e.vt.airtime_calls == 0
    tx = db_session.query(Transaction).filter_by(user_id=e.user.id).one()
    assert tx.status == TransactionStatus.failed
    assert db_session.query(Payment).filter_by(transaction_id=tx.id).count() == 0


# ── AML Task 6b: the transaction gate and wallet holds on purchases ──────────


def _admin(db):
    from app.core.security import hash_password
    from app.db.models.admin_user import AdminRole, AdminUser

    a = AdminUser(
        email="comp@example.com",
        password_hash=hash_password("pw"),
        full_name="Comp",
        role=AdminRole.compliance,
    )
    db.add(a)
    db.commit()
    return a


@pytest.mark.asyncio
async def test_held_purchase_leaves_no_row_no_debit_no_provider_call(db_session, monkeypatch):
    from app.services import transaction_gate as gate_mod
    from app.services.payment_hold_service import PaymentHoldService
    from app.services.transaction_gate import TransferUnderReview

    monkeypatch.setattr(gate_mod, "_alert", lambda *a, **k: None)
    monkeypatch.setattr(gate_mod, "_notify_user", lambda *a, **k: None)
    e = _env(db_session)
    PaymentHoldService.place_review(
        db_session,
        actor=_admin(db_session),
        user_id=e.user.id,
        min_amount="500",
        reason_code="fraud_suspected",
        note=None,
    )
    db_session.commit()
    with pytest.raises(TransferUnderReview) as exc:
        await _airtime(e, "1000.00")
    assert exc.value.details["reference"].startswith("HLD")
    assert db_session.query(Transaction).filter_by(user_id=e.user.id).count() == 0
    assert e.fake._transfers == {} and e.vt.airtime_calls == 0
    assert _mirror(e) == Decimal("5000.00")
    # under the review floor: goes through
    result = await _airtime(e, "400.00")
    assert result.tx.status == TransactionStatus.success


@pytest.mark.asyncio
async def test_released_purchase_covers_only_that_phone(db_session, monkeypatch):
    """Opus review: a release for airtime to phone A must not let the same
    amount through to phone B."""
    from app.services import transaction_gate as gate_mod
    from app.services.payment_hold_service import PaymentHoldService
    from app.services.transaction_gate import TransferUnderReview

    monkeypatch.setattr(gate_mod, "_alert", lambda *a, **k: None)
    monkeypatch.setattr(gate_mod, "_notify_user", lambda *a, **k: None)
    e = _env(db_session)
    comp = _admin(db_session)
    PaymentHoldService.place_review(
        db_session,
        actor=comp,
        user_id=e.user.id,
        min_amount=None,
        reason_code="fraud_suspected",
        note=None,
    )
    db_session.commit()
    with pytest.raises(TransferUnderReview) as exc:
        await _airtime(e, "1000.00")
    PaymentHoldService.release(
        db_session, actor=comp, ref=exc.value.details["reference"], reason="customer confirmed"
    )
    db_session.commit()
    with pytest.raises(TransferUnderReview):
        await e.svc.purchase_airtime(
            user_id=e.user.id, network="MTN", phone="08099999999", amount_ngn=Decimal("1000.00")
        )
    result = await _airtime(e, "1000.00")
    assert result.tx.status == TransactionStatus.success


@pytest.mark.asyncio
async def test_wallet_hold_refuses_purchase_on_both_rails(db_session, _no_public_switch):
    from app.services.wallet_hold_service import WalletHoldService
    from app.services.wallet_service import InsufficientBalance

    comp = _admin(db_session)
    for provider in (WalletProvider.anchor, WalletProvider.paystack):
        e = _env(db_session, provider=provider)
        WalletHoldService.place(
            db_session,
            actor=comp,
            user_id=e.user.id,
            amount="4500.00",
            reason_code="transfer_recall",
            note="disputed",
        )
        db_session.commit()
        with pytest.raises(InsufficientBalance):
            await _airtime(e, "600.00")
        assert _mirror(e) == Decimal("5000.00") and e.vt.airtime_calls == 0
        result = await _airtime(e, "500.00")
        assert result.tx.status == TransactionStatus.success
        assert _mirror(e) == Decimal("4500.00")

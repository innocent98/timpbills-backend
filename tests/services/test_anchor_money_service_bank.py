"""AnchorMoneyService.send_bank_transfer: wallet to bank by NIP (phase 6, Task 3)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.config import settings
from app.db.models._enums import (
    BookDirection,
    BookPurpose,
    BookStatus,
    NipStatus,
    SpendLockReason,
    TransactionStatus,
    TransactionType,
    WalletProvider,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.anchor_counterparty import AnchorCounterparty
from app.db.models.anchor_nip_transfer import AnchorNipTransfer
from app.db.models.app_setting import AppSetting
from app.db.models.payment import Payment
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.models.wallet_credit_key import WalletCreditKey
from app.integrations.anchor.errors import AnchorUnavailable
from app.integrations.anchor.fake import FakeAnchorClient
from app.services.anchor_bank_transfer_service import (
    CODE_BANK_ACCOUNT_NOT_FOUND,
    CODE_BANK_UNAVAILABLE,
    AnchorBankTransferService,
    BankOutcome,
    bank_failed_error,
    bank_failure_code,
)
from app.services.anchor_money_errors import (
    AccountFrozen,
    AmountTooLow,
    LimitExceeded,
    PaymentsUnavailable,
    PurchaseInFlight,
    SelfTransfer,
)
from app.services.anchor_money_service import AnchorMoneyService, SettleOutcome
from app.services.bank_transfer_lookup_service import BeneficiaryRef
from app.services.narration import NarrationTooLong
from app.services.p2p_errors import BeneficiaryExpired, FeeChanged
from app.services.transaction_service import TransactionService
from app.services.wallet_service import InsufficientBalance, WalletSpendLocked

DEP_A = "dep-acct-a"
DEP_B = "dep-acct-b"
MASTER = "master-acct-0001"
ACCT_NO = "0123456789"
ACCT_NAME = "ZZTESTNAME ZZSURNAME"
BEN = BeneficiaryRef(
    bank_code="000014", account_number=ACCT_NO, account_name=ACCT_NAME, bank_name="ACCESS BANK"
)
from app.services.wallet_hold_service import unmirrored_outbound


class _Logs:
    def __init__(self):
        self.text = ""


@pytest.fixture
def logs():
    from loguru import logger as log

    cap = _Logs()
    hid = log.add(lambda m: setattr(cap, "text", cap.text + str(m)), level="DEBUG")
    yield cap
    log.remove(hid)


@pytest.fixture(autouse=True)
def _enabled(db_session, monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    from app.workers.tasks import anchor_tasks

    monkeypatch.setattr(anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: None)
    monkeypatch.setattr(
        AnchorMoneyService, "_dispatch_p2p_notifications", lambda self, a, b: None
    )
    db_session.add(AppSetting(key="anchor_bank_out_enabled", value="true"))
    db_session.commit()


def _mk_user(db, first, last, dep, number, balance, tier=KycLevel.tier_2):
    u = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Signup Name",
        password_hash="x",
        kyc_level=tier,
    )
    db.add(u)
    db.commit()
    db.add(
        AnchorAccount(
            user_id=u.id,
            status=AnchorAccountStatus.active,
            deposit_account_id=dep,
            account_number=number,
            first_name=first,
            last_name=last,
            account_name=f"{first} {last}".upper(),
        )
    )
    db.add(
        Wallet(
            user_id=u.id,
            balance=Decimal(balance),
            balance_cap=Decimal("5000000.00"),
            provider=WalletProvider.anchor,
        )
    )
    db.commit()
    return u


@pytest.fixture
def env(db_session, fake_redis):
    db = db_session
    a = _mk_user(db, "Ada", "Obi", DEP_A, "5500000001", "50000.00")
    b = _mk_user(db, "Bola", "Ade", DEP_B, "5500000002", "100.00")
    fake = FakeAnchorClient()
    fake.add_org_account(MASTER, "MASTER")
    fake.set_balance(DEP_A, 5_000_000)
    fake.set_balance(DEP_B, 10_000)
    fake.set_balance(MASTER, 100_000_000)
    clock = {"now": datetime.now(UTC)}
    svc = AnchorMoneyService(db, fake, fake_redis, now=lambda: clock["now"])
    return SimpleNamespace(db=db, fake=fake, redis=fake_redis, svc=svc, a=a.id, b=b.id, clock=clock)


def _send(env, amount="100.00", narration=None, fee="0.00", ben=BEN, user=None, key="k1"):
    return env.svc.send_bank_transfer(
        user_id=user or env.a,
        beneficiary=ben,
        amount=Decimal(amount),
        narration=narration,
        expected_fee=Decimal(fee),
        idem_key=key,
    )


def _bal(env, uid=None):
    env.db.expire_all()
    return env.db.query(Wallet).filter_by(user_id=uid or env.a).one().balance


def _txs(env, type_):
    env.db.expire_all()
    return env.db.query(Transaction).filter_by(type=type_).order_by(Transaction.created_at).all()


def _nip(env):
    env.db.expire_all()
    return env.db.query(AnchorNipTransfer).one()


def _prior_bank_transfers(env, n, status=TransactionStatus.success, at=None):
    for _ in range(n):
        env.db.add(
            Transaction(
                user_id=env.a,
                reference=f"R{uuid4().hex[:20]}",
                type=TransactionType.bank_transfer,
                status=status,
                amount=Decimal("100.00"),
                meta={},
                created_at=at or datetime.now(UTC),
            )
        )
    env.db.commit()


def _fund(env, naira):
    env.db.query(Wallet).filter_by(user_id=env.a).update({"balance": Decimal(naira)})
    env.db.commit()
    env.fake.set_balance(DEP_A, int(Decimal(naira) * 100))


def _set(env, key, value):
    env.db.add(AppSetting(key=key, value=value))
    env.db.commit()


async def _land_credits(env):
    """Send every queued staged credit (what the outbox task does)."""
    env.db.expire_all()
    rows = (
        env.db.query(AnchorBookTransfer)
        .filter_by(direction=BookDirection.credit, status=BookStatus.queued)
        .all()
    )
    ids = [r.id for r in rows]
    for rid in ids:
        assert await env.svc.settle(rid) is SettleOutcome.completed


# ── accepted (PENDING) ──────────────────────────────────────────────────────


async def test_nip_pending_one_commit_mirror_amount_levy_processing(env):
    res = await _send(env, "10000.00", narration="rent")
    assert res.outcome is BankOutcome.processing and res.code is None
    assert res.quote.stamp_duty == Decimal("50.00")
    # amount and duty left both the mirror and the Anchor account
    assert _bal(env) == Decimal("50000.00") - Decimal("10050.00")
    assert env.fake._balances[DEP_A] == 5_000_000 - 1_000_000 - 5_000
    assert env.fake._balances[MASTER] == 100_000_000 + 5_000
    tx = _txs(env, TransactionType.bank_transfer)[0]
    levy = _txs(env, TransactionType.levy)[0]
    row = _nip(env)
    assert tx.status == TransactionStatus.processing and res.tx_reference == tx.reference
    assert "TMPB" in tx.reference and "TMPL" in levy.reference
    assert levy.status == TransactionStatus.processing and levy.amount == Decimal("50.00")
    assert levy.meta["parent_reference"] == tx.reference
    assert tx.meta["levy_reference"] == levy.reference
    assert row.status == NipStatus.pending and row.transaction_id == tx.id
    assert row.levy_transaction_id == levy.id and row.fee_transaction_id is None
    assert (row.amount_kobo, row.fee_kobo, row.levy_kobo) == (1_000_000, 0, 5_000)
    assert row.anchor_transfer_id and row.next_check_at is not None
    pays = {p.provider_reference: p for p in env.db.query(Payment).all()}
    assert pays[f"anchor_nip:{row.id}:out"].transaction_id == tx.id
    assert f"anchor_nip:{row.id}:levy" not in pays  # never debited twice
    assert [p.transaction_id for p in pays.values()].count(levy.id) == 1
    assert all(p.provider == "anchor" for p in pays.values())
    keys = {k.key for k in env.db.query(WalletCreditKey).all()}
    assert f"anchor_nip:{row.id}:out" in keys
    assert tx.meta["bank_name"] == "ACCESS BANK" and tx.meta["narration"] == "rent"
    assert tx.meta["paid_from"] == "anchor" and tx.meta["fee"] == "0.00"
    assert tx.meta["stamp_duty"] == "50.00" and tx.meta["idempotency_key"] == "k1"
    # the duty is its own book debit, sent before the NIP
    assert [t.kind for t in env.fake._transfers.values()] == ["BOOK", "NIP"]
    duty_row = env.db.query(AnchorBookTransfer).filter_by(transaction_id=levy.id).one()
    assert duty_row.purpose == BookPurpose.fee and duty_row.amount_kobo == 5_000
    assert duty_row.status == BookStatus.completed


async def test_nip_completed_at_create_goes_through_the_same_pending_commit(env, monkeypatch):
    seen = []
    monkeypatch.setattr(
        AnchorMoneyService, "_after_nip_accepted", lambda self, rid, result: seen.append(result)
    )
    env.fake.set_nip_outcome("COMPLETED")
    res = await _send(env, "100.00")
    assert res.outcome is BankOutcome.processing
    row = _nip(env)
    assert row.status == NipStatus.pending  # settle_nip (Task 4) finishes it
    assert [r.status for r in seen] == ["COMPLETED"]
    assert _bal(env) == Decimal("49900.00")


async def test_after_accepted_hook_called_once_and_its_failure_is_swallowed(env, monkeypatch):
    calls = []

    def boom(self, rid, result):
        calls.append((rid, result.id))
        raise RuntimeError("hook fault")

    monkeypatch.setattr(AnchorMoneyService, "_after_nip_accepted", boom)
    res = await _send(env, "100.00")
    assert res.outcome is BankOutcome.processing
    row = _nip(env)
    assert calls == [(row.id, row.anchor_transfer_id)]
    assert row.status == NipStatus.pending


async def test_hook_not_called_when_nothing_was_accepted(env, monkeypatch):
    calls = []
    monkeypatch.setattr(
        AnchorMoneyService, "_after_nip_accepted", lambda self, rid, result: calls.append(rid)
    )
    env.fake.set_nip_outcome("FAILED", "INVALID_ACCOUNT")
    await _send(env, "100.00")
    env.fake.set_nip_outcome("PENDING")
    env.fake.fail_next_nip_create(503)
    await _send(env, "100.00")
    assert calls == []


async def test_nip_create_timeout_but_recorded_is_accepted(env):
    env.fake.fail_next_nip_create(503, after_record=True)
    res = await _send(env, "100.00")
    assert res.outcome is BankOutcome.processing
    assert _nip(env).status == NipStatus.pending
    assert _bal(env) == Decimal("49900.00")


# ── failed and unknown ──────────────────────────────────────────────────────


async def test_nip_failed_sync_refunds_fee_nothing_else_moved(env):
    _prior_bank_transfers(env, 3)
    env.fake.set_nip_outcome("FAILED", "INVALID_ACCOUNT")
    res = await _send(env, "10000.00", fee="10.00")
    assert (res.outcome, res.code) == (BankOutcome.failed, CODE_BANK_ACCOUNT_NOT_FOUND)
    tx = _txs(env, TransactionType.bank_transfer)[-1]
    fee_tx = _txs(env, TransactionType.transfer_fee)[0]
    assert tx.status == TransactionStatus.failed and fee_tx.status == TransactionStatus.failed
    row = _nip(env)
    assert row.status == NipStatus.failed and row.failure_reason == "INVALID_ACCOUNT"
    levy = _txs(env, TransactionType.levy)[0]
    assert levy.status == TransactionStatus.failed
    assert not any(
        p.provider_reference.startswith("anchor_nip:") for p in env.db.query(Payment).all()
    )
    # fee and duty are out until the staged refunds land; nothing else moved
    assert _bal(env) == Decimal("49940.00")
    refunds = {r.meta["original_reference"] for r in _txs(env, TransactionType.refund)}
    assert refunds == {fee_tx.reference, levy.reference}
    credits = env.db.query(AnchorBookTransfer).filter_by(direction=BookDirection.credit).all()
    assert sorted(c.amount_kobo for c in credits) == [1_000, 5_000]
    assert all(c.purpose == BookPurpose.refund for c in credits)
    await _land_credits(env)
    assert _bal(env) == Decimal("50000.00")
    assert env.fake._balances[DEP_A] == 5_000_000


async def test_nip_unknown_leaves_pending_row_sending_no_mirror_change(env):
    env.fake.fail_next_nip_create(503)
    res = await _send(env, "10000.00")
    assert res.outcome is BankOutcome.pending and res.code is None
    assert _bal(env) == Decimal("49950.00")  # only the collected duty has moved
    assert _txs(env, TransactionType.bank_transfer)[0].status == TransactionStatus.pending
    levy = _txs(env, TransactionType.levy)[0]
    row = _nip(env)
    assert row.status == NipStatus.sending and row.anchor_transfer_id is None
    assert row.levy_transaction_id == levy.id
    # the collected duty is not promised a second time
    assert env.svc.in_flight_outbound_total(env.a) == Decimal("10000.00")
    assert unmirrored_outbound(env.db, env.a) == Decimal("10000.00")
    # the sweep looks it up by reference; the reference is stable and unsent
    assert f"{row.base_reference}-a1" not in env.fake._transfers


async def test_anchor_down_before_send_fails_and_refunds_fee(env):
    _prior_bank_transfers(env, 3)

    async def down(ref):
        if ref.endswith("-n-a1"):
            raise AnchorUnavailable(503, "x")
        return await orig(ref)

    orig = env.fake.get_transfer_by_reference
    env.fake.get_transfer_by_reference = down
    res = await _send(env, "100.00", fee="10.00")
    assert (res.outcome, res.code) == (BankOutcome.failed, "payments_unavailable")
    assert _txs(env, TransactionType.bank_transfer)[-1].status == TransactionStatus.failed
    assert _nip(env).status == NipStatus.failed
    assert env.db.query(AnchorBookTransfer).filter_by(direction=BookDirection.credit).count() == 1


# ── fees and quote ──────────────────────────────────────────────────────────


async def test_first_three_free_fourth_costs_ten(env):
    for _ in range(3):
        res = await _send(env, "100.00")
        assert res.quote.fee == Decimal("0.00")
    assert _txs(env, TransactionType.transfer_fee) == []
    res = await _send(env, "100.00", fee="10.00")
    assert res.outcome is BankOutcome.processing
    assert res.quote.fee == Decimal("10.00") and res.quote.free_left_today == 0
    fee_tx = _txs(env, TransactionType.transfer_fee)[0]
    assert fee_tx.amount == Decimal("10.00") and fee_tx.status == TransactionStatus.processing
    assert "TMPF" in fee_tx.reference
    bank = _txs(env, TransactionType.bank_transfer)[-1]
    assert fee_tx.meta["parent_reference"] == bank.reference
    assert bank.meta["fee_reference"] == fee_tx.reference and bank.meta["fee"] == "10.00"
    assert _bal(env) == Decimal("50000.00") - Decimal("400.00") - Decimal("10.00")


async def test_failed_and_refunded_do_not_use_free_slots(env):
    env.fake.set_nip_outcome("FAILED", "INVALID_ACCOUNT")
    for _ in range(3):
        assert (await _send(env, "100.00")).outcome is BankOutcome.failed
    env.fake.set_nip_outcome("PENDING")
    res = await _send(env, "100.00")  # still the first free one
    assert res.outcome is BankOutcome.processing and res.quote.free_left_today == 3


async def test_free_count_resets_at_lagos_midnight(env):
    yesterday = datetime.now(UTC) - timedelta(days=2)
    _prior_bank_transfers(env, 3, at=yesterday)
    res = await _send(env, "100.00")  # yesterday's three do not count
    assert res.outcome is BankOutcome.processing and res.quote.fee == Decimal("0.00")


async def test_free_count_at_the_real_lagos_midnight_boundary(env):
    # Lagos is UTC+1: 23:30 UTC on the 7th is 00:30 on the 8th, a new Lagos day.
    env.clock["now"] = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
    _prior_bank_transfers(env, 3, at=datetime(2026, 12, 7, 22, 59, tzinfo=UTC))
    res = await _send(env, "100.00")  # 23:59 Lagos on the 7th: yesterday, free
    assert res.outcome is BankOutcome.processing and res.quote.fee == Decimal("0.00")


async def test_free_count_counts_23_30_utc_as_the_new_lagos_day(env):
    env.clock["now"] = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
    _prior_bank_transfers(env, 3, at=datetime(2026, 12, 7, 23, 30, tzinfo=UTC))
    with pytest.raises(FeeChanged) as e:
        await _send(env, "100.00", fee="0.00")
    assert e.value.preview["fee"] == "10.00"


async def test_anchor_4xx_rejection_on_create_is_payment_declined(env):
    env.fake.fail_next_nip_create(400)
    res = await _send(env, "100.00")
    assert (res.outcome, res.code) == (BankOutcome.failed, "payment_declined")
    assert _bal(env) == Decimal("50000.00")


async def test_fee_changed_409_nothing_moves(env):
    _prior_bank_transfers(env, 3)
    with pytest.raises(FeeChanged) as e:
        await _send(env, "100.00", fee="0.00")
    assert e.value.preview["fee"] == "10.00" and e.value.preview["total"] == "110.00"
    assert env.fake._transfers == {}
    assert _txs(env, TransactionType.transfer_fee) == []
    assert len(_txs(env, TransactionType.bank_transfer)) == 3  # only the priors
    assert _bal(env) == Decimal("50000.00")


async def test_fee_settings_override_defaults(env):
    _set(env, "anchor_bank_free_per_day", "1")
    _set(env, "anchor_bank_fee_naira", "25")
    await _send(env, "100.00")
    res = await _send(env, "100.00", fee="25.00")
    assert res.quote.fee == Decimal("25.00")
    assert _txs(env, TransactionType.transfer_fee)[0].amount == Decimal("25.00")


async def test_p2p_and_timpbills_routed_sends_do_not_use_free_slots(env):
    for _ in range(4):
        res = await env.svc.send_p2p(
            sender_id=env.a,
            recipient_id=env.b,
            amount=Decimal("100.00"),
            narration=None,
            idem_key=None,
        )
        assert res.outcome.value == "completed"
    res = await _send(env, "100.00")  # all three free slots are still there
    assert res.quote.free_left_today == 3 and res.quote.fee == Decimal("0.00")


# ── amounts ─────────────────────────────────────────────────────────────────


async def test_duty_applies_from_10000_exactly(env):
    res = await _send(env, "9999.99")
    assert res.quote.stamp_duty == Decimal("0.00") and _txs(env, TransactionType.levy) == []
    res = await _send(env, "10000.00")
    assert res.quote.stamp_duty == Decimal("50.00")
    assert _txs(env, TransactionType.levy)[0].amount == Decimal("50.00")


async def test_duty_anchor_deducts_mode_records_only(env):
    _set(env, "anchor_nip_stamp_duty_mode", "anchor_deducts")
    res = await _send(env, "10000.00")
    assert res.quote.stamp_duty == Decimal("50.00")
    assert _bal(env) == Decimal("39950.00")
    assert env.fake._balances[DEP_A] == 4_000_000  # Anchor takes its own duty
    assert [t.kind for t in env.fake._transfers.values()] == ["NIP"]
    row = _nip(env)
    keys = {k.key for k in env.db.query(WalletCreditKey).all()}
    assert f"anchor_nip:{row.id}:levy" in keys
    failed = env.fake._transfers[f"{row.base_reference}-a1"].model_copy(
        update={"status": "FAILED"}
    )
    env.svc.settle_nip(row.id, failed)
    assert _bal(env) == Decimal("50000.00")  # mirror only: given back at once
    assert env.db.query(AnchorBookTransfer).count() == 0


async def test_duty_failure_sends_no_nip_and_returns_the_fee(env):
    _prior_bank_transfers(env, 3)
    orig = env.fake.create_book_transfer
    calls = {"n": 0}

    async def second_fails(**k):
        calls["n"] += 1
        if calls["n"] == 2:
            env.fake.freeze(DEP_A)
        return await orig(**k)

    env.fake.create_book_transfer = second_fails
    res = await _send(env, "10000.00", fee="10.00")
    env.fake.create_book_transfer = orig
    assert res.outcome is BankOutcome.failed
    assert env.db.query(AnchorNipTransfer).count() == 0
    assert all(t.kind != "NIP" for t in env.fake._transfers.values())
    assert _txs(env, TransactionType.bank_transfer)[-1].status == TransactionStatus.failed
    assert _txs(env, TransactionType.levy)[0].status == TransactionStatus.failed
    env.fake.unfreeze(DEP_A)
    await _land_credits(env)
    assert _bal(env) == Decimal("50000.00")
    assert env.fake._balances[DEP_A] == 5_000_000


async def test_duty_unknown_fails_transfer_and_late_duty_refunded(env):
    orig_get = env.fake.get_transfer_by_reference
    orig_create = env.fake.create_book_transfer
    calls = {"n": 0}

    async def flaky(ref):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise AnchorUnavailable(503, "x")
        return await orig_get(ref)

    async def lands_then_errors(**k):
        await orig_create(**k)
        raise AnchorUnavailable(503, "x")

    env.fake.get_transfer_by_reference = flaky
    env.fake.create_book_transfer = lands_then_errors
    res = await _send(env, "10000.00")
    env.fake.get_transfer_by_reference = orig_get
    env.fake.create_book_transfer = orig_create
    assert res.outcome is BankOutcome.failed
    assert env.db.query(AnchorNipTransfer).count() == 0
    duty_row = env.db.query(AnchorBookTransfer).filter_by(purpose=BookPurpose.fee).one()
    duty_row_id = duty_row.id
    env.clock["now"] += timedelta(minutes=3)
    assert await env.svc.settle(duty_row_id) is SettleOutcome.late_completed
    await _land_credits(env)
    assert _bal(env) == Decimal("50000.00")
    assert env.fake._balances[DEP_A] == 5_000_000


async def test_orphan_returns_fee_and_duty(env, monkeypatch):
    """A crash after both charges and before the NIP row."""
    _prior_bank_transfers(env, 3)

    def crash(*a, **k):
        raise RuntimeError("process died")

    monkeypatch.setattr(AnchorBankTransferService, "_lock_tx", crash)
    with pytest.raises(RuntimeError):
        await _send(env, "10000.00", fee="10.00")
    monkeypatch.undo()
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    env.db.rollback()
    env.clock["now"] += timedelta(minutes=11)
    assert await AnchorBankTransferService(env.svc).sweep_orphans() == 1
    await _land_credits(env)
    assert _bal(env) == Decimal("50000.00")
    assert env.fake._balances[DEP_A] == 5_000_000
    assert _txs(env, TransactionType.bank_transfer)[-1].status == TransactionStatus.failed


async def test_orphan_with_a_duty_that_was_never_sent_returns_the_fee(env, monkeypatch):
    """A crash after the duty's transaction and before its book row: nothing was
    sent for it, so it must not hold the fee refund back forever."""
    _prior_bank_transfers(env, 3)
    orig = AnchorMoneyService._debit_locked
    calls = {"n": 0}

    async def die_on_second(self, tx, purpose=BookPurpose.purchase):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("process died")
        return await orig(self, tx, purpose=purpose)

    monkeypatch.setattr(AnchorMoneyService, "_debit_locked", die_on_second)
    with pytest.raises(RuntimeError):
        await _send(env, "10000.00", fee="10.00")
    env.db.rollback()
    env.clock["now"] += timedelta(minutes=11)
    assert await AnchorBankTransferService(env.svc).sweep_orphans() == 1
    assert _txs(env, TransactionType.levy)[0].status == TransactionStatus.failed
    await _land_credits(env)
    assert _bal(env) == Decimal("50000.00")
    assert env.fake._balances[DEP_A] == 5_000_000


async def test_no_duty_taken_once_the_sweep_has_closed_the_transfer(env):
    """A request stalls between the fee and the duty for longer than the orphan
    window: the sweep cancels the transfer and returns the fee. The request must
    not then take a duty that nothing would ever give back."""
    _prior_bank_transfers(env, 3)
    orig = env.fake.create_counterparty

    async def stalls(bank_code, account_number, account_name):
        env.clock["now"] += timedelta(minutes=11)
        assert await AnchorBankTransferService(env.svc).sweep_orphans() == 1
        return await orig(bank_code, account_number, account_name)

    env.fake.create_counterparty = stalls
    res = await _send(env, "10000.00", fee="10.00")
    assert res.outcome is BankOutcome.failed
    assert _txs(env, TransactionType.levy) == []
    assert env.db.query(AnchorNipTransfer).count() == 0
    await _land_credits(env)
    assert _bal(env) == Decimal("50000.00")
    assert env.fake._balances[DEP_A] == 5_000_000


async def test_duty_mode_none_no_levy(env):
    _set(env, "anchor_nip_stamp_duty_mode", "none")
    res = await _send(env, "20000.00")
    assert res.quote.stamp_duty == Decimal("0.00")
    assert _txs(env, TransactionType.levy) == []
    assert _bal(env) == Decimal("30000.00")


async def test_precheck_requires_amount_fee_duty(env):
    _fund(env, "10049.00")  # amount 10,000 + duty 50 needs 10,050
    with pytest.raises(InsufficientBalance):
        await _send(env, "10000.00")
    assert env.fake._transfers == {}
    assert _txs(env, TransactionType.bank_transfer) == []
    _prior_bank_transfers(env, 3)
    _fund(env, "109.99")  # amount 100 + fee 10 needs 110
    with pytest.raises(InsufficientBalance):
        await _send(env, "100.00", fee="10.00")
    assert env.fake._transfers == {}


async def test_limit_shared_with_p2p(env):
    env.db.add(
        Transaction(
            user_id=env.a,
            reference=f"R{uuid4().hex[:20]}",
            type=TransactionType.p2p_sent,
            status=TransactionStatus.success,
            amount=Decimal("150000.00"),
            meta={},
        )
    )
    env.db.commit()
    with pytest.raises(LimitExceeded) as e:
        await _send(env, "60000.00")
    assert e.value.kind == "daily" and e.value.remaining == Decimal("50000.00")
    assert env.fake._transfers == {}


async def test_limit_counts_principal_only(env):
    _prior_bank_transfers(env, 3)
    await _send(env, "10000.00", fee="10.00")  # fee 10 and duty 50 ride along
    from app.services.outbound_limit_service import OutboundLimitService

    spent = OutboundLimitService(env.db).spent_today(env.a)
    assert spent == Decimal("300.00") + Decimal("10000.00")


async def test_per_transfer_limit_tier_2(env):
    with pytest.raises(LimitExceeded) as e:
        await _send(env, "100000.01")
    assert e.value.kind == "per_transaction"


async def test_min_100(env):
    with pytest.raises(AmountTooLow):
        await _send(env, "99.99")
    assert (await _send(env, "100.00")).outcome is BankOutcome.processing


async def test_amount_must_be_whole_kobo(env):
    with pytest.raises(ValueError):
        await _send(env, "100.001")


# ── the fee step ────────────────────────────────────────────────────────────


async def test_fee_book_debit_before_nip(env):
    _prior_bank_transfers(env, 3)
    await _send(env, "100.00", fee="10.00")
    kinds = [t.kind for t in env.fake._transfers.values()]
    assert kinds == ["BOOK", "NIP"]
    fee_row = env.db.query(AnchorBookTransfer).filter_by(purpose=BookPurpose.fee).one()
    assert fee_row.direction == BookDirection.debit and fee_row.status == BookStatus.completed
    assert fee_row.amount_kobo == 1_000
    reasons = list(env.fake.reasons.values())
    assert reasons[0].startswith("Timpbills fee ")  # a fee, not a purchase
    assert env.fake._balances[MASTER] == 100_000_000 + 1_000


async def test_fee_failure_sends_no_nip(env):
    _prior_bank_transfers(env, 3)
    env.fake.freeze(DEP_A)
    res = await _send(env, "100.00", fee="10.00")
    assert (res.outcome, res.code) == (BankOutcome.failed, "account_frozen")
    assert [t.kind for t in env.fake._transfers.values()] == ["BOOK"]
    assert _txs(env, TransactionType.bank_transfer)[-1].status == TransactionStatus.failed
    assert _txs(env, TransactionType.transfer_fee)[0].status == TransactionStatus.failed
    assert env.db.query(AnchorNipTransfer).count() == 0
    assert _bal(env) == Decimal("50000.00")


async def test_fee_unknown_fails_transfer_and_late_fee_refunded(env):
    _prior_bank_transfers(env, 3)
    orig_get = env.fake.get_transfer_by_reference
    orig_create = env.fake.create_book_transfer
    calls = {"n": 0}

    async def flaky(ref):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise AnchorUnavailable(503, "x")
        return await orig_get(ref)

    async def lands_then_errors(**k):
        await orig_create(**k)  # Anchor moved the fee, the answer is lost
        raise AnchorUnavailable(503, "x")

    env.fake.get_transfer_by_reference = flaky
    env.fake.create_book_transfer = lands_then_errors
    res = await _send(env, "100.00", fee="10.00")
    env.fake.get_transfer_by_reference = orig_get
    env.fake.create_book_transfer = orig_create
    assert (res.outcome, res.code) == (BankOutcome.failed, "payment_declined")
    assert _txs(env, TransactionType.bank_transfer)[-1].status == TransactionStatus.failed
    assert env.db.query(AnchorNipTransfer).count() == 0
    assert [t.kind for t in env.fake._transfers.values()] == ["BOOK"]  # no NIP
    fee_row = env.db.query(AnchorBookTransfer).filter_by(purpose=BookPurpose.fee).one()
    assert fee_row.status == BookStatus.sending
    assert env.fake._balances[DEP_A] == 5_000_000 - 1_000  # Anchor took the fee
    # the sweep must treat the fee like a purchase: lookup only, late refund
    fee_row_id = fee_row.id
    assert await env.svc.settle(fee_row_id) is SettleOutcome.too_young
    env.clock["now"] += timedelta(minutes=3)
    assert await env.svc.settle(fee_row_id) is SettleOutcome.late_completed
    assert len(env.fake._transfers) == 1  # never re-created
    assert _bal(env) == Decimal("49990.00")
    await _land_credits(env)
    assert _bal(env) == Decimal("50000.00")
    assert env.fake._balances[DEP_A] == 5_000_000


# ── counterparty and reason ─────────────────────────────────────────────────


async def test_counterparty_created_once_then_cached(env):
    made = []
    orig = env.fake.create_counterparty

    async def spy(bank_code, account_number, account_name):
        made.append(1)
        return await orig(bank_code, account_number, account_name)

    env.fake.create_counterparty = spy
    await _send(env, "100.00")
    await _send(env, "100.00")
    assert len(made) == 1
    rows = env.db.query(AnchorCounterparty).all()
    assert len(rows) == 1 and rows[0].account_number == ACCT_NO
    assert {r.counterparty_id for r in env.db.query(AnchorNipTransfer).all()} == {rows[0].id}


async def test_counterparty_failure_refunds_fee(env):
    _prior_bank_transfers(env, 3)

    async def boom(*a, **k):
        raise AnchorUnavailable(503, "x")

    env.fake.create_counterparty = boom
    res = await _send(env, "100.00", fee="10.00")
    assert (res.outcome, res.code) == (BankOutcome.failed, "payments_unavailable")
    assert _txs(env, TransactionType.bank_transfer)[-1].status == TransactionStatus.failed
    assert _txs(env, TransactionType.transfer_fee)[0].status == TransactionStatus.failed
    assert env.db.query(AnchorNipTransfer).count() == 0
    assert all(t.kind != "NIP" for t in env.fake._transfers.values())
    await _land_credits(env)
    assert _bal(env) == Decimal("50000.00")


async def test_reference_lowercase_and_reason_narration_or_fixed(env):
    await _send(env, "100.00", narration="  rent \n  now ")
    await _send(env, "100.00")
    refs = [t for t in env.fake._transfers.values() if t.kind == "NIP"]
    txs = _txs(env, TransactionType.bank_transfer)
    for t, tx in zip(refs, txs, strict=True):
        assert t.reference == f"{tx.reference.lower()}-n-a1"
        assert t.reference == t.reference.lower() and len(t.reference) < 64
    assert env.fake.reasons[refs[0].reference] == "rent now"
    assert env.fake.reasons[refs[1].reference] == "Timpbills transfer"
    assert txs[0].meta["narration"] == "rent now" and "narration" not in txs[1].meta


async def test_narration_too_long_rejected_before_anything(env):
    with pytest.raises(NarrationTooLong):
        await _send(env, "100.00", narration="a" * 101)
    assert _txs(env, TransactionType.bank_transfer) == []


async def test_hundred_char_narration_is_sent_whole(env):
    await _send(env, "100.00", narration="n" * 100)
    (reason,) = env.fake.reasons.values()
    assert reason == "n" * 100


# ── guards ──────────────────────────────────────────────────────────────────


async def test_sending_row_blocks_new_sends_and_purchases_pending_row_does_not(env):
    env.fake.fail_next_nip_create(503)
    assert (await _send(env, "100.00")).outcome is BankOutcome.pending  # row: sending
    with pytest.raises(PurchaseInFlight):
        await _send(env, "100.00")
    with pytest.raises(PurchaseInFlight):
        await env.svc.send_p2p(
            sender_id=env.a, recipient_id=env.b, amount=Decimal("100.00"),
            narration=None, idem_key=None,
        )
    tx = TransactionService(db=env.db).create(
        user_id=env.a, type=TransactionType.airtime, amount=Decimal("100.00")
    )
    with pytest.raises(PurchaseInFlight):
        await env.svc.debit_for_purchase(tx)
    # an accepted (pending) transfer blocks nothing
    env.db.query(AnchorNipTransfer).update({"status": NipStatus.pending})
    env.db.commit()
    assert (await _send(env, "100.00")).outcome is BankOutcome.processing
    p2p = await env.svc.send_p2p(
        sender_id=env.a, recipient_id=env.b, amount=Decimal("100.00"),
        narration=None, idem_key=None,
    )
    assert p2p.outcome.value == "completed"
    tx2 = TransactionService(db=env.db).create(
        user_id=env.a, type=TransactionType.airtime, amount=Decimal("100.00")
    )
    assert (await env.svc.debit_for_purchase(tx2)).outcome.value == "completed"


async def test_other_users_sending_row_does_not_block(env):
    env.fake.fail_next_nip_create(503)
    await _send(env, "100.00")
    res = await _send(env, "100.00", user=env.b)
    assert res.outcome is BankOutcome.processing


@pytest.mark.parametrize(
    ("reason", "code", "status"),
    [
        ("INSUFFICIENT_BALANCE", "insufficient_balance", 402),
        ("ACCOUNT_FROZEN", "account_frozen", 403),
        ("INVALID_ACCOUNT", CODE_BANK_ACCOUNT_NOT_FOUND, 404),
        ("BENEFICIARY_BANK_NOT_AVAILABLE", CODE_BANK_UNAVAILABLE, 422),
        ("BENEFICIARY_BANK_NOT_AVAILABLE ", CODE_BANK_UNAVAILABLE, 422),
        ("SYSTEM_UNAVAILABLE", CODE_BANK_UNAVAILABLE, 422),
        ("INSUFFICIENT_BALANCE_IN_MASTER_ACCOUNT", "payments_unavailable", 503),
        ("TRANSFER_LIMIT_EXCEEDED", "payment_declined", 422),
        ("ACCOUNT_NAME_MISMATCH", "payment_declined", 422),
        ("PROVIDER_ERROR", "payment_declined", 422),
        ("SOMETHING_NEW", "payment_declined", 422),
    ],
)
async def test_failure_reason_mapping_table(env, reason, code, status):
    env.fake.set_nip_outcome("FAILED", reason)
    res = await _send(env, "100.00")
    assert (res.outcome, res.code) == (BankOutcome.failed, code)
    assert bank_failed_error(code).status_code == status
    assert bank_failure_code(reason) == code
    assert _nip(env).status == NipStatus.failed
    assert _bal(env) == Decimal("50000.00") and env.db.query(Payment).count() == 0


async def test_master_short_for_fees_alerts(env, logs):
    env.fake.set_nip_outcome("FAILED", "INSUFFICIENT_BALANCE_IN_MASTER_ACCOUNT")
    await _send(env, "100.00")
    assert "anchor_master_short_for_fees" in logs.text


async def test_insufficient_balance_at_anchor_alerts_mirror_above(env, logs):
    env.fake.set_nip_outcome("FAILED", "INSUFFICIENT_BALANCE")
    await _send(env, "100.00")
    assert "anchor_mirror_above_available" in logs.text


async def test_kill_switches_including_bank_out_default_off(env, monkeypatch):
    def fresh():
        return AnchorMoneyService(env.db, env.fake, env.redis)

    async def go():
        return await fresh().send_bank_transfer(
            user_id=env.a, beneficiary=BEN, amount=Decimal("100.00"), narration=None,
            expected_fee=Decimal("0.00"), idem_key=None,
        )

    row = env.db.query(AppSetting).filter_by(key="anchor_bank_out_enabled").one()
    env.db.delete(row)  # absent means OFF
    env.db.commit()
    with pytest.raises(PaymentsUnavailable):
        await go()
    env.db.add(AppSetting(key="anchor_bank_out_enabled", value="false"))
    env.db.commit()
    with pytest.raises(PaymentsUnavailable):
        await go()
    env.db.query(AppSetting).filter_by(key="anchor_bank_out_enabled").update({"value": "true"})
    env.db.add(AppSetting(key="anchor_money_out_enabled", value="false"))
    env.db.commit()
    with pytest.raises(PaymentsUnavailable):
        await go()
    env.db.query(AppSetting).filter_by(key="anchor_money_out_enabled").update({"value": "true"})
    env.db.commit()
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", False)
    with pytest.raises(PaymentsUnavailable):
        await go()
    assert _txs(env, TransactionType.bank_transfer) == [] and env.fake._transfers == {}
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    assert (await go()).outcome is BankOutcome.processing


async def test_frozen_sender(env):
    env.db.query(AnchorAccount).filter_by(user_id=env.a).update(
        {"status": AnchorAccountStatus.frozen}
    )
    env.db.commit()
    with pytest.raises(AccountFrozen):
        await _send(env, "100.00")
    assert env.fake._transfers == {} and _txs(env, TransactionType.bank_transfer) == []


async def test_spend_locked_sender(env):
    env.db.query(Wallet).filter_by(user_id=env.a).update(
        {"spend_locked": True, "spend_locked_reason": SpendLockReason.over_cap}
    )
    env.db.commit()
    with pytest.raises(WalletSpendLocked):
        await _send(env, "100.00")
    assert env.fake._transfers == {} and _txs(env, TransactionType.bank_transfer) == []


async def test_own_providus_number_refused(env):
    own = BeneficiaryRef("000023", "5500000001", "ADA OBI", "PROVIDUS BANK")
    with pytest.raises(SelfTransfer):
        await _send(env, "100.00", ben=own)
    assert env.fake._transfers == {}


async def test_timpbills_account_never_goes_over_nip(env):
    other = BeneficiaryRef("000023", "5500000002", "BOLA ADE", "PROVIDUS BANK")
    with pytest.raises(BeneficiaryExpired):
        await _send(env, "100.00", ben=other)
    assert env.fake._transfers == {} and _txs(env, TransactionType.bank_transfer) == []
    real_providus = BeneficiaryRef("000023", "9999999999", "SOMEONE ELSE", "PROVIDUS BANK")
    assert (await _send(env, "100.00", ben=real_providus)).outcome is BankOutcome.processing


# ── logging ─────────────────────────────────────────────────────────────────


async def test_never_logs_account_number_name_narration(env, logs):
    secret = "SECRETNOTE-4411"
    _prior_bank_transfers(env, 3)
    await _send(env, "10000.00", narration=secret, fee="10.00")  # accepted
    env.fake.set_nip_outcome("FAILED", "PROVIDER_ERROR")
    await _send(env, "100.00", narration=secret, fee="10.00")  # declined
    env.fake.set_nip_outcome("FAILED", "INSUFFICIENT_BALANCE")
    await _send(env, "100.00", narration=secret, fee="10.00")
    env.fake.set_nip_outcome("PENDING")
    env.fake.fail_next_nip_create(503)
    await _send(env, "100.00", narration=secret, fee="10.00")  # unknown
    assert logs.text  # something was logged
    for needle in (secret, ACCT_NO, "ZZTESTNAME", "ZZSURNAME", DEP_A, "5500000001"):
        assert needle not in logs.text


# ── own bank code from settings: the NIP guard follows ANCHOR_OWN_BANK_CODE ──


async def test_guard_uses_the_configured_own_bank_code(env, monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_OWN_BANK_CODE", "000014")
    with pytest.raises(SelfTransfer):
        await _send(
            env, "100.00", ben=BeneficiaryRef("000014", "5500000001", "ADA OBI", "ACCESS BANK")
        )
    with pytest.raises(BeneficiaryExpired):
        await _send(
            env, "100.00", ben=BeneficiaryRef("000014", "5500000002", "BOLA ADE", "ACCESS BANK")
        )
    assert env.fake._transfers == {} and _txs(env, TransactionType.bank_transfer) == []


async def test_guard_honours_the_code_stored_on_our_rows(env, monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_OWN_BANK_CODE", "000014")
    env.db.query(AnchorAccount).filter(AnchorAccount.account_number == "5500000002").update(
        {"bank_code": "000023"}
    )
    env.db.commit()
    with pytest.raises(BeneficiaryExpired):
        await _send(
            env, "100.00", ben=BeneficiaryRef("000023", "5500000002", "BOLA ADE", "PROVIDUS BANK")
        )
    assert env.fake._transfers == {}


async def test_guard_lets_a_real_account_at_another_bank_through(env, monkeypatch):
    # Our bank is 000014; the same ten digits at Providus belong to someone else.
    monkeypatch.setattr(settings, "ANCHOR_OWN_BANK_CODE", "000014")
    ben = BeneficiaryRef("000023", "5500000002", "SOMEONE ELSE", "PROVIDUS BANK")
    assert (await _send(env, "100.00", ben=ben)).outcome is BankOutcome.processing


async def test_guard_refuses_an_unreachable_timpbills_account(env):
    # Frozen (or otherwise unreachable) is still ours: never a paid NIP send.
    env.db.query(AnchorAccount).filter(AnchorAccount.account_number == "5500000002").update(
        {"status": AnchorAccountStatus.frozen}
    )
    env.db.commit()
    ben = BeneficiaryRef("000023", "5500000002", "BOLA ADE", "PROVIDUS BANK")
    with pytest.raises(BeneficiaryExpired):
        await _send(env, "100.00", ben=ben)
    assert env.fake._transfers == {} and _txs(env, TransactionType.bank_transfer) == []


async def test_guard_setting_match_ignores_a_row_issued_at_another_bank(env, monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_OWN_BANK_CODE", "000023")
    env.db.query(AnchorAccount).filter(AnchorAccount.account_number == "5500000002").update(
        {"bank_code": "120001"}
    )
    env.db.commit()
    ben = BeneficiaryRef("000023", "5500000002", "PROVIDUS OWNER", "PROVIDUS BANK")
    assert (await _send(env, "100.00", ben=ben)).outcome is BankOutcome.processing


async def test_bank_transfer_writes_out_facts_with_hashed_beneficiary(env):
    """AML Task 6a: the beneficiary is keyed (hashed); fee and levy rows get facts too."""
    from app.db.models.transaction_fact import TransactionFact
    from app.services import transaction_facts_service as facts

    await _send(env, "100.00")
    tx = _txs(env, TransactionType.bank_transfer)[0]
    f = env.db.query(TransactionFact).filter_by(transaction_id=tx.id).one()
    assert f.direction == "out"
    assert f.counterparty_key == facts.bank_key(ACCT_NO)
    assert f.counterparty_name == ACCT_NAME
    assert ACCT_NO not in f.counterparty_key
    every = {t.id for t in env.db.query(Transaction).all()}
    have = {row.transaction_id for row in env.db.query(TransactionFact).all()}
    assert every <= have


# ── AML Task 6b: the transaction gate and wallet holds on bank transfers ────


def _comp(db):
    from app.core.security import hash_password
    from app.db.models.admin_user import AdminRole, AdminUser

    a = AdminUser(email="comp@example.com", password_hash=hash_password("pw"),
                  full_name="Comp", role=AdminRole.compliance)
    db.add(a)
    db.commit()
    return a


async def test_bank_send_refused_by_wallet_hold(env):
    from app.services.wallet_hold_service import WalletHoldService

    WalletHoldService.place(env.db, actor=_comp(env.db), user_id=env.a, amount="49950.00",
                            reason_code="transfer_recall", note="disputed")
    env.db.commit()
    with pytest.raises(InsufficientBalance):
        await _send(env, "100.00")
    assert env.db.query(AnchorNipTransfer).count() == 0
    assert _txs(env, TransactionType.bank_transfer) == []
    assert _bal(env) == Decimal("50000.00")


async def test_held_bank_send_keyed_by_hashed_account(env, monkeypatch):
    from app.db.models.transaction_hold import TransactionHold
    from app.services import transaction_facts_service as facts
    from app.services import transaction_gate as gate_mod
    from app.services.payment_hold_service import PaymentHoldService
    from app.services.transaction_gate import TransferUnderReview

    monkeypatch.setattr(gate_mod, "_alert", lambda *a, **k: None)
    monkeypatch.setattr(gate_mod, "_notify_user", lambda *a, **k: None)
    PaymentHoldService.place_review(env.db, actor=_comp(env.db), user_id=env.a, min_amount=None,
                                    reason_code="fraud_suspected", note=None)
    env.db.commit()
    with pytest.raises(TransferUnderReview):
        await _send(env, "100.00")
    hold = env.db.query(TransactionHold).one()
    assert hold.rail == "bank"
    assert hold.counterparty_key == facts.bank_key(BEN.account_number)
    assert BEN.account_number not in (hold.counterparty_key or "")
    assert _txs(env, TransactionType.bank_transfer) == []
    assert _bal(env) == Decimal("50000.00")

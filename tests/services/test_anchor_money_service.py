"""AnchorMoneyService: synchronous debits, staged credits, settle."""

import logging
import re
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
    TransactionStatus,
    TransactionType,
    WalletProvider,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.app_setting import AppSetting
from app.db.models.payment import Payment
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.models.wallet_credit_key import WalletCreditKey
from app.integrations.anchor.fake import FakeAnchorClient
from app.integrations.anchor.schemas import TransferResult
from app.services.anchor_master import MASTER_CACHE_KEY, get_master_account_id
from app.services.anchor_money_service import (
    AnchorMoneyService,
    DebitOutcome,
    PaymentsUnavailable,
    PurchaseInFlight,
    SettleOutcome,
    book_reference,
    credit_backoff,
)
from app.services.transaction_service import TransactionService
from app.services.wallet_service import WalletSpendLocked

DEP = "dep-acct-0001"
MASTER = "master-acct-0001"


class _Logs:
    def __init__(self):
        self.text = ""

    def clear(self):
        self.text = ""

    def at_level(self, _level):
        import contextlib

        return contextlib.nullcontext()


@pytest.fixture
def caplog():
    from loguru import logger as log

    cap = _Logs()
    hid = log.add(lambda m: setattr(cap, "text", cap.text + str(m)), level="ERROR")
    yield cap
    log.remove(hid)


@pytest.fixture(autouse=True)
def _enabled(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    from app.workers.tasks import anchor_tasks

    sent: list[str] = []
    monkeypatch.setattr(
        anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: sent.append(rid)
    )
    return sent


@pytest.fixture
def enqueued(_enabled):
    return _enabled


@pytest.fixture
def env(db_session, fake_redis):
    db = db_session
    user = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Ada Obi",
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
            balance=Decimal("5000.00"),
            balance_cap=Decimal("300000.00"),
            provider=WalletProvider.anchor,
        )
    )
    db.commit()
    fake = FakeAnchorClient()
    fake.add_org_account(MASTER, "MASTER")
    fake.set_balance(DEP, 500_000)
    fake.set_balance(MASTER, 10_000_000)
    clock = {"now": datetime.now(UTC)}
    svc = AnchorMoneyService(db, fake, fake_redis, now=lambda: clock["now"])
    return SimpleNamespace(db=db, fake=fake, redis=fake_redis, svc=svc, user=user, clock=clock)


def _tx(env, amount="1000.00", status=TransactionStatus.pending, type_=TransactionType.airtime):
    tx = TransactionService(db=env.db).create(
        user_id=env.user.id, type=type_, amount=Decimal(amount)
    )
    if status is not TransactionStatus.pending:
        TransactionService(db=env.db).transition(tx, to_status=status, reason="t")
    return tx


def _mirror(env):
    env.db.expire_all()
    return env.db.query(Wallet).filter_by(user_id=env.user.id).one().balance


def _row(env, tx=None):
    env.db.expire_all()
    q = env.db.query(AnchorBookTransfer)
    if tx is not None:
        q = q.filter_by(transaction_id=tx.id)
    return q.one()


def _refund_tx(env, amount="1000.00"):
    original = _tx(env, amount, status=TransactionStatus.failed)
    refund, _ = TransactionService(db=env.db).create_refund(
        original_tx=original,
        amount=Decimal(amount),
        reason="t",
        status=TransactionStatus.processing,
    )
    return original, refund


# ── helpers ─────────────────────────────────────────────────────────────────


def test_base_references_are_lowercase_anchor_safe():
    for ref in ("202612041530TMPfb14b1ABCDEFGHJKMN", "202612041530TMPRfb14b10D50G291W0"):
        for d in BookDirection:
            out = book_reference(ref, d)
            assert re.fullmatch(r"[a-z0-9_-]+", out)
            assert len(out) + 4 < 64


def test_credit_backoff_schedule():
    got = [int(credit_backoff(n).total_seconds()) for n in range(1, 8)]
    assert got == [30, 60, 120, 300, 900, 900, 900]


def test_fake_rejects_uppercase_reference(env):
    import asyncio

    from app.integrations.anchor.errors import AnchorError

    with pytest.raises(AnchorError):
        asyncio.run(
            env.fake.create_book_transfer(
                source_account_id=DEP,
                destination_account_id=MASTER,
                amount_kobo=100,
                reference="ABC-a1",
                reason="x",
            )
        )


# ── switches ────────────────────────────────────────────────────────────────


def test_kill_switch_raises_payments_unavailable(env):
    env.svc.guard_enabled(env.user)
    env.db.add(AppSetting(key="anchor_money_out_enabled", value="false"))
    env.db.commit()
    with pytest.raises(PaymentsUnavailable):
        AnchorMoneyService(env.db, env.fake, env.redis).guard_enabled(env.user)


def test_anchor_disabled_raises(env, monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", False)
    with pytest.raises(PaymentsUnavailable):
        env.svc.guard_enabled(env.user)


def test_uses_anchor(env):
    assert env.svc.uses_anchor(env.user.id) is True
    env.db.query(Wallet).update({"provider": WalletProvider.paystack})
    env.db.commit()
    assert env.svc.uses_anchor(env.user.id) is False


async def test_master_id_cached_and_unique(env):
    assert await get_master_account_id(env.fake, env.redis) == MASTER
    env.fake._org_accounts.clear()  # cached: no second lookup
    assert await get_master_account_id(env.fake, env.redis) == MASTER
    await env.redis.delete(MASTER_CACHE_KEY)
    with pytest.raises(PaymentsUnavailable):  # none
        await get_master_account_id(env.fake, env.redis)
    env.fake.add_org_account("m1", "MASTER")
    env.fake.add_org_account("m2", "MASTER")
    with pytest.raises(PaymentsUnavailable):  # two
        await get_master_account_id(env.fake, env.redis)


# ── debit ───────────────────────────────────────────────────────────────────


async def test_debit_completed_mirrors_once_and_marks_processing(env):
    tx = _tx(env)
    res = await env.svc.debit_for_purchase(tx)
    assert res.outcome is DebitOutcome.completed
    assert _mirror(env) == Decimal("4000.00")
    env.db.refresh(tx)
    assert tx.status == TransactionStatus.processing
    assert tx.meta["paid_from"] == "anchor"
    row = _row(env, tx)
    assert row.status == BookStatus.completed and row.amount_kobo == 100_000
    assert row.base_reference == tx.reference.lower() + "-d"
    pay = env.db.query(Payment).filter_by(transaction_id=tx.id).one()
    assert pay.provider_reference == f"anchor_bk:{row.anchor_transfer_id}"
    assert env.fake._balances[DEP] == 400_000 and env.fake._balances[MASTER] == 10_100_000
    # lock released
    assert await env.redis.get(f"anchor:money:{env.user.id}") is None


async def test_debit_insufficient_mirror_no_anchor_call(env):
    tx = _tx(env, "9000.00")
    res = await env.svc.debit_for_purchase(tx)
    assert (res.outcome, res.code) == (DebitOutcome.failed, "insufficient_balance")
    env.db.refresh(tx)
    assert tx.status == TransactionStatus.failed
    assert env.fake._transfers == {}
    assert env.db.query(AnchorBookTransfer).count() == 0


async def test_debit_anchor_insufficient_but_mirror_enough_logs_error_and_422_code(env, caplog):
    env.fake.set_balance(DEP, 10_000)  # Anchor holds less than the mirror says
    tx = _tx(env)
    with caplog.at_level(logging.ERROR):
        res = await env.svc.debit_for_purchase(tx)
    assert (res.outcome, res.code) == (DebitOutcome.failed, "insufficient_balance")
    assert "anchor_mirror_above_available" in caplog.text
    assert _mirror(env) == Decimal("5000.00")
    assert _row(env, tx).status == BookStatus.failed
    env.db.refresh(tx)
    assert tx.status == TransactionStatus.failed


async def test_debit_frozen_account_code(env):
    env.fake.freeze(DEP)
    tx = _tx(env)
    res = await env.svc.debit_for_purchase(tx)
    assert (res.outcome, res.code) == (DebitOutcome.failed, "account_frozen")
    assert _mirror(env) == Decimal("5000.00")


async def test_debit_unknown_reason_is_payment_declined(env, monkeypatch):
    async def fake_send(*a, **k):
        return TransferResult(
            id="t1",
            reference="x-a1",
            status="FAILED",
            amount_kobo=100_000,
            failure_reason="SOME_NEW_LIMIT",
            kind="BOOK",
            attempt=1,
        )

    monkeypatch.setattr("app.services.anchor_money_service.send_book_transfer_safely", fake_send)
    res = await env.svc.debit_for_purchase(_tx(env))
    assert (res.outcome, res.code) == (DebitOutcome.failed, "payment_declined")


async def test_debit_unknown_leaves_pending_no_mirror_change(env):
    env.fake.fail_next(503, after_record=False)  # pre-create lookup fails: nothing sent
    # force a SendUnknown: create fails and the follow-up lookup fails too
    calls = {"n": 0}
    orig = env.fake.get_transfer_by_reference

    async def flaky(ref):
        calls["n"] += 1
        if calls["n"] >= 2:
            from app.integrations.anchor.errors import AnchorUnavailable

            raise AnchorUnavailable(503, "x")
        return await orig(ref)

    env.fake._fail_next = None
    env.fake.get_transfer_by_reference = flaky

    async def boom(**k):
        from app.integrations.anchor.errors import AnchorUnavailable

        raise AnchorUnavailable(503, "x")

    env.fake.create_book_transfer = boom
    tx = _tx(env)
    res = await env.svc.debit_for_purchase(tx)
    assert res.outcome is DebitOutcome.unknown
    env.db.refresh(tx)
    assert tx.status == TransactionStatus.pending
    assert _row(env, tx).status == BookStatus.sending
    assert _mirror(env) == Decimal("5000.00")


async def test_debit_never_sent_is_failed_503_code(env):
    await get_master_account_id(env.fake, env.redis)  # prime the cache
    env.fake.fail_next(503)  # the pre-create lookup fails: nothing was sent
    tx = _tx(env)
    res = await env.svc.debit_for_purchase(tx)
    assert (res.outcome, res.code) == (DebitOutcome.failed, "payments_unavailable")
    env.db.refresh(tx)
    assert tx.status == TransactionStatus.failed
    assert _row(env, tx).status == BookStatus.failed
    assert _mirror(env) == Decimal("5000.00")


async def test_debit_lock_busy_tx_in_flight(env):
    await env.redis.set(f"anchor:money:{env.user.id}", "other", ex=90)
    tx = _tx(env)
    with pytest.raises(PurchaseInFlight):
        await env.svc.debit_for_purchase(tx)
    assert env.fake._transfers == {}
    assert await env.redis.get(f"anchor:money:{env.user.id}") == "other"
    env.db.refresh(tx)
    assert tx.status == TransactionStatus.failed


async def test_debit_spend_locked_raises_and_fails_tx(env):
    env.db.query(Wallet).update({"spend_locked": True})
    env.db.commit()
    tx = _tx(env)
    with pytest.raises(WalletSpendLocked):
        await env.svc.debit_for_purchase(tx)
    assert env.fake._transfers == {}


async def test_debit_kill_switch_returns_unavailable(env, monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", False)
    tx = _tx(env)
    res = await env.svc.debit_for_purchase(tx)
    assert (res.outcome, res.code) == (DebitOutcome.failed, "payments_unavailable")


# ── staging ─────────────────────────────────────────────────────────────────


def test_stage_credit_does_not_commit_and_enqueues_after_commit_only(env, enqueued):
    _orig, refund = _refund_tx(env)
    row = env.svc.stage_credit(
        user_id=env.user.id, tx=refund, purpose=BookPurpose.refund, amount=Decimal("1000.00")
    )
    assert row.status == BookStatus.queued
    assert row.base_reference == refund.reference.lower() + "-c"
    assert enqueued == []
    env.db.commit()
    assert enqueued == [str(row.id)]
    env.db.commit()
    assert enqueued == [str(row.id)]  # cleared, not re-sent


def test_stage_credit_idempotent_per_tx(env):
    _orig, refund = _refund_tx(env)
    a = env.svc.stage_credit(
        user_id=env.user.id, tx=refund, purpose=BookPurpose.refund, amount=Decimal("1000.00")
    )
    b = env.svc.stage_credit(
        user_id=env.user.id, tx=refund, purpose=BookPurpose.refund, amount=Decimal("1000.00")
    )
    assert a.id == b.id


def test_rollback_does_not_enqueue(env, enqueued):
    _orig, refund = _refund_tx(env)
    env.db.commit()
    env.svc.stage_credit(
        user_id=env.user.id, tx=refund, purpose=BookPurpose.refund, amount=Decimal("1000.00")
    )
    env.db.rollback()
    env.db.commit()
    assert enqueued == []


# ── settle: credits ─────────────────────────────────────────────────────────


def _staged_credit(env, amount="1000.00", purpose=BookPurpose.refund):
    original, refund = _refund_tx(env, amount)
    row = env.svc.stage_credit(
        user_id=env.user.id, tx=refund, purpose=purpose, amount=Decimal(amount)
    )
    env.db.commit()
    return original, refund, row.id


async def test_settle_credit_completed_once(env):
    _o, refund, rid = _staged_credit(env)
    assert await env.svc.settle(rid) is SettleOutcome.completed
    assert await env.svc.settle(rid) is SettleOutcome.already_applied
    assert _mirror(env) == Decimal("6000.00")
    env.db.refresh(refund)
    assert refund.status == TransactionStatus.success
    row = _row(env)
    assert row.status == BookStatus.completed
    assert (
        env.db.query(WalletCreditKey).filter_by(key=f"anchor_bk:{row.anchor_transfer_id}").count()
        == 1
    )
    assert env.db.query(Payment).filter_by(transaction_id=refund.id).count() == 1
    assert env.fake._balances[DEP] == 600_000


async def test_settle_credit_failed_reschedules_with_next_attempt_reference(env):
    env.fake.set_balance(MASTER, 0)  # Master short: INSUFFICIENT_BALANCE
    _o, refund, rid = _staged_credit(env)
    assert await env.svc.settle(rid) is SettleOutcome.rescheduled
    row = _row(env)
    assert row.status == BookStatus.queued and row.last_attempt == 1
    assert row.failure_reason == "INSUFFICIENT_BALANCE"
    assert _aware(row.next_attempt_at) - env.clock["now"] == timedelta(seconds=30)
    assert _mirror(env) == Decimal("5000.00")
    # not due yet
    assert await env.svc.settle(rid) is SettleOutcome.not_due
    # Master funded; retry once due uses -a2
    env.fake.set_balance(MASTER, 10_000_000)
    env.clock["now"] += timedelta(seconds=31)
    assert await env.svc.settle(rid) is SettleOutcome.completed
    base = refund.reference.lower() + "-c"
    assert set(env.fake._transfers) == {f"{base}-a1", f"{base}-a2"}
    assert _row(env).last_attempt == 2
    assert _mirror(env) == Decimal("6000.00")


def _aware(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


async def test_settle_credit_stuck_alerts_on_5th_then_hourly(env, caplog):
    env.fake.set_balance(MASTER, 0)
    _o, _r, rid = _staged_credit(env)
    alerts = []
    for _ in range(7):
        env.clock["now"] += timedelta(minutes=16)
        caplog.clear()
        with caplog.at_level(logging.ERROR):
            assert await env.svc.settle(rid) is SettleOutcome.rescheduled
        alerts.append("anchor_book_credit_stuck" in caplog.text)
    # failures 1-4 silent, 5th alerts, 6th and 7th (16 min later) suppressed
    assert alerts == [False, False, False, False, True, False, False]
    env.clock["now"] += timedelta(hours=1)
    with caplog.at_level(logging.ERROR):
        await env.svc.settle(rid)
    assert "anchor_book_credit_stuck" in caplog.text


async def test_settle_credit_over_cap_locks(env):
    env.db.query(Wallet).update({"balance": Decimal("299500.00")})
    env.db.commit()
    _o, _r, rid = _staged_credit(env, "1000.00")
    await env.svc.settle(rid)
    env.db.expire_all()
    w = env.db.query(Wallet).one()
    assert w.balance == Decimal("300500.00") and w.spend_locked is True


async def test_settle_anchor_completed_we_timed_out_credits_once(env):
    _o, refund, rid = _staged_credit(env)
    env.fake.fail_next(503, after_record=True)
    assert await env.svc.settle(rid) is SettleOutcome.completed  # create timed out, lookup found it
    assert _mirror(env) == Decimal("6000.00")
    assert env.fake._balances[DEP] == 600_000


async def test_settle_credit_unreachable_leaves_sending_with_backoff(env):
    _o, _r, rid = _staged_credit(env)
    env.fake.fail_next(503)
    assert await env.svc.settle(rid) is SettleOutcome.pending
    row = _row(env)
    assert row.status == BookStatus.sending and row.next_attempt_at is not None
    assert _mirror(env) == Decimal("5000.00")


async def test_settle_missing_row_not_found(env):
    assert await env.svc.settle(uuid4()) is SettleOutcome.not_found


async def test_settle_reward_calls_hook(env, monkeypatch):
    called = []
    monkeypatch.setattr(
        "app.services.anchor_money_service.notify_reward_credited",
        lambda **k: called.append(k),
    )
    original = _tx(env, "500.00", type_=TransactionType.reward)
    TransactionService(db=env.db).transition(
        original, to_status=TransactionStatus.processing, reason="t"
    )
    row = env.svc.stage_credit(
        user_id=env.user.id, tx=original, purpose=BookPurpose.reward, amount=Decimal("500.00")
    )
    env.db.commit()
    assert await env.svc.settle(row.id) is SettleOutcome.completed
    assert len(called) == 1 and called[0]["amount"] == Decimal("500.00")


# ── settle: purchase debits found by the sweep ──────────────────────────────


def _sending_debit(env, *, age_minutes=5, send=False):
    tx = _tx(env)
    row = AnchorBookTransfer(
        user_id=env.user.id,
        transaction_id=tx.id,
        direction=BookDirection.debit,
        purpose=BookPurpose.purchase,
        status=BookStatus.sending,
        amount_kobo=100_000,
        base_reference=book_reference(tx.reference, BookDirection.debit),
        last_attempt=1,
    )
    env.db.add(row)
    env.db.commit()
    row.created_at = datetime.now(UTC) - timedelta(minutes=age_minutes)
    env.db.commit()
    env.clock["now"] = datetime.now(UTC)
    return tx, row.id


async def test_settle_late_debit_refunds(env):
    tx, rid = _sending_debit(env)
    await env.fake.create_book_transfer(
        source_account_id=DEP,
        destination_account_id=MASTER,
        amount_kobo=100_000,
        reference=f"{tx.reference.lower()}-d-a1",
        reason="x",
    )
    assert await env.svc.settle(rid) is SettleOutcome.late_completed
    assert _mirror(env) == Decimal("4000.00")
    env.db.refresh(tx)
    assert tx.status == TransactionStatus.failed
    events = TransactionService(db=env.db).events_for(tx)
    assert events[-1].reason == "anchor_debit_late"
    assert _row(env, tx).status == BookStatus.late_completed
    refund_rows = env.db.query(AnchorBookTransfer).filter_by(direction=BookDirection.credit).all()
    assert len(refund_rows) == 1 and refund_rows[0].amount_kobo == 100_000
    refund = env.db.get(Transaction, refund_rows[0].transaction_id)
    assert refund.status == TransactionStatus.processing and refund.type == TransactionType.refund
    # the refund then lands through the same settle path
    assert await env.svc.settle(refund_rows[0].id) is SettleOutcome.completed
    assert _mirror(env) == Decimal("5000.00")
    assert await env.svc.settle(rid) is SettleOutcome.already_applied


async def test_settle_absent_debit_after_2_min_fails_without_refund(env):
    tx, rid = _sending_debit(env)
    assert await env.svc.settle(rid) is SettleOutcome.failed
    env.db.refresh(tx)
    assert tx.status == TransactionStatus.failed
    assert _row(env, tx).status == BookStatus.failed
    assert _mirror(env) == Decimal("5000.00")
    assert env.db.query(AnchorBookTransfer).filter_by(direction=BookDirection.credit).count() == 0
    assert env.fake._transfers == {}  # looked up, never created


async def test_settle_failed_debit_after_2_min_fails_without_refund(env):
    env.fake.set_balance(DEP, 0)
    tx, rid = _sending_debit(env)
    await env.fake.create_book_transfer(
        source_account_id=DEP,
        destination_account_id=MASTER,
        amount_kobo=100_000,
        reference=f"{tx.reference.lower()}-d-a1",
        reason="x",
    )
    assert await env.svc.settle(rid) is SettleOutcome.failed
    assert _mirror(env) == Decimal("5000.00")
    assert env.db.query(AnchorBookTransfer).filter_by(direction=BookDirection.credit).count() == 0


async def test_settle_young_debit_is_left_to_the_request(env):
    tx, rid = _sending_debit(env, age_minutes=0)
    assert await env.svc.settle(rid) is SettleOutcome.too_young
    assert _row(env, tx).status == BookStatus.sending


# ── external credit ─────────────────────────────────────────────────────────


async def _master_to_user(env, kobo=50_000, ref="dashboard-1"):
    return await env.fake.create_book_transfer(
        source_account_id=MASTER,
        destination_account_id=DEP,
        amount_kobo=kobo,
        reference=ref,
        reason="x",
    )


async def test_external_credit_requires_master_source(env):
    env.fake.set_balance("other", 1_000_000)
    t = await env.fake.create_book_transfer(
        source_account_id="other",
        destination_account_id=DEP,
        amount_kobo=50_000,
        reference="u2u-1",
        reason="x",
    )
    assert await env.svc.apply_external_credit(t) is SettleOutcome.not_master_source
    assert _mirror(env) == Decimal("5000.00")
    assert env.db.query(Transaction).count() == 0


async def test_external_credit_applies_once(env):
    t = await _master_to_user(env)
    assert await env.svc.apply_external_credit(t) is SettleOutcome.completed
    assert await env.svc.apply_external_credit(t) is SettleOutcome.already_applied
    assert _mirror(env) == Decimal("5500.00")
    tx = env.db.query(Transaction).one()
    assert tx.type == TransactionType.wallet_funding and tx.status == TransactionStatus.success
    assert tx.meta["funding_channel"] == "anchor_book"
    assert tx.meta["anchor_transfer_id"] == t.id


async def test_external_credit_unknown_destination(env):
    env.fake.set_balance(MASTER, 10_000_000)
    t = await env.fake.create_book_transfer(
        source_account_id=MASTER,
        destination_account_id="nobody",
        amount_kobo=100,
        reference="x-1",
        reason="x",
    )
    assert await env.svc.apply_external_credit(t) is SettleOutcome.unknown_account


async def test_external_credit_and_settle_share_key(env):
    _o, refund, rid = _staged_credit(env)
    assert await env.svc.settle(rid) is SettleOutcome.completed
    row = _row(env)
    t = await env.fake.get_transfer(row.anchor_transfer_id)
    # the webhook path sees the same transfer: it must not credit again
    assert await env.svc.apply_external_credit(t) is SettleOutcome.already_applied
    assert _mirror(env) == Decimal("6000.00")

    # reverse order: external first, then the outbox row settles
    _o2, refund2, rid2 = _staged_credit(env, "300.00")
    r2 = env.db.get(AnchorBookTransfer, rid2)
    t2 = await env.fake.create_book_transfer(
        source_account_id=MASTER,
        destination_account_id=DEP,
        amount_kobo=30_000,
        reference=f"{r2.base_reference}-a1",
        reason="x",
    )
    assert await env.svc.apply_external_credit(t2) is SettleOutcome.matched_outbox
    assert await env.svc.settle(rid2) is SettleOutcome.completed
    assert _mirror(env) == Decimal("6300.00")
    # and a forced key collision: another writer already holds the key
    env.db.add(WalletCreditKey(key="anchor_bk:zzz", user_id=env.user.id, amount=Decimal("1")))
    env.db.commit()
    t3 = TransferResult(
        id="zzz",
        reference="r-a1",
        status="COMPLETED",
        amount_kobo=100,
        kind="BOOK",
        source_account_id=MASTER,
        destination_account_id=DEP,
    )
    assert await env.svc.apply_external_credit(t3) is SettleOutcome.already_applied


# ── fix round 1 ─────────────────────────────────────────────────────────────


def _pending_transfer(env, ref, kobo, src, dst):
    env.fake._seq += 1
    t = TransferResult(
        id=f"fake-p{env.fake._seq}",
        reference=ref,
        status="PENDING",
        amount_kobo=kobo,
        kind="BOOK",
        source_account_id=src,
        destination_account_id=dst,
    )
    env.fake._transfers[ref] = t
    env.fake._transfers_by_id[t.id] = t
    return t


async def test_failed_then_pending_never_opens_a_new_attempt(env):
    env.fake.set_balance(MASTER, 0)
    _o, refund, rid = _staged_credit(env)
    assert await env.svc.settle(rid) is SettleOutcome.rescheduled  # a1 FAILED
    base = refund.reference.lower() + "-c"
    t2 = _pending_transfer(env, f"{base}-a2", 100_000, MASTER, DEP)  # a2 is live
    for _ in range(3):
        env.clock["now"] += timedelta(minutes=1)
        assert await env.svc.settle(rid) is SettleOutcome.pending
    assert set(env.fake._transfers) == {f"{base}-a1", f"{base}-a2"}
    row = _row(env)
    assert row.last_attempt == 2 and row.failure_reason is None
    # a2 lands: the row completes once
    done = t2.model_copy(update={"status": "COMPLETED"})
    env.fake._transfers[t2.reference] = done
    env.fake._transfers_by_id[t2.id] = done
    env.clock["now"] += timedelta(minutes=1)
    assert await env.svc.settle(rid) is SettleOutcome.completed
    assert _mirror(env) == Decimal("6000.00")
    assert set(env.fake._transfers) == {f"{base}-a1", f"{base}-a2"}


async def test_sync_completion_after_sweep_gave_up_books_late_and_refunds(env):
    tx, rid = _sending_debit(env)
    assert await env.svc.settle(rid) is SettleOutcome.failed  # sweep: absent
    t = await env.fake.create_book_transfer(
        source_account_id=DEP,
        destination_account_id=MASTER,
        amount_kobo=100_000,
        reference=f"{tx.reference.lower()}-d-a1",
        reason="x",
    )
    out = env.svc._complete_purchase_debit(rid, tx.id, t.model_copy(update={"attempt": 1}))
    assert out is SettleOutcome.late_completed
    assert _mirror(env) == Decimal("4000.00")
    env.db.refresh(tx)
    assert tx.status == TransactionStatus.failed
    assert _row(env, tx).status == BookStatus.late_completed
    credits = env.db.query(AnchorBookTransfer).filter_by(direction=BookDirection.credit).all()
    assert len(credits) == 1 and credits[0].amount_kobo == 100_000


async def test_sync_debit_master_lookup_holds_no_db_transaction(env, monkeypatch):
    seen = {}
    real = get_master_account_id

    async def spy(client, redis):
        seen["in_tx"] = env.db.in_transaction()
        return await real(client, redis)

    monkeypatch.setattr("app.services.anchor_money_service.get_master_account_id", spy)
    res = await env.svc.debit_for_purchase(_tx(env))
    assert res.outcome is DebitOutcome.completed
    assert seen["in_tx"] is False


def test_lock_ttl_covers_worst_case_send():
    from app.services.anchor_money_service import LOCK_TTL_SECONDS

    assert LOCK_TTL_SECONDS >= 180


async def test_deferrals_alert_on_5th_then_hourly(env, caplog):
    _o, _r, rid = _staged_credit(env)
    alerts = []
    for _ in range(7):
        env.clock["now"] += timedelta(minutes=2)
        env.fake.fail_next(503)
        caplog.clear()
        assert await env.svc.settle(rid) is SettleOutcome.pending
        alerts.append("anchor_book_credit_stuck" in caplog.text)
    assert alerts == [False, False, False, False, True, False, False]
    env.clock["now"] += timedelta(hours=1)
    env.fake.fail_next(503)
    await env.svc.settle(rid)
    assert "anchor_book_credit_stuck" in caplog.text
    # a recovered Anchor still completes the credit once
    env.clock["now"] += timedelta(minutes=2)
    assert await env.svc.settle(rid) is SettleOutcome.completed
    assert _mirror(env) == Decimal("6000.00")


async def test_mirror_short_deferral_alerts_instead_of_looping_silently(env, caplog):
    tx, rid = _sending_debit(env)
    await env.fake.create_book_transfer(
        source_account_id=DEP,
        destination_account_id=MASTER,
        amount_kobo=100_000,
        reference=f"{tx.reference.lower()}-d-a1",
        reason="x",
    )
    env.db.query(Wallet).update({"balance": Decimal("10.00")})
    env.db.commit()
    seen = False
    for i in range(5):
        env.clock["now"] += timedelta(minutes=2)
        caplog.clear()
        assert await env.svc.settle(rid) is SettleOutcome.pending
        seen = "anchor_book_debit_stuck" in caplog.text
        assert seen == (i == 4)


async def test_late_debit_with_key_already_applied_finishes_once(env):
    tx, rid = _sending_debit(env)
    t = await env.fake.create_book_transfer(
        source_account_id=DEP,
        destination_account_id=MASTER,
        amount_kobo=100_000,
        reference=f"{tx.reference.lower()}-d-a1",
        reason="x",
    )
    env.db.add(
        WalletCreditKey(key=f"anchor_bk:{t.id}", user_id=env.user.id, amount=Decimal("1000"))
    )
    env.db.commit()
    assert await env.svc.settle(rid) is SettleOutcome.late_completed
    assert _mirror(env) == Decimal("5000.00")  # no second mirror debit
    assert env.db.query(AnchorBookTransfer).filter_by(direction=BookDirection.credit).count() == 1
    assert await env.svc.settle(rid) is SettleOutcome.already_applied


async def test_clawback_with_key_already_applied_completes_row(env):
    tx = _tx(env, "300.00", type_=TransactionType.reward_clawback)
    row = env.svc.stage_debit(
        user_id=env.user.id, tx=tx, purpose=BookPurpose.clawback, amount=Decimal("300.00")
    )
    env.db.commit()
    rid = row.id
    base = tx.reference.lower() + "-d"
    # Anchor already moved it and the mirror key exists, row still queued
    t = await env.fake.create_book_transfer(
        source_account_id=DEP,
        destination_account_id=MASTER,
        amount_kobo=30_000,
        reference=f"{base}-a1",
        reason="x",
    )
    env.db.add(WalletCreditKey(key=f"anchor_bk:{t.id}", user_id=env.user.id, amount=Decimal("300")))
    env.db.commit()
    assert await env.svc.settle(rid) is SettleOutcome.completed
    assert _mirror(env) == Decimal("5000.00")
    assert _row(env).status == BookStatus.completed


async def test_clawback_completed_debits_mirror_once(env):
    tx = _tx(env, "300.00", type_=TransactionType.reward_clawback)
    row = env.svc.stage_debit(
        user_id=env.user.id, tx=tx, purpose=BookPurpose.clawback, amount=Decimal("300.00")
    )
    env.db.commit()
    assert await env.svc.settle(row.id) is SettleOutcome.completed
    assert await env.svc.settle(row.id) is SettleOutcome.already_applied
    assert _mirror(env) == Decimal("4700.00")


async def test_raw_integrity_error_in_finish_becomes_deferral_not_500(env, monkeypatch):
    from sqlalchemy.exc import IntegrityError

    tx, rid = _sending_debit(env)
    await env.fake.create_book_transfer(
        source_account_id=DEP,
        destination_account_id=MASTER,
        amount_kobo=100_000,
        reference=f"{tx.reference.lower()}-d-a1",
        reason="x",
    )

    def boom(*a, **k):
        raise IntegrityError("x", {}, Exception("dup payments.provider_reference"))

    monkeypatch.setattr(env.svc._wallet, "debit", boom)
    assert await env.svc.settle(rid) is SettleOutcome.pending
    assert _mirror(env) == Decimal("5000.00")


async def test_late_debit_with_existing_success_refund_stages_no_second_credit(env):
    tx, rid = _sending_debit(env)
    TransactionService(db=env.db).transition(tx, to_status=TransactionStatus.failed, reason="t")
    TransactionService(db=env.db).create_refund(
        original_tx=tx, amount=Decimal("1000.00"), reason="legacy"
    )
    env.db.commit()
    await env.fake.create_book_transfer(
        source_account_id=DEP,
        destination_account_id=MASTER,
        amount_kobo=100_000,
        reference=f"{tx.reference.lower()}-d-a1",
        reason="x",
    )
    assert await env.svc.settle(rid) is SettleOutcome.late_completed
    assert env.db.query(AnchorBookTransfer).filter_by(direction=BookDirection.credit).count() == 0


async def test_raced_sync_debit_reports_unknown_and_stages_one_refund(env):
    tx = _tx(env)
    # sync path committed its row, then the sweep gave up on it
    row = AnchorBookTransfer(
        user_id=env.user.id,
        transaction_id=tx.id,
        direction=BookDirection.debit,
        purpose=BookPurpose.purchase,
        status=BookStatus.sending,
        amount_kobo=100_000,
        base_reference=book_reference(tx.reference, BookDirection.debit),
        last_attempt=1,
    )
    env.db.add(row)
    env.db.commit()
    row.created_at = datetime.now(UTC) - timedelta(minutes=5)
    env.db.commit()
    env.clock["now"] = datetime.now(UTC)
    assert await env.svc.settle(row.id) is SettleOutcome.failed

    async def late_send(*a, **k):
        t = await env.fake.create_book_transfer(
            source_account_id=DEP,
            destination_account_id=MASTER,
            amount_kobo=100_000,
            reference=f"{tx.reference.lower()}-d-a1",
            reason="x",
        )
        return t.model_copy(update={"attempt": 1})

    # drive the sync tail: row is failed, tx failed, Anchor says COMPLETED
    t = await late_send()
    env.db.refresh(row)
    out = env.svc._complete_purchase_debit(row.id, tx.id, t)
    assert out is SettleOutcome.late_completed
    # and the second call is a no-op (MINOR 1): no spurious refund-exists ERROR
    assert env.svc._complete_purchase_debit(row.id, tx.id, t) is SettleOutcome.already_applied
    env.db.refresh(tx)
    assert tx.status == TransactionStatus.failed
    assert TransactionService(db=env.db).events_for(tx)[-1].reason == "anchor_debit_late"
    assert env.db.query(AnchorBookTransfer).filter_by(direction=BookDirection.credit).count() == 1


async def test_raced_sync_path_end_to_end_returns_unknown(env, monkeypatch):
    tx = _tx(env)

    async def send_then_sweep(client, **k):
        # the request is slow: the sweep fails the row while Anchor completes
        row = env.db.query(AnchorBookTransfer).one()
        row.created_at = datetime.now(UTC) - timedelta(minutes=5)
        env.db.commit()
        env.clock["now"] = datetime.now(UTC)
        assert await env.svc.settle(row.id) is SettleOutcome.failed
        t = await client.create_book_transfer(
            source_account_id=k["source_account_id"],
            destination_account_id=k["destination_account_id"],
            amount_kobo=k["amount_kobo"],
            reference=f"{k['base_reference']}-a1",
            reason="x",
        )
        return t.model_copy(update={"attempt": 1})

    monkeypatch.setattr(
        "app.services.anchor_money_service.send_book_transfer_safely", send_then_sweep
    )
    res = await env.svc.debit_for_purchase(tx)
    assert res.outcome is DebitOutcome.unknown
    env.db.refresh(tx)
    assert tx.status == TransactionStatus.failed
    assert env.db.query(AnchorBookTransfer).filter_by(direction=BookDirection.credit).count() == 1
    assert _mirror(env) == Decimal("4000.00")


async def test_forever_pending_transfer_alerts_on_5th_then_hourly(env, caplog):
    env.fake.set_balance(MASTER, 0)
    _o, refund, rid = _staged_credit(env)
    await env.svc.settle(rid)  # a1 FAILED
    base = refund.reference.lower() + "-c"
    _pending_transfer(env, f"{base}-a2", 100_000, MASTER, DEP)
    alerts = []
    for _ in range(7):
        env.clock["now"] += timedelta(minutes=2)
        caplog.clear()
        assert await env.svc.settle(rid) is SettleOutcome.pending
        alerts.append("anchor_book_credit_stuck" in caplog.text)
    assert alerts == [False, False, False, False, True, False, False]
    env.clock["now"] += timedelta(hours=1)
    await env.svc.settle(rid)
    assert "anchor_book_credit_stuck" in caplog.text


async def test_debit_tx_failed_during_master_lookup_sends_nothing(env, monkeypatch):
    """Race: the commit before the Master lookup ends the read, so a sweeper
    can fail the tx meanwhile. No debit row, no send, a clean failure."""
    from app.services import anchor_money_service as mod

    tx = _tx(env)

    async def _lookup_then_fail(client, redis):
        TransactionService(db=env.db).transition(
            env.db.get(Transaction, tx.id), to_status=TransactionStatus.failed, reason="sweep"
        )
        return MASTER

    monkeypatch.setattr(mod, "get_master_account_id", _lookup_then_fail)
    res = await env.svc.debit_for_purchase(tx)
    assert res.outcome is DebitOutcome.failed
    assert res.code == "payments_unavailable"
    assert env.db.query(AnchorBookTransfer).count() == 0
    assert env.fake._transfers == {}
    assert _mirror(env) == Decimal("5000.00")


async def test_debit_existing_row_returns_its_state_and_sends_nothing(env):
    """A debit row already exists for the tx (a retried call): its state is
    returned under the tx lock and no second transfer is sent."""
    tx = _tx(env)
    env.db.add(
        AnchorBookTransfer(
            id=uuid4(),
            user_id=env.user.id,
            transaction_id=tx.id,
            direction=BookDirection.debit,
            purpose=BookPurpose.purchase,
            status=BookStatus.sending,
            amount_kobo=100_000,
            base_reference=book_reference(tx.reference, BookDirection.debit),
            last_attempt=1,
        )
    )
    env.db.commit()
    res = await env.svc.debit_for_purchase(tx)
    assert res.outcome is DebitOutcome.unknown
    assert env.db.query(AnchorBookTransfer).count() == 1
    assert env.fake._transfers == {}
    env.db.refresh(tx)
    assert tx.status == TransactionStatus.pending

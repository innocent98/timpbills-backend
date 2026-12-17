"""AnchorMoneyService.send_p2p: free user to user book transfer (phase 5, Task 3)."""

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
    MoneyRequestStatus,
    SpendLockReason,
    TransactionStatus,
    TransactionType,
    WalletProvider,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.app_setting import AppSetting
from app.db.models.money_request import MoneyRequest
from app.db.models.payment import Payment
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.models.wallet_credit_key import WalletCreditKey
from app.integrations.anchor.errors import AnchorUnavailable
from app.integrations.anchor.fake import FakeAnchorClient
from app.integrations.anchor.schemas import TransferResult
from app.services.anchor_money_errors import (
    AccountFrozen,
    AmountTooLow,
    BookRaceLost,
    LimitExceeded,
    PaymentsUnavailable,
    PurchaseInFlight,
    RequestNotOpen,
    SelfTransfer,
)
from app.services.anchor_money_service import (
    AnchorMoneyService,
    P2POutcome,
    SettleOutcome,
    book_reference,
    p2p_reason,
)
from app.services.narration import NarrationTooLong
from app.services.p2p_errors import AccountNotReady, RecipientNotFound
from app.services.transaction_service import TransactionService
from app.services.wallet_service import (
    InsufficientBalance,
    WalletService,
    WalletSpendLocked,
)

DEP_A = "dep-acct-a"
DEP_B = "dep-acct-b"
MASTER = "master-acct-0001"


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
def _enabled(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    from app.workers.tasks import anchor_tasks

    monkeypatch.setattr(anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: None)
    sent: list[str] = []
    monkeypatch.setattr(
        AnchorMoneyService,
        "_dispatch_p2p_notifications",
        lambda self, sender_tx_id, recipient_tx_id: sent.append(str(sender_tx_id)),
    )
    return sent


@pytest.fixture
def notified(_enabled):
    return _enabled


def _mk_user(db, first, last, dep, number, balance, tier=KycLevel.tier_2, **kw):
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
            status=kw.get("status", AnchorAccountStatus.active),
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
            balance_cap=Decimal("500000.00"),
            provider=kw.get("provider", WalletProvider.anchor),
        )
    )
    db.commit()
    return u


@pytest.fixture
def env(db_session, fake_redis):
    db = db_session
    a = _mk_user(db, "Ada", "Obi", DEP_A, "5500000001", "5000.00")
    b = _mk_user(db, "Bola", "Ade", DEP_B, "5500000002", "100.00")
    fake = FakeAnchorClient()
    fake.add_org_account(MASTER, "MASTER")
    fake.set_balance(DEP_A, 500_000)
    fake.set_balance(DEP_B, 10_000)
    fake.set_balance(MASTER, 10_000_000)
    clock = {"now": datetime.now(UTC)}
    svc = AnchorMoneyService(db, fake, fake_redis, now=lambda: clock["now"])
    return SimpleNamespace(db=db, fake=fake, redis=fake_redis, svc=svc, a=a.id, b=b.id, clock=clock)


def _send(env, amount="100.00", narration=None, svc=None, sender=None, recipient=None, **kw):
    return (svc or env.svc).send_p2p(
        sender_id=sender or env.a,
        recipient_id=recipient or env.b,
        amount=Decimal(amount),
        narration=narration,
        idem_key="k1",
        **kw,
    )


def _bal(env, uid):
    env.db.expire_all()
    return env.db.query(Wallet).filter_by(user_id=uid).one().balance


def _fund(env, uid, naira, dep):
    env.db.query(Wallet).filter_by(user_id=uid).update({"balance": Decimal(naira)})
    env.db.commit()
    env.fake.set_balance(dep, int(Decimal(naira) * 100))


def _row(env):
    env.db.expire_all()
    return env.db.query(AnchorBookTransfer).filter_by(direction=BookDirection.transfer).one()


def _txs(env, type_):
    env.db.expire_all()
    return env.db.query(Transaction).filter_by(type=type_).all()


async def _unknown(env, amount="100.00"):
    """A send whose create and follow-up lookup both fail: outcome unknown."""
    calls = {"n": 0}
    orig = env.fake.get_transfer_by_reference

    async def flaky(ref):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise AnchorUnavailable(503, "x")
        return await orig(ref)

    async def boom(**k):
        raise AnchorUnavailable(503, "x")

    env.fake.get_transfer_by_reference = flaky
    env.fake.create_book_transfer = boom
    return await _send(env, amount)


# ── happy path ──────────────────────────────────────────────────────────────


async def test_send_completes_moves_both_mirrors_once(env):
    res = await _send(env, "100.00")
    assert res.outcome is P2POutcome.completed and res.code is None
    assert _bal(env, env.a) == Decimal("4900.00")
    assert _bal(env, env.b) == Decimal("200.00")
    assert env.fake._balances[DEP_A] == 490_000
    assert env.fake._balances[DEP_B] == 20_000
    assert len(env.fake._transfers) == 1


async def test_sender_and_recipient_rows_and_payments(env):
    res = await _send(env, "100.00", narration="rent")
    sent = _txs(env, TransactionType.p2p_sent)[0]
    got = _txs(env, TransactionType.p2p_received)[0]
    assert res.tx_reference == sent.reference
    assert sent.user_id == env.a and sent.status == TransactionStatus.success
    assert got.user_id == env.b and got.status == TransactionStatus.success
    assert "TMPT" in sent.reference and "TMPI" in got.reference
    assert sent.amount == got.amount == Decimal("100.00")
    assert sent.meta["recipient_name"] == "Bola Ade"
    assert sent.meta["counterparty_reference"] == got.reference
    assert sent.meta["paid_from"] == "anchor"
    assert got.meta["sender_name"] == "Ada Obi"
    assert got.meta["counterparty_reference"] == sent.reference
    row = _row(env)
    assert row.status == BookStatus.completed and row.purpose == BookPurpose.p2p
    assert row.recipient_transaction_id == got.id
    assert row.counterparty_user_id == env.b and row.transaction_id == sent.id
    tid = row.anchor_transfer_id
    pays = {p.provider_reference: p for p in env.db.query(Payment).all()}
    assert pays[f"anchor_bk:{tid}:out"].transaction_id == sent.id
    assert pays[f"anchor_bk:{tid}:in"].transaction_id == got.id
    assert all(p.provider == "anchor" for p in pays.values())


async def test_references_lowercase_and_no_names_in_reason(env):
    await _send(env, "100.00")
    row = _row(env)
    sent = _txs(env, TransactionType.p2p_sent)[0]
    assert row.base_reference == book_reference(sent.reference, BookDirection.transfer)
    assert row.base_reference == f"{sent.reference.lower()}-t"
    reason = env.fake.reasons[f"{row.base_reference}-a1"]
    assert reason == f"Timpbills transfer {sent.reference}"
    for name in ("Ada", "Obi", "Bola", "Ade"):
        assert name not in reason


def test_reason_short_narration_intact():
    ref = "202612081530TMPTabcdef0123456789"
    assert p2p_reason(ref, "rent for december") == f"Timpbills transfer {ref}: rent for december"
    assert p2p_reason(ref, None) == f"Timpbills transfer {ref}"


def test_reason_long_ascii_narration_cut_reference_intact():
    ref = "202612081530TMPTabcdef0123456789"
    out = p2p_reason(ref, "x" * 100)
    assert len(out.encode()) <= 100
    assert out.startswith(f"Timpbills transfer {ref}: x")
    assert out.endswith("x")


def test_reason_non_ascii_narration_cut_to_100_bytes():
    ref = "202612081530TMPTabcdef0123456789"
    out = p2p_reason(ref, "₦" * 100)
    assert len(out.encode()) <= 100
    assert out.startswith(f"Timpbills transfer {ref}: ")
    assert set(out.split(": ", 1)[1]) == {"₦"}  # no half characters


def test_reason_trailing_space_stripped_after_cut():
    ref = "202612081530TMPTabcdef0123456789"
    prefix = f"Timpbills transfer {ref}: "
    budget = 100 - len(prefix.encode())
    narration = "a" * (budget - 1) + " " + "b" * 20
    out = p2p_reason(ref, narration)
    assert not out.endswith(" ") and len(out.encode()) <= 100
    assert out == prefix + "a" * (budget - 1)


def test_reason_uses_fixed_text_when_no_narration_survives():
    ref = "r" * 80  # prefix alone leaves no room for ": x"
    assert p2p_reason(ref, "hello") == f"Timpbills transfer {ref}"


async def test_reason_sent_to_anchor_carries_narration(env):
    await _send(env, "100.00", narration="Dinner ₦ split " + "z" * 80)
    row = _row(env)
    sent = _txs(env, TransactionType.p2p_sent)[0]
    reason = env.fake.reasons[f"{row.base_reference}-a1"]
    assert len(reason.encode()) <= 100
    assert reason.startswith(f"Timpbills transfer {sent.reference}: Dinner")


async def test_narration_stored_on_both_tx_meta(env):
    await _send(env, "100.00", narration="  rent \n  now ")
    assert _txs(env, TransactionType.p2p_sent)[0].meta["narration"] == "rent now"
    assert _txs(env, TransactionType.p2p_received)[0].meta["narration"] == "rent now"


async def test_no_narration_means_no_key(env):
    await _send(env, "100.00", narration="   ")
    assert "narration" not in _txs(env, TransactionType.p2p_sent)[0].meta


async def test_narration_too_long_rejected_before_anything(env):
    with pytest.raises(NarrationTooLong):
        await _send(env, "100.00", narration="a" * 101)
    assert _txs(env, TransactionType.p2p_sent) == []


async def test_narration_never_logged(env, logs):
    secret = "SECRETNOTE-4411"
    await _send(env, "100.00", narration=secret)
    env.fake.freeze_destination(DEP_B)
    await _send(env, "100.00", narration=secret)
    assert secret not in logs.text
    assert "Bola" not in logs.text and "Ada" not in logs.text
    assert DEP_A not in logs.text and "5500000001" not in logs.text


# ── pre-checks: no Anchor call ──────────────────────────────────────────────


async def test_insufficient_mirror_no_anchor_call(env):
    with pytest.raises(InsufficientBalance):
        await _send(env, "5000.01")
    assert env.fake._transfers == {}
    assert _txs(env, TransactionType.p2p_sent) == []


async def test_per_transaction_limit_by_tier(env):
    _fund(env, env.a, "200000.00", DEP_A)
    await _send(env, "100000.00")
    with pytest.raises(LimitExceeded) as e:
        await _send(env, "100000.01")
    assert e.value.kind == "per_transaction"
    env.db.query(User).filter_by(id=env.a).update({"kyc_level": KycLevel.tier_3})
    env.db.commit()
    _fund(env, env.a, "5000000.00", DEP_A)
    env.db.query(Wallet).filter_by(user_id=env.b).update({"balance": Decimal("0.00")})
    env.db.commit()
    svc = AnchorMoneyService(env.db, env.fake, env.redis)
    await _send(env, "100000.01", svc=svc)  # now allowed on tier 3


async def test_daily_limit_counts_pending_and_success_not_failed(env):
    _fund(env, env.a, "400000.00", DEP_A)
    await _send(env, "100000.00")  # success
    res = await _unknown(env, "100000.00")  # pending, 100,000 more
    assert res.outcome is P2POutcome.pending
    env.db.query(AnchorBookTransfer).update({"status": BookStatus.failed})  # lift the L8 guard only
    env.db.commit()
    with pytest.raises(LimitExceeded) as e:
        await _send(env, "100.00")  # the pending tx still counts: 200,000 used
    assert e.value.kind == "daily" and e.value.remaining == Decimal("0.00")
    for t in _txs(env, TransactionType.p2p_sent):
        if t.status == TransactionStatus.pending:
            t.status = TransactionStatus.failed
    env.db.commit()
    # failed no longer counts: 100,000 used, 100,000 left
    env.fake.get_transfer_by_reference = FakeAnchorClient.get_transfer_by_reference.__get__(
        env.fake
    )
    env.fake.create_book_transfer = FakeAnchorClient.create_book_transfer.__get__(env.fake)
    assert (await _send(env, "100000.00")).outcome is P2POutcome.completed


async def test_daily_total_resets_at_lagos_midnight(env):
    _fund(env, env.a, "400000.00", DEP_A)
    env.clock["now"] = datetime(2026, 12, 8, 22, 30, tzinfo=UTC)  # 23:30 Lagos
    await _send(env, "100000.00")
    await _send(env, "100000.00")
    for t in _txs(env, TransactionType.p2p_sent):
        t.created_at = env.clock["now"]
    env.db.commit()
    with pytest.raises(LimitExceeded):
        await _send(env, "100.00")
    env.clock["now"] = datetime(2026, 12, 8, 23, 10, tzinfo=UTC)  # 00:10 Lagos next day
    res = await _send(env, "100.00")
    assert res.outcome is P2POutcome.completed


async def test_limit_checked_inside_lock_two_sends_cannot_both_pass(env):
    _fund(env, env.a, "400000.00", DEP_A)
    # while one send holds the sender's money lock, another is refused outright
    await env.redis.set(f"anchor:money:{env.a}", "someone", ex=60)
    with pytest.raises(PurchaseInFlight):
        await _send(env, "100000.00")
    await env.redis.delete(f"anchor:money:{env.a}")
    # and sequentially the second sees the first (pending or success) in the total
    await _send(env, "100000.00")
    await _send(env, "100000.00")
    with pytest.raises(LimitExceeded):
        await _send(env, "100.00")
    assert len(env.fake._transfers) == 2


async def test_amount_below_minimum(env):
    with pytest.raises(AmountTooLow):
        await _send(env, "99.99")
    res = await _send(env, "100.00")
    assert res.outcome is P2POutcome.completed


async def test_self_transfer_refused(env):
    with pytest.raises(SelfTransfer):
        await _send(env, "100.00", recipient=env.a)
    assert env.fake._transfers == {}


@pytest.mark.parametrize(
    "status",
    [
        AnchorAccountStatus.account_pending,
        AnchorAccountStatus.frozen,
        AnchorAccountStatus.kyc_pending,
    ],
)
async def test_recipient_not_active_refused_no_anchor_call(env, status):
    env.db.query(AnchorAccount).filter_by(user_id=env.b).update({"status": status})
    env.db.commit()
    with pytest.raises(RecipientNotFound):
        await _send(env, "100.00")
    assert env.fake._transfers == {} and _txs(env, TransactionType.p2p_sent) == []


async def test_deleted_or_inactive_recipient_refused(env):
    env.db.query(User).filter_by(id=env.b).update({"is_active": False})
    env.db.commit()
    with pytest.raises(RecipientNotFound):
        await _send(env, "100.00")


async def test_paystack_sender_or_recipient_refused(env):
    env.db.query(Wallet).filter_by(user_id=env.b).update({"provider": WalletProvider.paystack})
    env.db.commit()
    with pytest.raises(RecipientNotFound):
        await _send(env, "100.00")
    env.db.query(Wallet).filter_by(user_id=env.b).update({"provider": WalletProvider.anchor})
    env.db.query(Wallet).filter_by(user_id=env.a).update({"provider": WalletProvider.paystack})
    env.db.commit()
    with pytest.raises(AccountNotReady):
        await _send(env, "100.00")
    assert env.fake._transfers == {}


async def test_sender_account_frozen_in_our_db(env):
    env.db.query(AnchorAccount).filter_by(user_id=env.a).update(
        {"status": AnchorAccountStatus.frozen}
    )
    env.db.commit()
    with pytest.raises(AccountFrozen):
        await _send(env, "100.00")


async def test_sender_spend_locked_refused(env):
    env.db.query(Wallet).filter_by(user_id=env.a).update(
        {"spend_locked": True, "spend_locked_reason": SpendLockReason.over_cap}
    )
    env.db.commit()
    with pytest.raises(WalletSpendLocked):
        await _send(env, "100.00")
    assert _txs(env, TransactionType.p2p_sent) == []


# ── recipient state never matters (N8) ──────────────────────────────────────


async def test_recipient_over_cap_lands_and_locks(env):
    _fund(env, env.b, "499950.00", DEP_B)
    res = await _send(env, "100.00")
    assert res.outcome is P2POutcome.completed and res.code is None
    env.db.expire_all()
    w = env.db.query(Wallet).filter_by(user_id=env.b).one()
    assert w.balance == Decimal("500050.00")
    assert w.spend_locked is True and w.spend_locked_reason == SpendLockReason.over_cap


async def test_recipient_already_spend_locked_still_receives(env):
    env.db.query(Wallet).filter_by(user_id=env.b).update(
        {"spend_locked": True, "spend_locked_reason": SpendLockReason.over_cap}
    )
    env.db.commit()
    res = await _send(env, "100.00")
    assert res.outcome is P2POutcome.completed
    assert _bal(env, env.b) == Decimal("200.00")


# ── Anchor failures ─────────────────────────────────────────────────────────


async def test_frozen_sender_failed_account_frozen(env):
    env.fake.freeze(DEP_A)
    res = await _send(env, "100.00")
    assert (res.outcome, res.code) == (P2POutcome.failed, "account_frozen")
    assert _bal(env, env.a) == Decimal("5000.00") and _bal(env, env.b) == Decimal("100.00")
    sent = _txs(env, TransactionType.p2p_sent)[0]
    assert sent.status == TransactionStatus.failed
    assert _row(env).status == BookStatus.failed
    assert _txs(env, TransactionType.p2p_received) == []


async def test_frozen_destination_maps_recipient_unavailable(env):
    env.fake.freeze_destination(DEP_B)
    res = await _send(env, "100.00")
    assert (res.outcome, res.code) == (P2POutcome.failed, "recipient_unavailable")
    assert _bal(env, env.a) == Decimal("5000.00") and _bal(env, env.b) == Decimal("100.00")
    assert _txs(env, TransactionType.p2p_sent)[0].status == TransactionStatus.failed


async def test_anchor_insufficient_but_mirror_enough_logs_error(env, logs):
    env.fake.set_balance(DEP_A, 1_000)
    res = await _send(env, "100.00")
    assert (res.outcome, res.code) == (P2POutcome.failed, "insufficient_balance")
    assert "anchor_mirror_above_available" in logs.text
    assert _bal(env, env.a) == Decimal("5000.00")


async def test_unreachable_before_send_is_payments_unavailable(env):
    env.fake.fail_next(503)
    res = await _send(env, "100.00")
    assert (res.outcome, res.code) == (P2POutcome.failed, "payments_unavailable")
    assert _txs(env, TransactionType.p2p_sent)[0].status == TransactionStatus.failed


async def test_unknown_outcome_pending_no_mirror_change(env):
    res = await _unknown(env)
    assert res.outcome is P2POutcome.pending and res.tx_reference
    assert _bal(env, env.a) == Decimal("5000.00") and _bal(env, env.b) == Decimal("100.00")
    assert _row(env).status == BookStatus.sending
    assert _txs(env, TransactionType.p2p_sent)[0].status == TransactionStatus.pending
    assert _txs(env, TransactionType.p2p_received) == []


async def test_anchor_pending_status_leaves_row_sending(env):
    async def pending(**k):
        return TransferResult(
            id="t-1",
            reference=k["reference"],
            status="PENDING",
            amount_kobo=k["amount_kobo"],
            kind="BOOK",
        )

    env.fake.create_book_transfer = pending
    res = await _send(env)
    assert res.outcome is P2POutcome.pending
    assert _bal(env, env.a) == Decimal("5000.00")


async def test_second_send_while_unresolved_is_tx_in_flight(env):
    await _unknown(env)
    env.fake.get_transfer_by_reference = FakeAnchorClient.get_transfer_by_reference.__get__(
        env.fake
    )
    with pytest.raises(PurchaseInFlight):
        await _send(env, "100.00")
    assert len(_txs(env, TransactionType.p2p_sent)) == 1


async def test_unresolved_purchase_row_blocks_p2p(env):
    tx = TransactionService(db=env.db).create(
        user_id=env.a, type=TransactionType.airtime, amount=Decimal("100.00")
    )
    env.db.add(
        AnchorBookTransfer(
            id=uuid4(),
            user_id=env.a,
            transaction_id=tx.id,
            direction=BookDirection.debit,
            purpose=BookPurpose.purchase,
            status=BookStatus.sending,
            amount_kobo=10_000,
            base_reference="x-d",
            last_attempt=1,
        )
    )
    env.db.commit()
    with pytest.raises(PurchaseInFlight):
        await _send(env, "100.00")


async def test_open_row_as_counterparty_does_not_block_that_user(env):
    await _unknown(env)  # A -> B pending
    env.fake.get_transfer_by_reference = FakeAnchorClient.get_transfer_by_reference.__get__(
        env.fake
    )
    env.fake.create_book_transfer = FakeAnchorClient.create_book_transfer.__get__(env.fake)
    res = await _send(env, "100.00", sender=env.b, recipient=env.a)
    assert res.outcome is P2POutcome.completed


async def test_purchase_debit_refuses_while_p2p_sending(env):
    await _unknown(env)
    env.fake.get_transfer_by_reference = FakeAnchorClient.get_transfer_by_reference.__get__(
        env.fake
    )
    tx = TransactionService(db=env.db).create(
        user_id=env.a, type=TransactionType.airtime, amount=Decimal("100.00")
    )
    with pytest.raises(PurchaseInFlight):
        await env.svc.debit_for_purchase(tx)
    env.db.refresh(tx)
    assert tx.status == TransactionStatus.failed
    assert _bal(env, env.a) == Decimal("5000.00")


async def test_kill_switches(env):
    def fresh():
        return AnchorMoneyService(env.db, env.fake, env.redis)

    # p2p switch absent means on
    assert (await _send(env, "100.00", svc=fresh())).outcome is P2POutcome.completed
    settings.ANCHOR_ENABLED = False
    try:
        with pytest.raises(PaymentsUnavailable):
            await _send(env, "100.00", svc=fresh())
    finally:
        settings.ANCHOR_ENABLED = True
    for key in ("anchor_money_out_enabled", "anchor_p2p_enabled"):
        env.db.add(AppSetting(key=key, value="false"))
        env.db.commit()
        with pytest.raises(PaymentsUnavailable):
            await _send(env, "100.00", svc=fresh())
        env.db.query(AppSetting).filter_by(key=key).delete()
        env.db.commit()
    assert len(env.fake._transfers) == 1


# ── completion: replay, races, ordering ─────────────────────────────────────


async def test_key_collision_no_double_move(env):
    await _send(env, "100.00")
    row = _row(env)
    result = await env.fake.get_transfer(row.anchor_transfer_id)
    out = env.svc._complete_p2p(row.id, row.transaction_id, result)
    assert out is SettleOutcome.already_applied
    assert _bal(env, env.a) == Decimal("4900.00") and _bal(env, env.b) == Decimal("200.00")
    assert len(_txs(env, TransactionType.p2p_received)) == 1


async def test_preexisting_in_key_loses_race_and_moves_nothing(env):
    env.db.add(
        WalletCreditKey(key="anchor_bk:fake-1-anc_trsf:in", user_id=env.b, amount=Decimal("1"))
    )
    env.db.commit()
    res = await _send(env, "100.00")
    assert res.outcome is P2POutcome.pending
    assert _bal(env, env.a) == Decimal("5000.00") and _bal(env, env.b) == Decimal("100.00")
    assert _txs(env, TransactionType.p2p_received) == []


async def test_mirror_short_after_anchor_completed_marks_row_and_stays_pending(env, logs):
    orig = env.fake.create_book_transfer

    async def drain_then_send(**k):
        out = await orig(**k)
        env.db.query(Wallet).filter_by(user_id=env.a).update({"balance": Decimal("10.00")})
        env.db.commit()
        return out

    env.fake.create_book_transfer = drain_then_send
    res = await _send(env, "100.00")
    assert res.outcome is P2POutcome.pending
    assert "anchor_mirror_debit_short" in logs.text
    row = _row(env)
    assert row.last_error == "mirror_short" and row.status == BookStatus.sending
    assert _bal(env, env.b) == Decimal("100.00")  # never credit without the debit
    assert _txs(env, TransactionType.p2p_received) == []


async def test_opposite_direction_sends_no_deadlock(env, monkeypatch):
    seen: list = []
    orig = WalletService._lock_wallet

    def spy(self, uid):
        seen.append(uid)
        return orig(self, uid)

    monkeypatch.setattr(WalletService, "_lock_wallet", spy)
    await _send(env, "100.00")
    await _send(env, "100.00", sender=env.b, recipient=env.a)
    assert len(seen) == 4
    for i in (0, 2):
        assert seen[i] < seen[i + 1]


async def test_crash_after_anchor_completed_finishes_once(env):
    orig = env.svc._complete_p2p

    def crash(*a, **k):
        raise RuntimeError("process died")

    env.svc._complete_p2p = crash
    with pytest.raises(RuntimeError):
        await _send(env, "100.00")
    env.db.rollback()
    env.svc._complete_p2p = orig
    assert env.fake._balances[DEP_A] == 490_000  # Anchor moved it
    assert _bal(env, env.a) == Decimal("5000.00")
    row = _row(env)
    env.clock["now"] = datetime.now(UTC) + timedelta(minutes=3)
    assert await env.svc.settle(row.id) is SettleOutcome.completed
    assert _bal(env, env.a) == Decimal("4900.00") and _bal(env, env.b) == Decimal("200.00")
    assert await env.svc.settle(row.id) is SettleOutcome.already_applied
    assert _bal(env, env.a) == Decimal("4900.00")
    assert len(_txs(env, TransactionType.p2p_received)) == 1


# ── sweep ───────────────────────────────────────────────────────────────────


async def _unknown_but_landed(env):
    """Anchor completed, we never heard back, our lookups failed too."""
    orig_lookup = env.fake.get_transfer_by_reference
    calls = {"n": 0}

    async def flaky(ref):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise AnchorUnavailable(503, "x")
        return await orig_lookup(ref)

    env.fake.get_transfer_by_reference = flaky
    env.fake.fail_next(503, after_record=True)
    res = await _send(env)
    env.fake.get_transfer_by_reference = orig_lookup
    return res


async def test_sweep_completed_late_finishes_p2p_not_refund(env, notified):
    res = await _unknown_but_landed(env)
    assert res.outcome is P2POutcome.pending
    row = _row(env)
    env.clock["now"] = datetime.now(UTC) + timedelta(minutes=3)
    assert await env.svc.settle(row.id) is SettleOutcome.completed
    assert _bal(env, env.a) == Decimal("4900.00") and _bal(env, env.b) == Decimal("200.00")
    sent = _txs(env, TransactionType.p2p_sent)[0]
    assert sent.status == TransactionStatus.success
    assert _txs(env, TransactionType.refund) == []
    assert _row(env).status == BookStatus.completed
    assert notified == [str(sent.id)]


async def test_sweep_too_young_is_left_alone(env):
    await _unknown(env)
    assert await env.svc.settle(_row(env).id) is SettleOutcome.too_young


async def test_sweep_absent_after_two_minutes_fails_sender_tx(env):
    await _unknown(env)
    env.fake.get_transfer_by_reference = FakeAnchorClient.get_transfer_by_reference.__get__(
        env.fake
    )
    env.clock["now"] = datetime.now(UTC) + timedelta(minutes=3)
    assert await env.svc.settle(_row(env).id) is SettleOutcome.failed
    sent = _txs(env, TransactionType.p2p_sent)[0]
    assert sent.status == TransactionStatus.failed
    events = TransactionService(db=env.db).events_for(sent)
    assert events[-1].reason == "anchor_p2p_not_sent"
    assert _row(env).status == BookStatus.failed
    assert _bal(env, env.a) == Decimal("5000.00") and _bal(env, env.b) == Decimal("100.00")


async def test_sweep_still_pending_is_rechecked(env):
    await _unknown(env)

    async def pending(ref):
        return TransferResult(
            id="t-9", reference=ref, status="PENDING", amount_kobo=10_000, kind="BOOK"
        )

    env.fake.get_transfer_by_reference = pending
    env.clock["now"] = datetime.now(UTC) + timedelta(minutes=3)
    assert await env.svc.settle(_row(env).id) is SettleOutcome.pending
    assert _row(env).status == BookStatus.sending
    assert _txs(env, TransactionType.p2p_sent)[0].status == TransactionStatus.pending


# ── notification claim (R2) ─────────────────────────────────────────────────


async def test_notify_twice_claims_once(env, notified):
    await _send(env, "100.00")
    sent = _txs(env, TransactionType.p2p_sent)[0]
    assert notified == [str(sent.id)]  # send_p2p already notified once
    assert env.svc.notify_p2p_completed(sent.id) is False
    assert env.svc.notify_p2p_completed(sent.id) is False
    assert notified == [str(sent.id)]
    assert _txs(env, TransactionType.p2p_received)[0].meta["notified"] is True


async def test_notify_unknown_or_unfinished_tx_does_nothing(env, notified):
    await _unknown(env)
    sent = _txs(env, TransactionType.p2p_sent)[0]
    assert env.svc.notify_p2p_completed(sent.id) is False
    assert env.svc.notify_p2p_completed(uuid4()) is False
    assert notified == []


# ── request hooks (R3) ──────────────────────────────────────────────────────


def _request(env, amount="100.00"):
    r = MoneyRequest(
        requester_id=env.b,
        payee_id=env.a,
        amount=Decimal(amount),
        expires_at=datetime.now(UTC) + timedelta(days=7),
    )
    env.db.add(r)
    env.db.commit()
    return r.id


async def test_paying_a_request_marks_it_paid_in_the_same_commit(env):
    rid = _request(env)
    res = await _send(env, "100.00", request_id=rid)
    assert res.outcome is P2POutcome.completed
    env.db.expire_all()
    req = env.db.get(MoneyRequest, rid)
    sent = _txs(env, TransactionType.p2p_sent)[0]
    assert req.status == MoneyRequestStatus.paid
    assert req.paid_transaction_id == sent.id and req.resolved_at is not None
    assert sent.meta["request_id"] == str(rid)
    assert _txs(env, TransactionType.p2p_received)[0].meta["request_id"] == str(rid)


async def test_request_pay_transaction_set_with_the_sender_tx(env):
    rid = _request(env)
    env.fake.freeze_destination(DEP_B)
    res = await _send(env, "100.00", request_id=rid)
    assert res.outcome is P2POutcome.failed
    env.db.expire_all()
    req = env.db.get(MoneyRequest, rid)
    assert req.pay_transaction_id is None and req.status == MoneyRequestStatus.pending


async def test_pending_send_keeps_request_linked_then_sweep_failure_clears_it(env):
    rid = _request(env)
    calls = {"n": 0}
    orig = env.fake.get_transfer_by_reference

    async def flaky(ref):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise AnchorUnavailable(503, "x")
        return await orig(ref)

    async def boom(**k):
        raise AnchorUnavailable(503, "x")

    env.fake.get_transfer_by_reference = flaky
    env.fake.create_book_transfer = boom
    await _send(env, "100.00", request_id=rid)
    env.db.expire_all()
    sent = _txs(env, TransactionType.p2p_sent)[0]
    assert env.db.get(MoneyRequest, rid).pay_transaction_id == sent.id
    env.fake.get_transfer_by_reference = orig
    env.clock["now"] = datetime.now(UTC) + timedelta(minutes=3)
    assert await env.svc.settle(_row(env).id) is SettleOutcome.failed
    env.db.expire_all()
    req = env.db.get(MoneyRequest, rid)
    assert req.pay_transaction_id is None and req.status == MoneyRequestStatus.pending


async def test_sweep_late_completion_marks_request_paid(env):
    rid = _request(env)
    await _unknown_but_landed_with(env, rid)
    env.clock["now"] = datetime.now(UTC) + timedelta(minutes=3)
    assert await env.svc.settle(_row(env).id) is SettleOutcome.completed
    env.db.expire_all()
    req = env.db.get(MoneyRequest, rid)
    assert req.status == MoneyRequestStatus.paid
    assert req.paid_transaction_id == _txs(env, TransactionType.p2p_sent)[0].id


async def _unknown_but_landed_with(env, rid):
    orig_lookup = env.fake.get_transfer_by_reference
    calls = {"n": 0}

    async def flaky(ref):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise AnchorUnavailable(503, "x")
        return await orig_lookup(ref)

    env.fake.get_transfer_by_reference = flaky
    env.fake.fail_next(503, after_record=True)
    await _send(env, "100.00", request_id=rid)
    env.fake.get_transfer_by_reference = orig_lookup


async def test_duplicate_book_reference_helper_suffix():
    assert book_reference("ABC", BookDirection.transfer) == "abc-t"


@pytest.mark.parametrize(
    "case",
    ["missing", "wrong_payee", "wrong_requester", "amount", "status", "expired", "in_progress"],
)
async def test_request_must_be_payable_else_nothing_written(env, case):
    rid = _request(env, "100.00")
    amount = "100.00"
    req = env.db.get(MoneyRequest, rid)
    if case == "missing":
        rid = uuid4()
    elif case == "wrong_payee":
        req.payee_id = env.b
        req.requester_id = env.a
    elif case == "wrong_requester":
        third = _mk_user(env.db, "Cy", "Zed", "dep-c", "5500000003", "0.00")
        req.requester_id = third.id
    elif case == "amount":
        amount = "101.00"
    elif case == "status":
        req.status = MoneyRequestStatus.cancelled
    elif case == "expired":
        req.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    elif case == "in_progress":
        other = TransactionService(db=env.db).create(
            user_id=env.a, type=TransactionType.p2p_sent, amount=Decimal("100.00")
        )
        req.pay_transaction_id = other.id
    env.db.commit()
    with pytest.raises(RequestNotOpen):
        await _send(env, amount, request_id=rid)
    assert env.fake._transfers == {}
    sent = [t for t in _txs(env, TransactionType.p2p_sent) if t.meta.get("request_id")]
    assert sent == []
    assert env.db.query(AnchorBookTransfer).count() == 0


async def test_request_with_failed_prior_payment_is_payable_again(env):
    rid = _request(env)
    env.fake.freeze_destination(DEP_B)
    assert (await _send(env, "100.00", request_id=rid)).outcome is P2POutcome.failed
    env.fake.frozen_destination.clear()
    assert (await _send(env, "100.00", request_id=rid)).outcome is P2POutcome.completed


# ── fix round 1 ─────────────────────────────────────────────────────────────


async def test_purchase_blocked_by_p2p_row_reason_label(env):
    await _unknown(env)
    env.fake.get_transfer_by_reference = FakeAnchorClient.get_transfer_by_reference.__get__(
        env.fake
    )
    tx = TransactionService(db=env.db).create(
        user_id=env.a, type=TransactionType.airtime, amount=Decimal("100.00")
    )
    with pytest.raises(PurchaseInFlight):
        await env.svc.debit_for_purchase(tx)
    env.db.refresh(tx)
    assert TransactionService(db=env.db).events_for(tx)[-1].reason == "anchor_p2p_in_flight"


async def test_purchase_not_blocked_by_a_sending_purchase_row(env):
    old = TransactionService(db=env.db).create(
        user_id=env.a, type=TransactionType.airtime, amount=Decimal("100.00")
    )
    env.db.add(
        AnchorBookTransfer(
            id=uuid4(),
            user_id=env.a,
            transaction_id=old.id,
            direction=BookDirection.debit,
            purpose=BookPurpose.purchase,
            status=BookStatus.sending,
            amount_kobo=10_000,
            base_reference="old-d",
            last_attempt=1,
        )
    )
    env.db.commit()
    tx = TransactionService(db=env.db).create(
        user_id=env.a, type=TransactionType.airtime, amount=Decimal("100.00")
    )
    res = await env.svc.debit_for_purchase(tx)  # phase 4 behaviour unchanged
    assert res.outcome.value == "completed"


async def _close_by_sweep_then_land(env):
    """Sweep failed the send as absent, then the transfer lands at Anchor."""
    await _unknown(env)
    env.fake.get_transfer_by_reference = FakeAnchorClient.get_transfer_by_reference.__get__(
        env.fake
    )
    env.fake.create_book_transfer = FakeAnchorClient.create_book_transfer.__get__(env.fake)
    env.clock["now"] = datetime.now(UTC) + timedelta(minutes=3)
    assert await env.svc.settle(_row(env).id) is SettleOutcome.failed
    row = _row(env)
    await env.fake.create_book_transfer(
        source_account_id=DEP_A,
        destination_account_id=DEP_B,
        amount_kobo=10_000,
        reference=f"{row.base_reference}-a1",
        reason="late",
    )
    return row


async def test_revisit_books_a_transfer_that_landed_after_close(env, notified, logs):
    row = await _close_by_sweep_then_land(env)
    out = await env.svc.revisit_failed_transfer(row.id, env.clock["now"])
    assert out is SettleOutcome.completed
    assert _bal(env, env.a) == Decimal("4900.00") and _bal(env, env.b) == Decimal("200.00")
    sent = _txs(env, TransactionType.p2p_sent)[0]
    assert sent.status == TransactionStatus.success
    assert _row(env).status == BookStatus.completed
    assert "anchor_p2p_completed_after_close" in logs.text
    assert notified == [str(sent.id)]
    assert len(_txs(env, TransactionType.p2p_received)) == 1
    # a replay books nothing more
    assert await env.svc.revisit_failed_transfer(row.id, env.clock["now"]) is None
    assert _bal(env, env.a) == Decimal("4900.00")


async def test_revisit_finds_nothing_when_absent_and_schedules_next(env):
    await _unknown(env)
    env.fake.get_transfer_by_reference = FakeAnchorClient.get_transfer_by_reference.__get__(
        env.fake
    )
    env.clock["now"] = datetime.now(UTC) + timedelta(minutes=3)
    await env.svc.settle(_row(env).id)
    row = _row(env)
    assert await env.svc.revisit_failed_transfer(row.id, env.clock["now"]) is None
    assert _row(env).next_attempt_at is not None
    assert _bal(env, env.a) == Decimal("5000.00")


async def test_revisit_late_completion_marks_pending_request_paid(env):
    rid = _request(env)
    calls = {"n": 0}
    orig = env.fake.get_transfer_by_reference

    async def flaky(ref):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise AnchorUnavailable(503, "x")
        return await orig(ref)

    async def boom(**k):
        raise AnchorUnavailable(503, "x")

    real_create = env.fake.create_book_transfer
    env.fake.get_transfer_by_reference = flaky
    env.fake.create_book_transfer = boom
    await _send(env, "100.00", request_id=rid)
    env.fake.get_transfer_by_reference = orig
    env.fake.create_book_transfer = real_create
    env.clock["now"] = datetime.now(UTC) + timedelta(minutes=3)
    await env.svc.settle(_row(env).id)
    env.db.expire_all()
    assert env.db.get(MoneyRequest, rid).pay_transaction_id is None
    row = _row(env)
    await real_create(
        source_account_id=DEP_A,
        destination_account_id=DEP_B,
        amount_kobo=10_000,
        reference=f"{row.base_reference}-a1",
        reason="late",
    )
    assert (
        await env.svc.revisit_failed_transfer(row.id, env.clock["now"]) is SettleOutcome.completed
    )
    env.db.expire_all()
    req = env.db.get(MoneyRequest, rid)
    assert req.status == MoneyRequestStatus.paid
    assert req.paid_transaction_id == _txs(env, TransactionType.p2p_sent)[0].id


async def test_revisit_late_completion_leaves_a_closed_request_alone(env, logs):
    rid = _request(env)
    calls = {"n": 0}
    orig = env.fake.get_transfer_by_reference

    async def flaky(ref):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise AnchorUnavailable(503, "x")
        return await orig(ref)

    async def boom(**k):
        raise AnchorUnavailable(503, "x")

    real_create = env.fake.create_book_transfer
    env.fake.get_transfer_by_reference = flaky
    env.fake.create_book_transfer = boom
    await _send(env, "100.00", request_id=rid)
    env.fake.get_transfer_by_reference = orig
    env.clock["now"] = datetime.now(UTC) + timedelta(minutes=3)
    await env.svc.settle(_row(env).id)
    env.db.query(MoneyRequest).filter_by(id=rid).update({"status": MoneyRequestStatus.cancelled})
    env.db.commit()
    row = _row(env)
    await real_create(
        source_account_id=DEP_A,
        destination_account_id=DEP_B,
        amount_kobo=10_000,
        reference=f"{row.base_reference}-a1",
        reason="late",
    )
    assert (
        await env.svc.revisit_failed_transfer(row.id, env.clock["now"]) is SettleOutcome.completed
    )
    env.db.expire_all()
    req = env.db.get(MoneyRequest, rid)
    assert req.status == MoneyRequestStatus.cancelled and req.paid_transaction_id is None
    assert "anchor_p2p_late_request_conflict" in logs.text


async def test_sweep_revisit_picks_up_failed_transfer_rows(env, notified):
    from contextlib import contextmanager

    from app.workers.tasks import anchor_tasks

    row = await _close_by_sweep_then_land(env)

    @contextmanager
    def scope():
        yield env.db

    ran = await anchor_tasks._revisit_failed_purchase_debits(
        scope, env.fake, env.redis, lambda: env.clock["now"]
    )
    assert ran == 1
    assert _row(env).status == BookStatus.completed
    assert _txs(env, TransactionType.p2p_sent)[0].status == TransactionStatus.success
    assert row.id == _row(env).id


async def test_send_completing_after_sweep_closed_it_books_and_reports_completed(env, logs):
    real = env.fake.create_book_transfer

    async def slow(**k):
        out = await real(**k)
        # the sweep gave up on this send while the request was still in flight
        env.db.query(AnchorBookTransfer).update({"status": BookStatus.failed})
        env.db.query(Transaction).update({"status": TransactionStatus.failed})
        env.db.commit()
        return out

    env.fake.create_book_transfer = slow
    res = await _send(env, "100.00")
    assert res.outcome is P2POutcome.completed
    assert "anchor_p2p_completed_after_close" in logs.text
    assert _bal(env, env.a) == Decimal("4900.00") and _bal(env, env.b) == Decimal("200.00")
    assert _txs(env, TransactionType.p2p_sent)[0].status == TransactionStatus.success


async def test_send_reports_real_state_failed_not_pending(env):
    real = env.fake.create_book_transfer

    async def slow(**k):
        out = await real(**k)
        env.db.query(AnchorBookTransfer).update({"status": BookStatus.failed})
        env.db.query(Transaction).update({"status": TransactionStatus.failed})
        env.db.commit()
        return out

    env.fake.create_book_transfer = slow

    def race(*a, **k):
        raise BookRaceLost("k")

    env.svc._complete_p2p = race
    res = await _send(env, "100.00")
    assert res.outcome is P2POutcome.failed


def test_reason_check_is_not_an_assert():
    import inspect

    assert "assert " not in inspect.getsource(p2p_reason)


async def test_fake_enforces_100_utf8_bytes(env):
    from app.integrations.anchor.errors import AnchorError

    with pytest.raises(AnchorError):
        await env.fake.create_book_transfer(
            source_account_id=DEP_A,
            destination_account_id=DEP_B,
            amount_kobo=100,
            reference="r-a1",
            reason="\u20a6" * 40,
        )


async def test_exception_inside_money_lock_rolls_back_before_release(env):
    """F1: an unexpected error in the locked block drops the DB row locks
    (rolls the session back) BEFORE the Redis release is awaited."""
    seen: dict[str, bool] = {}
    real = env.svc._release_lock

    async def spy(key, token):
        seen["in_tx"] = env.db.in_transaction()
        await real(key, token)

    env.svc._release_lock = spy
    with pytest.raises(RuntimeError):
        async with env.svc._money_lock(env.a):
            env.db.query(Wallet).filter_by(user_id=env.a).with_for_update().one()
            assert env.db.in_transaction()
            raise RuntimeError("boom")
    assert seen == {"in_tx": False}


async def test_normal_exit_of_money_lock_does_not_roll_back(env):
    seen: dict[str, bool] = {}
    real = env.svc._release_lock

    async def spy(key, token):
        seen["in_tx"] = env.db.in_transaction()
        await real(key, token)

    env.svc._release_lock = spy
    async with env.svc._money_lock(env.a):
        env.db.query(Wallet).filter_by(user_id=env.a).one()
    assert seen == {"in_tx": True}


async def test_p2p_writes_facts_for_both_rows(env):
    """AML Task 6a: each side names the other user as the counterparty."""
    from app.db.models.transaction_fact import TransactionFact

    await _send(env, "100.00")
    sent = _txs(env, TransactionType.p2p_sent)[0]
    got = _txs(env, TransactionType.p2p_received)[0]
    fs = env.db.query(TransactionFact).filter_by(transaction_id=sent.id).one()
    fg = env.db.query(TransactionFact).filter_by(transaction_id=got.id).one()
    assert (fs.direction, fs.counterparty_key, fs.counterparty_name) == (
        "out",
        f"user:{env.b}",
        "Bola Ade",
    )
    assert (fg.direction, fg.counterparty_key, fg.counterparty_name) == (
        "in",
        f"user:{env.a}",
        "Ada Obi",
    )

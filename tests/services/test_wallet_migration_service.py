"""WalletMigrationService: one commit per user, settle never touches the mirror."""

import asyncio
import base64
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.config import settings
from app.core.pii_crypto import encrypt_pii
from app.db.models._enums import (
    BookDirection,
    BookPurpose,
    BookStatus,
    MigrationStatus,
    SpendLockReason,
    TransactionStatus,
    TransactionType,
    VirtualAccountStatus,
    WalletProvider,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.anchor_wallet_migration import AnchorWalletMigration
from app.db.models.payment import Payment
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.db.models.virtual_account import VirtualAccount
from app.db.models.wallet import Wallet
from app.db.models.wallet_credit_key import WalletCreditKey
from app.integrations.anchor.fake import FakeAnchorClient
from app.schemas.anchor_account import AddressIn
from app.services.anchor_account_service import AnchorAccountService
from app.services.anchor_money_service import AnchorMoneyService, SettleOutcome
from app.services.transaction_service import TransactionService
from app.services.wallet_migration_service import (
    RETRYABLE,
    MigrationOutcome,
    WalletMigrationService,
)
from app.services.wallet_service import OverCapPolicy, WalletService

DEP = "dep-acct-0001"
MASTER = "master-acct-0001"


class _Logs:
    def __init__(self):
        self.text = ""

    def clear(self):
        self.text = ""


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
    migrate_calls: list[str] = []
    monkeypatch.setattr(
        anchor_tasks.migrate_wallet_to_anchor, "delay", lambda uid: migrate_calls.append(uid)
    )
    return SimpleNamespace(sent=sent, migrate_calls=migrate_calls)


def _make_env(
    db, redis, *, balance="5000.00", provider=WalletProvider.paystack, kyc=KycLevel.tier_1
):
    user = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Ada Obi",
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
    db.add(
        Wallet(
            user_id=user.id,
            balance=Decimal(balance),
            balance_cap=Decimal("300000.00"),
            provider=provider,
        )
    )
    db.commit()
    fake = FakeAnchorClient()
    fake.add_org_account(MASTER, "MASTER")
    fake.set_balance(DEP, 0)
    fake.set_balance(MASTER, 100_000_000)
    clock = {"now": datetime.now(UTC)}
    now = lambda: clock["now"]  # noqa: E731
    return SimpleNamespace(
        db=db,
        fake=fake,
        redis=redis,
        user=user,
        clock=clock,
        mig=WalletMigrationService(db, fake, redis, now=now),
        money=AnchorMoneyService(db, fake, redis, now=now),
    )


@pytest.fixture
def env(db_session, fake_redis):
    return _make_env(db_session, fake_redis)


def _wallet(env):
    env.db.expire_all()
    return env.db.query(Wallet).filter_by(user_id=env.user.id).one()


def _migration_row(env):
    env.db.expire_all()
    return env.db.query(AnchorWalletMigration).filter_by(user_id=env.user.id).one()


def _book_rows(env):
    env.db.expire_all()
    return env.db.query(AnchorBookTransfer).filter_by(user_id=env.user.id).all()


# ── migrate ─────────────────────────────────────────────────────────────────


async def test_zero_balance_flips_and_completes_no_outbox(env, _enabled):
    env.db.query(Wallet).update({"balance": Decimal("0.00")})
    env.db.commit()
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.completed_zero
    w = _wallet(env)
    assert w.provider is WalletProvider.anchor and not w.spend_locked
    m = _migration_row(env)
    assert m.status == MigrationStatus.completed and m.amount_kobo == 0
    assert m.completed_at is not None and m.book_transfer_id is None
    assert _book_rows(env) == [] and _enabled.sent == []
    assert env.db.query(Transaction).filter_by(user_id=env.user.id).count() == 0


async def test_positive_balance_one_commit_flip_lock_outbox_row(env, _enabled):
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.staged
    w = _wallet(env)
    assert w.provider is WalletProvider.anchor
    assert w.spend_locked and w.spend_locked_reason == SpendLockReason.migrating
    assert w.balance == Decimal("5000.00")  # the mirror is untouched
    (book,) = _book_rows(env)
    assert book.purpose == BookPurpose.migration and book.direction == BookDirection.credit
    assert book.status == BookStatus.queued and book.amount_kobo == 500_000
    m = _migration_row(env)
    assert m.status == MigrationStatus.staged and m.amount_kobo == 500_000
    assert m.book_transfer_id == book.id
    tx = env.db.get(Transaction, book.transaction_id)
    assert tx.type == TransactionType.migration and tx.status == TransactionStatus.processing
    assert _enabled.sent == [str(book.id)]  # sent only after the commit


async def test_not_active_anchor_noop(env, _enabled):
    env.db.query(AnchorAccount).update({"status": AnchorAccountStatus.kyc_pending})
    env.db.commit()
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.not_active
    assert _wallet(env).provider is WalletProvider.paystack
    assert env.db.query(AnchorWalletMigration).count() == 0 and _enabled.sent == []


async def test_already_anchor_noop(db_session, fake_redis, _enabled):
    env = _make_env(db_session, fake_redis, provider=WalletProvider.anchor)
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.not_paystack
    assert env.db.query(AnchorWalletMigration).count() == 0 and _enabled.sent == []
    assert not _wallet(env).spend_locked


@pytest.mark.parametrize(
    ("tx_type", "status"),
    [
        (TransactionType.airtime, TransactionStatus.pending),
        (TransactionType.data, TransactionStatus.processing),
        (TransactionType.wallet_funding, TransactionStatus.pending),
        (TransactionType.gift_card, TransactionStatus.processing),
    ],
)
async def test_in_flight_paystack_tx_skipped(env, _enabled, tx_type, status):
    tx = TransactionService(db=env.db).create(
        user_id=env.user.id, type=tx_type, amount=Decimal("100.00")
    )
    if status is not TransactionStatus.pending:
        TransactionService(db=env.db).transition(tx, to_status=status, reason="t")
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.in_flight
    w = _wallet(env)
    assert w.provider is WalletProvider.paystack and not w.spend_locked
    assert _enabled.sent == [] and _book_rows(env) == []
    row = _migration_row(env)
    assert row.status == MigrationStatus.retrying and row.attempts == 1
    assert row.amount_kobo == 0 and row.book_transfer_id is None
    # once it resolves, the next run moves the money
    env.db.refresh(tx)
    TransactionService(db=env.db).transition(
        tx,
        to_status=TransactionStatus.success
        if tx.status == TransactionStatus.processing
        else TransactionStatus.failed,
        reason="t",
    )
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.staged


async def test_rerun_same_user_one_row(env, _enabled):
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.staged
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.already_migrated
    assert len(_book_rows(env)) == 1 and env.db.query(AnchorWalletMigration).count() == 1
    assert len(_enabled.sent) == 1


async def test_two_racing_calls_stage_once(env, _enabled):
    outcomes = await asyncio.gather(env.mig.migrate(env.user.id), env.mig.migrate(env.user.id))
    assert list(outcomes).count(MigrationOutcome.staged) == 1
    assert len(_book_rows(env)) == 1 and len(_enabled.sent) == 1


async def test_wallet_created_on_anchor_when_none_exists(db_session, fake_redis):
    env = _make_env(db_session, fake_redis)
    env.db.query(Wallet).delete()
    env.db.commit()
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.completed_zero
    w = _wallet(env)
    assert w.provider is WalletProvider.anchor and w.balance == 0


# ── Anchor already holds money (review fix) ─────────────────────────────────


async def _inbound(env, kobo, *, apply):
    """An inbound transfer Anchor holds; ``apply`` also credits the mirror."""
    from app.services.anchor_inbound_service import AnchorInboundService

    iid = env.fake.add_inbound(DEP, kobo)
    if apply:
        res = await AnchorInboundService(env.db, env.fake).apply(iid, source="reconcile")
        assert res.outcome.value == "credited"
        env.db.commit()
    return iid


async def test_stages_only_the_difference_when_inbound_already_applied(env, _enabled):
    await _inbound(env, 100_000, apply=True)  # 1,000 naira in both Anchor and the mirror
    assert _wallet(env).balance == Decimal("6000.00")
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.staged
    (book,) = _book_rows(env)
    assert book.amount_kobo == 500_000  # P, not P + X
    assert _migration_row(env).amount_kobo == 500_000
    assert env.db.get(Transaction, book.transaction_id).amount == Decimal("5000.00")
    assert _wallet(env).balance == Decimal("6000.00")
    assert await env.money.settle(book.id) is SettleOutcome.completed
    assert env.fake._balances[DEP] == 600_000 == int(_wallet(env).balance * 100)


async def test_inbound_unapplied_at_migration_waits_then_lands_once_and_ends_equal(env, _enabled):
    from app.services.anchor_inbound_service import AnchorInboundService

    iid = await _inbound(env, 100_000, apply=False)  # Anchor holds X, mirror does not
    assert env.fake._balances[DEP] == 100_000
    # lead ruling: Anchor must equal the applied inbound money, so this waits
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.balance_mismatch
    assert _book_rows(env) == [] and _enabled.sent == []
    # the webhook (or the backstop) lands the inbound, any number of times
    svc = AnchorInboundService(env.db, env.fake)
    first = await svc.apply(iid, source="webhook")
    env.db.commit()
    second = await svc.apply(iid, source="reconcile")
    env.db.commit()
    assert first.outcome.value == "credited" and second.outcome.value == "already_applied"
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.staged
    (book,) = _book_rows(env)
    assert book.amount_kobo == 500_000
    assert await env.money.settle(book.id) is SettleOutcome.completed
    assert _wallet(env).balance == Decimal("6000.00")
    assert env.fake._balances[DEP] == 600_000  # mirror == Anchor
    assert _migration_row(env).status == MigrationStatus.completed


async def test_all_mirror_is_applied_inbound_flips_and_completes_no_outbox(db_session, fake_redis, _enabled):
    env = _make_env(db_session, fake_redis, balance="0.00")
    await _inbound(env, 100_000, apply=True)
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.completed_zero
    w = _wallet(env)
    assert w.provider is WalletProvider.anchor and not w.spend_locked
    assert _migration_row(env).amount_kobo == 0 and _book_rows(env) == []
    assert _enabled.sent == []


async def test_negative_delta_not_migrated_and_logged(db_session, fake_redis, caplog, _enabled):
    env = _make_env(db_session, fake_redis, balance="0.00")
    await _inbound(env, 100_000, apply=True)
    env.db.query(Wallet).update({"balance": Decimal("400.00")})  # spent on the Paystack rail
    env.db.commit()
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.negative_delta
    assert "anchor_migration_negative_delta" in caplog.text
    assert _wallet(env).provider is WalletProvider.paystack
    assert _enabled.sent == [] and _book_rows(env) == []
    assert _migration_row(env).status == MigrationStatus.retrying


async def test_anchor_below_applied_inbound_is_a_retryable_mismatch(env, caplog, _enabled):
    await _inbound(env, 100_000, apply=True)
    env.fake.set_balance(DEP, 50_000)  # money left the deposit account
    out = await env.mig.migrate(env.user.id)
    assert out is MigrationOutcome.balance_mismatch and out in RETRYABLE
    assert "anchor_migration_balance_mismatch" in caplog.text
    assert _wallet(env).provider is WalletProvider.paystack
    row = _migration_row(env)
    assert row.status == MigrationStatus.retrying and row.attempts == 1
    assert _book_rows(env) == []


async def test_external_master_credit_is_counted_as_applied(env, _enabled):
    """L12: a Master credit on a Paystack wallet credits the mirror and Anchor
    both, so migration must stage only the Paystack part."""
    env.fake.set_balance(MASTER, 10_000_000)
    t = await env.fake.create_book_transfer(
        source_account_id=MASTER,
        destination_account_id=DEP,
        amount_kobo=70_000,
        reference="ext-credit-1",
        reason="x",
    )
    assert await env.money.apply_external_credit(t) is SettleOutcome.completed
    assert _wallet(env).balance == Decimal("5700.00")
    assert env.fake._balances[DEP] == 70_000
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.staged
    (book,) = _book_rows(env)
    assert book.amount_kobo == 500_000


async def test_dva_forward_rows_are_not_counted_as_applied(env, _enabled):
    from app.db.models.payment import Payment

    tx = TransactionService(db=env.db).create(
        user_id=env.user.id,
        type=TransactionType.wallet_funding,
        amount=Decimal("300.00"),
        meta={"forwarded_to_anchor": True},
    )
    TransactionService(db=env.db).transition(tx, to_status=TransactionStatus.success, reason="t")
    env.db.add(
        Payment(
            transaction_id=tx.id,
            provider="anchor",
            provider_reference="anchor_bk:fwd-1",
            status="success",
        )
    )
    env.db.commit()
    from app.services.wallet_migration_service import applied_inbound_kobo

    assert applied_inbound_kobo(env.db, env.user.id) == 0


def _levy(env, kobo):
    tx = TransactionService(db=env.db).create(
        user_id=env.user.id, type=TransactionType.levy, amount=Decimal(kobo) / 100
    )
    TransactionService(db=env.db).transition(tx, to_status=TransactionStatus.success, reason="t")
    env.db.commit()


async def test_modelled_levy_deduction_matches_and_migrates(db_session, fake_redis, _enabled):
    env = _make_env(db_session, fake_redis, balance="0.00")
    await _inbound(env, 1_000_000, apply=True)  # 10,000 naira in both
    # Anchor takes a 50 naira stamp duty; phase 6 recorded it as a levy row and
    # a mirror debit, so mirror and Anchor both sit at 9,950
    _levy(env, 5_000)
    env.db.query(Wallet).update({"balance": Decimal("9950.00")})
    env.db.commit()
    env.fake.set_balance(DEP, 995_000)
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.completed_zero
    assert _book_rows(env) == []


async def test_unknown_extra_anchor_money_mismatches_then_needs_ops(env, caplog, _enabled):
    from app.services.wallet_migration_service import MAX_FAILED_ATTEMPTS

    env.fake.set_balance(DEP, 123_456)  # money we cannot explain
    for i in range(MAX_FAILED_ATTEMPTS - 1):
        out = await env.mig.migrate(env.user.id)
        assert out is MigrationOutcome.balance_mismatch and out in RETRYABLE
        assert _migration_row(env).attempts == i + 1
    assert "anchor_migration_needs_ops" not in caplog.text
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.needs_ops
    assert "anchor_migration_needs_ops" in caplog.text
    row = _migration_row(env)
    assert row.status == MigrationStatus.needs_ops and row.attempts == MAX_FAILED_ATTEMPTS
    assert MigrationOutcome.needs_ops not in RETRYABLE
    # parked: later passes (task, script) stage nothing, even if Anchor now matches
    env.fake.set_balance(DEP, 0)
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.needs_ops
    assert _book_rows(env) == [] and _enabled.sent == []
    assert _wallet(env).provider is WalletProvider.paystack
    assert env.db.query(AnchorWalletMigration).filter_by(user_id=env.user.id).count() == 1


async def test_retrying_row_is_finished_in_place_never_two_rows(env, _enabled):
    env.fake.set_balance(DEP, 777)
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.balance_mismatch
    env.fake.set_balance(DEP, 0)
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.staged
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.already_migrated
    assert env.db.query(AnchorWalletMigration).filter_by(user_id=env.user.id).count() == 1
    assert len(_book_rows(env)) == 1
    assert _migration_row(env).status == MigrationStatus.staged


async def test_open_anchor_book_row_skips_retryable(env, _enabled):
    tx = TransactionService(db=env.db).create(
        user_id=env.user.id, type=TransactionType.airtime, amount=Decimal("100.00")
    )
    env.db.add(
        AnchorBookTransfer(
            user_id=env.user.id,
            transaction_id=tx.id,
            direction=BookDirection.debit,
            purpose=BookPurpose.purchase,
            status=BookStatus.queued,
            amount_kobo=10_000,
            base_reference="ref-open-1",
        )
    )
    TransactionService(db=env.db).transition(tx, to_status=TransactionStatus.failed, reason="t")
    env.db.commit()
    out = await env.mig.migrate(env.user.id)
    assert out is MigrationOutcome.anchor_rows_open and out in RETRYABLE
    assert _wallet(env).provider is WalletProvider.paystack
    env.db.query(AnchorBookTransfer).update({"status": BookStatus.completed})
    env.db.commit()
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.staged


async def test_mirror_moving_during_the_anchor_fetch_is_retried(env, _enabled):
    real = env.fake.get_balance

    async def moving(account_id):
        out = await real(account_id)
        env.db.query(Wallet).update({"balance": Decimal("5100.00")})
        env.db.commit()
        return out

    env.fake.get_balance = moving
    out = await env.mig.migrate(env.user.id)
    assert out is MigrationOutcome.busy and out in RETRYABLE
    assert _wallet(env).provider is WalletProvider.paystack
    assert env.db.query(AnchorWalletMigration).count() == 0


async def test_anchor_balance_fetch_failure_is_retryable(env, _enabled):
    async def boom(account_id):
        raise RuntimeError("down")

    env.fake.get_balance = boom
    out = await env.mig.migrate(env.user.id)
    assert out is MigrationOutcome.anchor_unavailable and out in RETRYABLE
    assert _wallet(env).provider is WalletProvider.paystack


def _funding(env, *, channel, age_hours):
    tx = TransactionService(db=env.db).create(
        user_id=env.user.id,
        type=TransactionType.wallet_funding,
        amount=Decimal("100.00"),
        meta={"funding_channel": channel} if channel else {},
    )
    env.db.query(Transaction).filter_by(id=tx.id).update(
        {"created_at": datetime.now(UTC) - timedelta(hours=age_hours)}
    )
    env.db.commit()


async def test_abandoned_card_checkout_older_than_a_day_does_not_block(env, _enabled):
    _funding(env, channel=None, age_hours=25)
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.staged


@pytest.mark.parametrize(("channel", "age"), [(None, 2), ("dedicated_nuban", 48)])
async def test_fresh_card_or_old_dva_funding_still_blocks(env, _enabled, channel, age):
    _funding(env, channel=channel, age_hours=age)
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.in_flight


# ── settle ──────────────────────────────────────────────────────────────────


async def _staged(env):
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.staged
    (book,) = _book_rows(env)
    return book.id


async def test_completion_does_not_change_mirror(env):
    rid = await _staged(env)
    assert await env.money.settle(rid) is SettleOutcome.completed
    w = _wallet(env)
    assert w.balance == Decimal("5000.00")  # not credited a second time
    assert not w.spend_locked and w.spend_locked_reason is None
    (book,) = _book_rows(env)
    assert book.status == BookStatus.completed
    key = f"anchor_bk:{book.anchor_transfer_id}"
    pay = env.db.query(Payment).filter_by(provider_reference=key).one()
    assert pay.provider == "anchor"
    assert env.db.query(WalletCreditKey).filter_by(key=key).count() == 0
    m = _migration_row(env)
    assert m.status == MigrationStatus.completed and m.completed_at is not None
    tx = env.db.get(Transaction, book.transaction_id)
    assert tx.status == TransactionStatus.success
    assert env.fake._balances[DEP] == 500_000
    assert env.fake._balances[MASTER] == 100_000_000 - 500_000
    # a second settle is a no-op
    assert await env.money.settle(rid) is SettleOutcome.already_applied
    assert _wallet(env).balance == Decimal("5000.00")


async def test_completion_clears_only_migrating_lock(env):
    rid = await _staged(env)
    w = _wallet(env)
    w.spend_locked_reason = SpendLockReason.over_cap  # someone else's lock
    env.db.commit()
    assert await env.money.settle(rid) is SettleOutcome.completed
    w = _wallet(env)
    assert w.spend_locked and w.spend_locked_reason == SpendLockReason.over_cap


async def test_completion_hands_lock_to_over_cap_when_balance_above_cap(db_session, fake_redis):
    env = _make_env(db_session, fake_redis, balance="400000.00")  # tier 1 cap is 300,000
    rid = await _staged(env)
    assert await env.money.settle(rid) is SettleOutcome.completed
    w = _wallet(env)
    assert w.spend_locked and w.spend_locked_reason == SpendLockReason.over_cap
    assert w.balance == Decimal("400000.00")


async def test_credit_while_migrating_keeps_migrating_reason(env):
    await _staged(env)
    WalletService(db=env.db).credit(
        user_id=env.user.id,
        amount=Decimal("400000.00"),
        over_cap=OverCapPolicy.LOCK,
    )
    assert _wallet(env).spend_locked_reason == SpendLockReason.migrating


async def test_failed_retries_new_reference_and_alerts_on_fifth(env, caplog):
    env.fake.set_balance(MASTER, 0)
    rid = await _staged(env)
    alerts = []
    for _ in range(5):
        env.clock["now"] += timedelta(minutes=16)
        caplog.clear()
        assert await env.money.settle(rid) is SettleOutcome.rescheduled
        alerts.append("anchor_migration_stuck" in caplog.text)
    assert alerts == [False, False, False, False, True]
    assert "anchor_book_credit_stuck" not in caplog.text
    (book,) = _book_rows(env)
    assert book.status == BookStatus.queued and book.last_attempt == 5
    assert _wallet(env).spend_locked_reason == SpendLockReason.migrating
    assert _migration_row(env).status == MigrationStatus.staged
    base = env.db.get(Transaction, book.transaction_id).reference.lower() + "-c"
    assert set(env.fake._transfers) == {f"{base}-a{n}" for n in range(1, 6)}


async def test_master_short_retries(env):
    env.fake.set_balance(MASTER, 100)  # short
    rid = await _staged(env)
    assert await env.money.settle(rid) is SettleOutcome.rescheduled
    (book,) = _book_rows(env)
    assert book.failure_reason == "INSUFFICIENT_BALANCE"
    assert _wallet(env).balance == Decimal("5000.00") and _wallet(env).spend_locked
    env.fake.set_balance(MASTER, 10_000_000)  # ops funds Master
    env.clock["now"] += timedelta(seconds=31)
    assert await env.money.settle(rid) is SettleOutcome.completed
    assert _migration_row(env).status == MigrationStatus.completed
    assert not _wallet(env).spend_locked


def test_kyc_upgrade_keeps_migrating_lock(env):
    asyncio.run(env.mig.migrate(env.user.id))
    env.db.query(User).update({"kyc_level": KycLevel.tier_3})
    env.db.commit()
    assert WalletService(db=env.db).clear_spend_lock_if_within_cap(user_id=env.user.id) is False
    w = _wallet(env)
    assert w.spend_locked and w.spend_locked_reason == SpendLockReason.migrating


# ── auto-migrate on activation ──────────────────────────────────────────────

ADDR = AddressIn(line1="12 Marina Road", city="Ikeja", state="Lagos")


@pytest.fixture
def _pii(monkeypatch):
    monkeypatch.setattr(
        settings, "PII_ENCRYPTION_KEYS", "k1:" + base64.b64encode(b"\x01" * 32).decode()
    )
    monkeypatch.setattr(settings, "PII_ACTIVE_KEY_ID", "k1")
    monkeypatch.setattr("app.workers.tasks.notification_tasks.dispatch_delay", lambda **kw: None)


def _activating_user(db, balance):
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
    db.add(Wallet(user_id=u.id, balance=Decimal(balance), balance_cap=Decimal("300000")))
    db.commit()
    return u


def _activate(db, user, client):
    svc = AnchorAccountService(db, client)
    svc.ensure_row(user, address=ADDR, gender=None)
    acct = asyncio.run(svc.advance(user.id))
    assert acct.status == AnchorAccountStatus.active
    db.expire_all()


async def test_activation_migrates_existing_balance(db_session, fake_redis, _pii, _enabled):
    from app.workers.tasks.anchor_tasks import migrate_wallet_impl

    user = _activating_user(db_session, "250.00")
    fake = FakeAnchorClient()
    fake.add_org_account(MASTER, "MASTER")
    fake.set_balance(MASTER, 10_000_000)
    await asyncio.to_thread(_activate, db_session, user, fake)
    # activation only queues the move; nothing was flipped inline
    assert _enabled.migrate_calls == [str(user.id)]
    assert (
        db_session.query(Wallet).filter_by(user_id=user.id).one().provider
        is WalletProvider.paystack
    )
    assert await migrate_wallet_impl(db_session, fake, fake_redis, user.id) == "staged"
    db_session.expire_all()
    w = db_session.query(Wallet).filter_by(user_id=user.id).one()
    assert w.provider is WalletProvider.anchor and w.balance == Decimal("250.00")
    assert w.spend_locked_reason == SpendLockReason.migrating
    assert (
        db_session.query(AnchorBookTransfer).filter_by(user_id=user.id).one().amount_kobo == 25_000
    )


async def test_activation_with_live_dva_still_migrates(db_session, fake_redis, _pii, _enabled):
    from app.workers.tasks.anchor_tasks import migrate_wallet_impl

    user = _activating_user(db_session, "250.00")
    db_session.add(
        VirtualAccount(
            user_id=user.id,
            paystack_customer_code=f"CUS_{uuid4().hex[:8]}",
            status=VirtualAccountStatus.active,
        )
    )
    db_session.commit()
    fake = FakeAnchorClient()
    fake.add_org_account(MASTER, "MASTER")
    fake.set_balance(MASTER, 10_000_000)
    await asyncio.to_thread(_activate, db_session, user, fake)
    assert _enabled.migrate_calls == [str(user.id)]
    assert await migrate_wallet_impl(db_session, fake, fake_redis, user.id) == "staged"
    db_session.expire_all()
    assert (
        db_session.query(Wallet).filter_by(user_id=user.id).one().provider is WalletProvider.anchor
    )


# ── L14: the moved notice, once per user ─────────────────────────────────────


@pytest.fixture
def moved_calls(monkeypatch):
    from app.workers.tasks import notification_tasks

    calls: list[dict] = []
    monkeypatch.setattr(notification_tasks, "dispatch_delay", lambda **kw: calls.append(kw))
    return calls


async def test_settled_migration_sends_the_moved_notice_once(env, _enabled, moved_calls):
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.staged
    assert moved_calls == []  # nothing until the money is at Anchor
    (book,) = _book_rows(env)
    assert await env.money.settle(book.id) is SettleOutcome.completed
    assert [c["event"].value for c in moved_calls] == ["anchor_account_moved"]
    assert moved_calls[0]["user_id"] == str(env.user.id)
    assert _migration_row(env).notified_at is not None
    assert await env.money.settle(book.id) is SettleOutcome.already_applied  # a replay
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.already_migrated
    assert len(moved_calls) == 1


async def test_zero_balance_migration_sends_the_moved_notice_at_once(env, _enabled, moved_calls):
    env.db.query(Wallet).update({"balance": Decimal("0.00")})
    env.db.commit()
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.completed_zero
    assert [c["event"].value for c in moved_calls] == ["anchor_account_moved"]
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.already_migrated
    assert len(moved_calls) == 1


async def test_in_flight_is_counted_then_needs_ops_at_the_cap(env, caplog, _enabled):
    from app.services.wallet_migration_service import MAX_FAILED_ATTEMPTS

    TransactionService(db=env.db).create(
        user_id=env.user.id, type=TransactionType.gift_card, amount=Decimal("100.00")
    )
    for _ in range(MAX_FAILED_ATTEMPTS - 1):
        assert await env.mig.migrate(env.user.id) is MigrationOutcome.in_flight
    assert _migration_row(env).status == MigrationStatus.retrying
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.needs_ops
    row = _migration_row(env)
    assert row.status == MigrationStatus.needs_ops and row.attempts == MAX_FAILED_ATTEMPTS
    assert "anchor_migration_needs_ops" in caplog.text
    assert _book_rows(env) == [] and _wallet(env).provider is WalletProvider.paystack
    assert env.db.query(AnchorWalletMigration).filter_by(user_id=env.user.id).count() == 1


async def test_in_flight_then_cleared_finishes_the_same_row(env, _enabled):
    tx = TransactionService(db=env.db).create(
        user_id=env.user.id, type=TransactionType.airtime, amount=Decimal("100.00")
    )
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.in_flight
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.in_flight
    TransactionService(db=env.db).transition(tx, to_status=TransactionStatus.failed, reason="t")
    env.db.commit()
    assert await env.mig.migrate(env.user.id) is MigrationOutcome.staged
    assert env.db.query(AnchorWalletMigration).filter_by(user_id=env.user.id).count() == 1
    row = _migration_row(env)
    assert row.status == MigrationStatus.staged and row.attempts == 2
    assert row.amount_kobo > 0 and len(_book_rows(env)) == 1

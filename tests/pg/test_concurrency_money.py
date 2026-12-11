"""Two real sessions, two threads, one barrier right before the critical section.

What each test proves is the DATABASE outcome (rows, balances), not who happened
to win: the winner is whichever thread Postgres lets in first.
"""

import asyncio
import threading
import time
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models._enums import (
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
from app.db.models.anchor_nip_transfer import AnchorNipTransfer
from app.db.models.anchor_wallet_migration import AnchorWalletMigration
from app.db.models.app_setting import AppSetting
from app.db.models.payment import Payment
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.models.wallet_credit_key import WalletCreditKey
from app.services.anchor_bank_transfer_service import NipSettleOutcome
from app.services.anchor_money_service import (
    AnchorMoneyService,
    DebitOutcome,
    P2POutcome,
    SettleOutcome,
)
from app.services.bank_transfer_lookup_service import BeneficiaryRef
from app.services.transaction_service import TransactionService
from app.services.wallet_migration_service import MigrationOutcome, WalletMigrationService
from app.services.wallet_service import OverCapPolicy, WalletService

pytestmark = pytest.mark.pg

DEP_A, DEP_B = "dep-acct-a", "dep-acct-b"
MASTER = "master-acct-0001"
_WAIT = 20  # seconds a racer waits on a handshake event
BEN = BeneficiaryRef(
    bank_code="000014",
    account_number="0123456789",
    account_name="ZZTESTNAME ZZSURNAME",
    bank_name="ACCESS BANK",
)


# ── seeding (committed through its own session, like production data) ───────


def mk_user(s, dep, number, balance, *, provider=WalletProvider.anchor, first="Ada", last="Obi"):
    u = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Signup Name",
        password_hash="x",
        kyc_level=KycLevel.tier_2,
    )
    s.add(u)
    s.commit()
    s.add(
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
    s.add(
        Wallet(
            user_id=u.id,
            balance=Decimal(balance),
            balance_cap=Decimal("5000000.00"),
            provider=provider,
        )
    )
    s.commit()
    return u.id


def seed_anchor(fake, **balances_kobo):
    fake.add_org_account(MASTER, "MASTER")
    fake.set_balance(MASTER, 100_000_000)
    for acct, kobo in balances_kobo.items():
        fake.set_balance(acct.replace("_", "-"), kobo)


def make_tx(s, user_id, amount, type_=TransactionType.airtime):
    tx = TransactionService(db=s).create(user_id=user_id, type=type_, amount=Decimal(amount))
    return tx.id


def check(pg):
    """A fresh session for assertions: never sees a racer's identity map."""
    return pg.factory()


def mirror(s, user_id) -> Decimal:
    return s.execute(select(Wallet.balance).where(Wallet.user_id == user_id)).scalar_one()


def count(s, model, *where) -> int:
    return s.execute(select(func.count()).select_from(model).where(*where)).scalar_one()


async def drain(pg, fake, redis, *, passes=4):
    """Land every open outbox row, as the worker would."""
    s = pg.factory()
    try:
        svc = AnchorMoneyService(s, fake, redis)
        for _ in range(passes):
            ids = (
                s.execute(
                    select(AnchorBookTransfer.id).where(
                        AnchorBookTransfer.status.in_([BookStatus.queued, BookStatus.sending])
                    )
                )
                .scalars()
                .all()
            )
            s.rollback()
            if not ids:
                return
            for rid in ids:
                await svc.settle(rid)
    finally:
        s.close()


def fresh_redis():
    from fakeredis import FakeServer
    from fakeredis.aioredis import FakeRedis

    return FakeRedis(server=FakeServer(), decode_responses=True)


# ── 1. two purchases, one user ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "anchor_kobo",
    [
        pytest.param(500_000, id="anchor_equals_mirror"),
        # Anchor can pay both, so only the mirror's wallet row lock stops a
        # second mirror debit: the mirror must never go negative or debit twice.
        pytest.param(1_000_000, id="anchor_has_surplus"),
    ],
)
def test_two_purchases_same_user_one_wins_mirror_consistent(pg, fake_anchor, race, anchor_kobo):
    s = pg.factory()
    uid = mk_user(s, DEP_A, "5500000001", "5000.00")
    tx_ids = [make_tx(s, uid, "3000.00"), make_tx(s, uid, "3000.00")]
    s.close()
    seed_anchor(fake_anchor, dep_acct_a=anchor_kobo)

    def purchase(tx_id):
        async def job(r):
            tx = r.session.get(Transaction, tx_id)
            svc = AnchorMoneyService(r.session, fake_anchor, r.redis)
            r.sync()
            return await svc.debit_for_purchase(tx)

        return job

    out = race(*(purchase(t) for t in tx_ids))

    assert all(o.error is None for o in out), [o.error for o in out]
    done = [o for o in out if o.value.outcome is DebitOutcome.completed]
    assert len(done) == 1
    c = check(pg)
    assert mirror(c, uid) == Decimal("2000.00")  # one debit, never negative
    assert count(c, AnchorBookTransfer, AnchorBookTransfer.status == BookStatus.completed) == 1
    assert count(c, Payment, Payment.provider == "anchor") == 1
    assert (
        count(
            c,
            Transaction,
            Transaction.user_id == uid,
            Transaction.status == TransactionStatus.processing,
        )
        == 1
    )
    if anchor_kobo == 500_000:
        # Anchor agrees with the mirror: the loser was declined, nothing else moved.
        assert fake_anchor._balances[DEP_A] == 200_000
    c.close()


# ── 2. P2P against a purchase ────────────────────────────────────────────────


def test_p2p_and_purchase_race_one_wins(pg, fake_anchor, race):
    s = pg.factory()
    a = mk_user(s, DEP_A, "5500000001", "5000.00")
    b = mk_user(s, DEP_B, "5500000002", "100.00", first="Bola", last="Ade")
    tx_id = make_tx(s, a, "3000.00")
    s.close()
    seed_anchor(fake_anchor, dep_acct_a=500_000, dep_acct_b=10_000)

    async def p2p(r):
        svc = AnchorMoneyService(r.session, fake_anchor, r.redis)
        r.sync()
        return await svc.send_p2p(
            sender_id=a,
            recipient_id=b,
            amount=Decimal("3000.00"),
            narration=None,
            idem_key="pg-race",
        )

    async def purchase(r):
        tx = r.session.get(Transaction, tx_id)
        svc = AnchorMoneyService(r.session, fake_anchor, r.redis)
        r.sync()
        return await svc.debit_for_purchase(tx)

    p, d = race(p2p, purchase)

    p2p_won = p.error is None and p.value.outcome is P2POutcome.completed
    buy_won = d.error is None and d.value.outcome is DebitOutcome.completed
    assert p2p_won != buy_won, (p.value, p.error, d.value, d.error)
    c = check(pg)
    assert mirror(c, a) == Decimal("2000.00")  # exactly one 3,000 left the sender
    assert mirror(c, b) == Decimal("3100.00" if p2p_won else "100.00")
    assert fake_anchor._balances[DEP_A] == 200_000
    assert count(c, AnchorBookTransfer, AnchorBookTransfer.status == BookStatus.completed) == 1
    c.close()


# ── 3. the migration twice ───────────────────────────────────────────────────


def test_migrate_twice_concurrently_one_outbox_row(pg, fake_anchor, race, _pg_money_env):
    s = pg.factory()
    uid = mk_user(s, DEP_A, "5500000001", "5000.00", provider=WalletProvider.paystack)
    s.close()
    seed_anchor(fake_anchor, dep_acct_a=0)

    async def migrate(r):
        svc = WalletMigrationService(r.session, fake_anchor, r.redis)
        r.sync()
        return await svc.migrate(uid)

    out = race(migrate, migrate)

    assert all(o.error is None for o in out), [o.error for o in out]
    results = [o.value for o in out]
    assert results.count(MigrationOutcome.staged) == 1, results
    c = check(pg)
    assert count(c, AnchorWalletMigration, AnchorWalletMigration.user_id == uid) == 1
    assert count(c, AnchorBookTransfer, AnchorBookTransfer.purpose == BookPurpose.migration) == 1
    assert count(c, Transaction, Transaction.type == TransactionType.migration) == 1
    assert len(_pg_money_env.outbox) == 1
    w = c.execute(select(Wallet).where(Wallet.user_id == uid)).scalar_one()
    assert w.balance == Decimal("5000.00")  # a migration never touches the mirror
    assert w.provider == WalletProvider.anchor
    assert w.spend_locked and w.spend_locked_reason == SpendLockReason.migrating
    c.close()


# ── 4. a late DVA credit against the migration ───────────────────────────────


def dva_credit(session, user_id, amount, start_hook=None) -> str:
    """The money block of the Paystack DVA webhook (webhooks.py, dedicated_nuban):
    create the funding tx, forward it if the wallet now lives on Anchor, else
    credit the mirror. Same service calls, same order, one commit."""
    if start_hook is not None:
        start_hook()
    tx_svc = TransactionService(db=session)
    tx = tx_svc.create(
        user_id=user_id,
        type=TransactionType.wallet_funding,
        amount=Decimal(amount),
        meta={"funding_channel": "dedicated_nuban"},
    )
    if AnchorMoneyService(session, None, None).forward_dva_credit(tx):
        return "forwarded"
    WalletService(db=session).credit(
        user_id=user_id,
        amount=Decimal(amount),
        over_cap=OverCapPolicy.LOCK,
        idempotency_key=tx.reference,
    )
    tx_svc.transition(tx, to_status=TransactionStatus.success, reason="paystack.webhook")
    session.commit()
    return "credited"


def test_dva_forward_and_migration_race_balance_correct(pg, fake_anchor, race):
    s = pg.factory()
    uid = mk_user(s, DEP_A, "5500000001", "5000.00", provider=WalletProvider.paystack)
    s.close()
    seed_anchor(fake_anchor, dep_acct_a=0)

    # The barrier is NOT at thread start. Migrate has already passed its in-flight
    # check, read the mirror and fetched the Anchor balance, and waits right
    # before its wallet row lock; the webhook waits at its first step. Both are
    # released together, so the provider decision in forward_dva_credit and the
    # flip in migrate genuinely contend on the wallet FOR UPDATE. (A DVA tx that
    # is already pending is a separate guard: migrate returns in_flight.)
    async def migrate(r):
        svc = WalletMigrationService(r.session, fake_anchor, r.redis)

        async def hook():
            r.sync()

        svc._before_wallet_lock = hook
        return await svc.migrate(uid)

    async def late_dva(r):
        return dva_credit(r.session, uid, "2000.00", start_hook=r.sync)

    mig, dva = race(migrate, late_dva)

    assert mig.error is None and dva.error is None, (mig.error, dva.error)
    assert dva.value in ("forwarded", "credited")

    # Whatever the interleaving, a pass that did not migrate is retried (the
    # batch does exactly this); then everything open lands.
    async def converge():
        redis = fresh_redis()
        c = check(pg)
        # A pass that was busy or saw the webhook's pending tx (in_flight, which
        # leaves a `retrying` row) is simply run again; one that staged is a no-op.
        retry = WalletMigrationService(c, fake_anchor, redis)
        assert await retry.migrate(uid) in (
            MigrationOutcome.staged,
            MigrationOutcome.already_migrated,
        )
        c.close()
        await drain(pg, fake_anchor, redis)
        await redis.aclose()

    asyncio.run(converge())

    c = check(pg)
    # 5,000 migrated + 2,000 late credit: counted once, on both sides.
    assert mirror(c, uid) == Decimal("7000.00")
    assert fake_anchor._balances[DEP_A] == 700_000
    fundings = (
        c.execute(
            select(Transaction).where(
                Transaction.user_id == uid, Transaction.type == TransactionType.wallet_funding
            )
        )
        .scalars()
        .all()
    )
    assert len(fundings) == 1 and fundings[0].status == TransactionStatus.success
    w = c.execute(select(Wallet).where(Wallet.user_id == uid)).scalar_one()
    assert w.provider == WalletProvider.anchor and not w.spend_locked
    assert count(c, AnchorWalletMigration, AnchorWalletMigration.user_id == uid) == 1
    c.close()


# ── 5. the same book row settled twice ───────────────────────────────────────


def test_settle_same_book_row_twice_one_credit(pg, fake_anchor, race):
    s = pg.factory()
    uid = mk_user(s, DEP_A, "5500000001", "100.00")
    tx_svc = TransactionService(db=s)
    tx = tx_svc.create(
        user_id=uid,
        type=TransactionType.wallet_funding,
        amount=Decimal("2000.00"),
        meta={"forwarded_to_anchor": True},
    )
    tx_svc.transition(tx, to_status=TransactionStatus.processing, reason="t")
    row = AnchorMoneyService(s, fake_anchor, None).stage_credit(
        user_id=uid, tx=tx, purpose=BookPurpose.dva_forward, amount=Decimal("2000.00")
    )
    row_id = row.id
    s.commit()
    s.close()
    seed_anchor(fake_anchor, dep_acct_a=0)

    async def settle(r):
        svc = AnchorMoneyService(r.session, fake_anchor, r.redis)
        r.sync()
        return await svc.settle(row_id)

    out = race(settle, settle)

    assert all(o.error is None for o in out), [o.error for o in out]
    results = [o.value for o in out]
    assert results.count(SettleOutcome.completed) == 1, results
    c = check(pg)
    assert mirror(c, uid) == Decimal("2100.00")  # credited once
    assert count(c, WalletCreditKey, WalletCreditKey.key.like("anchor_bk:%")) == 1
    assert count(c, Payment, Payment.provider == "anchor") == 1
    assert fake_anchor._balances[DEP_A] == 200_000  # Anchor moved it once too
    assert c.get(AnchorBookTransfer, row_id).status == BookStatus.completed
    c.close()


# ── 6. NIP failure: webhook and sweep together ───────────────────────────────


def test_settle_nip_webhook_and_sweep_race_one_refund(pg, fake_anchor, race):
    s = pg.factory()
    uid = mk_user(s, DEP_A, "5500000001", "50000.00")
    s.add(AppSetting(key="anchor_bank_out_enabled", value="true"))
    s.commit()
    seed_anchor(fake_anchor, dep_acct_a=5_000_000)

    async def send():
        redis = fresh_redis()
        try:
            return await AnchorMoneyService(s, fake_anchor, redis).send_bank_transfer(
                user_id=uid,
                beneficiary=BEN,
                amount=Decimal("100.00"),
                narration=None,
                expected_fee=Decimal("0.00"),
                idem_key="pg-nip",
            )
        finally:
            await redis.aclose()

    res = asyncio.run(send())
    assert res.outcome.value == "processing"
    nip = s.execute(select(AnchorNipTransfer)).scalar_one()
    nip_id, anchor_id = nip.id, nip.anchor_transfer_id
    assert nip.status == NipStatus.pending
    s.close()
    c = check(pg)
    assert mirror(c, uid) == Decimal("49900.00")
    c.close()
    failed = fake_anchor.settle_nip(anchor_id, "FAILED", "SYSTEM_UNAVAILABLE")

    async def webhook(r):
        svc = AnchorMoneyService(r.session, fake_anchor, r.redis)
        r.sync()
        return svc.settle_nip(nip_id, failed)

    async def sweep(r):
        svc = AnchorMoneyService(r.session, fake_anchor, r.redis)
        r.sync()
        return await svc.sweep_nip_row(nip_id)

    wh, sw = race(webhook, sweep)

    assert wh.error is None and sw.error is None, (wh.error, sw.error)
    outcomes = [wh.value, sw.value]
    assert outcomes.count(NipSettleOutcome.failed) == 1, outcomes

    async def land():
        redis = fresh_redis()
        await drain(pg, fake_anchor, redis)
        await redis.aclose()

    asyncio.run(land())
    c = check(pg)
    assert count(c, WalletCreditKey, WalletCreditKey.key == f"anchor_nip:{nip_id}:refund") == 1
    assert count(c, Transaction, Transaction.type == TransactionType.bank_transfer) == 1
    tx_status = c.execute(
        select(Transaction.status).where(Transaction.type == TransactionType.bank_transfer)
    ).scalar_one()
    assert tx_status == TransactionStatus.refunded
    assert mirror(c, uid) == Decimal("50000.00")  # refunded exactly once
    assert fake_anchor._balances[DEP_A] == 5_000_000
    assert c.get(AnchorNipTransfer, nip_id).status == NipStatus.failed
    c.close()


# ── 7. FOR UPDATE + populate_existing sees what another session committed ────


def test_for_update_populate_existing_sees_committed_balance(pg):
    setup = pg.factory()
    uid = mk_user(setup, DEP_A, "5500000001", "1000.00")
    setup.close()

    # expire_on_commit=False so the second half can show the identity map going stale.
    first = Session(pg.engine, autoflush=False, expire_on_commit=False)
    try:
        mine = first.execute(select(Wallet).where(Wallet.user_id == uid)).scalar_one()
        assert mine.balance == Decimal("1000.00")  # now in this session's identity map

        holding = threading.Event()
        hold_for = 0.6

        def other_session(new_balance: str):
            s = pg.factory()
            s.execute(select(Wallet).where(Wallet.user_id == uid).with_for_update()).scalar_one()
            holding.set()
            time.sleep(hold_for)  # the first session's lock request queues behind this
            s.execute(
                Wallet.__table__.update()
                .where(Wallet.user_id == uid)
                .values(balance=Decimal(new_balance))
            )
            s.commit()
            s.close()

        def locked_read(**opts):
            holding.clear()
            t = threading.Thread(target=other_session, args=(opts.pop("new"),))
            t.start()
            assert holding.wait(10)
            began = time.monotonic()
            row = first.execute(
                select(Wallet)
                .where(Wallet.user_id == uid)
                .with_for_update()
                .execution_options(**opts)
            ).scalar_one()
            waited = time.monotonic() - began
            t.join(10)
            first.commit()  # release our row lock before the next round
            return row, waited

        got, waited = locked_read(new="1500.00", populate_existing=True)
        assert waited >= hold_for * 0.5  # it really queued behind the other session's lock
        assert got is mine and got.balance == Decimal("1500.00")

        # Why populate_existing is mandatory: without it the identity map wins
        # and a locked read still hands back the stale attribute.
        stale, waited = locked_read(new="1700.00")
        assert waited >= hold_for * 0.5
        assert stale is mine and stale.balance == Decimal("1500.00")
        assert first.execute(
            select(Wallet.balance).where(Wallet.user_id == uid)
        ).scalar_one() == Decimal("1700.00")
    finally:
        first.close()


# ── 9. the tx is failed during the Master lookup ─────────────────────────────


@pytest.mark.parametrize("failer", ["committed", "holds_lock"])
def test_debit_tx_failed_during_master_lookup_sends_nothing(
    pg, fake_anchor, race, monkeypatch, failer
):
    """``_debit_locked`` commits to end its read before the Master lookup (an
    HTTP call). A sweeper failing the tx in that window must win: no debit row,
    no book transfer, a clean ``failed``. ``committed``: the failer is done
    before the debit locks the tx. ``holds_lock``: the failer still holds the tx
    row lock when the lookup returns and commits only after it, so the debit
    queues behind the lock and must then see the committed ``failed``."""
    from app.services import anchor_money_service as mod

    s = pg.factory()
    uid = mk_user(s, DEP_A, "5500000001", "5000.00")
    tx_id = make_tx(s, uid, "1000.00")
    s.close()
    seed_anchor(fake_anchor, dep_acct_a=500_000)

    in_lookup = threading.Event()
    failer_ready = threading.Event()  # committed: done; holds_lock: lock held
    lookup_returned = threading.Event()
    committed_at: list[float] = []

    async def slow_lookup(client, redis):
        in_lookup.set()
        assert failer_ready.wait(_WAIT)
        lookup_returned.set()
        return MASTER

    monkeypatch.setattr(mod, "get_master_account_id", slow_lookup)

    async def debit(r):
        tx = r.session.get(Transaction, tx_id)
        svc = AnchorMoneyService(r.session, fake_anchor, r.redis)
        r.sync()
        res = await svc.debit_for_purchase(tx)
        return res, time.monotonic()

    async def sweeper(r):
        r.sync()
        assert in_lookup.wait(_WAIT)
        tx = r.session.execute(
            select(Transaction).where(Transaction.id == tx_id).with_for_update()
        ).scalar_one()
        if failer == "holds_lock":
            failer_ready.set()
            # The lookup has returned while this session still holds the lock:
            # the debit is now on its way into (or queued on) the tx row lock.
            assert lookup_returned.wait(_WAIT)
            time.sleep(0.3)
        TransactionService(db=r.session).transition(
            tx, to_status=TransactionStatus.failed, reason="sweep_stale_pending"
        )
        committed_at.append(time.monotonic())
        failer_ready.set()

    d, sw = race(debit, sweeper)

    assert d.error is None and sw.error is None, (d.error, sw.error)
    res, finished_at = d.value
    assert (res.outcome, res.code) == (DebitOutcome.failed, "payments_unavailable")
    if failer == "holds_lock":
        # The lookup returned before the sweeper committed, yet the debit only
        # finished after that commit: it waited on the tx row lock.
        assert finished_at >= committed_at[0]
    c = check(pg)
    assert count(c, AnchorBookTransfer, AnchorBookTransfer.transaction_id == tx_id) == 0
    assert fake_anchor._transfers == {}
    assert fake_anchor._balances[DEP_A] == 500_000
    assert mirror(c, uid) == Decimal("5000.00")
    assert c.get(Transaction, tx_id).status == TransactionStatus.failed
    c.close()

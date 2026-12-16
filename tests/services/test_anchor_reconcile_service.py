"""AnchorReconcileService: balance comparison, drift list, inbound backstop."""

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from loguru import logger
from sqlalchemy import event

from app.db.models._enums import WalletProvider
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_balance_drift import AnchorBalanceDrift, DriftStatus
from app.db.models.app_setting import AppSetting
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.integrations.anchor.errors import AnchorUnavailable
from app.integrations.anchor.fake import FakeAnchorClient
from app.services.anchor_inbound_service import (
    AnchorInboundService,
    InboundRaceLost,
)
from app.services.anchor_reconcile_service import AnchorReconcileService, ReconcileOutcome

DEP = "dep-acct-0001"
# The fake stamps inbound items "2026-12-03T10:00:00" (naive, UTC).
OLD = datetime(2026, 12, 3, 10, 30, tzinfo=UTC)
YOUNG = datetime(2026, 12, 3, 10, 3, tzinfo=UTC)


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


def _setup(db, *, balance="0.00", provider=WalletProvider.anchor, status=None):
    user = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Ada Grace Obi",
        password_hash="x",
        kyc_level=KycLevel.tier_1,
    )
    db.add(user)
    db.commit()
    acct = AnchorAccount(
        user_id=user.id,
        status=status or AnchorAccountStatus.active,
        deposit_account_id=DEP,
        account_number="5500000001",
    )
    db.add(acct)
    db.add(
        Wallet(
            user_id=user.id,
            balance=Decimal(balance),
            balance_cap=Decimal("300000.00"),
            provider=provider,
        )
    )
    db.commit()
    return user, acct


def _svc(db, fake, now=OLD):
    return AnchorReconcileService(db, fake, now=lambda: now)


def _run(svc, acct):
    return asyncio.run(svc.reconcile_account(acct.id))


def _drifts(db, user):
    db.expire_all()
    return db.query(AnchorBalanceDrift).filter_by(user_id=user.id).all()


def _bal(db, user):
    db.expire_all()
    return db.query(Wallet).filter_by(user_id=user.id).one().balance


def test_match_clears_live_drift(db_session):
    user, acct = _setup(db_session, balance="1000.00")
    fake = FakeAnchorClient()
    fake.set_balance(DEP, 50_000)  # mismatch -> suspect
    assert _run(_svc(db_session, fake), acct) is ReconcileOutcome.drift_suspect
    fake.set_balance(DEP, 100_000)
    assert _run(_svc(db_session, fake), acct) is ReconcileOutcome.matched
    (d,) = _drifts(db_session, user)
    assert d.status is DriftStatus.cleared
    db_session.refresh(acct)
    assert acct.reconciled_at is not None


def test_missed_webhook_credited_by_backstop_then_matched(db_session):
    user, acct = _setup(db_session)
    fake = FakeAnchorClient()
    fake.add_inbound(DEP, 100_000)  # no webhook ever processed
    out = _run(_svc(db_session, fake), acct)
    assert out is ReconcileOutcome.credited_then_matched
    assert _bal(db_session, user) == Decimal("1000.00")
    tx = db_session.query(Transaction).one()
    assert tx.meta["credit_source"] == "reconcile"
    assert _drifts(db_session, user) == []


def test_backstop_skips_inbound_younger_than_5_min(db_session):
    user, acct = _setup(db_session)
    fake = FakeAnchorClient()
    fake.add_inbound(DEP, 100_000)
    out = _run(_svc(db_session, fake, now=YOUNG), acct)
    assert out is ReconcileOutcome.drift_suspect
    assert _bal(db_session, user) == Decimal("0.00")
    assert db_session.query(Transaction).count() == 0


def test_backstop_skips_unparseable_created_at(db_session):
    user, acct = _setup(db_session)
    fake = FakeAnchorClient()
    iid = fake.add_inbound(DEP, 100_000)
    fake._inbound[iid].created_at = "not-a-date"
    assert _run(_svc(db_session, fake), acct) is ReconcileOutcome.drift_suspect
    assert db_session.query(Transaction).count() == 0


def test_reconcile_and_webhook_race_credits_once(db_session):
    user, acct = _setup(db_session)
    fake = FakeAnchorClient()
    fake.add_inbound(DEP, 100_000)
    original = fake.list_inbound_transfers

    async def list_then_webhook_wins(account_id, *, size=20):
        rows = await original(account_id, size=size)
        # The webhook applies the same transfer between our list and our apply.
        await AnchorInboundService(db_session, fake).apply(rows[0].id, source="webhook")
        db_session.commit()
        return rows

    fake.list_inbound_transfers = list_then_webhook_wins
    out = _run(_svc(db_session, fake), acct)
    assert out in (ReconcileOutcome.matched, ReconcileOutcome.credited_then_matched)
    assert _bal(db_session, user) == Decimal("1000.00")
    assert db_session.query(Transaction).count() == 1


def test_race_lost_skips_account_and_retries_next_pass(db_session, monkeypatch):
    user, acct = _setup(db_session)
    fake = FakeAnchorClient()
    fake.add_inbound(DEP, 100_000)

    async def lost(self, inbound_id, *, source):
        self._db.rollback()
        raise InboundRaceLost(inbound_id)

    monkeypatch.setattr(AnchorInboundService, "apply", lost)
    assert _run(_svc(db_session, fake), acct) is ReconcileOutcome.skipped
    assert _drifts(db_session, user) == []
    monkeypatch.undo()
    assert _run(_svc(db_session, fake), acct) is ReconcileOutcome.credited_then_matched


def test_first_mismatch_suspect_no_error_log(db_session, log_lines):
    user, acct = _setup(db_session, balance="1000.00")
    fake = FakeAnchorClient()
    fake.set_balance(DEP, 90_000)
    assert _run(_svc(db_session, fake), acct) is ReconcileOutcome.drift_suspect
    (d,) = _drifts(db_session, user)
    assert d.status is DriftStatus.suspect
    assert d.diff_kobo == -10_000 and d.passes == 1
    assert not [m for lvl, m in log_lines if lvl == "ERROR" and "anchor_drift_open" in m]


def test_second_mismatch_open_logs_error_once(db_session, log_lines):
    user, acct = _setup(db_session, balance="1000.00")
    fake = FakeAnchorClient()
    fake.set_balance(DEP, 90_000)
    svc = _svc(db_session, fake)
    _run(svc, acct)
    assert _run(svc, acct) is ReconcileOutcome.drift_open
    errors = [m for lvl, m in log_lines if lvl == "ERROR" and "anchor_drift_open" in m]
    assert errors == [f"anchor_drift_open user_id={user.id} diff_kobo=-10000"]
    (d,) = _drifts(db_session, user)
    assert d.status is DriftStatus.open and d.passes == 2
    # Same diff on a third pass: still open, no new error line.
    assert _run(svc, acct) is ReconcileOutcome.drift_open
    assert len([m for lvl, m in log_lines if lvl == "ERROR" and "anchor_drift_open" in m]) == 1
    (d,) = _drifts(db_session, user)
    assert d.passes == 3
    # Diff changes: logged again.
    fake.set_balance(DEP, 80_000)
    _run(svc, acct)
    assert len([m for lvl, m in log_lines if lvl == "ERROR" and "anchor_drift_open" in m]) == 2
    assert len(_drifts(db_session, user)) == 1


def test_drift_never_changes_wallet_balance(db_session):
    # Card top-up on an anchor wallet: the mirror is higher than Anchor.
    user, acct = _setup(db_session, balance="1500.00")
    fake = FakeAnchorClient()
    fake.set_balance(DEP, 100_000)
    svc = _svc(db_session, fake)
    _run(svc, acct)
    _run(svc, acct)
    assert _bal(db_session, user) == Decimal("1500.00")
    assert db_session.query(Transaction).count() == 0
    (d,) = _drifts(db_session, user)
    assert d.diff_kobo == -50_000 and d.mirror_kobo == 150_000


def test_paystack_wallet_gets_no_drift_row(db_session):
    user, acct = _setup(db_session, provider=WalletProvider.paystack)
    fake = FakeAnchorClient()
    fake.set_balance(DEP, 100_000)
    assert _run(_svc(db_session, fake), acct) is ReconcileOutcome.backstop_only
    assert _drifts(db_session, user) == []
    db_session.refresh(acct)
    assert acct.reconciled_at is not None


def test_paystack_wallet_missed_inbound_credited_by_backstop_no_drift(db_session):
    user, acct = _setup(db_session, provider=WalletProvider.paystack)
    fake = FakeAnchorClient()
    fake.add_inbound(DEP, 100_000)  # webhook path failed for good
    assert _run(_svc(db_session, fake), acct) is ReconcileOutcome.backstop_only
    assert _bal(db_session, user) == Decimal("1000.00")
    assert db_session.query(Transaction).one().meta["credit_source"] == "reconcile"
    assert _drifts(db_session, user) == []
    # exactly once: a second pass credits nothing more
    _run(_svc(db_session, fake), acct)
    assert _bal(db_session, user) == Decimal("1000.00")
    assert db_session.query(Transaction).count() == 1


def test_anchor_wallet_backstop_runs_when_balance_equals_mirror(db_session):
    # Mirror (card top-up) equals Anchor's balance, yet an inbound was missed:
    # the old gate (anchor > mirror) skipped the backstop here.
    user, acct = _setup(db_session, balance="1000.00")
    fake = FakeAnchorClient()
    fake.add_inbound(DEP, 100_000)  # raises Anchor balance to 100_000 == mirror
    assert fake._balances[DEP] == 100_000
    out = _run(_svc(db_session, fake), acct)
    assert _bal(db_session, user) == Decimal("2000.00")  # missed inbound applied
    assert db_session.query(Transaction).one().meta["credit_source"] == "reconcile"
    assert out is ReconcileOutcome.drift_suspect  # composite drift is now visible
    (d,) = _drifts(db_session, user)
    assert d.diff_kobo == -100_000


def test_inactive_account_skipped(db_session):
    user, acct = _setup(db_session, status=AnchorAccountStatus.frozen)
    assert _run(_svc(db_session, FakeAnchorClient()), acct) is ReconcileOutcome.skipped


def test_master_low_alert_only_in_first_5_minutes(db_session, log_lines):
    fake = FakeAnchorClient()
    fake.add_org_account("master-1", "MASTER")
    fake.set_balance("master-1", 1_000_000)  # 10,000 naira, below the 50,000 default
    early = datetime(2026, 12, 3, 10, 2, tzinfo=UTC)
    late = datetime(2026, 12, 3, 10, 7, tzinfo=UTC)
    asyncio.run(_svc(db_session, fake, now=late).check_master_float())
    assert not [m for lvl, m in log_lines if lvl == "ERROR"]
    asyncio.run(_svc(db_session, fake, now=early).check_master_float())
    errors = [m for lvl, m in log_lines if lvl == "ERROR"]
    assert errors == ["anchor_master_low available_naira=10000"]


def test_master_above_threshold_is_quiet(db_session, log_lines):
    db_session.add(AppSetting(key="anchor_master_float_alert_naira", value="5000"))
    db_session.commit()
    fake = FakeAnchorClient()
    fake.add_org_account("master-1", "MASTER")
    fake.set_balance("master-1", 1_000_000)
    early = datetime(2026, 12, 3, 10, 2, tzinfo=UTC)
    asyncio.run(_svc(db_session, fake, now=early).check_master_float())
    assert not [m for lvl, m in log_lines if lvl == "ERROR"]


def test_anchor_unavailable_propagates_from_reconcile_account(db_session):
    _, acct = _setup(db_session)
    fake = FakeAnchorClient()
    fake.fail_next(503)
    with pytest.raises(AnchorUnavailable):
        _run(_svc(db_session, fake), acct)


# ── payments backstop: bank transfers into a virtual NUBAN ──


def test_backstop_credits_missed_payment_then_matched(db_session):
    user, acct = _setup(db_session)
    fake = FakeAnchorClient()
    pid = fake.add_payment(DEP, 10_000)  # no transaction.created ever processed
    assert _run(_svc(db_session, fake), acct) is ReconcileOutcome.credited_then_matched
    assert _bal(db_session, user) == Decimal("100.00")
    tx = db_session.query(Transaction).one()
    assert tx.meta["credit_source"] == "reconcile"
    assert tx.meta["anchor_payment_id"] == pid
    assert _drifts(db_session, user) == []


def test_backstop_payment_second_pass_is_idempotent(db_session):
    user, acct = _setup(db_session)
    fake = FakeAnchorClient()
    fake.add_payment(DEP, 10_000)
    _run(_svc(db_session, fake), acct)
    assert _run(_svc(db_session, fake), acct) is ReconcileOutcome.matched
    assert db_session.query(Transaction).count() == 1
    assert _bal(db_session, user) == Decimal("100.00")


def test_backstop_skips_payment_younger_than_5_min_or_unparseable(db_session):
    user, acct = _setup(db_session)
    fake = FakeAnchorClient()
    young = fake.add_payment(DEP, 10_000)
    junk = fake.add_payment(DEP, 10_000)
    fake._payments[junk].paid_at = fake._payments[junk].created_at = "not-a-date"
    assert _run(_svc(db_session, fake, now=YOUNG), acct) is ReconcileOutcome.drift_suspect
    assert db_session.query(Transaction).count() == 0
    assert young and _bal(db_session, user) == Decimal("0.00")


def test_backstop_skips_unsettled_payment_and_credits_it_once_settled(db_session):
    user, acct = _setup(db_session)
    fake = FakeAnchorClient()
    pid = fake.add_payment(DEP, 10_000, settled=False)
    _run(_svc(db_session, fake), acct)
    assert db_session.query(Transaction).count() == 0
    assert _bal(db_session, user) == Decimal("0.00")
    fake.settle_payment(pid)
    assert _run(_svc(db_session, fake), acct) is ReconcileOutcome.credited_then_matched
    assert _bal(db_session, user) == Decimal("100.00")


def test_backstop_payments_for_paystack_wallet_still_credit(db_session):
    user, acct = _setup(db_session, provider=WalletProvider.paystack)
    fake = FakeAnchorClient()
    fake.add_payment(DEP, 10_000)
    assert _run(_svc(db_session, fake), acct) is ReconcileOutcome.backstop_only
    assert _bal(db_session, user) == Decimal("100.00")


def test_backstop_amount_mismatch_not_credited_and_flagged_as_drift(db_session, log_lines):
    user, acct = _setup(db_session)
    fake = FakeAnchorClient()
    pid = fake.add_payment(DEP, 10_000)  # balance 10_000 at Anchor
    fake._payments[pid].settlements[0].settled_amount_kobo = 5_000
    assert _run(_svc(db_session, fake), acct) is ReconcileOutcome.drift_suspect
    assert db_session.query(Transaction).count() == 0
    (d,) = _drifts(db_session, user)
    assert d.diff_kobo == 10_000
    assert any(lvl == "ERROR" and "anchor_payment_amount_mismatch" in m for lvl, m in log_lines)


def test_backstop_ignores_unmapped_payments_quietly(db_session, log_lines):
    user, acct = _setup(db_session)
    fake = FakeAnchorClient()
    fake.add_payment(DEP, 10_000)
    original = fake.list_payments

    async def with_foreign(account_id, *, size=20):
        rows = await original(account_id, size=size)
        stray = rows[0].model_copy(update={"id": "x-anc_py", "account_id": "probe-anc_acc"})
        return [stray, *rows]

    fake.list_payments = with_foreign
    assert _run(_svc(db_session, fake), acct) is ReconcileOutcome.credited_then_matched
    assert db_session.query(Transaction).count() == 1
    assert not [m for lvl, m in log_lines if lvl == "ERROR"]


def test_reconcile_and_webhook_race_on_payment_credits_once(db_session):
    user, acct = _setup(db_session)
    fake = FakeAnchorClient()
    pid = fake.add_payment(DEP, 10_000)
    original = fake.list_payments

    async def list_then_webhook_wins(account_id, *, size=20):
        rows = await original(account_id, size=size)
        await AnchorInboundService(db_session, fake).apply_transaction(
            fake.transaction_id_for(pid), source="webhook"
        )
        db_session.commit()
        return rows

    fake.list_payments = list_then_webhook_wins
    out = _run(_svc(db_session, fake), acct)
    assert out in (ReconcileOutcome.matched, ReconcileOutcome.credited_then_matched)
    assert _bal(db_session, user) == Decimal("100.00")
    assert db_session.query(Transaction).count() == 1


def test_payment_race_lost_skips_account_and_retries_next_pass(db_session, monkeypatch):
    user, acct = _setup(db_session)
    fake = FakeAnchorClient()
    fake.add_payment(DEP, 10_000)

    async def lost(self, payment_id, *, source):
        self._db.rollback()
        raise InboundRaceLost(payment_id)

    monkeypatch.setattr(AnchorInboundService, "apply_payment", lost)
    assert _run(_svc(db_session, fake), acct) is ReconcileOutcome.skipped
    monkeypatch.undo()
    assert _run(_svc(db_session, fake), acct) is ReconcileOutcome.credited_then_matched


def test_live_drift_recomputed_in_place_after_late_payment_credit(db_session):
    user, acct = _setup(db_session)
    fake = FakeAnchorClient()
    fake.add_payment(DEP, 10_000)
    fake.set_balance(DEP, 60_000)  # Anchor holds more than the payment explains
    # First pass: the payment is too young for the backstop, so the drift is recorded.
    assert _run(_svc(db_session, fake, now=YOUNG), acct) is ReconcileOutcome.drift_suspect
    (d,) = _drifts(db_session, user)
    assert (d.anchor_available_kobo, d.mirror_kobo, d.diff_kobo, d.passes) == (60_000, 0, 60_000, 1)
    # Later pass: the backstop credits the N100 payment and the same row is recomputed.
    assert _run(_svc(db_session, fake), acct) is ReconcileOutcome.drift_open
    (d,) = _drifts(db_session, user)
    assert (d.anchor_available_kobo, d.mirror_kobo, d.diff_kobo) == (60_000, 10_000, 50_000)
    assert d.passes == 2 and d.status is DriftStatus.open
    assert _bal(db_session, user) == Decimal("100.00")
    # When the remainder is explained the row clears; nothing is double counted.
    fake.set_balance(DEP, 10_000)
    assert _run(_svc(db_session, fake), acct) is ReconcileOutcome.matched
    (d,) = _drifts(db_session, user)
    assert d.status is DriftStatus.cleared
    assert db_session.query(Transaction).count() == 1


def test_backstop_credits_payment_and_runs_drift_step(db_session):
    user, acct = _setup(db_session)
    fake = FakeAnchorClient()
    fake.add_payment(DEP, 10_000)
    fake.set_balance(DEP, 30_000)
    original = fake.list_payments

    async def list_skipping_bad(account_id, *, size=20):
        return await original(account_id, size=size)  # real client drops the bad item

    fake.list_payments = list_skipping_bad
    assert _run(_svc(db_session, fake), acct) is ReconcileOutcome.drift_suspect
    assert _bal(db_session, user) == Decimal("100.00")
    (d,) = _drifts(db_session, user)
    assert d.diff_kobo == 20_000


def test_get_payment_error_for_one_payment_does_not_stop_the_next(db_session, log_lines):
    from app.integrations.anchor.errors import AnchorUnavailable

    user, acct = _setup(db_session)
    fake = FakeAnchorClient()
    first = fake.add_payment(DEP, 10_000)
    second = fake.add_payment(DEP, 20_000)  # listed first (newest first)
    original = fake.get_payment

    async def flaky(payment_id):
        if payment_id == second:
            raise AnchorUnavailable(503, "down")
        return await original(payment_id)

    fake.get_payment = flaky
    out = _run(_svc(db_session, fake), acct)
    assert out is ReconcileOutcome.drift_suspect  # Anchor holds 30_000, mirror 10_000
    assert _bal(db_session, user) == Decimal("100.00")
    assert first and any(lvl == "WARNING" and second in m for lvl, m in log_lines)


def test_first_pass_over_credit_logs_error(db_session, log_lines):
    user, acct = _setup(db_session, balance="1000.00")
    fake = FakeAnchorClient()
    fake.set_balance(DEP, 90_000)  # mirror above Anchor
    _run(_svc(db_session, fake), acct)
    errs = [m for lvl, m in log_lines if lvl == "ERROR" and "anchor_drift_overcredit" in m]
    assert len(errs) == 1 and "10000" in errs[0]

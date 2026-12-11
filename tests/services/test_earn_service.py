"""Earn pot (C3): move to balance on both rails, removal on refund, clawback,
clawback waiting for the move, missed-accrual retry, month summary and alarms."""

import uuid
from datetime import date
from decimal import Decimal

import pytest

from app.core.config import settings
from app.db.models._enums import (
    BookPurpose,
    BookStatus,
    TransactionStatus,
    TransactionType,
    WalletProvider,
)
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.earning import CashbackRule, Earning
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.services.admin_service import AdminService
from app.services.cashback_service import CashbackService
from app.services.earn_service import (
    MOVE_KIND,
    EarnService,
    NothingToMove,
    lagos_month_bounds,
)
from app.services.refund_router import credit_refund_ex
from app.services.transaction_service import TransactionService
from app.services.wallet_service import KycCapExceeded, _resolve_cap
from app.workers.tasks.earn_tasks import earn_sweep_impl

D = Decimal


@pytest.fixture
def cashback_on(monkeypatch):
    monkeypatch.setattr(settings, "CASHBACK_ENABLED", True)


def _user(db, *, balance="1000", cap="500000", anchor=False) -> User:
    u = User(
        id=uuid.uuid4(),
        email=f"e-{uuid.uuid4().hex[:6]}@t.co",
        phone=f"+234{uuid.uuid4().int % 10**10:010d}",
        full_name="E",
        password_hash="x",
        is_active=True,
    )
    db.add(u)
    db.flush()
    w = Wallet(id=uuid.uuid4(), user_id=u.id, balance=D(balance), balance_cap=D(cap))
    if anchor:
        w.provider = WalletProvider.anchor
    db.add(w)
    db.commit()
    return u


def _rule(db):
    db.add(
        CashbackRule(
            service_key="airtime",
            mode="percent",
            rate=D("2"),
            min_amount=D("0"),
            cap_group="airtime_data",
            daily_cap=D("200"),
            monthly_cap=None,
            max_commission_share=D("0.5"),
            enabled=True,
        )
    )
    db.commit()


def _earning(db, user, amount, kind="cashback", ref=None) -> Earning:
    e = Earning(
        user_id=user.id,
        kind=kind,
        amount=D(amount),
        status="accrued",
        source_reference=ref or uuid.uuid4().hex[:20],
        period_key="",
        lagos_day=date.today().isoformat(),
        cap_group="airtime_data" if kind == "cashback" else None,
    )
    db.add(e)
    db.commit()
    return e


def _bill(db, user, amount="1000", commission="35") -> Transaction:
    tx_svc = TransactionService(db=db)
    t = tx_svc.create(
        user_id=user.id,
        type=TransactionType.airtime,
        amount=D(amount),
        meta={"service_id": "mtn", "provider_commission": {"computed_amount": commission}},
    )
    tx_svc.transition(t, to_status=TransactionStatus.processing, reason="t")
    tx_svc.transition(t, to_status=TransactionStatus.success, reason="t")
    return t


def _balance(db, user) -> Decimal:
    db.expire_all()
    return db.query(Wallet).filter(Wallet.user_id == user.id).one().balance


# ── move ─────────────────────────────────────────────────────────────────


def test_move_pays_the_whole_pot_as_one_reward_on_a_paystack_wallet(db_session):
    user = _user(db_session)
    _earning(db_session, user, "12.50")
    _earning(db_session, user, "100", kind="task")
    _earning(db_session, user, "1000", kind="referral")
    svc = EarnService(db_session)
    assert svc.pot(user.id)["total"] == D("1112.50")

    out = svc.move(user.id)
    assert out.amount == D("1112.50") and out.count == 3
    assert out.by_bucket == {"cashback": D("12.50"), "referral": D("1000"), "bonus": D("100")}
    tx = out.tx
    assert (tx.type, tx.status, tx.amount) == (
        TransactionType.reward,
        TransactionStatus.success,
        D("1112.50"),
    )
    assert tx.meta["kind"] == MOVE_KIND and tx.meta["title"] == "Earnings moved to balance"
    assert _balance(db_session, user) == D("2112.50")
    rows = db_session.query(Earning).all()
    assert {r.status for r in rows} == {"moved"} and {r.moved_tx_id for r in rows} == {tx.id}
    assert svc.pot(user.id)["total"] == D("0")
    with pytest.raises(NothingToMove):
        svc.move(user.id)
    assert (
        db_session.query(Transaction).filter(Transaction.type == TransactionType.reward).count()
        == 1
    )


def test_move_on_an_anchor_wallet_stages_one_book_credit(db_session):
    user = _user(db_session, anchor=True)
    _earning(db_session, user, "40")
    out = EarnService(db_session).move(user.id)
    assert out.tx.status is TransactionStatus.processing
    staged = (
        db_session.query(AnchorBookTransfer)
        .filter(AnchorBookTransfer.transaction_id == out.tx.id)
        .one()
    )
    assert staged.purpose == BookPurpose.reward and staged.amount_kobo == 4000
    assert _balance(db_session, user) == D("1000")  # mirror credits when Anchor confirms


def test_move_over_the_kyc_cap_moves_nothing(db_session):
    user = _user(db_session)
    near_cap = _resolve_cap(user.kyc_level) - D("10")
    wallet = db_session.query(Wallet).filter(Wallet.user_id == user.id).one()
    wallet.balance = near_cap
    db_session.commit()
    _earning(db_session, user, "50")
    with pytest.raises(KycCapExceeded):
        EarnService(db_session).move(user.id)
    db_session.expire_all()
    assert db_session.query(Earning).one().status == "accrued"
    assert db_session.query(Transaction).count() == 0
    assert _balance(db_session, user) == near_cap


def test_void_rows_never_move(db_session):
    user = _user(db_session)
    e = _earning(db_session, user, "10")
    e.status = "void"
    db_session.commit()
    with pytest.raises(NothingToMove):
        EarnService(db_session).move(user.id)


def test_an_earnings_move_settled_on_anchor_sends_no_referral_push(db_session, monkeypatch):
    from app.services import anchor_money_service as ams

    sent = []
    monkeypatch.setattr(ams, "notify_reward_credited", lambda **kw: sent.append(kw))
    svc = ams.AnchorMoneyService(db_session, None, None)
    uid = uuid.uuid4()
    svc._notify_credit(BookPurpose.reward, uid, "R1", {"kind": MOVE_KIND}, D("5"), D("5"))
    assert sent == []
    svc._notify_credit(BookPurpose.reward, uid, "R2", {"referral_id": "x"}, D("5"), D("5"))
    assert len(sent) == 1


# ── refunds and clawback ─────────────────────────────────────────────────


def _refund(db, tx):
    return credit_refund_ex(db, original_tx=tx, amount=tx.amount, reason="admin_manual_refund")


def test_refund_before_the_move_voids_the_cashback(db_session, cashback_on):
    _rule(db_session)
    user = _user(db_session)
    tx = _bill(db_session, user)
    CashbackService(db_session).accrue(tx)
    _refund(db_session, tx)
    db_session.expire_all()
    row = db_session.query(Earning).one()
    assert (row.status, row.void_reason) == ("void", "bill_refunded")


def test_a_refunded_bill_never_accrues(db_session, cashback_on):
    _rule(db_session)
    user = _user(db_session)
    tx = _bill(db_session, user)
    _refund(db_session, tx)
    assert CashbackService(db_session).accrue(tx) is None
    row = db_session.query(Earning).one()  # the checked marker
    assert (row.status, row.amount, row.void_reason) == ("void", D("0"), "bill_refunded")


def test_partial_delivery_refund_still_accrues_on_the_delivered_part(db_session, cashback_on):
    _rule(db_session)
    user = _user(db_session)
    tx = _bill(db_session, user, amount="1000", commission="21")
    _refund(db_session, tx)
    tx.meta = {**tx.meta, "partial_delivery": True, "delivered_amount_ngn": "600"}
    db_session.commit()
    row = CashbackService(db_session).accrue(tx)
    assert row is not None and row.amount == D("10.50")  # min(2% of 600 = 12, half of 21)


def test_refund_after_the_move_claws_back_from_a_paystack_wallet(db_session, cashback_on):
    _rule(db_session)
    user = _user(db_session)
    tx = _bill(db_session, user)
    CashbackService(db_session).accrue(tx)  # ₦17.50
    EarnService(db_session).move(user.id)
    _refund(db_session, tx)  # +₦1,000 back
    db_session.expire_all()
    row = db_session.query(Earning).one()
    assert (row.status, row.clawback_status) == ("moved", "pending")
    assert _balance(db_session, user) == D("2017.50")

    report = earn_sweep_impl(db=db_session)
    assert report["clawbacks"]["done"] == 1
    db_session.expire_all()
    row = db_session.query(Earning).one()
    claw = db_session.get(Transaction, row.clawback_tx_id)
    assert row.clawback_status == "done"
    assert (claw.type, claw.status, claw.amount) == (
        TransactionType.reward_clawback,
        TransactionStatus.success,
        D("17.50"),
    )
    assert _balance(db_session, user) == D("2000.00")
    # a second sweep does nothing
    assert earn_sweep_impl(db=db_session)["clawbacks"] == {
        "done": 0,
        "staged": 0,
        "inflight": 0,
        "short": 0,
        "waiting": 0,
        "stuck": 0,
    }


def _moved_then_refunded(db, user, amount="30"):
    """A cashback row moved by a real move, then marked for clawback."""
    e = _earning(db, user, amount)
    out = EarnService(db).move(user.id)
    db.expire_all()
    e = db.get(Earning, e.id)
    e.clawback_status = "pending"
    db.commit()
    return e, out.tx


def test_clawback_waits_while_the_balance_is_short(db_session):
    user = _user(db_session, balance="0")
    _moved_then_refunded(db_session, user)
    w = db_session.query(Wallet).filter(Wallet.user_id == user.id).one()
    w.balance = D("0")  # spent meanwhile
    db_session.commit()
    assert EarnService(db_session).process_clawbacks()["short"] == 1
    db_session.expire_all()
    assert db_session.query(Earning).one().clawback_status == "pending"
    assert _balance(db_session, user) == D("0")


def test_clawback_waits_until_an_anchor_move_has_landed(db_session):
    user = _user(db_session, balance="100", anchor=True)
    e, move_tx = _moved_then_refunded(db_session, user)
    assert move_tx.status is TransactionStatus.processing
    svc = EarnService(db_session)
    assert svc.process_clawbacks()["waiting"] == 1
    assert (
        db_session.query(Transaction)
        .filter(Transaction.type == TransactionType.reward_clawback)
        .count()
        == 0
    )


def test_anchor_clawback_is_staged_then_marked_done_once_settled(db_session):
    user = _user(db_session, balance="100", anchor=True)
    e, move_tx = _moved_then_refunded(db_session, user)
    move_tx.status = TransactionStatus.success  # what settle does when Anchor confirms
    db_session.commit()
    svc = EarnService(db_session)
    assert svc.process_clawbacks()["staged"] == 1
    claw = (
        db_session.query(Transaction)
        .filter(Transaction.type == TransactionType.reward_clawback)
        .one()
    )
    staged = (
        db_session.query(AnchorBookTransfer)
        .filter(AnchorBookTransfer.transaction_id == claw.id)
        .one()
    )
    assert staged.purpose == BookPurpose.clawback
    assert svc.process_clawbacks()["inflight"] == 1
    claw.status = TransactionStatus.success
    db_session.commit()
    assert svc.process_clawbacks()["done"] == 1
    db_session.expire_all()
    assert db_session.get(Earning, e.id).clawback_tx_id == claw.id


# ── clawback never takes held or pocket money ────────────────────────────


def _hold(db, user, amount):
    from app.db.models.admin_user import AdminRole, AdminUser
    from app.db.models.wallet_hold import WalletHold

    admin = AdminUser(
        email=f"ops-{uuid.uuid4().hex[:6]}@t.co",
        password_hash="x",
        full_name="Ops",
        role=AdminRole.superadmin,
    )
    db.add(admin)
    db.flush()
    db.add(
        WalletHold(
            user_id=user.id, amount=D(amount), reason_code="transfer_recall", placed_by=admin.id
        )
    )
    db.commit()


def _set_aside(db, user, pockets="0"):
    w = db.query(Wallet).filter(Wallet.user_id == user.id).one()
    w.pockets_total = D(pockets)
    db.commit()


@pytest.mark.parametrize("anchor", [False, True])
@pytest.mark.parametrize("blocked_by", ["pocket", "hold"])
def test_clawback_waits_rather_than_take_held_or_pocket_money(db_session, anchor, blocked_by):
    """The move paid ₦30 into a ₦100 balance; ₦120 of the ₦130 is then held or
    in a pocket. Only ₦10 is free, so the ₦30 clawback waits: nothing is
    debited or staged, and the pocket and hold are untouched."""
    user = _user(db_session, balance="100", anchor=anchor)
    e, move_tx = _moved_then_refunded(db_session, user)
    # What settle does when Anchor confirms the move (Paystack is already there).
    move_tx.status = TransactionStatus.success
    db_session.query(Wallet).filter(Wallet.user_id == user.id).update({"balance": D("130")})
    db_session.commit()
    if blocked_by == "pocket":
        _set_aside(db_session, user, "120")
    else:
        _hold(db_session, user, "120")
    svc = EarnService(db_session)
    assert svc.process_clawbacks()["short"] == 1
    db_session.expire_all()
    w = db_session.query(Wallet).filter(Wallet.user_id == user.id).one()
    assert w.balance == D("130.00")
    assert w.pockets_total == (D("120.00") if blocked_by == "pocket" else D("0"))
    assert db_session.get(Earning, e.id).clawback_status == "pending"
    assert (
        db_session.query(Transaction)
        .filter(Transaction.type == TransactionType.reward_clawback)
        .count()
        == 0
    )
    assert db_session.query(AnchorBookTransfer).filter_by(purpose=BookPurpose.clawback).count() == 0
    # Once enough is free again, the next sweep takes it back.
    if blocked_by == "pocket":
        _set_aside(db_session, user, "100")
    else:
        from app.db.models.wallet_hold import WalletHold

        db_session.query(WalletHold).update({"amount": D("100")})
        db_session.commit()
    assert svc.process_clawbacks()["staged" if anchor else "done"] == 1


def _settled_anchor_clawback(db):
    user = _user(db, balance="100", anchor=True)
    e, move_tx = _moved_then_refunded(db, user)
    move_tx.status = TransactionStatus.success
    db.query(Wallet).filter(Wallet.user_id == user.id).update({"balance": D("130")})
    db.commit()
    return user, e


def _claws(db):
    return (
        db.query(Transaction)
        .filter(Transaction.type == TransactionType.reward_clawback)
        .order_by(Transaction.created_at)
        .all()
    )


def test_clawback_waits_while_the_wallet_is_migrating_to_anchor(db_session):
    """Mid migration the mirror counts money Anchor does not hold yet: a
    clawback then would only fail at Anchor (Opus review)."""
    from app.db.models._enums import SpendLockReason

    user, e = _settled_anchor_clawback(db_session)
    db_session.query(Wallet).filter(Wallet.user_id == user.id).update(
        {"spend_locked": True, "spend_locked_reason": SpendLockReason.migrating}
    )
    db_session.commit()
    assert EarnService(db_session).process_clawbacks()["waiting"] == 1
    assert _claws(db_session) == []


def test_a_clawback_anchor_keeps_refusing_stops_after_three_attempts(db_session):
    """Each failed Anchor attempt is retried by the next sweep, but not
    forever: after three failures the sweep stops and raises an ops alert."""
    user, e = _settled_anchor_clawback(db_session)
    svc = EarnService(db_session)
    for attempt in range(1, 4):
        assert svc.process_clawbacks()["staged"] == 1
        claws = _claws(db_session)
        assert len(claws) == attempt
        claws[-1].status = TransactionStatus.failed  # what settle does on FAILED
        db_session.query(AnchorBookTransfer).filter(
            AnchorBookTransfer.transaction_id == claws[-1].id
        ).update({"status": BookStatus.failed})
        db_session.commit()
    assert svc.process_clawbacks()["stuck"] == 1
    assert len(_claws(db_session)) == 3
    db_session.expire_all()
    assert db_session.get(Earning, e.id).clawback_status == "pending"


# ── sweeps ───────────────────────────────────────────────────────────────


def test_the_sweep_accrues_a_bill_the_hook_missed(db_session, cashback_on):
    _rule(db_session)
    user = _user(db_session)
    _bill(db_session, user)
    assert earn_sweep_impl(db=db_session)["reaccrued"] == 1
    assert earn_sweep_impl(db=db_session)["reaccrued"] == 0
    assert db_session.query(Earning).one().amount == D("17.50")


def test_a_bill_that_earned_nothing_is_marked_and_not_requoted(db_session, cashback_on):
    _rule(db_session)
    user = _user(db_session)
    tx_svc = TransactionService(db=db_session)
    t = tx_svc.create(user_id=user.id, type=TransactionType.airtime, amount=D("1000"), meta={})
    tx_svc.transition(t, to_status=TransactionStatus.success, reason="t")
    assert earn_sweep_impl(db=db_session)["reaccrued"] == 0
    row = db_session.query(Earning).one()
    assert (row.status, row.amount, row.void_reason) == ("void", D("0"), "no_commission")
    earn_sweep_impl(db=db_session)
    assert db_session.query(Earning).count() == 1


# ── month summary, alarms, admin overview ────────────────────────────────


def test_month_bounds_follow_lagos():
    month, start, end = lagos_month_bounds(date(2026, 12, 10))
    assert month == "2026-12"
    assert start.isoformat() == "2026-11-30T23:00:00+00:00"
    assert end.isoformat() == "2026-12-31T23:00:00+00:00"


def test_summary_and_alarms(db_session, cashback_on, monkeypatch):
    _rule(db_session)
    user = _user(db_session)
    CashbackService(db_session).accrue(_bill(db_session, user))  # ₦17.50 of ₦35
    _earning(db_session, user, "600", kind="task")
    svc = EarnService(db_session)
    s = svc.month_summary()
    assert s["cashback_given_ngn"] == "17.50"
    assert s["commission_earned_ngn"] == "35.00"
    assert s["cashback_share_of_commission"] == 0.5
    assert s["alarms"] == []
    monkeypatch.setattr(settings, "EARN_MARKETING_BUDGET_MONTHLY_NGN", D("500"))
    monkeypatch.setattr(settings, "EARN_CASHBACK_ALARM_SHARE", D("0.4"))
    assert set(svc.check_alarms()) == {
        "cashback_over_commission_share",
        "marketing_over_budget",
    }


def test_admin_overview_carries_the_earn_line(db_session):
    out = AdminService(db=db_session).overview(days=7)
    assert set(out["earn"]) >= {
        "month",
        "cashback_given_ngn",
        "commission_earned_ngn",
        "marketing_paid_ngn",
        "marketing_budget_ngn",
        "alarms",
    }

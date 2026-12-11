"""Cashback engine (plan section 8.3, C2): the pure quote, and accrual into the
Earn ledger after a bill succeeds. Commission comes from the real VTPass
sandbox capture used by C1 (airtime 3.5%)."""

import importlib.util
import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fakeredis.aioredis import FakeRedis

from app.core.config import settings
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.earning import CashbackRule, Earning, EarningStatus
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.vtpass.client import translate_response
from app.integrations.vtpass.fake import FakeVTPassClient
from app.services.bill_service import BillService
from app.services.cashback_service import (
    CashbackService,
    Outcome,
    bill_value,
    lagos_day,
    quote,
    service_key_for,
    stored_commission,
    tightest_caps,
)
from app.services.transaction_service import TransactionService
from app.services.wallet_service import WalletService

ROOT = Path(__file__).resolve().parents[2]
D = Decimal


def _rule(**kw) -> CashbackRule:
    base = {
        "service_key": "airtime",
        "mode": "percent",
        "rate": D("2"),
        "min_amount": D("0"),
        "cap_group": "airtime_data",
        "daily_cap": D("200"),
        "monthly_cap": None,
        "max_commission_share": D("0.5"),
        "enabled": True,
    }
    base.update(kw)
    return CashbackRule(**base)


def _seed_rules(db) -> None:
    """The migration's seed, read from the migration itself so they cannot drift."""
    path = ROOT / "alembic" / "versions" / "202612210001_cashback_rules_earnings.py"
    spec = importlib.util.spec_from_file_location("_mig", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for key, mode, rate, mn, group, daily, monthly, enabled in mod._SEED:
        db.add(
            CashbackRule(
                service_key=key,
                mode=mode,
                rate=D(rate),
                min_amount=D(mn),
                cap_group=group,
                daily_cap=D(daily) if daily else None,
                monthly_cap=D(monthly) if monthly else None,
                max_commission_share=D("0.5"),
                enabled=enabled,
            )
        )
    db.commit()


# ── the pure quote ───────────────────────────────────────────────────────


def test_rate_below_half_the_commission_pays_the_rate():
    q = quote(service_key="airtime", rule=_rule(), value=D("1000"), commission=D("40"))
    assert (q.amount, q.outcome) == (D("20.00"), Outcome.paid)


def test_rate_above_half_the_commission_is_clipped_to_half():
    # Airtime at 3.5% commission: 2% would hand the user 57% of it. Clip to 1.75%.
    q = quote(service_key="airtime", rule=_rule(), value=D("1000"), commission=D("35"))
    assert q.amount == D("17.50")
    assert q.rate_amount == D("20.00") and q.commission_cap == D("17.50")


def test_no_stored_commission_pays_nothing_never_a_guess():
    q = quote(service_key="data", rule=_rule(service_key="data"), value=D("1000"), commission=None)
    assert (q.amount, q.outcome) == (D("0"), Outcome.no_commission)


def test_flat_electricity_needs_the_minimum_token():
    rule = _rule(
        service_key="electricity",
        mode="flat",
        rate=D("50"),
        min_amount=D("5000"),
        cap_group="electricity",
        daily_cap=None,
    )
    below = quote(service_key="electricity", rule=rule, value=D("4999.99"), commission=D("200"))
    assert (below.amount, below.outcome) == (D("0"), Outcome.below_min)
    at = quote(service_key="electricity", rule=rule, value=D("5000"), commission=D("200"))
    assert at.amount == D("50.00")
    # DisCo paying 0.5%: ₦25 commission, half is ₦12.50, so not the flat ₦50.
    low = quote(service_key="electricity", rule=rule, value=D("5000"), commission=D("25"))
    assert low.amount == D("12.50")


def test_daily_cap_cuts_the_last_bill_and_then_pays_nothing():
    rule = _rule()
    q = quote(
        service_key="airtime", rule=rule, value=D("5000"), commission=D("200"), used_day=D("190")
    )
    assert (q.amount, q.outcome) == (D("10.00"), Outcome.capped)
    full = quote(
        service_key="airtime", rule=rule, value=D("5000"), commission=D("200"), used_day=D("200")
    )
    assert (full.amount, full.outcome) == (D("0"), Outcome.cap_reached)


def test_monthly_cap_applies_on_its_own():
    rule = _rule(service_key="card", cap_group="card", daily_cap=None, monthly_cap=D("1000"))
    q = quote(
        service_key="card",
        rule=rule,
        value=D("10000"),
        commission=D("1000"),
        used_month=D("950"),
    )
    assert (q.amount, q.outcome) == (D("50.00"), Outcome.capped)


def test_disabled_or_missing_rule_and_ineligible_service_pay_nothing():
    assert quote(service_key=None, rule=None, value=D("1"), commission=D("1")).outcome == (
        Outcome.not_eligible
    )
    assert quote(service_key="card", rule=None, value=D("1"), commission=D("1")).outcome == (
        Outcome.rule_off
    )
    off = _rule(enabled=False)
    assert quote(service_key="airtime", rule=off, value=D("100"), commission=D("4")).outcome == (
        Outcome.rule_off
    )


def test_amounts_round_down_to_the_kobo():
    # ₦50 airtime at 3.5%: commission ₦1.75, half is 0.875, paid 0.87.
    q = quote(service_key="airtime", rule=_rule(), value=D("50"), commission=D("1.75"))
    assert q.amount == D("0.87")


def test_tiny_commission_that_rounds_to_zero_pays_nothing():
    q = quote(service_key="airtime", rule=_rule(), value=D("1"), commission=D("0.01"))
    assert (q.amount, q.outcome) == (D("0"), Outcome.no_commission)


class _Tx:
    def __init__(self, type_, amount="1000", fee="0", meta=None, created_at=None):
        self.type, self.amount, self.fee = type_, D(amount), D(fee)
        self.meta = meta or {}
        self.created_at = created_at


def test_service_mapping_and_showmax_exclusion():
    assert service_key_for(_Tx(TransactionType.airtime)) == "airtime"
    assert service_key_for(_Tx(TransactionType.cable, meta={"service_id": "dstv"})) == "cable"
    assert service_key_for(_Tx(TransactionType.cable, meta={"service_id": "showmax"})) is None
    for t in (
        TransactionType.education,
        TransactionType.gift_card,
        TransactionType.betting_funding,
        TransactionType.epin,
        TransactionType.international_airtime,
        TransactionType.p2p_sent,
    ):
        assert service_key_for(_Tx(t)) is None


def test_bill_value_excludes_our_fee_and_counts_only_what_was_delivered():
    assert bill_value(_Tx(TransactionType.cable, "5100", "100")) == D("5000")
    partial = _Tx(
        TransactionType.airtime,
        "1000",
        meta={"partial_delivery": True, "delivered_amount_ngn": "600"},
    )
    assert bill_value(partial) == D("600")


@pytest.mark.parametrize(
    "pc",
    [
        None,
        "x",
        {},
        {"computed_amount": "abc"},
        {"computed_amount": "0"},
        {"computed_amount": "-1"},
        {"computed_amount": "NaN"},
    ],
)
def test_unreadable_commission_is_none(pc):
    assert stored_commission(_Tx(TransactionType.airtime, meta={"provider_commission": pc})) is None


def test_lagos_day_crosses_midnight_an_hour_early():
    assert lagos_day(datetime(2026, 12, 10, 23, 30, tzinfo=UTC)) == "2026-12-11"
    assert lagos_day(datetime(2026, 12, 10, 22, 30)) == "2026-12-10"  # naive = UTC


# ── accrual ──────────────────────────────────────────────────────────────


@pytest.fixture
def cashback_on(monkeypatch):
    monkeypatch.setattr(settings, "CASHBACK_ENABLED", True)


def _user(db) -> User:
    u = User(
        id=uuid.uuid4(),
        email=f"cb-{uuid.uuid4().hex[:6]}@t.co",
        phone=f"+234{uuid.uuid4().int % 10**10:010d}",
        full_name="C",
        password_hash="x",
        is_active=True,
    )
    db.add(u)
    db.flush()
    db.add(Wallet(id=uuid.uuid4(), user_id=u.id, balance=D("50000"), balance_cap=D("500000")))
    db.commit()
    return u


def _bill(db, user, *, type_=TransactionType.airtime, amount="1000", commission="35"):
    tx_svc = TransactionService(db=db)
    meta = {"service_id": "mtn"}
    if commission is not None:
        meta["provider_commission"] = {
            "rate": "3.50",
            "rate_type": "percent",
            "computed_amount": commission,
        }
    t = tx_svc.create(user_id=user.id, type=type_, amount=D(amount), meta=meta)
    tx_svc.transition(t, to_status=TransactionStatus.processing, reason="t")
    tx_svc.transition(t, to_status=TransactionStatus.success, reason="t")
    return t


def test_accrue_writes_one_row_and_is_idempotent(db_session, cashback_on):
    _seed_rules(db_session)
    user = _user(db_session)
    tx = _bill(db_session, user)
    svc = CashbackService(db_session)
    first = svc.accrue(tx)
    again = svc.accrue(tx)
    assert first is not None and again.id == first.id
    rows = db_session.query(Earning).all()
    assert len(rows) == 1
    row = rows[0]
    assert (row.kind, row.status, row.amount) == ("cashback", "accrued", D("17.50"))
    assert (row.source_reference, row.service_key, row.cap_group) == (
        tx.reference,
        "airtime",
        "airtime_data",
    )
    assert row.detail["commission"] == "35" and row.detail["outcome"] == Outcome.paid


def test_accrue_is_off_by_default(db_session):
    _seed_rules(db_session)
    tx = _bill(db_session, _user(db_session))
    assert settings.CASHBACK_ENABLED is False
    assert CashbackService(db_session).accrue(tx) is None
    assert db_session.query(Earning).count() == 0


def test_airtime_and_data_share_the_daily_cap(db_session, cashback_on):
    _seed_rules(db_session)
    user = _user(db_session)
    svc = CashbackService(db_session)
    # Each ₦6,000 bill at commission ₦300: min(2% = 120, half = 150) = 120.
    a = svc.accrue(_bill(db_session, user, amount="6000", commission="300"))
    d = svc.accrue(
        _bill(db_session, user, type_=TransactionType.data, amount="6000", commission="300")
    )
    third = svc.accrue(_bill(db_session, user, amount="6000", commission="300"))
    assert (a.amount, d.amount) == (D("120.00"), D("80.00"))  # ₦200 a day in all
    assert third is None
    assert d.detail["outcome"] == Outcome.capped


def test_void_rows_do_not_use_up_the_cap(db_session, cashback_on):
    _seed_rules(db_session)
    user = _user(db_session)
    svc = CashbackService(db_session)
    first = svc.accrue(_bill(db_session, user, amount="20000", commission="800"))
    assert first.amount == D("200.00")
    first.status = EarningStatus.void.value
    db_session.commit()
    again = svc.accrue(_bill(db_session, user, amount="20000", commission="800"))
    assert again is not None and again.amount == D("200.00")


def test_no_commission_and_card_and_unfinished_bills_accrue_nothing(db_session, cashback_on):
    _seed_rules(db_session)
    user = _user(db_session)
    svc = CashbackService(db_session)
    assert svc.accrue(_bill(db_session, user, commission=None)) is None
    tx_svc = TransactionService(db=db_session)
    pending = tx_svc.create(
        user_id=user.id,
        type=TransactionType.airtime,
        amount=D("1000"),
        meta={"provider_commission": {"computed_amount": "35"}},
    )
    assert svc.accrue(pending) is None
    edu = _bill(db_session, user, type_=TransactionType.education, commission="100")
    assert svc.accrue(edu) is None
    # Only the no-commission airtime bill was eligible: one zero void marker.
    row = db_session.query(Earning).one()
    assert (row.status, row.amount, row.void_reason) == ("void", D("0"), "no_commission")


def test_compute_reads_but_never_writes(db_session, cashback_on):
    _seed_rules(db_session)
    tx = _bill(db_session, _user(db_session))
    q = CashbackService(db_session).compute(tx)
    assert q.amount == D("17.50")
    assert db_session.query(Earning).count() == 0


# ── through the bill success path, with the real VTPass capture ──────────


def _cap(path: str) -> dict:
    d = json.loads((ROOT / "docs" / "captures" / path).read_text())
    return d["body"] if "body" in d else d


def _bill_svc(db) -> BillService:
    return BillService(
        db=db,
        tx_svc=TransactionService(db=db),
        wallet_svc=WalletService(db=db),
        provider=FakeVTPassClient(),
        redis=FakeRedis(decode_responses=True),
    )


def _processing(db, user, amount="50.00"):
    tx_svc = TransactionService(db=db)
    t = tx_svc.create(
        user_id=user.id,
        type=TransactionType.airtime,
        amount=D(amount),
        meta={"service_id": "mtn"},
    )
    tx_svc.transition(t, to_status=TransactionStatus.processing, reason="t")
    return t


def test_bill_success_accrues_cashback_from_the_stored_commission(db_session, cashback_on):
    _seed_rules(db_session)
    user = _user(db_session)
    tx = _processing(db_session, user)
    r = translate_response(
        _cap("vtpass-ambiguous-codes/pay-first-attempt.json"),
        request_id="R",
        requested=D("50"),
    )
    svc = _bill_svc(db_session)
    svc.apply_provider_result(tx=tx, amount=tx.amount, result=r)
    db_session.expire_all()
    row = db_session.query(Earning).one()
    # ₦50 at 3.5%: commission ₦1.75; 2% is ₦1.00; half the commission ₦0.87 wins.
    assert row.amount == D("0.87") and row.source_reference == tx.reference


def test_an_accrue_fault_never_breaks_the_bill(db_session, cashback_on, monkeypatch):
    _seed_rules(db_session)
    user = _user(db_session)
    tx = _processing(db_session, user)

    def boom(self, tx):
        raise RuntimeError("earn down")

    monkeypatch.setattr(CashbackService, "accrue", boom)
    r = translate_response(
        _cap("vtpass-ambiguous-codes/pay-first-attempt.json"),
        request_id="R",
        requested=D("50"),
    )
    _bill_svc(db_session).apply_provider_result(tx=tx, amount=tx.amount, result=r)
    db_session.expire_all()
    assert tx.status is TransactionStatus.success
    assert db_session.query(Earning).count() == 0


def test_a_failed_bill_accrues_nothing(db_session, cashback_on):
    _seed_rules(db_session)
    user = _user(db_session)
    tx = _processing(db_session, user)
    body = _cap("vtpass-ambiguous-codes/pay-first-attempt.json")
    body["content"]["transactions"]["status"] = "failed"
    r = translate_response(body, request_id="R", requested=D("50"))
    _bill_svc(db_session).apply_provider_result(tx=tx, amount=tx.amount, result=r)
    assert db_session.query(Earning).count() == 0


def test_a_cap_group_uses_its_tightest_cap_whichever_service_was_bought(db_session, cashback_on):
    _seed_rules(db_session)
    data = db_session.get(CashbackRule, "data")
    data.daily_cap = D("100")  # misconfigured: airtime still says 200
    db_session.commit()
    user = _user(db_session)
    svc = CashbackService(db_session)
    a = svc.accrue(_bill(db_session, user, amount="20000", commission="800"))
    assert a.amount == D("100.00")
    assert tightest_caps([_rule(), _rule(daily_cap=None, monthly_cap=D("5"))]) == (
        D("200"),
        D("5"),
    )

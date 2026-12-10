"""Money between the wallet and the card (virtual cards plan Task C4,
Review Focus 1 and 2)."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.db.models._enums import TransactionStatus, TransactionType, UserAccessState
from app.db.models.admin_user import AdminUser
from app.db.models.app_setting import AppSetting
from app.db.models.card import Card, CardTransfer
from app.db.models.transaction import Transaction
from app.db.models.transaction_fact import TransactionFact
from app.db.models.transaction_hold import PaymentReview
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.models.wallet_credit_key import WalletCreditKey
from app.db.models.wallet_hold import WalletHold
from app.services import card_funding_service as cfs
from app.services import card_service as cs
from app.services.anchor_money_service import AnchorMoneyService
from app.services.card_errors import (
    CardAmountTooLow,
    CardBalanceLimit,
    CardBalanceTooLow,
    CardInsufficientBalance,
    CardMonthlyLimit,
    CardNotActive,
    CardsDisabled,
    CardUnavailable,
)
from app.services.card_funding_service import CardFundingService, sweep_card_transfers
from app.services.outbound_limit_service import LimitExceeded, OutboundLimitService
from app.services.transaction_gate import StepUpRequired, TransferUnderReview
from app.services.wallet_service import InsufficientBalance
from app.core.security import hash_password
from tests.services.test_card_service import DEP, _make, _wallet

# The fixtures in test_card_service (settings, book transfer delay) apply here.
from tests.services.test_card_service import _env  # noqa: F401


class Clock:
    def __init__(self) -> None:
        self.t = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.t

    def advance(self, **kw) -> None:
        self.t += timedelta(**kw)


@pytest.fixture
def pushes(monkeypatch):
    sent = []
    monkeypatch.setattr(cfs, "_notify", lambda db, uid, ev, ctx: sent.append((ev, ctx)))
    monkeypatch.setattr(cs, "_notify", lambda db, uid, ev, ctx: None)
    return sent


@pytest.fixture
def alerts(monkeypatch):
    seen = []
    monkeypatch.setattr(cfs, "card_alert", lambda kind, detail, **kw: seen.append((kind, detail)))
    return seen


async def _env_with_card(db, *, balance="21000.00", tier=KycLevel.tier_2):
    """A tier 2 user with an active card; the ₦1,000 fee is already taken."""
    e = _make(db, balance=balance, tier=tier)
    card = await e.svc.create(e.user)
    assert card.status == "active"
    e.card_id = card.id
    e.anchor_card_id = card.anchor_card_id
    e.clock = Clock()
    e.funding = CardFundingService(
        db, card_client=e.fake, money_client=e.fake, redis=e.redis, now=e.clock
    )
    return e


def _tx(db, row):
    db.expire_all()
    return db.get(Transaction, row.transaction_id)


def _rows(db, user):
    db.expire_all()
    return db.query(CardTransfer).filter_by(user_id=user.id).all()


def _spendable(db, e):
    return AnchorMoneyService(db, e.fake, e.redis).spendable_now(e.user.id)


def _admin(db):
    a = AdminUser(
        email=f"ops-{uuid.uuid4().hex[:6]}@x.co", password_hash=hash_password("pw"), full_name="Ops"
    )
    db.add(a)
    db.commit()
    return a


# ── Review Focus 1: the mirror moves only on COMPLETED, once ────────────


async def test_fund_debits_mirror_only_on_completed(db_session, pushes):
    db = db_session
    e = await _env_with_card(db)
    assert _wallet(db, e.user) == Decimal("20000.00")
    e.fake.card_transfer_outcome("PENDING")
    row = await e.funding.fund(e.user, e.card_id, "5000")
    assert row.status == "submitted" and row.anchor_transfer_id
    assert _wallet(db, e.user) == Decimal("20000.00")  # pending is not moved money
    assert _tx(db, row).status == TransactionStatus.pending
    # ...but the money is promised: nothing else may spend it.
    assert _spendable(db, e) == Decimal("15000.00")

    e.fake.settle_card_transfer(row.reference, "COMPLETED")
    assert await e.funding.on_transfer_event(row.anchor_transfer_id) == "completed"
    assert _wallet(db, e.user) == Decimal("15000.00")
    assert _tx(db, row).status == TransactionStatus.success
    assert _spendable(db, e) == Decimal("15000.00")
    db.expire_all()
    assert db.get(Card, e.card_id).balance_cached == Decimal("5000.00")
    assert ("card_funded", {"amount": "5000.00"}) in pushes


async def test_replayed_completed_event_debits_once(db_session, pushes):
    db = db_session
    e = await _env_with_card(db)
    row = await e.funding.fund(e.user, e.card_id, "3000")
    assert row.status == "completed"
    assert _wallet(db, e.user) == Decimal("17000.00")
    for _ in range(3):
        assert await e.funding.on_transfer_event(row.anchor_transfer_id) == "already_applied"
    r = await e.fake.get_card_transfer(row.anchor_transfer_id)
    assert await e.funding.apply(row.id, r) == "already_applied"
    assert _wallet(db, e.user) == Decimal("17000.00")
    keys = db.query(WalletCreditKey).filter_by(key=f"card_transfer:{row.id}").count()
    assert keys == 1
    assert [p for p in pushes if p[0] == "card_funded"] == [("card_funded", {"amount": "3000.00"})]


async def test_failed_fund_moves_nothing(db_session, pushes):
    db = db_session
    e = await _env_with_card(db)
    e.fake.card_transfer_outcome("FAILED", "SYSTEM_ERROR")
    row = await e.funding.fund(e.user, e.card_id, "4000")
    assert row.status == "failed" and row.failure_reason == "SYSTEM_ERROR"
    assert _tx(db, row).status == TransactionStatus.failed
    assert _wallet(db, e.user) == Decimal("20000.00")
    assert _spendable(db, e) == Decimal("20000.00")
    assert e.fake.card_balance(e.anchor_card_id) == 0
    assert ("card_funding_failed", {"amount": "4000.00"}) in pushes
    # A later webhook saying FAILED again changes nothing.
    assert await e.funding.on_transfer_event(row.anchor_transfer_id) == "already_failed"


async def test_refused_fund_moves_nothing(db_session, pushes):
    db = db_session
    e = await _env_with_card(db)
    e.fake.card_transfer_fail_next(422)  # refused before anything was recorded
    row = await e.funding.fund(e.user, e.card_id, "4000")
    assert row.status == "failed" and row.failure_reason == "refused_422"
    assert _wallet(db, e.user) == Decimal("20000.00")


# ── Review Focus 2: every control applies to adding money ────────────────


async def test_fund_counts_toward_daily_limit(db_session, pushes):
    db = db_session
    e = await _env_with_card(db, balance="301000.00")
    db.add(AppSetting(key="card_monthly_funding_limit", value="1000000.00"))
    db.commit()
    lim = OutboundLimitService(db)
    per_tx, daily = lim.limits_for(e.user)
    before = lim.spent_today(e.user.id)
    row = await e.funding.fund(e.user, e.card_id, "10000")
    assert row.status == "completed"
    assert OutboundLimitService(db).spent_today(e.user.id) == before + Decimal("10000.00")
    # Fill the rest of today with an ordinary send, then one naira over.
    left = daily - OutboundLimitService(db).spent_today(e.user.id)
    db.add(
        Transaction(
            user_id=e.user.id,
            type=TransactionType.bank_transfer,
            amount=left,
            status=TransactionStatus.success,
            reference=f"TMP{uuid.uuid4().hex[:12]}",
        )
    )
    db.commit()
    with pytest.raises(LimitExceeded):
        await e.funding.fund(e.user, e.card_id, "100")
    assert len(_rows(db, e.user)) == 1


async def test_fund_respects_monthly_card_limit(db_session, pushes):
    db = db_session
    e = await _env_with_card(db)
    db.add(AppSetting(key="card_monthly_funding_limit", value="10000.00"))
    db.commit()
    e.fake.card_transfer_outcome("PENDING")
    await e.funding.fund(e.user, e.card_id, "6000")  # pending counts too
    with pytest.raises(CardMonthlyLimit) as err:
        await e.funding.fund(e.user, e.card_id, "5000")
    assert err.value.details == {"monthly_funding_left": "4000.00"}
    row = await e.funding.fund(e.user, e.card_id, "4000")
    assert row.status == "submitted"


async def test_fund_respects_holds_and_pockets(db_session, pushes):
    db = db_session
    e = await _env_with_card(db)
    admin = _admin(db)
    db.add(
        WalletHold(user_id=e.user.id, amount=Decimal("8000"), reason_code="aml", placed_by=admin.id)
    )
    w = db.query(Wallet).filter_by(user_id=e.user.id).one()
    w.pockets_total = Decimal("7000.00")
    db.commit()
    # 20,000 less 8,000 held less 7,000 in pockets leaves 5,000.
    with pytest.raises(CardInsufficientBalance):
        await e.funding.fund(e.user, e.card_id, "5000.01")
    row = await e.funding.fund(e.user, e.card_id, "5000")
    assert row.status == "completed"
    assert _wallet(db, e.user) == Decimal("15000.00")


async def test_fund_respects_wallet_plus_card_tier_cap(db_session, pushes):
    db = db_session
    e = await _env_with_card(db, balance="451000.00")  # tier 2 cap is 500,000
    e.fake.set_card_balance(e.anchor_card_id, 6_000_000)  # 60,000 already on the card
    with pytest.raises(CardBalanceLimit) as err:
        await e.funding.fund(e.user, e.card_id, "1000")
    assert err.value.details == {"limit": "500000.00"}
    assert _rows(db, e.user) == []
    # Within the limit (440,000 + 60,000): allowed.
    w = db.query(Wallet).filter_by(user_id=e.user.id).one()
    w.balance = Decimal("440000.00")
    db.commit()
    row = await e.funding.fund(e.user, e.card_id, "1000")
    assert row.status == "completed"


async def test_fund_goes_through_gate_step_up_and_hold(db_session, pushes, monkeypatch):
    db = db_session
    e = await _env_with_card(db)
    seen = []
    real = cfs.TransactionGate

    class Spy(real):
        def enforce(self, **kw):
            seen.append(kw)
            if kw["amount"] == Decimal("777.00"):
                raise StepUpRequired({"step_up_id": "x"})
            return super().enforce(**kw)

    monkeypatch.setattr(cfs, "TransactionGate", Spy)
    with pytest.raises(StepUpRequired):
        await e.funding.fund(e.user, e.card_id, "777")
    assert seen[-1]["rail"] == "card_funding"
    assert seen[-1]["counterparty_key"] == f"card:{e.card_id}"
    assert _rows(db, e.user) == [] and _wallet(db, e.user) == Decimal("20000.00")

    # An admin payment review holds every payment: nothing is written.
    db.add(
        PaymentReview(
            user_id=e.user.id,
            min_amount=Decimal("0"),
            reason_code="fraud_suspected",
            placed_by=_admin(db).id,
        )
    )
    db.commit()
    with pytest.raises(TransferUnderReview):
        await e.funding.fund(e.user, e.card_id, "2000")
    assert _rows(db, e.user) == [] and _wallet(db, e.user) == Decimal("20000.00")


async def test_concurrent_fund_and_p2p_cannot_overspend(db_session, pushes):
    """An open funding is money promised to Anchor: a P2P started while it is
    pending sees only what is left (the Postgres race is in tests/pg)."""
    db = db_session
    e = await _env_with_card(db, balance="7000.00")  # 6,000 after the fee
    e.fake.card_transfer_outcome("PENDING")
    row = await e.funding.fund(e.user, e.card_id, "5000")
    assert row.status == "submitted"
    from tests.services.test_card_service import _user

    friend = _user(db)
    e.fake.set_balance(
        db.query(cs.AnchorAccount.deposit_account_id).filter_by(user_id=friend.id).scalar(), 0
    )
    money = AnchorMoneyService(db, e.fake, e.redis)
    with pytest.raises(InsufficientBalance):
        await money.send_p2p(
            sender_id=e.user.id,
            recipient_id=friend.id,
            amount=Decimal("3000.00"),
            narration=None,
            idem_key="race",
        )
    # And a second funding cannot take the same money either.
    with pytest.raises(CardInsufficientBalance):
        await e.funding.fund(e.user, e.card_id, "2000")


async def test_fund_refusals_write_nothing(db_session, pushes):
    db = db_session
    e = await _env_with_card(db)
    with pytest.raises(CardAmountTooLow):
        await e.funding.fund(e.user, e.card_id, "99.99")
    card = db.get(Card, e.card_id)
    card.user_frozen_at = datetime.now(UTC)
    card.status = "frozen"
    db.commit()
    with pytest.raises(CardNotActive):
        await e.funding.fund(e.user, e.card_id, "1000")
    card.status = "compliance_frozen"
    db.commit()
    with pytest.raises(CardUnavailable):
        await e.funding.fund(e.user, e.card_id, "1000")
    card.status, card.user_frozen_at = "active", None
    db.commit()
    db.query(AppSetting).filter_by(key="cards_enabled").update({"value": "false"})
    db.commit()
    with pytest.raises(CardsDisabled):
        await e.funding.fund(e.user, e.card_id, "1000")
    assert _rows(db, e.user) == []


async def test_fund_writes_an_out_fact_for_the_card(db_session, pushes):
    db = db_session
    e = await _env_with_card(db)
    row = await e.funding.fund(e.user, e.card_id, "1500")
    fact = db.query(TransactionFact).filter_by(transaction_id=row.transaction_id).one()
    assert fact.direction == "out" and fact.counterparty_key == f"card:{e.card_id}"


# ── moving money back ────────────────────────────────────────────────────


async def test_unfund_credits_once_never_refused_over_cap(db_session, pushes):
    db = db_session
    e = await _env_with_card(db, balance="500000.00")  # 499,000 after the fee
    e.fake.set_card_balance(e.anchor_card_id, 500_000)  # 5,000 on the card
    row = await e.funding.unfund(e.user, e.card_id, "5000")
    assert row.status == "completed"
    db.expire_all()
    w = db.query(Wallet).filter_by(user_id=e.user.id).one()
    assert w.balance == Decimal("504000.00")  # over the 500,000 cap: still landed
    assert w.spend_locked is True
    assert _tx(db, row).type == TransactionType.card_unfunding
    assert _tx(db, row).status == TransactionStatus.success
    for _ in range(2):
        assert await e.funding.on_transfer_event(row.anchor_transfer_id) == "already_applied"
    assert _wallet(db, e.user) == Decimal("504000.00")
    assert ("card_unfunded", {"amount": "5000.00"}) in pushes
    assert db.get(Card, e.card_id).balance_cached == Decimal("0.00")


async def test_unfund_counts_no_limit(db_session, pushes):
    db = db_session
    e = await _env_with_card(db)
    e.fake.set_card_balance(e.anchor_card_id, 300_000)
    before = OutboundLimitService(db).spent_today(e.user.id)
    await e.funding.unfund(e.user, e.card_id, "3000")
    assert OutboundLimitService(db).spent_today(e.user.id) == before


async def test_unfund_allowed_when_user_frozen(db_session, pushes):
    db = db_session
    e = await _env_with_card(db)
    e.fake.set_card_balance(e.anchor_card_id, 200_000)
    card = db.get(Card, e.card_id)
    card.status, card.user_frozen_at = "frozen", datetime.now(UTC)
    db.commit()
    row = await e.funding.unfund(e.user, e.card_id, "2000")
    assert row.status == "completed"
    assert _wallet(db, e.user) == Decimal("22000.00")


async def test_unfund_refused_when_compliance_frozen(db_session, pushes):
    db = db_session
    e = await _env_with_card(db)
    e.fake.set_card_balance(e.anchor_card_id, 200_000)
    card = db.get(Card, e.card_id)
    card.status, card.compliance_frozen_at = "compliance_frozen", datetime.now(UTC)
    db.commit()
    with pytest.raises(CardUnavailable) as err:
        await e.funding.unfund(e.user, e.card_id, "2000")
    assert "compliance" not in err.value.message.lower()
    # A restricted user is refused the same neutral way, even before C6 freezes the card.
    card.status, card.compliance_frozen_at = "active", None
    db.get(User, e.user.id).access_state = UserAccessState.restricted
    db.commit()
    with pytest.raises(CardUnavailable):
        await e.funding.unfund(db.get(User, e.user.id), e.card_id, "2000")
    assert _rows(db, e.user) == []


async def test_unfund_cannot_take_more_than_the_card_holds(db_session, pushes):
    db = db_session
    e = await _env_with_card(db)
    e.fake.set_card_balance(e.anchor_card_id, 500_000)
    e.fake.card_transfer_outcome("PENDING")
    await e.funding.unfund(e.user, e.card_id, "3000")  # still open at Anchor
    with pytest.raises(CardBalanceTooLow) as err:
        await e.funding.unfund(e.user, e.card_id, "2500")
    assert err.value.details == {"card_balance": "2000.00"}


async def test_unfund_works_while_the_flag_is_off(db_session, pushes):
    db = db_session
    e = await _env_with_card(db)
    e.fake.set_card_balance(e.anchor_card_id, 100_000)
    db.query(AppSetting).filter_by(key="cards_enabled").update({"value": "false"})
    db.commit()
    row = await e.funding.unfund(e.user, e.card_id, "1000")
    assert row.status == "completed"


# ── lost answers ─────────────────────────────────────────────────────────


async def test_unknown_outcome_resolved_by_reference(db_session, pushes):
    db = db_session
    e = await _env_with_card(db)
    # Anchor records the transfer, then the answer is lost (503).
    e.fake.card_transfer_fail_next(503, after_record=True)
    row = await e.funding.fund(e.user, e.card_id, "5000")
    assert row.status == "submitted" and row.anchor_transfer_id is None
    assert _wallet(db, e.user) == Decimal("20000.00")
    assert _spendable(db, e) == Decimal("15000.00")  # held until we know
    calls = len(e.fake.card_calls)
    e.clock.advance(minutes=6)
    counts = await sweep_card_transfers(e.funding)
    assert counts == {"completed": 1}
    db.expire_all()
    done = db.get(CardTransfer, row.id)
    assert done.status == "completed" and done.anchor_transfer_id
    assert _wallet(db, e.user) == Decimal("15000.00")
    # Looked up, never sent again.
    assert [c for c in e.fake.card_calls[calls:] if c[0] == "create_card_transfer"] == []


@pytest.fixture
def lookup_confirmed(monkeypatch):
    monkeypatch.setattr(cfs.settings, "ANCHOR_CARD_TRANSFER_LOOKUP_CONFIRMED", True)


async def test_lost_create_that_never_happened_fails_after_absent_lookups(
    db_session, pushes, alerts, lookup_confirmed
):
    db = db_session
    e = await _env_with_card(db)
    e.fake.card_transfer_fail_next(503)  # nothing recorded at Anchor
    row = await e.funding.fund(e.user, e.card_id, "5000")
    assert row.status == "submitted"
    outcomes = []
    for _ in range(4):
        e.clock.advance(minutes=6)
        outcomes.append(await sweep_card_transfers(e.funding))
    assert outcomes[:2] == [{"absent": 1}, {"absent": 1}]
    assert {"failed_absent": 1} in outcomes
    db.expire_all()
    failed = db.get(CardTransfer, row.id)
    assert failed.status == "failed" and failed.failure_reason == "absent"
    assert _tx(db, row).status == TransactionStatus.failed
    assert _wallet(db, e.user) == Decimal("20000.00")
    assert _spendable(db, e) == Decimal("20000.00")


async def test_absent_then_found_completed_reopens_and_books(
    db_session, pushes, alerts, lookup_confirmed
):
    db = db_session
    e = await _env_with_card(db)
    e.fake.card_transfer_fail_next(503)
    row = await e.funding.fund(e.user, e.card_id, "5000")
    for _ in range(4):
        e.clock.advance(minutes=6)
        await sweep_card_transfers(e.funding)
    db.expire_all()
    assert db.get(CardTransfer, row.id).status == "failed"
    # Anchor shows it after all (made by hand here, as a slow Anchor would).
    from app.integrations.anchor.schemas import CardTransferResult

    late = CardTransferResult(
        id="late-1",
        reference=row.reference,
        status="COMPLETED",
        direction="fund",
        amount_kobo=500_000,
        card_id=e.anchor_card_id,
    )
    e.fake._store_transfer(late)
    e.clock.advance(minutes=31)
    assert await sweep_card_transfers(e.funding) == {"completed": 1}
    db.expire_all()
    assert db.get(CardTransfer, row.id).status == "completed"
    assert _tx(db, row).status == TransactionStatus.success
    assert _wallet(db, e.user) == Decimal("15000.00")


async def test_mismatched_answer_is_not_applied(db_session, pushes, alerts):
    db = db_session
    e = await _env_with_card(db)
    e.fake.card_transfer_outcome("PENDING")
    row = await e.funding.fund(e.user, e.card_id, "5000")
    from app.integrations.anchor.schemas import CardTransferResult

    wrong = CardTransferResult(
        id=row.anchor_transfer_id,
        reference=row.reference,
        status="COMPLETED",
        direction="fund",
        amount_kobo=900_000,
        card_id=e.anchor_card_id,
    )
    assert await e.funding.apply(row.id, wrong) == "mismatch"
    assert alerts and alerts[0][0] == "card_transfer_mismatch"
    assert _wallet(db, e.user) == Decimal("20000.00")
    db.expire_all()
    assert db.get(CardTransfer, row.id).status == "submitted"


async def test_stuck_pending_alerts_once(db_session, pushes, alerts):
    db = db_session
    e = await _env_with_card(db)
    e.fake.card_transfer_outcome("PENDING")
    await e.funding.fund(e.user, e.card_id, "5000")
    e.clock.advance(minutes=61)
    await sweep_card_transfers(e.funding)
    e.clock.advance(minutes=6)
    await sweep_card_transfers(e.funding)
    assert [a[0] for a in alerts] == ["card_transfer_stuck"]


async def test_card_transfer_model_reference_is_ours(db_session, pushes):
    db = db_session
    e = await _env_with_card(db)
    row = await e.funding.fund(e.user, e.card_id, "1000")
    assert row.reference == f"tbcard{row.id.hex}"
    assert DEP not in row.reference


async def test_500_after_anchor_recorded_is_unknown_not_failed(db_session, pushes):
    """A 500 may sit behind a committed transfer: never "nothing moved"."""
    db = db_session
    e = await _env_with_card(db)
    e.fake.card_transfer_fail_next(500, after_record=True)
    row = await e.funding.fund(e.user, e.card_id, "5000")
    assert row.status == "submitted" and row.last_error == "AnchorError:500"
    assert _spendable(db, e) == Decimal("15000.00")
    e.clock.advance(minutes=6)
    assert await sweep_card_transfers(e.funding) == {"completed": 1}
    assert _wallet(db, e.user) == Decimal("15000.00")
    assert not [p for p in pushes if p[0] == "card_funding_failed"]


async def test_absent_is_never_failed_until_the_lookup_is_confirmed(db_session, pushes, alerts):
    """GET by reference is not documented (C11): "not found" may be a broken
    route, so the money stays set aside and ops is told, once."""
    db = db_session
    e = await _env_with_card(db)
    e.fake.card_transfer_fail_next(503)
    row = await e.funding.fund(e.user, e.card_id, "5000")
    outcomes = []
    for _ in range(8):
        e.clock.advance(minutes=31)
        outcomes.append(await sweep_card_transfers(e.funding))
    assert {"failed_absent": 1} not in outcomes and {"unresolved": 1} in outcomes
    db.expire_all()
    assert db.get(CardTransfer, row.id).status == "submitted"
    assert _tx(db, row).status == TransactionStatus.pending
    assert _spendable(db, e) == Decimal("15000.00")  # still set aside
    assert [a[0] for a in alerts].count("card_transfer_unresolved") == 1
    assert not [p for p in pushes if p[0] == "card_funding_failed"]


async def test_reopen_that_cannot_book_stays_open_and_locks_spending(
    db_session, pushes, alerts, lookup_confirmed
):
    db = db_session
    e = await _env_with_card(db)
    e.fake.card_transfer_fail_next(503)
    row = await e.funding.fund(e.user, e.card_id, "5000")
    for _ in range(4):
        e.clock.advance(minutes=6)
        await sweep_card_transfers(e.funding)
    db.expire_all()
    assert db.get(CardTransfer, row.id).status == "failed"
    # Meanwhile the user spent the money elsewhere; then Anchor shows the fund.
    w = db.query(Wallet).filter_by(user_id=e.user.id).one()
    w.balance = Decimal("1000.00")
    db.commit()
    from app.integrations.anchor.schemas import CardTransferResult

    e.fake._store_transfer(
        CardTransferResult(
            id="late-2",
            reference=row.reference,
            status="COMPLETED",
            direction="fund",
            amount_kobo=500_000,
            card_id=e.anchor_card_id,
        )
    )
    e.clock.advance(minutes=31)
    assert await sweep_card_transfers(e.funding) == {"mirror_short": 1}
    db.expire_all()
    reopened = db.get(CardTransfer, row.id)
    assert reopened.status == "submitted" and reopened.attempts == 1
    assert _spendable(db, e) < 0  # set aside again: nothing else can spend
    assert db.query(Wallet).filter_by(user_id=e.user.id).one().spend_locked is True
    assert "card_transfer_found_after_absent" in [a[0] for a in alerts]


async def test_mismatch_alerts_once(db_session, pushes, alerts):
    db = db_session
    e = await _env_with_card(db)
    e.fake.card_transfer_outcome("PENDING")
    row = await e.funding.fund(e.user, e.card_id, "5000")
    from app.integrations.anchor.schemas import CardTransferResult

    wrong = CardTransferResult(
        id=row.anchor_transfer_id,
        reference=row.reference,
        status="COMPLETED",
        direction="fund",
        amount_kobo=900_000,
        card_id=e.anchor_card_id,
    )
    for _ in range(3):
        assert await e.funding.apply(row.id, wrong) == "mismatch"
    assert [a[0] for a in alerts] == ["card_transfer_mismatch"]

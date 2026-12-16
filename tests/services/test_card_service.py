"""CardService create with the fee (virtual cards plan Task C3, Review Focus 4)."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fakeredis.aioredis import FakeRedis

from app.core.config import settings
from app.db.models._enums import (
    BookDirection,
    TransactionStatus,
    TransactionType,
    UserAccessState,
    WalletProvider,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.app_setting import AppSetting
from app.db.models.card import Card
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.integrations.anchor.fake import FakeAnchorClient
from app.services import card_service as cs
from app.services.card_errors import (
    CardExists,
    CardInsufficientBalance,
    CardNotEligible,
    CardProviderUnavailable,
    CardsDisabled,
)
from app.services.card_service import CardService, eligibility, sweep_creating_cards
from app.services.card_settings import load
from app.services.wallet_service import AccountRestricted, WalletService

DEP = "dep-card-0001"
CST = "cst-card-0001"
MASTER = "master-card-0001"
FEE = Decimal("1000.00")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    monkeypatch.setattr(settings, "ANCHOR_CARD_PRODUCT_NAME", "NAIRA_VIRTUAL_TEST")
    from app.workers.tasks import anchor_tasks

    monkeypatch.setattr(anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: None)


@pytest.fixture
def pushes(monkeypatch):
    sent = []
    monkeypatch.setattr(cs, "_notify", lambda db, uid, ev, ctx: sent.append((ev, ctx)))
    return sent


def _user(
    db, *, tier=KycLevel.tier_2, balance="5000.00", provider=WalletProvider.anchor, primary=False
):
    tag = uuid.uuid4().hex[:8]
    user = User(
        id=uuid.uuid4(),
        email=f"c-{uuid.uuid4().hex[:6]}@t.co",
        phone=f"+234{uuid.uuid4().int % 10**10:010d}",
        full_name="Ada Obi",
        password_hash="x",
        is_active=True,
        kyc_level=tier,
    )
    db.add(user)
    db.flush()
    db.add(
        Wallet(
            user_id=user.id,
            balance=Decimal(balance),
            balance_cap=Decimal("500000.00"),
            provider=provider,
        )
    )
    if provider == WalletProvider.anchor:
        db.add(
            AnchorAccount(
                user_id=user.id,
                status=AnchorAccountStatus.active,
                customer_id=CST if primary else f"cst-{tag}",
                deposit_account_id=DEP if primary else f"dep-{tag}",
                account_number="5500000001" if primary else f"55{uuid.uuid4().int % 10**8:08d}",
            )
        )
    db.commit()
    return user


class Env:
    pass


def _make(db, *, flag=True, balance="5000.00", **kw):
    e = Env()
    if flag:
        db.add(AppSetting(key="cards_enabled", value="true"))
        db.commit()
    e.user = _user(db, balance=balance, primary=True, **kw)
    e.fake = FakeAnchorClient()
    e.fake.add_org_account(MASTER, "MASTER")
    e.fake.set_balance(DEP, int(Decimal(balance) * 100))
    e.fake.set_balance(MASTER, 10_000_000)
    e.redis = FakeRedis(decode_responses=True)
    e.svc = CardService(db, card_client=e.fake, money_client=e.fake, redis=e.redis)
    return e


def _wallet(db, user):
    db.expire_all()
    return Decimal(db.query(Wallet.balance).filter(Wallet.user_id == user.id).scalar())


def _refunds(db, user):
    return db.query(Transaction).filter_by(user_id=user.id, type=TransactionType.refund).all()


def _credit_rows(db, user):
    return (
        db.query(AnchorBookTransfer)
        .filter_by(user_id=user.id, direction=BookDirection.credit)
        .all()
    )


# ── eligibility ─────────────────────────────────────────────────────────


async def test_create_requires_tier2_anchor_wallet_and_flag(db_session):
    db = db_session
    off = _make(db, flag=False)
    with pytest.raises(CardsDisabled):
        await off.svc.create(off.user)
    db.add(AppSetting(key="cards_enabled", value="true"))
    db.commit()

    low = _user(db, tier=KycLevel.tier_1)
    with pytest.raises(CardNotEligible) as exc:
        await off.svc.create(low)
    assert exc.value.details == {"reasons": ["tier"]}

    paystack = _user(db, provider=WalletProvider.paystack)
    with pytest.raises(CardNotEligible) as exc:
        await off.svc.create(paystack)
    assert exc.value.details == {"reasons": ["wallet_not_anchor"]}
    assert db.query(Card).count() == 0
    assert db.query(Transaction).count() == 0


async def test_no_product_name_is_provider_unavailable(db_session, monkeypatch):
    e = _make(db_session)
    monkeypatch.setattr(settings, "ANCHOR_CARD_PRODUCT_NAME", None)
    with pytest.raises(CardProviderUnavailable):
        await e.svc.create(e.user)


async def test_restricted_user_cannot_create(db_session):
    db = db_session
    e = _make(db)
    e.user.access_state = UserAccessState.restricted
    db.commit()
    assert eligibility(db, e.user, load(db)).reasons == ["account_restricted"]
    with pytest.raises(CardNotEligible):
        await e.svc.create(e.user)
    assert db.query(Transaction).count() == 0


async def test_spend_locked_wallet_cannot_create(db_session):
    db = db_session
    e = _make(db)
    w = db.query(Wallet).filter_by(user_id=e.user.id).one()
    w.spend_locked = True
    db.commit()
    with pytest.raises(CardNotEligible) as exc:
        await e.svc.create(e.user)
    assert exc.value.details == {"reasons": ["account_restricted"]}


# ── create and fee ──────────────────────────────────────────────────────


async def test_create_debits_fee_then_calls_anchor(db_session, pushes):
    db = db_session
    e = _make(db)
    card = await e.svc.create(e.user)
    assert card.status == "active"
    assert card.anchor_card_id and card.last4 and card.activated_at
    assert _wallet(db, e.user) == Decimal("4000.00")
    assert e.fake._balances[DEP] == 400_000 and e.fake._balances[MASTER] == 10_100_000
    fee = db.get(Transaction, card.fee_transaction_id)
    assert (fee.type, fee.status, fee.amount) == (
        TransactionType.card_fee,
        TransactionStatus.success,
        FEE,
    )
    # Anchor was called after the fee, with our id as the description only.
    anchor = e.fake._cards[card.anchor_card_id]
    assert anchor.description == f"tb:{card.id}"
    assert anchor.product_name == "NAIRA_VIRTUAL_TEST"
    assert [p[0] for p in pushes] == ["card_ready"]


async def test_one_card_only(db_session, pushes):
    e = _make(db_session)
    await e.svc.create(e.user)
    with pytest.raises(CardExists):
        await e.svc.create(e.user)
    assert db_session.query(Transaction).filter_by(type=TransactionType.card_fee).count() == 1


async def test_create_uses_available_balance_not_balance(db_session, monkeypatch):
    """Holds (and later pockets) lower what can pay the fee."""
    e = _make(db_session)
    monkeypatch.setattr(
        WalletService,
        "available_balance",
        lambda self, *, user_id, now=None: Decimal("999.99"),
        raising=False,
    )
    with pytest.raises(CardInsufficientBalance):
        await e.svc.create(e.user)
    assert db_session.query(Card).count() == 0
    assert db_session.query(Transaction).count() == 0


async def test_insufficient_mirror_fails_card_without_refund(db_session, pushes):
    db = db_session
    e = _make(db, balance="500.00")
    with pytest.raises(CardInsufficientBalance):
        await e.svc.create(e.user)
    assert db.query(Card).count() == 0  # refused before anything was written


async def test_fee_declined_at_anchor_fails_card_nothing_taken(db_session, pushes):
    db = db_session
    e = _make(db)
    e.fake.freeze(DEP)  # the fee book transfer fails ACCOUNT_FROZEN
    from app.services.anchor_money_errors import AccountFrozen

    with pytest.raises(AccountFrozen):
        await e.svc.create(e.user)
    card = db.query(Card).one()
    assert card.status == "failed" and card.fee_refund_transaction_id is None
    assert _wallet(db, e.user) == Decimal("5000.00")
    assert _refunds(db, e.user) == []
    assert e.fake.card_calls == []
    # The slot is free again.
    e.fake.unfreeze(DEP)
    assert (await e.svc.create(e.user)).status == "active"


async def test_create_refused_refunds_fee_once(db_session, pushes):
    db = db_session
    e = _make(db)
    e.fake.card_fail_next(400)
    card = await e.svc.create(e.user)
    assert card.status == "failed"
    assert card.failure_reason == "anchor_refused_400"
    fee = db.get(Transaction, card.fee_transaction_id)
    assert fee.status == TransactionStatus.failed
    refunds = _refunds(db, e.user)
    assert len(refunds) == 1 and refunds[0].amount == FEE
    assert card.fee_refund_transaction_id == refunds[0].id
    assert len(_credit_rows(db, e.user)) == 1  # Master to user, settled by the outbox
    # Again, from every entry point: nothing more.
    assert await e.svc.fail_and_refund(card.id, "again") is False
    assert await sweep_creating_cards(e.svc) == {}
    assert len(_refunds(db, e.user)) == 1 and len(_credit_rows(db, e.user)) == 1
    assert [p[0] for p in pushes] == ["card_creation_failed"]
    assert pushes[0][1]["fee"] == "1000.00"


async def test_create_timeout_found_by_description_not_duplicated(db_session, pushes):
    db = db_session
    e = _make(db)
    e.fake.card_fail_next(504, after_record=True)  # Anchor made it; we saw a timeout
    card = await e.svc.create(e.user)
    assert card.status == "creating" and card.anchor_card_id is None
    assert card.attempts == 1 and card.last_error == "AnchorUnavailable:504"
    # The sweeper finds it by description instead of creating another.
    card.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    db.commit()
    assert await sweep_creating_cards(e.svc) == {"create_attempted": 1}
    db.expire_all()
    card = db.get(Card, card.id)
    assert card.status == "active"
    assert [c for c in e.fake.card_calls if c[0] == "create_card"].__len__() == 1
    assert len(e.fake._cards) == 1
    assert _refunds(db, e.user) == []


async def test_lookup_unavailable_never_creates_blind(db_session, pushes, monkeypatch):
    db = db_session
    e = _make(db)
    e.fake.card_fail_next(503)  # nothing made
    card = await e.svc.create(e.user)
    assert card.status == "creating"

    async def cannot_list(*a, **k):
        from app.integrations.anchor.errors import AnchorUnavailable

        raise AnchorUnavailable(404, "card_list_unsupported")

    monkeypatch.setattr(e.fake, "find_card_by_description", cannot_list)
    card.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    db.commit()
    await sweep_creating_cards(e.svc)
    assert e.fake._cards == {}  # never created while it cannot tell


async def test_stale_claim_does_nothing(db_session, pushes):
    """Two callers that saw the same attempts value: only one calls Anchor."""
    db = db_session
    e = _make(db)
    e.fake.card_fail_next(503)
    card = await e.svc.create(e.user)  # attempts is now 1
    await e.svc.create_at_anchor(card.id, seen_attempts=0)  # a loser of the race
    assert [c for c in e.fake.card_calls if c[0] == "create_card"] == []
    await e.svc.create_at_anchor(card.id, seen_attempts=1)
    db.expire_all()
    assert db.get(Card, card.id).status == "active"


async def test_pending_card_activated_by_event_confirmed_by_get(db_session, pushes):
    db = db_session
    e = _make(db)
    e.fake.card_create_outcome("PENDING")
    card = await e.svc.create(e.user)
    assert card.status == "creating" and card.anchor_card_id
    fee = db.get(Transaction, card.fee_transaction_id)
    assert fee.status == TransactionStatus.processing
    # An event for a card still PENDING at Anchor changes nothing.
    assert await e.svc.on_card_event(card.anchor_card_id) == "applied"
    db.expire_all()
    assert db.get(Card, card.id).status == "creating"
    e.fake.activate_card(card.anchor_card_id)
    await e.svc.on_card_event(card.anchor_card_id)
    db.expire_all()
    card = db.get(Card, card.id)
    assert card.status == "active"
    assert db.get(Transaction, card.fee_transaction_id).status == TransactionStatus.success


async def test_never_active_after_30_minutes_refunds_fee(db_session, pushes):
    db = db_session
    e = _make(db)
    e.fake.card_create_outcome("PENDING")
    card = await e.svc.create(e.user)
    anchor_id = card.anchor_card_id
    card.created_at = datetime.now(UTC) - timedelta(minutes=31)
    card.next_attempt_at = None
    db.commit()
    assert await sweep_creating_cards(e.svc) == {"refunded": 1}
    db.expire_all()
    card = db.get(Card, card.id)
    assert card.status == "failed" and card.failure_reason == "not_activated"
    assert len(_refunds(db, e.user)) == 1
    # The card we gave up on is cancelled at Anchor.
    assert ("cancel_card", anchor_id) in e.fake.card_calls


async def test_fee_not_refunded_when_card_active(db_session, pushes):
    db = db_session
    e = _make(db)
    e.fake.card_create_outcome("PENDING")
    card = await e.svc.create(e.user)
    e.fake.activate_card(card.anchor_card_id)
    card.created_at = datetime.now(UTC) - timedelta(minutes=45)
    card.next_attempt_at = None
    db.commit()
    # Overdue, but Anchor says ACTIVE: activate, never refund.
    assert await sweep_creating_cards(e.svc) == {"applied": 1}
    db.expire_all()
    assert db.get(Card, card.id).status == "active"
    assert await e.svc.fail_and_refund(card.id, "late") is False
    assert _refunds(db, e.user) == []


async def test_late_card_created_after_refund_is_cancelled(db_session, pushes):
    db = db_session
    e = _make(db)
    e.fake.card_create_outcome("PENDING")
    card = await e.svc.create(e.user)
    await e.svc.fail_and_refund(card.id, "not_activated")
    e.fake.activate_card(card.anchor_card_id)
    e.fake.card_calls.clear()
    await e.svc.on_card_event(card.anchor_card_id)
    db.expire_all()
    assert db.get(Card, card.id).status == "failed"
    assert ("cancel_card", card.anchor_card_id) in e.fake.card_calls
    assert len(_refunds(db, e.user)) == 1


async def test_unknown_fee_debit_waits_for_book_sweep(db_session, pushes, monkeypatch):
    db = db_session
    e = _make(db)
    from app.integrations.anchor.errors import AnchorSendUnknown
    from app.services import anchor_money_service

    async def lost(*a, **k):  # sent, then neither the answer nor the lookup came back
        raise AnchorSendUnknown("lost")

    monkeypatch.setattr(anchor_money_service, "send_book_transfer_safely", lost)
    card = await e.svc.create(e.user)
    assert card.status == "creating"
    fee = db.get(Transaction, card.fee_transaction_id)
    assert fee.status == TransactionStatus.pending
    assert e.fake.card_calls == []
    # The sweeper never creates a card, nor refunds, while the fee is unknown,
    # even past the 30 minutes.
    card.created_at = datetime.now(UTC) - timedelta(hours=1)
    db.commit()
    assert await sweep_creating_cards(e.svc) == {"fee_pending": 1}
    assert e.fake.card_calls == [] and _refunds(db, e.user) == []


async def test_fee_not_sent_fails_card_unpaid(db_session, pushes):
    db = db_session
    e = _make(db)
    e.fake.fail_next(503)  # refused before anything moved
    from app.services.anchor_money_errors import PaymentsUnavailable

    with pytest.raises(PaymentsUnavailable):
        await e.svc.create(e.user)
    card = db.query(Card).one()
    assert card.status == "failed" and card.failure_reason.startswith("fee_")
    assert _wallet(db, e.user) == Decimal("5000.00")
    assert _refunds(db, e.user) == [] and e.fake.card_calls == []


async def test_unexpected_fee_error_never_claims_nothing_taken(db_session, pushes, monkeypatch):
    """An error from deep in the debit may come after the send: the card waits."""
    db = db_session
    e = _make(db)

    async def boom(tx):
        raise RuntimeError("db went away")

    monkeypatch.setattr(e.svc._money, "debit_for_purchase", boom)
    card = await e.svc.create(e.user)
    assert card.status == "creating" and card.failure_reason is None
    assert e.fake.card_calls == [] and _refunds(db, e.user) == []


async def test_pending_fee_with_no_debit_row_fails_after_give_up(db_session, pushes, monkeypatch):
    db = db_session
    e = _make(db)

    async def boom(tx):
        raise RuntimeError("before the row")

    monkeypatch.setattr(e.svc._money, "debit_for_purchase", boom)
    card = await e.svc.create(e.user)
    # Before the give-up time: wait, even with no row (the request may be slow).
    card.created_at = datetime.now(UTC) - timedelta(minutes=10)
    card.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    db.commit()
    assert await sweep_creating_cards(e.svc) == {"fee_pending": 1}
    # Past it with no debit row: nothing was sent.
    db.expire_all()
    card = db.get(Card, card.id)
    card.created_at = datetime.now(UTC) - timedelta(minutes=31)
    card.next_attempt_at = None
    db.commit()
    assert await sweep_creating_cards(e.svc) == {"failed_unpaid": 1}
    db.expire_all()
    card = db.get(Card, card.id)
    assert card.status == "failed" and card.failure_reason == "fee_not_sent"
    assert db.get(Transaction, card.fee_transaction_id).status == TransactionStatus.failed
    assert _refunds(db, e.user) == []


async def test_zero_fee_skips_the_debit(db_session, pushes):
    db = db_session
    db.add(AppSetting(key="card_creation_fee", value="0"))
    db.commit()
    e = _make(db)
    card = await e.svc.create(e.user)
    assert card.status == "active" and card.fee_transaction_id is None
    assert _wallet(db, e.user) == Decimal("5000.00")


async def test_suspended_after_check_refused_by_spend_lock(db_session, pushes, monkeypatch):
    db = db_session
    e = _make(db)

    def restricted(self, *, user_id):
        raise AccountRestricted("restricted")

    monkeypatch.setattr(WalletService, "raise_if_spend_locked", restricted)
    with pytest.raises(AccountRestricted):
        await e.svc.create(e.user)
    assert db.query(Transaction).count() == 0


async def test_user_outside_anchor_rollout_is_unavailable(db_session, monkeypatch):
    """Production defaults the rollout to staff; conftest makes it public."""
    db = db_session
    e = _make(db)
    monkeypatch.setattr("app.services.anchor_rollout._DEFAULT_MODE", "staff")
    assert eligibility(db, e.user, load(db)).reasons == ["unavailable"]
    with pytest.raises(CardProviderUnavailable):
        await e.svc.create(e.user)
    assert db.query(Card).count() == 0 and db.query(Transaction).count() == 0


async def test_money_out_paused_writes_nothing(db_session):
    db = db_session
    e = _make(db)
    db.add(AppSetting(key="anchor_money_out_enabled", value="false"))
    db.commit()
    from app.services.anchor_money_errors import PaymentsUnavailable

    with pytest.raises(PaymentsUnavailable):
        await e.svc.create(e.user)
    assert db.query(Card).count() == 0 and db.query(Transaction).count() == 0


async def test_failed_card_message_follows_the_refund(db_session, pushes):
    db = db_session
    e = _make(db)
    e.fake.card_fail_next(400)
    card = await e.svc.create(e.user)
    view = cs.card_view(db, card, load(db))
    assert view["message"] == cs.FAILED_REFUNDING  # refund staged, not settled yet
    refund = db.get(Transaction, card.fee_refund_transaction_id)
    refund.status = TransactionStatus.success
    db.commit()
    assert cs.card_view(db, card, load(db))["message"] == cs.FAILED_REFUNDED


async def test_failed_card_message_when_nothing_was_taken(db_session, pushes):
    db = db_session
    e = _make(db)
    e.fake.freeze(DEP)
    from app.services.anchor_money_errors import AccountFrozen

    with pytest.raises(AccountFrozen):
        await e.svc.create(e.user)
    unpaid = db.query(Card).one()
    assert cs.card_view(db, unpaid, load(db))["message"] == cs.FAILED_NOTHING_TAKEN


# ── Opus review of #156 ─────────────────────────────────────────────────


async def _stuck_pending_fee(db, e, monkeypatch):
    async def boom(tx):
        raise RuntimeError("before the row")

    monkeypatch.setattr(e.svc._money, "debit_for_purchase", boom)
    card = await e.svc.create(e.user)
    card.created_at = datetime.now(UTC) - timedelta(minutes=31)
    card.next_attempt_at = None
    db.commit()
    return card


async def test_fee_that_moved_mid_sweep_never_fails_the_card(db_session, pushes, monkeypatch):
    """The sweeper read the fee pending, then the debit completed before its lock."""
    db = db_session
    e = _make(db)
    card = await _stuck_pending_fee(db, e, monkeypatch)
    real = e.svc._fail_unsent_fee

    def moved_first(fee_id):
        fee = db.get(Transaction, fee_id)
        fee.status = TransactionStatus.processing  # what _complete_purchase_debit does
        db.commit()
        return real(fee_id)

    monkeypatch.setattr(e.svc, "_fail_unsent_fee", moved_first)
    assert await sweep_creating_cards(e.svc) == {"fee_pending": 1}
    db.expire_all()
    card = db.get(Card, card.id)
    assert card.status == "creating"
    assert db.get(Transaction, card.fee_transaction_id).status == TransactionStatus.processing


async def test_pending_fee_with_a_debit_row_is_never_failed(db_session, pushes, monkeypatch):
    from app.db.models._enums import BookPurpose, BookStatus

    db = db_session
    e = _make(db)
    card = await _stuck_pending_fee(db, e, monkeypatch)
    db.add(
        AnchorBookTransfer(
            id=uuid.uuid4(),
            user_id=e.user.id,
            transaction_id=card.fee_transaction_id,
            direction=BookDirection.debit,
            purpose=BookPurpose.purchase,
            status=BookStatus.sending,
            amount_kobo=100_000,
            base_reference="ref-sent-d",
            last_attempt=1,
        )
    )
    db.commit()
    assert await sweep_creating_cards(e.svc) == {"fee_pending": 1}
    db.expire_all()
    assert db.get(Card, card.id).status == "creating"
    assert db.get(Transaction, card.fee_transaction_id).status == TransactionStatus.pending


async def test_duplicate_anchor_card_with_our_description_is_cancelled(db_session, pushes):
    db = db_session
    e = _make(db)
    card = await e.svc.create(e.user)
    dup = await e.fake.create_card(CST, DEP, "NAIRA_VIRTUAL_TEST", card.anchor_description)
    stranger = await e.fake.create_card(CST, DEP, "NAIRA_VIRTUAL_TEST", "tb:someone-else")
    e.fake.card_calls.clear()
    await e.svc.apply_anchor_card(card.id, dup)
    await e.svc.apply_anchor_card(card.id, stranger)
    assert ("cancel_card", dup.id) in e.fake.card_calls
    assert ("cancel_card", stranger.id) not in e.fake.card_calls
    db.expire_all()
    assert db.get(Card, card.id).status == "active"


async def test_refused_retry_cancels_a_card_an_earlier_create_made(db_session, pushes, monkeypatch):
    db = db_session
    e = _make(db)
    e.fake.card_fail_next(504, after_record=True)  # made at Anchor, we saw a timeout
    card = await e.svc.create(e.user)
    made = next(iter(e.fake._cards))
    real_find = e.fake.find_card_by_description
    calls = {"n": 0}

    async def miss_once(customer, description):
        calls["n"] += 1
        return None if calls["n"] == 1 else await real_find(customer, description)

    monkeypatch.setattr(e.fake, "find_card_by_description", miss_once)
    e.fake.card_fail_next(400)  # the retry's create is refused
    card.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    db.commit()
    await sweep_creating_cards(e.svc)
    db.expire_all()
    assert db.get(Card, card.id).status == "failed"
    assert len(_refunds(db, e.user)) == 1
    assert ("cancel_card", made) in e.fake.card_calls


async def test_lookup_refusal_is_not_a_create_refusal(db_session, pushes, monkeypatch):
    from app.integrations.anchor.errors import AnchorError

    db = db_session
    e = _make(db)
    e.fake.card_fail_next(503)
    card = await e.svc.create(e.user)

    async def rate_limited(*a, **k):
        raise AnchorError(429, "slow down")

    monkeypatch.setattr(e.fake, "find_card_by_description", rate_limited)
    card.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    db.commit()
    await sweep_creating_cards(e.svc)
    db.expire_all()
    assert db.get(Card, card.id).status == "creating"
    assert _refunds(db, e.user) == []


async def test_failed_message_finds_a_refund_the_money_service_made(db_session, pushes):
    """The money service's late path fails the fee and refunds it itself."""
    from app.services.transaction_service import TransactionService

    db = db_session
    e = _make(db)
    card = await e.svc.create(e.user)
    fee = db.get(Transaction, card.fee_transaction_id)
    card.status, card.fee_refund_transaction_id = "failed", None
    fee.status = TransactionStatus.failed
    db.commit()
    TransactionService(db=db).create_refund(
        original_tx=fee, amount=fee.amount, reason="late", status=TransactionStatus.processing
    )
    db.commit()
    assert cs.card_view(db, card, load(db))["message"] == cs.FAILED_REFUNDING


async def test_refused_retry_never_cancels_a_card_that_went_active(db_session, pushes, monkeypatch):
    """The webhook activated the earlier card between the refused retry and
    fail_and_refund: the refund is skipped and the card must stay live."""
    from app.integrations.anchor.errors import AnchorError

    db = db_session
    e = _make(db)
    e.fake.card_fail_next(504, after_record=True)
    card = await e.svc.create(e.user)
    card_id = card.id
    made = next(iter(e.fake._cards))
    real_find = e.fake.find_card_by_description
    calls = {"n": 0}

    async def miss_once(customer, description):
        calls["n"] += 1
        return None if calls["n"] == 1 else await real_find(customer, description)

    async def refused_after_webhook(*a, **k):
        await e.svc.apply_anchor_card(card_id, e.fake._cards[made])  # the webhook lands
        raise AnchorError(400, "duplicate description")

    monkeypatch.setattr(e.fake, "find_card_by_description", miss_once)
    monkeypatch.setattr(e.fake, "create_card", refused_after_webhook)
    card.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    db.commit()
    await sweep_creating_cards(e.svc)
    db.expire_all()
    card = db.get(Card, card_id)
    assert card.status == "active" and card.anchor_card_id == made
    assert ("cancel_card", made) not in e.fake.card_calls
    assert _refunds(db, e.user) == []

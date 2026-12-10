"""Virtual card tables (plan Task C2, section 4.2)."""

from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from app.db.models._enums import TransactionType
from app.db.models.card import (
    CARD_STATUSES,
    LIVE_CARD_STATUSES,
    Card,
    CardPayment,
    CardPaymentReport,
    CardTransfer,
)
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.services import transaction_facts_service as facts
from app.services.outbound_limit_service import COUNTED_TYPES
from app.services.statement_service import _CREDITS, _LABELS

# Any column name that could hold a card secret (decision C7). ``masked_pan``
# is allowed by name; it holds the BIN and last four at most.
_SECRET_WORDS = ("pan", "cvv", "cvc", "expiry", "exp_month", "exp_year", "pin", "card_number")
_ALLOWED = {"masked_pan"}


def _user(db):
    s = uuid4().hex[:8]
    u = User(
        email=f"card_{s}@example.com",
        phone=f"+234803{s[:7]}",
        full_name="Card User",
        password_hash="x",
    )
    db.add(u)
    db.commit()
    return u


def _tx(db, user, type_=TransactionType.card_fee):
    tx = Transaction(
        user_id=user.id, reference=f"ref_{uuid4().hex}", type=type_, amount=Decimal("1000.00")
    )
    db.add(tx)
    db.commit()
    return tx


def _card(db, user, status="creating", **kw):
    c = Card(
        user_id=user.id,
        status=status,
        anchor_customer_id="cst-1",
        deposit_account_id="dep-1",
        product_name="VIRTUAL_PREPAID_TEST",
        **kw,
    )
    db.add(c)
    db.commit()
    return c


@pytest.mark.parametrize("model", [Card, CardTransfer, CardPayment, CardPaymentReport])
def test_card_model_has_no_secret_columns(model):
    names = {c.name.lower() for c in model.__table__.columns} - _ALLOWED
    hits = sorted(n for n in names for w in _SECRET_WORDS if w in n.split("_") or n == w)
    assert hits == [], f"{model.__tablename__} has a card secret column: {hits}"


def test_live_statuses():
    assert set(LIVE_CARD_STATUSES) == set(CARD_STATUSES) - {"terminated", "failed"}


def test_one_live_card_per_user(db):
    user = _user(db)
    _card(db, user)
    with pytest.raises(IntegrityError):
        _card(db, user, status="active")
    db.rollback()


def test_new_card_allowed_after_failed_or_terminated(db):
    user = _user(db)
    _card(db, user, status="failed")
    _card(db, user, status="terminated")
    live = _card(db, user, status="active")
    assert live.id is not None


def test_other_users_cards_do_not_clash(db):
    _card(db, _user(db))
    _card(db, _user(db))


def test_fee_refunded_at_most_once(db):
    """A refund transaction can belong to one card only (Review Focus 4)."""
    user = _user(db)
    refund = _tx(db, user, TransactionType.card_fee_refund)
    _card(db, user, status="failed", fee_refund_transaction_id=refund.id)
    with pytest.raises(IntegrityError):
        _card(db, user, status="failed", fee_refund_transaction_id=refund.id)
    db.rollback()


def test_bad_status_rejected(db):
    with pytest.raises(IntegrityError):
        _card(db, _user(db), status="lost")
    db.rollback()


def test_card_transfer_reference_unique_and_positive(db):
    user = _user(db)
    card = _card(db, user, status="active")
    tx1 = _tx(db, user, TransactionType.card_funding)
    tx2 = _tx(db, user, TransactionType.card_funding)
    db.add(
        CardTransfer(
            card_id=card.id,
            user_id=user.id,
            transaction_id=tx1.id,
            direction="fund",
            status="pending",
            amount_kobo=10000,
            reference="r-1",
        )
    )
    db.commit()
    db.add(
        CardTransfer(
            card_id=card.id,
            user_id=user.id,
            transaction_id=tx2.id,
            direction="fund",
            status="pending",
            amount_kobo=10000,
            reference="r-1",
        )
    )
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    db.add(
        CardTransfer(
            card_id=card.id,
            user_id=user.id,
            transaction_id=tx2.id,
            direction="fund",
            status="pending",
            amount_kobo=0,
            reference="r-2",
        )
    )
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_card_payment_upsert_key_and_one_open_report(db):
    user = _user(db)
    card = _card(db, user, status="active")
    p = CardPayment(
        card_id=card.id,
        user_id=user.id,
        anchor_payment_id="cpay-1",
        status="SETTLED",
        amount_authorized=Decimal("1500.00"),
    )
    db.add(p)
    db.commit()
    db.add(
        CardPayment(
            card_id=card.id,
            user_id=user.id,
            anchor_payment_id="cpay-1",
            status="AUTHORIZED",
            amount_authorized=Decimal("1.00"),
        )
    )
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    db.add(
        CardPaymentReport(
            card_payment_id=p.id, user_id=user.id, reason="not_recognised", status="open"
        )
    )
    db.commit()
    db.add(CardPaymentReport(card_payment_id=p.id, user_id=user.id, reason="other", status="open"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_anchor_description_is_our_id_only(db):
    card = _card(db, _user(db))
    assert card.anchor_description == f"tb:{card.id}"


def test_card_funding_is_counted_type():
    """Decision C8: adding money to a card uses the daily send limit; moving
    it back does not."""
    assert TransactionType.card_funding in COUNTED_TYPES
    assert TransactionType.card_unfunding not in COUNTED_TYPES
    assert TransactionType.card_fee not in COUNTED_TYPES


def test_card_types_have_fact_direction_and_statement_label():
    assert facts.DIRECTION_BY_TYPE[TransactionType.card_funding] == facts.OUT
    assert facts.DIRECTION_BY_TYPE[TransactionType.card_fee] == facts.OUT
    assert facts.DIRECTION_BY_TYPE[TransactionType.card_unfunding] == facts.IN
    assert facts.DIRECTION_BY_TYPE[TransactionType.card_fee_refund] == facts.IN
    for t in (
        TransactionType.card_fee,
        TransactionType.card_fee_refund,
        TransactionType.card_funding,
        TransactionType.card_unfunding,
    ):
        assert "-" not in _LABELS[t] and "–" not in _LABELS[t] and "—" not in _LABELS[t]
    assert TransactionType.card_unfunding in _CREDITS
    assert TransactionType.card_fee_refund in _CREDITS
    assert TransactionType.card_funding not in _CREDITS

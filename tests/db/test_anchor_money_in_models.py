from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from app.db.models.anchor_account import AnchorAccount
from app.db.models._enums import DriftStatus
from app.db.models.anchor_balance_drift import AnchorBalanceDrift
from app.db.models.user import User
from app.db.models.wallet import Wallet, WalletProvider
from app.db.models.webhook_event import WebhookEvent
from app.db.models._enums import WalletProvider as EnumsWalletProvider


def _user(db):
    s = uuid4().hex[:8]
    u = User(
        email=f"mi_{s}@example.com",
        phone=f"+234803{s[:7]}",
        full_name="Money In",
        password_hash="x",
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _drift(user, account, status):
    now = datetime.now(UTC)
    return AnchorBalanceDrift(
        user_id=user.id,
        anchor_account_id=account.id,
        status=status,
        anchor_available_kobo=1000,
        mirror_kobo=500,
        diff_kobo=500,
        first_seen_at=now,
        last_seen_at=now,
    )


def test_wallet_provider_defaults_paystack(db_session):
    u = _user(db_session)
    w = Wallet(user_id=u.id)
    db_session.add(w)
    db_session.commit()
    db_session.refresh(w)
    assert w.provider is WalletProvider.paystack
    assert WalletProvider is EnumsWalletProvider
    assert {p.value for p in WalletProvider} == {"paystack", "anchor"}


def test_one_live_drift_per_user(db_session):
    u = _user(db_session)
    acct = AnchorAccount(user_id=u.id)
    db_session.add(acct)
    db_session.commit()

    db_session.add(_drift(u, acct, DriftStatus.open))
    db_session.add(_drift(u, acct, DriftStatus.cleared))
    db_session.commit()

    db_session.add(_drift(u, acct, DriftStatus.suspect))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    row = db_session.query(AnchorBalanceDrift).filter_by(status=DriftStatus.open).one()
    assert row.passes == 1
    assert row.acknowledged_at is None


def test_webhook_event_attempts_default_zero(db_session):
    ev = WebhookEvent(
        provider="anchor",
        provider_event_id=f"evt_{uuid4().hex}",
        event_type="payment.settled",
        raw={},
    )
    db_session.add(ev)
    db_session.commit()
    db_session.refresh(ev)
    assert ev.attempts == 0
    assert ev.last_error is None


def test_anchor_account_reconciled_at_nullable(db_session):
    u = _user(db_session)
    acct = AnchorAccount(user_id=u.id)
    db_session.add(acct)
    db_session.commit()
    db_session.refresh(acct)
    assert acct.reconciled_at is None

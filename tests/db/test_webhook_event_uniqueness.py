"""webhook_events: dedupe is per provider, not global.

Paystack and VTPass store their raw event ids. With a global unique index, a
Paystack event id that equalled a VTPass one made the second webhook look like a
replay and it was dropped as ``deduped``."""
import pytest
from sqlalchemy.exc import IntegrityError

from app.db.models.webhook_event import WebhookEvent


def _ev(provider: str, event_id: str) -> WebhookEvent:
    return WebhookEvent(provider=provider, provider_event_id=event_id, event_type="t", raw={})


def test_same_event_id_from_two_providers_is_allowed(db_session):
    db_session.add_all([_ev("paystack", "12345"), _ev("vtpass", "12345")])
    db_session.commit()
    assert db_session.query(WebhookEvent).filter_by(provider_event_id="12345").count() == 2


def test_same_provider_same_event_id_still_rejected(db_session):
    db_session.add(_ev("paystack", "777"))
    db_session.commit()
    db_session.add(_ev("paystack", "777"))
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

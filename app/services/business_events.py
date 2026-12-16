"""Anchor events for business customers (Task B4, Review Focus 1).

``customer.identification.*`` and ``document.*`` arrive for individuals and
businesses alike. ``app.services.anchor_events`` sends an event here when
Anchor says the customer is a ``BusinessCustomer`` or the customer id is one
of our ``businesses.anchor_customer_id``; everything else keeps the
individual path, so a business event can never mark a person verified.

The event itself is never trusted: it only says "look now". The status comes
from ``GET`` (``BusinessKybService.apply_kyb_status``). With
``business_enabled`` off, the event is stored by the webhook and nothing else
happens; the KYB sweeper reads every business's status anyway once it is on.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models.business import Business
from app.integrations.anchor.business import select_anchor_business_client
from app.services import business_settings
from app.services.business_account_service import BusinessAccountService
from app.services.business_kyb import BusinessKybService

BUSINESS_CUSTOMER_TYPE = "BusinessCustomer"


def business_for(db: Session, customer_id: str | None) -> Business | None:
    if not customer_id:
        return None
    return db.execute(
        select(Business).where(Business.anchor_customer_id == customer_id)
    ).scalar_one_or_none()


def is_business_event(customer_type: str | None, business: Business | None) -> bool:
    return customer_type == BUSINESS_CUSTOMER_TYPE or business is not None


async def handle_business_event(
    db: Session, business: Business | None, *, event_type: str | None
) -> None:
    if not business_settings.business_enabled(db):
        log.info("business event: switched off, stored only type=%s", event_type)
        return
    if business is None:
        log.info("business event: unknown business customer type=%s", event_type)
        return
    client = select_anchor_business_client(db)
    await BusinessKybService(db, client).apply_kyb_status(business.id)
    # Task B7: a business Anchor just verified gets its account now (a no op
    # otherwise; the sweep retries a failed open).
    await BusinessAccountService(db, client).open_account(business.id)

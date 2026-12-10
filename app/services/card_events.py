"""Anchor card webhooks (virtual cards plan 4.4, Task C3 onward).

Every card event is a pointer: we read the id from ``relationships`` and
confirm the state with a GET before anything changes. ``card.created`` is
the only card event today; C4 adds ``cardTransfer.*`` and C5
``cardPayment.*``. A card that stays PENDING is also polled by the create
sweeper, so a lost ``card.created`` only delays activation.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.core.logger import log
from app.services.anchor_inbound_service import InboundNotReady, InboundOutcome

CARD_CREATED_EVENT_TYPE = "card.created"


async def handle_card_created(db: Session, payload: dict) -> None:
    from app.services.anchor_events import _new_redis, _relationship_id  # noqa: PLC0415
    from app.services.card_service import card_service_for  # noqa: PLC0415

    card_id = _relationship_id(payload, "card")
    if card_id is None:
        log.info("anchor event: card.created without a card id")
        return
    redis = _new_redis()
    try:
        outcome = await card_service_for(db, redis).on_card_event(card_id)
    finally:
        await redis.aclose()
    if outcome == "not_found":
        raise InboundNotReady(InboundOutcome.not_found)
    log.info("anchor event: card.created card=%s outcome=%s", card_id, outcome)


CARD_EVENT_HANDLERS = {CARD_CREATED_EVENT_TYPE: handle_card_created}

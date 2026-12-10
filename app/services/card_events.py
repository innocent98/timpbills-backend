"""Anchor card webhooks (virtual cards plan 4.4, Task C3 onward).

Every card event is a pointer: we read the id from ``relationships`` and
confirm the state with a GET before anything changes. ``card.created``
(C3) and ``cardTransfer.*`` (C4) are handled; C5 adds ``cardPayment.*``. A card that stays PENDING is also polled by the create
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


CARD_TRANSFER_EVENT_TYPES = (
    "cardTransfer.created",
    "cardTransfer.completed",
    "cardTransfer.failed",
)


async def handle_card_transfer(db: Session, payload: dict) -> None:
    """Money added to or moved back from a card: confirmed with
    ``GET /card-transfers/:id`` and applied once under the row lock. A
    transfer Anchor does not show yet is retried like any inbound event; the
    card transfer sweeper also looks every minute."""
    from app.services.anchor_events import _new_redis, _relationship_id  # noqa: PLC0415
    from app.services.card_funding_service import card_funding_service_for  # noqa: PLC0415

    transfer_id = _relationship_id(payload, "cardTransfer", "card_transfer", "transfer")
    if transfer_id is None:
        log.info("anchor event: cardTransfer without a transfer id")
        return
    redis = _new_redis()
    try:
        outcome = await card_funding_service_for(db, redis).on_transfer_event(transfer_id)
    finally:
        await redis.aclose()
    if outcome == "not_found":
        raise InboundNotReady(InboundOutcome.not_found)
    log.info("anchor event: cardTransfer transfer=%s outcome=%s", transfer_id, outcome)


CARD_EVENT_HANDLERS = {
    CARD_CREATED_EVENT_TYPE: handle_card_created,
    **dict.fromkeys(CARD_TRANSFER_EVENT_TYPES, handle_card_transfer),
}

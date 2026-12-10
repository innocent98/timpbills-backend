"""Showing the card number (virtual cards plan decision C7, Task C7; Review
Focus 5).

Our servers never see a card number, CVV, expiry or PIN. We mint a short
lived reveal token at Anchor (``POST /cards/:id/reveal-token``, 5 minutes) and
hand it to the app, which fetches the details straight from Anchor's
``GET /cards/details`` with it. The token is held in memory for this one
answer: never stored, never logged, never sent anywhere but the app.

Rules, in order:

1. **A fresh PIN or biometric check.** The money ops PIN token (``X-Pin-Token``)
   must have been minted in the last ``FRESH_FOR`` (60 s): by ``POST
   /auth/pin/verify`` or by the biometric payment approval, which both mint
   one. And each PIN token opens the card details once (its ``jti`` is spent
   in Redis), so the reusable 5 minute window for payments never doubles as a
   window to read the card.
2. **The user's own card, active, not frozen**, the cards flag on, and the
   account not limited (a limited account answers the neutral 423).
3. **At most ``REVEALS_PER_HOUR`` (5) per user per hour**, counted when a
   token is minted.
4. The answer carries ``Cache-Control: no-store`` (the endpoint sets it).

Logs carry ids only.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models.card import Card
from app.db.models.user import User
from app.integrations.anchor.errors import AnchorError
from app.services import card_settings
from app.services.card_errors import (
    CardNotActive,
    CardNotFound,
    CardProviderUnavailable,
    CardRevealLimit,
    CardRevealStalePin,
    CardsDisabled,
    CardUnavailable,
)
from app.services.user_access_errors import NO_MONEY_OUT_STATES

FRESH_FOR = timedelta(seconds=60)
REVEALS_PER_HOUR = 5
_HOUR = 3600
# A spent PIN token is remembered a little longer than it can live (5 min).
_SPENT_TTL = 6 * 60


def _now() -> datetime:
    return datetime.now(UTC)


def _rate_key(user_id: UUID) -> str:
    return f"card_reveal_count:{user_id}"


def _spent_key(jti: str) -> str:
    # The jti is not secret, but hash it anyway: nothing about the token is kept.
    return f"card_reveal_pin:{hashlib.sha256(jti.encode()).hexdigest()[:32]}"


def pin_claims_fresh(claims: dict[str, Any], now: datetime | None = None) -> bool:
    """True when the PIN token was minted within ``FRESH_FOR``."""
    iat_ms = claims.get("iat_ms")
    if isinstance(iat_ms, int) and not isinstance(iat_ms, bool):
        issued = datetime.fromtimestamp(iat_ms / 1000, tz=UTC)
    else:
        iat = claims.get("iat")
        if not isinstance(iat, (int, float)) or isinstance(iat, bool):
            return False
        issued = datetime.fromtimestamp(iat, tz=UTC)
    age = (now or _now()) - issued
    return timedelta(seconds=-5) <= age <= FRESH_FOR


class CardRevealService:
    def __init__(self, db: Session, *, card_client: Any, redis: Any, now: Any = None) -> None:
        self._db = db
        self._cards = card_client
        self._redis = redis
        self._clock = now or _now

    async def reveal(self, user: User, card_id: UUID, pin_claims: dict[str, Any]) -> dict[str, Any]:
        """A reveal token for the user's own active card. Raises ``CardError``."""
        if not card_settings.cards_enabled(self._db):
            raise CardsDisabled()
        card = self._db.get(Card, card_id)
        if card is None or card.user_id != user.id:
            raise CardNotFound()
        if card.status == "compliance_frozen" or card.compliance_frozen_at is not None:
            raise CardUnavailable()
        state = self._db.query(User.access_state).filter(User.id == user.id).scalar()
        if state in NO_MONEY_OUT_STATES:
            raise CardUnavailable()
        if card.status != "active" or card.user_frozen_at is not None or not card.anchor_card_id:
            raise CardNotActive()
        anchor_card_id = card.anchor_card_id
        self._db.commit()  # no transaction held across the HTTP call

        if not pin_claims_fresh(pin_claims, self._clock()):
            raise CardRevealStalePin()
        jti = pin_claims.get("jti")
        if not isinstance(jti, str) or not jti:
            raise CardRevealStalePin()
        # Count first, spend the PIN token second: a refused attempt over the
        # limit leaves the token for a payment.
        count = await self._redis.incr(_rate_key(user.id))
        if count == 1:
            await self._redis.expire(_rate_key(user.id), _HOUR)
        if count > REVEALS_PER_HOUR:
            raise CardRevealLimit()
        if not await self._redis.set(_spent_key(jti), "1", nx=True, ex=_SPENT_TTL):
            raise CardRevealStalePin()

        try:
            token = await self._cards.create_reveal_token(anchor_card_id)
        except AnchorError as exc:
            log.warning(
                "card_reveal_failed card=%s err=%s:%s", card_id, type(exc).__name__, exc.status
            )
            raise CardProviderUnavailable() from None
        log.info("card_reveal_issued card=%s user=%s", card_id, user.id)
        expires_at = token.expires_at
        if expires_at is None and token.expires_in_seconds:
            expires_at = (self._clock() + timedelta(seconds=token.expires_in_seconds)).isoformat()
        return {
            "reveal_token": token.token.get_secret_value(),
            "expires_at": expires_at,
            "expires_in_seconds": token.expires_in_seconds,
            "details_url": self._cards.card_details_url(),
        }


def card_reveal_service_for(db: Session, redis: Any) -> CardRevealService:
    from app.integrations.anchor.factory import select_anchor_card_client  # noqa: PLC0415

    return CardRevealService(db, card_client=select_anchor_card_client(), redis=redis)

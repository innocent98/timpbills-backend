"""Card freezes: the user's own switch and the compliance converge (virtual
cards plan 4.1 and 4.5, Task C6; Review Focus 3).

Two columns, never one flag: ``user_frozen_at`` (the user tapped Freeze) and
``compliance_frozen_at`` (we froze it because the user's access state is
``restricted``, ``suspended`` or ``closed``). Lifting one never lifts the
other, and Anchor is unfrozen only when neither is set. ``status`` follows the
columns: ``compliance_frozen`` when compliance holds it, else ``frozen`` when
the user does, else ``active`` (a ``terminating`` card keeps its status).

**User freeze and unfreeze.** Open while the cards flag is off (plan section
9). The user can never lift a compliance freeze: 423 ``CARD_UNAVAILABLE`` with
the neutral text (no tipping off). Anchor's unfreeze answer is checked ("not
every frozen card is eligible"): anything but ``ACTIVE`` leaves the card frozen
and answers 409 ``UNFREEZE_REFUSED``.

**Converge** (same contract as ``anchor_freeze_service.converge``): one
idempotent step run after every access change commits, after a card activates
for a restricted user, and by the daily reconcile.

- restricted, suspended or closed: ``compliance_frozen_at`` is set and the card
  frozen at Anchor (no call when the user already froze it: Anchor already
  holds it ``INACTIVE``). ``closed`` also starts the terminate (plan 4.3 path 5).
- active: lift ONLY our compliance freeze, and call Anchor's unfreeze only when
  the user has not frozen the card too.
- A failure never undoes the restriction. Fail closed: the card is blocked on
  our side at once, the error code is stored in ``compliance_freeze_error``,
  ops is alerted and the reconcile retries. A failed lift keeps the card
  blocked until it succeeds.

The card row is locked for the whole step (including the HTTP call), so a user
tap and a converge for the same card run one after the other. Logs and alerts
carry ids and enums only.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, NoReturn
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models._enums import UserAccessState
from app.db.models.card import Card
from app.db.models.user import User
from app.integrations.anchor.errors import AnchorError, AnchorUnavailable
from app.services.card_alerts import card_alert
from app.services.card_errors import (
    CardNotActive,
    CardNotFound,
    CardProviderUnavailable,
    CardUnavailable,
    CardUnfreezeRefused,
)
from app.services.user_access_errors import NO_MONEY_OUT_STATES

# Cards a freeze applies to. ``creating`` has no Anchor card yet (the converge
# runs again when it activates); ``terminated`` and ``failed`` are gone.
FREEZABLE = ("active", "frozen", "compliance_frozen", "terminating")
# Anchor's ``cardStatus`` for a frozen card and for a usable one.
ANCHOR_FROZEN = "INACTIVE"
ANCHOR_ACTIVE = "ACTIVE"


def _now() -> datetime:
    return datetime.now(UTC)


def _error_code(exc: Exception) -> str:
    return f"{type(exc).__name__}:{getattr(exc, 'status', '')}"[:120]


def settled_status(card: Card) -> str:
    """The status the two freeze columns give a card that is not closing."""
    if card.status == "terminating":
        return "terminating"
    if card.compliance_frozen_at is not None:
        return "compliance_frozen"
    if card.user_frozen_at is not None:
        return "frozen"
    return "active"


class CardFreezeService:
    def __init__(self, db: Session, *, card_client: Any, now: Any = None) -> None:
        self._db = db
        self._cards = card_client
        self._clock = now or _now

    def _lock(self, card_id: UUID) -> Card | None:
        return self._db.execute(
            select(Card)
            .where(Card.id == card_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()

    def _lock_own(self, user_id: UUID, card_id: UUID) -> Card:
        card = self._lock(card_id)
        if card is None or card.user_id != user_id:
            self._db.rollback()
            raise CardNotFound()
        return card

    def _refuse(self, exc: Exception) -> NoReturn:
        self._db.rollback()
        raise exc

    # ── the user's own switch ────────────────────────────────────────────

    async def freeze(self, user: User, card_id: UUID) -> Card:
        """Freeze by the user. Idempotent: a second tap answers the card."""
        card = self._lock_own(user.id, card_id)
        if card.compliance_frozen_at is not None or card.status == "compliance_frozen":
            self._refuse(CardUnavailable())
        if card.status not in ("active", "frozen") or not card.anchor_card_id:
            self._refuse(CardNotActive())
        if card.user_frozen_at is not None:
            self._db.commit()
            return card
        try:
            ac = await self._cards.freeze_card(card.anchor_card_id)
        except AnchorError as exc:
            log.warning("card_freeze_failed card=%s err=%s", card_id, _error_code(exc))
            ac = await self._read_back(card, exc, ANCHOR_FROZEN)
        if ac.status != ANCHOR_FROZEN:
            log.warning("card_freeze_unconfirmed card=%s anchor_status=%s", card_id, ac.status)
            self._refuse(CardProviderUnavailable())
        card.user_frozen_at = self._clock()
        card.status = settled_status(card)
        self._db.commit()
        log.info("card_frozen_by_user card=%s", card_id)
        return card

    async def unfreeze(self, user: User, card_id: UUID) -> Card:
        """Unfreeze by the user. Never lifts a compliance freeze (423)."""
        card = self._lock_own(user.id, card_id)
        if card.compliance_frozen_at is not None or card.status == "compliance_frozen":
            self._refuse(CardUnavailable())
        if card.status not in ("active", "frozen") or not card.anchor_card_id:
            self._refuse(CardNotActive())
        if card.user_frozen_at is None:
            self._db.commit()
            return card
        state = self._db.query(User.access_state).filter(User.id == user.id).scalar()
        if state in NO_MONEY_OUT_STATES:
            # The converge for this access change has not run yet: fail closed.
            self._refuse(CardUnavailable())
        try:
            ac = await self._cards.unfreeze_card(card.anchor_card_id)
        except AnchorError as exc:
            log.warning("card_unfreeze_failed card=%s err=%s", card_id, _error_code(exc))
            ac = await self._read_back(card, exc, ANCHOR_ACTIVE)
        if ac.status != ANCHOR_ACTIVE:
            # "Not every frozen card is eligible": it stays frozen, on both sides.
            self._db.rollback()
            card_alert(
                "card_unfreeze_refused",
                f"card={card_id} anchor_status={ac.status} after a user unfreeze",
                hint="Anchor kept the card frozen. Ask Anchor why before the user retries.",
            )
            raise CardUnfreezeRefused()
        card.user_frozen_at = None
        card.status = settled_status(card)
        self._db.commit()
        log.info("card_unfrozen_by_user card=%s", card_id)
        return card

    async def _read_back(self, card: Card, exc: AnchorError, want: str) -> Any:
        """A lost answer (timeout, 5xx) may hide a change Anchor made: read the
        card back so our columns follow Anchor. A refusal, or no answer to the
        read either, or a card not in the state we asked for, changes nothing
        (503 to the app)."""
        if not isinstance(exc, AnchorUnavailable) and int(getattr(exc, "status", 0) or 0) < 500:
            self._refuse(CardProviderUnavailable())
        try:
            ac = await self._cards.get_card(card.anchor_card_id)
        except AnchorError:
            ac = None
        if ac is None or ac.status != want:
            self._refuse(CardProviderUnavailable())
        return ac

    # ── the compliance converge ──────────────────────────────────────────

    def _card_for(self, user_id: UUID) -> Card | None:
        return self._db.execute(
            select(Card)
            .where(Card.user_id == user_id, Card.status.in_(FREEZABLE))
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()

    async def converge(self, user_id: UUID, *, verify: bool = False) -> str:
        """Make the card's compliance freeze match the user's access state and
        any admin hold on the card (Task C8).
        Commits; never raises for an Anchor failure. ``verify`` (the daily
        reconcile) also reads the card back from Anchor when we hold a freeze."""
        # The card lock first, then the access state: a converge that waited on
        # the lock acts on the state as it is now, never on an older read.
        card = self._card_for(user_id)
        user = self._db.query(User).filter(User.id == user_id).populate_existing().first()
        if user is None or card is None:
            self._db.commit()
            return "no_card"
        # Hold while the user's access state stops money out, or while an admin
        # holds the card itself (Task C8): the reconcile never lifts that.
        want = user.access_state in NO_MONEY_OUT_STATES or card.admin_hold_at is not None
        card_id = card.id
        try:
            if want:
                outcome = await self._hold(card, verify=verify)
                if user.access_state == UserAccessState.closed and card.status != "terminating":
                    from app.services.card_terminate_service import begin_terminate  # noqa: PLC0415

                    begin_terminate(card, "account_closed", self._clock())
                    outcome = "frozen_closing"
            else:
                outcome = await self._lift(card)
            self._db.commit()
        except Exception as exc:  # noqa: BLE001 - stored, alerted, retried by the reconcile
            self._db.rollback()
            code = _error_code(exc)
            self._store_failure(card_id, want, code)
            card_alert(
                "card_compliance_freeze_failed" if want else "card_compliance_unfreeze_failed",
                f"card={card_id} user={user_id} err={code}",
                hint="The card stays blocked on our side; the daily reconcile retries.",
            )
            return "failed"
        if outcome == "frozen_closing":
            from app.services.card_terminate_service import enqueue_step  # noqa: PLC0415

            enqueue_step(card_id)
        if outcome != "unchanged":
            log.info("card_compliance_converge card=%s outcome=%s", card_id, outcome)
        return outcome

    async def _hold(self, card: Card, *, verify: bool) -> str:
        """Hold a compliance freeze. Our side first (fail closed), then Anchor."""
        first = card.compliance_frozen_at is None
        retry = card.compliance_freeze_error is not None
        if first:
            card.compliance_frozen_at = self._clock()
        card.status = settled_status(card)
        if not card.anchor_card_id:
            card.compliance_freeze_error = None
            return "frozen" if first else "unchanged"
        if card.user_frozen_at is not None and not retry and not verify:
            # The user's own freeze already holds the card INACTIVE at Anchor.
            return "frozen" if first else "unchanged"
        if not first and not retry:
            if not verify:
                return "unchanged"
            ac = await self._cards.get_card(card.anchor_card_id)
            if ac is None or ac.status != ANCHOR_ACTIVE:
                return "unchanged"
            card_alert(
                "card_freeze_mismatch",
                f"card={card.id} active at Anchor while we hold a compliance freeze",
                hint="Frozen again automatically. Find out who unfroze it.",
            )
        ac = await self._cards.freeze_card(card.anchor_card_id)
        if ac.status != ANCHOR_FROZEN:
            raise AnchorError(200, f"freeze_unconfirmed_{ac.status}"[:60])
        card.compliance_freeze_error = None
        return "frozen" if first else "repaired"

    async def _lift(self, card: Card) -> str:
        """Lift ONLY our compliance freeze; Anchor only when the user has not
        frozen the card too. A refused unfreeze keeps the card blocked."""
        if card.compliance_frozen_at is None:
            if card.compliance_freeze_error is not None:
                card.compliance_freeze_error = None
            return "unchanged"
        if card.user_frozen_at is None and card.status != "terminating" and card.anchor_card_id:
            ac = await self._cards.unfreeze_card(card.anchor_card_id)
            if ac.status != ANCHOR_ACTIVE:
                raise AnchorError(200, f"unfreeze_refused_{ac.status}"[:60])
        card.compliance_frozen_at = None
        card.compliance_freeze_error = None
        card.status = settled_status(card)
        return "unfrozen"

    def _store_failure(self, card_id: UUID, want: bool, code: str) -> None:
        """After a failed step: block the card on our side (a hold that failed at
        Anchor still holds here) and keep the error for the reconcile."""
        try:
            card = self._lock(card_id)
            if card is not None:
                if want and card.compliance_frozen_at is None:
                    card.compliance_frozen_at = self._clock()
                card.status = settled_status(card)
                card.compliance_freeze_error = code
            self._db.commit()
        except Exception:  # noqa: BLE001
            self._db.rollback()


# ── queueing and the daily reconcile ─────────────────────────────────────


def enqueue_sync(user_id: Any) -> None:
    """Queue a converge after an access change commits. Never raises: the
    change already happened, and the daily reconcile repairs a missed sync."""
    try:
        from app.workers.tasks.card_tasks import sync_card_freeze  # noqa: PLC0415

        sync_card_freeze.delay(str(user_id))
    except Exception as exc:  # noqa: BLE001
        log.warning("card freeze sync not queued user_id=%s err=%s", user_id, type(exc).__name__)


RECONCILE_BATCH = 500


def reconcile_candidates(db: Session, after: UUID | None, limit: int) -> list[UUID]:
    """Users whose card should hold, or holds, a compliance freeze, or whose
    last attempt failed (keyset pages, so no row is starved)."""
    q = (
        db.query(Card.user_id)
        .join(User, User.id == Card.user_id)
        .filter(Card.status.in_(FREEZABLE))
        .filter(
            or_(
                User.access_state.in_(list(NO_MONEY_OUT_STATES)),
                Card.compliance_frozen_at.isnot(None),
                Card.compliance_freeze_error.isnot(None),
                Card.admin_hold_at.isnot(None),
            )
        )
    )
    if after is not None:
        q = q.filter(Card.user_id > after)
    return [uid for (uid,) in q.order_by(Card.user_id).limit(limit).all()]


async def reconcile(service: CardFreezeService) -> dict[str, int]:
    counts: dict[str, int] = {}
    after: UUID | None = None
    while True:
        page = reconcile_candidates(service._db, after, RECONCILE_BATCH)
        service._db.commit()
        if not page:
            return counts
        after = page[-1]
        for user_id in page:
            try:
                key = await service.converge(user_id, verify=True)
            except Exception as exc:  # noqa: BLE001 - one bad row never stops the rest
                service._db.rollback()
                log.warning(
                    "card freeze reconcile failed user=%s err=%s", user_id, type(exc).__name__
                )
                key = "error"
            counts[key] = counts.get(key, 0) + 1


def card_freeze_service_for(db: Session) -> CardFreezeService:
    from app.integrations.anchor.factory import select_anchor_card_client  # noqa: PLC0415

    return CardFreezeService(db, card_client=select_anchor_card_client())


__all__ = [
    "CardFreezeService",
    "card_freeze_service_for",
    "enqueue_sync",
    "reconcile",
    "settled_status",
]

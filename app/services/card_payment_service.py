"""Card payments, the payments list and the daily card reconcile (virtual cards
plan 4.3 paths 4 and 6, Task C5).

Card payments are a read model. A ``cardPayment.*`` webhook is a pointer: the
payment is read back with ``GET /card-payments/:id`` and upserted by Anchor's
id into ``card_payments``. Nothing here moves wallet money: card spend comes
out of the card's own balance at Anchor, which the user funded earlier (C4).

Amounts arrive as integer minor units ("10000 means 100.00") and are turned
into naira once, in ``_naira``.

The reconcile first stores Anchor's latest payments on the card (a lost
webhook is healed there), then compares each live card's balance at Anchor with what our rows
say it should be: completed fundings, minus completed moves back, minus what
the payments cost (held authorisations plus settled spend, less refunds and
reversals). A difference above ₦1 raises an ops alert carrying ids and kobo
only.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models.card import Card, CardPayment, CardTransfer
from app.integrations.anchor.errors import AnchorError
from app.integrations.anchor.schemas import CardPayment as AnchorCardPayment
from app.services.card_alerts import card_alert
from app.services.card_service import naira_from_kobo, payment_spend

_ZERO = Decimal("0.00")
# A drift at or below this is rounding, not money.
RECONCILE_TOLERANCE = Decimal("1.00")
# Cards the reconcile reads: Anchor holds a card and it may hold money.
RECONCILE_STATUSES = ("active", "frozen", "compliance_frozen", "terminating")
PAGE_MAX = 50
# Payments read back per card by the reconcile. A card with more payments in a
# day than this needs the webhook; the drift alert still catches the gap.
BACKFILL_SIZE = 50


def _naira(kobo: int | None) -> Decimal | None:
    """Minor units to naira, the only conversion on this path."""
    return naira_from_kobo(kobo)


def _clip(value: str | None, size: int) -> str | None:
    return value[:size] if value else None


def _when(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _error_code(exc: Exception) -> str:
    return f"{type(exc).__name__}:{getattr(exc, 'status', None)}"[:120]


# ── the payments list ───────────────────────────────────────────────────────


def payment_view(p: CardPayment) -> dict[str, Any]:
    """One card payment as the app sees it. Never a card number."""

    def money(v: Any) -> str | None:
        return str(Decimal(v).quantize(Decimal("0.01"))) if v is not None else None

    return {
        "id": str(p.id),
        "status": p.status.lower(),
        "amount": money(p.amount_authorized),
        "amount_settled": money(p.amount_settled),
        "amount_refunded": money(p.amount_refunded),
        "amount_reversed": money(p.amount_reversed),
        "spent": money(payment_spend(p)),
        "currency": p.currency,
        "merchant_name": p.merchant_name,
        "merchant_category_code": p.merchant_category_code,
        "merchant_country": p.merchant_country,
        "decline_reason": p.decline_reason,
        "transaction_date": _aware(p.transaction_date).isoformat(),
    }


class BadCursor(ValueError):
    pass


def _encode_cursor(p: CardPayment) -> str:
    raw = f"{_aware(p.transaction_date).isoformat()}|{p.id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        when, pid = raw.split("|", 1)
        dt = datetime.fromisoformat(when)
        return (dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)), UUID(pid)
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise BadCursor() from None


def list_payments(
    db: Session, card_id: UUID, *, cursor: str | None = None, limit: int = 20
) -> tuple[list[CardPayment], str | None]:
    """Newest first. ``cursor`` is the opaque ``next_cursor`` of the page
    before; ``None`` when there is no next page."""
    limit = max(1, min(limit, PAGE_MAX))
    q = db.query(CardPayment).filter(CardPayment.card_id == card_id)
    if cursor:
        when, pid = _decode_cursor(cursor)
        q = q.filter(
            or_(
                CardPayment.transaction_date < when,
                and_(CardPayment.transaction_date == when, CardPayment.id < pid),
            )
        )
    rows = (
        q.order_by(CardPayment.transaction_date.desc(), CardPayment.id.desc())
        .limit(limit + 1)
        .all()
    )
    more = len(rows) > limit
    rows = rows[:limit]
    return rows, (_encode_cursor(rows[-1]) if more and rows else None)


# ── webhooks and the reconcile ─────────────────────────────────────────────


@dataclass(frozen=True)
class Drift:
    card_id: UUID
    expected: Decimal
    anchor: Decimal


class CardPaymentService:
    def __init__(self, db: Session, *, card_client: Any, clock=None) -> None:
        self._db = db
        self._cards = card_client
        self._clock = clock or (lambda: datetime.now(UTC))

    # ── path 4: a card payment event ─────────────────────────────────────

    async def on_payment_event(self, payment_id: str, event: str | None = None) -> str:
        """Confirm with a GET, then upsert. ``not_found`` when Anchor does not
        show the payment yet (the webhook is retried); ``unmatched`` when it
        is on a card we do not hold. An unreadable answer raises (retried)."""
        payment = await self._cards.get_card_payment(payment_id)
        if payment is None:
            return "not_found"
        outcome, card_id = self.upsert(payment, event)
        if card_id is not None:
            await self._refresh_balance(card_id)
        return outcome

    def upsert(self, p: AnchorCardPayment, event: str | None = None) -> tuple[str, UUID | None]:
        """Store what Anchor says now, keyed by Anchor's payment id. The GET is
        the truth, so an event arriving late or twice writes the same row."""
        card = (
            self._db.query(Card).filter(Card.anchor_card_id == p.card_id).one_or_none()
            if p.card_id
            else None
        )
        if card is None:
            card_alert("card_payment_unmatched", f"anchor_payment={p.id}")
            return "unmatched", None
        values = {
            "status": p.status.upper()[:24],
            "currency": _clip(p.currency, 3),
            "amount_authorized": _naira(p.amount_kobo),
            "amount_settled": _naira(p.settled_kobo),
            "amount_refunded": _naira(p.refunded_kobo),
            "amount_reversed": _naira(p.reversed_kobo),
            "merchant_name": _clip(p.merchant_name, 140),
            "merchant_category_code": _clip(p.merchant_category_code, 8),
            "merchant_country": _clip(p.merchant_country, 56),
            "decline_reason": _clip(p.decline_reason, 60),
        }
        if event:
            values["last_event"] = _clip(event, 40)
        for attempt in (1, 2):
            row = (
                self._db.query(CardPayment)
                .filter(CardPayment.anchor_payment_id == p.id)
                .with_for_update()
                .one_or_none()
            )
            if row is not None:
                changed = any(getattr(row, k) != v for k, v in values.items() if k != "last_event")
                if row.card_id != card.id:
                    # Anchor moved a payment between cards: never follow it.
                    card_alert("card_payment_card_changed", f"anchor_payment={p.id}")
                    return "unmatched", None
                for k, v in values.items():
                    setattr(row, k, v)
                self._db.commit()
                return ("updated" if changed else "unchanged"), card.id
            self._db.add(
                CardPayment(
                    card_id=card.id,
                    user_id=card.user_id,
                    anchor_payment_id=p.id,
                    transaction_date=_when(p.transaction_date) or self._clock(),
                    **values,
                )
            )
            try:
                self._db.commit()
                return "created", card.id
            except IntegrityError:
                # Another worker stored it first: update that row instead.
                self._db.rollback()
                if attempt == 2:
                    raise
        raise AssertionError("unreachable")

    async def _refresh_balance(self, card_id: UUID) -> None:
        """Best effort: never raises."""
        card = self._db.get(Card, card_id)
        if card is None or not card.anchor_card_id:
            return
        try:
            ac = await self._cards.get_card(card.anchor_card_id)
        except AnchorError as exc:
            log.warning("card_balance_refresh_failed card=%s err=%s", card_id, _error_code(exc))
            return
        if ac is None or ac.available_kobo is None:
            return
        card.balance_cached = naira_from_kobo(ac.available_kobo)
        card.balance_checked_at = self._clock()
        self._db.commit()

    # ── path 6: the daily reconcile ──────────────────────────────────────

    def expected_balance(self, card_id: UUID) -> Decimal:
        """What our rows say the card holds: fundings in, moves back out, and
        what each payment costs now (``payment_spend``)."""

        def moved(direction: str) -> Decimal:
            kobo = (
                self._db.query(func.coalesce(func.sum(CardTransfer.amount_kobo), 0))
                .filter(
                    CardTransfer.card_id == card_id,
                    CardTransfer.direction == direction,
                    CardTransfer.status == "completed",
                )
                .scalar()
            )
            return naira_from_kobo(int(kobo or 0)) or _ZERO

        spend = sum(
            (payment_spend(p) for p in self._db.query(CardPayment).filter_by(card_id=card_id)),
            _ZERO,
        )
        return (moved("fund") - moved("unfund") - spend).quantize(Decimal("0.01"))

    def _has_open_transfer(self, card_id: UUID) -> bool:
        return (
            self._db.query(CardTransfer.id)
            .filter(
                CardTransfer.card_id == card_id,
                CardTransfer.status.in_(("pending", "submitted")),
            )
            .first()
            is not None
        )

    async def backfill(self, card: Card) -> None:
        """Store Anchor's latest payments on this card: a lost
        ``cardPayment.*`` webhook is healed here (card events are not in the
        webhook replay set). Raises ``AnchorError`` when the list is unreadable."""
        for p in await self._cards.list_card_payments(card.anchor_card_id, size=BACKFILL_SIZE):
            if p.card_id is None:
                p = p.model_copy(update={"card_id": card.anchor_card_id})
            elif p.card_id != card.anchor_card_id:
                continue
            self.upsert(p)

    async def reconcile_one(self, card: Card) -> str:
        """``ok``, ``drift``, ``skipped`` (a move still open: it would show as
        drift until it settles) or ``unreadable``."""
        if not card.anchor_card_id or self._has_open_transfer(card.id):
            return "skipped"
        try:
            await self.backfill(card)
            ac = await self._cards.get_card(card.anchor_card_id)
        except AnchorError as exc:
            log.warning("card_reconcile_unreadable card=%s err=%s", card.id, _error_code(exc))
            return "unreadable"
        if ac is None or ac.available_kobo is None:
            return "unreadable"
        anchor = naira_from_kobo(ac.available_kobo) or _ZERO
        card.balance_cached = anchor
        card.balance_checked_at = self._clock()
        self._db.commit()
        expected = self.expected_balance(card.id)
        if abs(anchor - expected) <= RECONCILE_TOLERANCE:
            return "ok"
        # Ids and kobo only: never names, numbers or Anchor bodies.
        card_alert(
            "card_reconcile_drift",
            f"card={card.id} anchor_card={card.anchor_card_id} "
            f"expected_kobo={int(expected * 100)} anchor_kobo={int(anchor * 100)}",
            "Compare the card's transfers and payments at Anchor with ours.",
        )
        return "drift"

    async def reconcile(self) -> dict[str, int]:
        """Every card Anchor holds, one at a time (ids first, so a long run
        never keeps a big result set open)."""
        counts: dict[str, int] = {}
        ids = [
            cid
            for (cid,) in self._db.query(Card.id)
            .filter(Card.status.in_(RECONCILE_STATUSES))
            .order_by(Card.created_at)
            .all()
        ]
        for cid in ids:
            card = self._db.get(Card, cid)
            if card is None or card.status not in RECONCILE_STATUSES:
                continue
            try:
                outcome = await self.reconcile_one(card)
            except Exception as exc:  # noqa: BLE001 - one card never stops the rest
                self._db.rollback()
                log.error("card_reconcile_error card=%s err=%s", card.id, _error_code(exc))
                outcome = "error"
            counts[outcome] = counts.get(outcome, 0) + 1
        return counts


def card_payment_service_for(db: Session) -> CardPaymentService:
    from app.integrations.anchor.factory import select_anchor_card_client  # noqa: PLC0415

    return CardPaymentService(db, card_client=select_anchor_card_client())

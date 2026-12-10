"""Closing a card (virtual cards plan 4.3 path 5, Task C6; decision C15).

Three ways in, one path out:

- the user's ``DELETE /cards/{id}`` (reason ``user_request``),
- the compliance converge when an account is ``closed`` (``account_closed``),
- account deletion (``account_deletion``): ``close_for_deletion`` refuses while
  the card still holds money or is busy, so a deleted account never leaves
  money behind on a card.

``begin_terminate`` marks the card ``terminating`` (the caller commits). Then
``step``, run at once by a task and every few minutes by the sweeper:

1. a move between balance and card still open: wait for it;
2. money available on the card (a fresh GET): move all of it back to the
   balance through the card transfer outbox (``unfund_for_close``: no limit,
   no gate, credited once on ``COMPLETED``);
3. money still held by unsettled card payments: wait, daily, until Anchor
   settles or voids them;
4. nothing left: cancel at Anchor (``DELETE``), then ``terminated``.

Money still on a closing card 30 days after the close began alerts ops once
(the sweeper keeps trying). Logs and alerts carry ids, enums and kobo only.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models.card import LIVE_CARD_STATUSES, Card, CardTransfer
from app.db.models.user import User
from app.integrations.anchor.errors import AnchorError
from app.services.card_alerts import card_alert
from app.services.card_errors import (
    CardError,
    CardNotActive,
    CardNotFound,
    CardUnavailable,
)
from app.services.card_service import naira_from_kobo
from app.services.user_access_errors import NO_MONEY_OUT_STATES

# The step for a card is claimed for this long (Anchor calls time out at 20 s).
STEP_LEASE = timedelta(minutes=5)
# Waiting on a move or a cancel we can retry soon.
SOON = timedelta(minutes=2)
# Waiting on card payments to settle, or a move back Anchor refused: daily.
DAILY = timedelta(hours=24)
# Money still on the card this long after the close began: tell ops (once).
OVERDUE_AFTER = timedelta(days=30)
OVERDUE_MARK = "terminate_overdue"
OPEN = ("pending", "submitted")
REASONS = ("user_request", "account_closed", "account_deletion")


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _error_code(exc: Exception) -> str:
    return f"{type(exc).__name__}:{getattr(exc, 'status', '')}"[:120]


def begin_terminate(card: Card, reason: str, now: datetime) -> bool:
    """Mark a live card ``terminating``. The caller holds the row lock and
    commits. False when the card is not one that can start closing."""
    if card.status not in ("active", "frozen", "compliance_frozen"):
        return False
    card.status = "terminating"
    card.terminate_requested_at = now
    card.terminate_reason = reason[:40]
    card.attempts = 0
    card.next_attempt_at = now
    card.last_error = None
    card.failure_reason = None
    return True


def _open_moves(db: Session, card_id: UUID) -> bool:
    return (
        db.query(CardTransfer.id)
        .filter(CardTransfer.card_id == card_id, CardTransfer.status.in_(OPEN))
        .first()
        is not None
    )


def close_for_deletion(db: Session, user_id: UUID, now: datetime) -> UUID | None:
    """Account deletion's card step (plan 4.5). Locks the live card and either
    starts closing it (returns its id; the caller commits, then calls
    ``enqueue_step``) or refuses with ``ValueError``:

    - ``CARD_NOT_EMPTY``: money on the card or on its way; the user moves it
      back to the balance (and out) first, like any balance;
    - ``CARD_BUSY``: the card is being created, or closing with money still on
      it.

    Uses the cached card balance; the anonymisation sweep still refuses any
    balance that lands later, and the close step moves back anything it finds."""
    card = db.execute(
        select(Card)
        .where(Card.user_id == user_id, Card.status.in_(LIVE_CARD_STATUSES))
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if card is None:
        return None
    holds_money = card.balance_cached > 0 or _open_moves(db, card.id)
    if card.status == "creating":
        raise ValueError("CARD_BUSY")
    if card.status == "terminating":
        if holds_money:
            raise ValueError("CARD_BUSY")
        return None
    if holds_money:
        raise ValueError("CARD_NOT_EMPTY")
    begin_terminate(card, "account_deletion", now)
    return card.id


def _card_client() -> Any:
    from app.integrations.anchor.factory import select_anchor_card_client  # noqa: PLC0415

    return select_anchor_card_client()


async def check_card_for_deletion(db: Session, user_id: UUID) -> None:
    """Before account deletion takes its locks: read the live card at Anchor
    (the cached balance misses refunds and voided holds since the last read).
    Raises ``ValueError`` like ``close_for_deletion``: ``CARD_NOT_EMPTY`` when
    money is available or held on it, ``CARD_BUSY`` when it is being made,
    closing with money, or Anchor cannot tell us (never guess). Stores the
    fresh balance, so the locked check that follows agrees."""
    card = (
        db.query(Card).filter(Card.user_id == user_id, Card.status.in_(LIVE_CARD_STATUSES)).first()
    )
    if card is None:
        return
    if card.status == "creating" or not card.anchor_card_id:
        raise ValueError("CARD_BUSY")
    card_id, closing = card.id, card.status == "terminating"
    db.commit()  # end the read before the HTTP call
    try:
        ac = await _card_client().get_card(card.anchor_card_id)
    except AnchorError as exc:
        log.warning("card_deletion_check_failed card=%s err=%s", card_id, _error_code(exc))
        raise ValueError("CARD_BUSY") from None
    if ac is None:
        return  # gone at Anchor: nothing on it
    if ac.available_kobo is None or ac.ledger_kobo is None:
        raise ValueError("CARD_BUSY")
    db.query(Card).filter(Card.id == card_id).update(
        {"balance_cached": naira_from_kobo(ac.available_kobo), "balance_checked_at": _now()}
    )
    db.commit()
    if ac.available_kobo > 0 or ac.ledger_kobo > 0:
        raise ValueError("CARD_BUSY" if closing else "CARD_NOT_EMPTY")


def enqueue_step(card_id: Any) -> None:
    """Queue one close step now. Never raises: the sweeper picks it up anyway."""
    try:
        from app.workers.tasks.card_tasks import terminate_card  # noqa: PLC0415

        terminate_card.delay(str(card_id))
    except Exception as exc:  # noqa: BLE001
        log.warning("card terminate not queued card=%s err=%s", card_id, type(exc).__name__)


class CardTerminateService:
    """``funding`` is a ``CardFundingService`` with the same session."""

    def __init__(self, db: Session, *, card_client: Any, funding: Any, now: Any = None) -> None:
        self._db = db
        self._cards = card_client
        self._funding = funding
        self._clock = now or _now

    def _lock(self, card_id: UUID) -> Card | None:
        return self._db.execute(
            select(Card)
            .where(Card.id == card_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()

    # ── the user's own close ─────────────────────────────────────────────

    def request_close(self, user: User, card_id: UUID) -> Card:
        """``DELETE /cards/{id}``. Money on the card comes back to the balance
        first. A compliance frozen card cannot be closed by the user (423)."""
        card = self._lock(card_id)
        if card is None or card.user_id != user.id:
            self._db.rollback()
            raise CardNotFound()
        if card.status == "terminating":
            self._db.commit()
            return card
        if card.status == "compliance_frozen" or card.compliance_frozen_at is not None:
            self._db.rollback()
            raise CardUnavailable()
        state = self._db.query(User.access_state).filter(User.id == user.id).scalar()
        if state in NO_MONEY_OUT_STATES:
            # Restricted, converge not run yet: closing would empty the card to
            # the balance, which only an approved admin action may do (C15).
            self._db.rollback()
            raise CardUnavailable()
        if not begin_terminate(card, "user_request", self._clock()):
            self._db.rollback()
            raise CardNotActive()
        self._db.commit()
        log.info("card_close_requested card=%s reason=user_request", card_id)
        enqueue_step(card_id)
        return card

    # ── one step ─────────────────────────────────────────────────────────

    def _later(self, card_id: UUID, wait: timedelta, error: str | None = None) -> None:
        card = self._lock(card_id)
        if card is not None and card.status == "terminating":
            card.next_attempt_at = self._clock() + wait
            card.last_error = error
            self._check_overdue(card)
        self._db.commit()

    def _check_overdue(self, card: Card) -> None:
        started = _aware(card.terminate_requested_at)
        if started is None or card.failure_reason == OVERDUE_MARK:
            return
        if self._clock() - started < OVERDUE_AFTER:
            return
        card.failure_reason = OVERDUE_MARK
        card_alert(
            "card_terminate_overdue",
            f"card={card.id} still closing 30 days after the close began"
            f" kobo_cached={int(card.balance_cached * 100)}",
            hint="Money is still on the card at Anchor. Take it up with Anchor.",
        )

    async def step(self, card_id: UUID) -> str:
        card = self._db.get(Card, card_id)
        if card is None or card.status != "terminating":
            return "skipped"
        if _open_moves(self._db, card_id):
            self._later(card_id, SOON)
            return "waiting_transfer"
        if not card.anchor_card_id:
            return self._finish(card_id)
        try:
            ac = await self._cards.get_card(card.anchor_card_id)
        except AnchorError as exc:
            self._later(card_id, SOON, _error_code(exc))
            return "unknown"
        if ac is None:
            # Not found at Anchor: nothing left to cancel.
            card_alert("card_missing_at_anchor", f"card={card_id} not found while closing")
            return self._finish(card_id)
        if ac.available_kobo is None or ac.ledger_kobo is None:
            # Never cancel on a balance we cannot read: money could be stranded.
            self._later(card_id, SOON, "balance_unknown")
            return "balance_unknown"
        available = int(ac.available_kobo)
        held = max(int(ac.ledger_kobo) - available, 0)
        if available > 0:
            return await self._move_back(card_id)
        if held > 0:
            self._later(card_id, DAILY, "held_by_payments")
            return "waiting_settlement"
        try:
            await self._cards.cancel_card(card.anchor_card_id)
        except AnchorError as exc:
            log.warning("card_cancel_failed card=%s err=%s", card_id, _error_code(exc))
            self._later(card_id, SOON, _error_code(exc))
            return "cancel_failed"
        return self._finish(card_id)

    async def _move_back(self, card_id: UUID) -> str:
        try:
            row = await self._funding.unfund_for_close(card_id)
        except CardError as exc:
            # Busy money lock or Anchor unreadable: try again soon.
            self._later(card_id, SOON, exc.code)
            return "unfund_retry"
        if row is None:
            self._later(card_id, SOON)
            return "unfund_retry"
        if row.status == "failed":
            log.warning("card_close_unfund_failed card=%s row=%s", card_id, row.id)
            self._later(card_id, DAILY, f"unfund_{row.failure_reason or 'failed'}"[:120])
            return "unfund_failed"
        self._later(card_id, timedelta(0) if row.status == "completed" else SOON)
        return "unfunded" if row.status == "completed" else "unfund_pending"

    def _finish(self, card_id: UUID) -> str:
        card = self._lock(card_id)
        if card is None or card.status != "terminating":
            self._db.rollback()
            return "skipped"
        card.status = "terminated"
        card.terminated_at = self._clock()
        card.next_attempt_at = None
        card.last_error = None
        card.balance_cached = 0
        card.balance_checked_at = self._clock()
        self._db.commit()
        log.info("card_terminated card=%s reason=%s", card_id, card.terminate_reason)
        return "terminated"

    # ── the sweeper ──────────────────────────────────────────────────────

    def claim_due(self, limit: int = 50) -> list[UUID]:
        now = self._clock()
        rows = (
            self._db.execute(
                select(Card)
                .where(
                    Card.status == "terminating",
                    or_(Card.next_attempt_at.is_(None), Card.next_attempt_at <= now),
                )
                .order_by(Card.next_attempt_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
            .scalars()
            .all()
        )
        ids = []
        for card in rows:
            card.next_attempt_at = now + STEP_LEASE
            card.attempts = (card.attempts or 0) + 1
            ids.append(card.id)
        self._db.commit()
        return ids


def card_terminate_service_for(db: Session, redis: Any) -> CardTerminateService:
    from app.integrations.anchor.factory import select_anchor_card_client  # noqa: PLC0415
    from app.services.card_funding_service import card_funding_service_for  # noqa: PLC0415

    return CardTerminateService(
        db, card_client=select_anchor_card_client(), funding=card_funding_service_for(db, redis)
    )


async def sweep_terminating_cards(service: CardTerminateService, limit: int = 50) -> dict[str, int]:
    counts: dict[str, int] = {}
    for card_id in service.claim_due(limit):
        try:
            outcome = await service.step(card_id)
        except Exception as exc:  # noqa: BLE001 - one card never stops the sweep
            service._db.rollback()
            log.error("card_terminate_failed card=%s err=%s", card_id, type(exc).__name__)
            outcome = "error"
        counts[outcome] = counts.get(outcome, 0) + 1
        await asyncio.sleep(0)
    return counts


__all__ = [
    "REASONS",
    "CardTerminateService",
    "begin_terminate",
    "card_terminate_service_for",
    "close_for_deletion",
    "enqueue_step",
    "sweep_terminating_cards",
]

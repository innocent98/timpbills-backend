"""Money between the wallet and the virtual card (virtual cards plan 4.3
paths 2 and 3, Task C4; Review Focus 1 and 2).

The card has its own balance at Anchor (decision C2). Adding money is a card
transfer from the user's deposit account to the card; moving it back is the
reverse. ``card_transfers`` is the outbox: one row per move, our ``reference``
sent to Anchor, statuses ``pending`` (written, not yet confirmed sent),
``submitted`` (sent, Anchor answered PENDING, or the answer was lost),
``completed`` and ``failed``.

**Add money (fund).** Inside the user's money lock, after the spend lock and
the access state: the card is active and not frozen, the amount is at least
``card_min_funding``, ``spendable_now`` covers it (balance minus holds, minus
pockets, minus money already promised to Anchor), the daily sending limit
(``card_funding`` is a counted type, C8), the monthly card limit (C6), the
tier balance limit on balance plus card (C9), then the transaction gate (rail
``card_funding``, counterparty ``card:<uuid>``). The ``card_funding``
transaction and the outbox row commit together, then Anchor is called. The
mirror is debited only when Anchor says ``COMPLETED``, once, keyed by the row
(``card_transfer:<row id>``). Until then the row counts in
``AnchorMoneyService.in_flight_outbound_total``, so the same money cannot be
spent twice by a P2P, a bill or a bank transfer.

**Move back (unfund).** Allowed on an active or a user frozen card, never on a
compliance frozen one (C15). The amount must be on the card now (a fresh GET,
less moves back still open). No limit and no gate: the money comes home. On
``COMPLETED`` the mirror is credited once (``OverCapPolicy.LOCK``: the user's
own money is never refused).

**Outcomes.** The request applies the answer it gets; ``cardTransfer.*``
webhooks and the sweeper confirm with a GET and apply through the same
``apply`` under the row lock, so a replay or a race applies nothing twice. A
lost answer (timeout, 5xx) leaves the row ``submitted``; the sweeper looks it
up by reference. Absent after ``ABSENT_LOOKUPS`` lookups and ``ABSENT_AFTER``,
it is failed (nothing moved) and looked up again for ``REVISIT_FOR``; if Anchor
shows it after all, the row is reopened and booked (the mirror follows Anchor).

Logs ids, enums and kobo only.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.db.models._enums import SpendLockReason, TransactionStatus, TransactionType
from app.db.models.card import Card, CardTransfer
from app.db.models.transaction import Transaction
from app.db.models.transaction_event import TransactionEvent
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.db.models.wallet_credit_key import WalletCreditKey
from app.integrations.anchor.errors import (
    AnchorDuplicateReference,
    AnchorError,
    AnchorReferenceConflict,
    AnchorUnavailable,
)
from app.integrations.anchor.schemas import AnchorCard, CardTransferResult
from app.services import card_settings
from app.services.anchor_money_errors import PaymentsUnavailable
from app.services.anchor_money_service import AnchorMoneyService, _LockBusy, _LockUnavailable
from app.services.card_alerts import card_alert
from app.services.card_errors import (
    CardAmountTooLow,
    CardBalanceLimit,
    CardBalanceTooLow,
    CardBusy,
    CardError,
    CardInsufficientBalance,
    CardMonthlyLimit,
    CardNotActive,
    CardNotFound,
    CardProviderUnavailable,
    CardsDisabled,
    CardUnavailable,
)
from app.services.card_service import _notify, funded_this_month, naira_from_kobo
from app.services.card_settings import CardSettings
from app.services.outbound_limit_service import OutboundLimitService
from app.services.transaction_facts_service import card_counterparty
from app.services.transaction_gate import TransactionGate
from app.services.transaction_service import TransactionService
from app.services.user_access_errors import NO_MONEY_OUT_STATES
from app.services.wallet_service import (
    ForcedDebit,
    InsufficientBalance,
    OverCapPolicy,
    WalletKeyAlreadyApplied,
    WalletService,
    balance_cap_for,
)

# The gate rail and the facts counterparty for money added to a card (plan 4.5).
CARD_RAIL = "card_funding"
OPEN = ("pending", "submitted")
# Cards an approved admin unfund may empty (Task C8). A closing card is emptied
# by the terminate step instead.
ADMIN_UNFUNDABLE = ("active", "frozen", "compliance_frozen")
ADMIN_UNFUND_STUCK_AFTER = timedelta(hours=1)
# The request that wrote a row holds it this long (the HTTP timeout is 20 s).
FUND_LEASE = timedelta(minutes=5)
# A move Anchor has not finished (PENDING, or an answer we lost): look again.
POLL_EVERY = timedelta(minutes=1)
# A lost answer is "never happened" only after this many lookups by reference
# that find nothing AND this much age (the NIP rule, S1 R7-p6).
ABSENT_LOOKUPS = 3
ABSENT_AFTER = timedelta(minutes=10)
ABSENT_REASON = "absent"
# A row failed as absent is still looked up this long, this often.
REVISIT_FOR = timedelta(hours=24)
REVISIT_EVERY = timedelta(minutes=30)
# Still not finished at Anchor after this long: tell ops once.
STUCK_ALERT_AFTER = timedelta(hours=1)

TITLES = {"fund": "Added to virtual card", "unfund": "Moved from virtual card"}
USER_STATUS = {
    "pending": "pending",
    "submitted": "pending",
    "completed": "completed",
    "failed": "failed",
}
FUND_FAILED_MESSAGE = "We could not add money to your card. Nothing left your balance."
UNFUND_FAILED_MESSAGE = (
    "We could not move money back to your balance. Your card balance has not changed."
)


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _naira(amount: Decimal | str | int) -> Decimal:
    return Decimal(str(amount)).quantize(Decimal("0.01"))


def _kobo(amount: Decimal) -> int:
    return int((amount * 100).to_integral_value())


def _amount(row: CardTransfer) -> Decimal:
    return naira_from_kobo(int(row.amount_kobo)) or Decimal("0.00")


def _error_code(exc: Exception) -> str:
    return f"{type(exc).__name__}:{getattr(exc, 'status', None)}"[:120]


def _maybe_landed(exc: AnchorError) -> bool:
    status = int(getattr(exc, "status", 0) or 0)
    return status == 0 or status >= 500 or status in (408, 409)


def transfer_reference(row_id: UUID) -> str:
    """Our reference at Anchor: the row id, nothing personal."""
    return f"tbcard{row_id.hex}"


def open_unfund_kobo(db: Session, card_id: UUID) -> int:
    """Money being moved back that Anchor may not show as gone yet."""
    total = (
        db.query(func.coalesce(func.sum(CardTransfer.amount_kobo), 0))
        .filter(
            CardTransfer.card_id == card_id,
            CardTransfer.direction == "unfund",
            CardTransfer.status.in_(OPEN),
        )
        .scalar()
    )
    return int(total or 0)


def transfer_view(row: CardTransfer, tx: Transaction | None) -> dict[str, Any]:
    """One move as the app sees it."""
    status = USER_STATUS[row.status]
    message = None
    if status == "failed":
        message = FUND_FAILED_MESSAGE if row.direction == "fund" else UNFUND_FAILED_MESSAGE
    return {
        "id": str(row.id),
        "reference": tx.reference if tx is not None else None,
        "direction": row.direction,
        "amount": str(_amount(row)),
        "status": status,
        "created_at": _aware(row.created_at).isoformat() if row.created_at else None,
        "completed_at": _aware(row.completed_at).isoformat() if row.completed_at else None,
        "message": message,
    }


@dataclass
class _Send:
    row_id: UUID
    direction: str
    anchor_card_id: str
    deposit_account_id: str
    amount_kobo: int
    reference: str


class CardFundingService:
    """Same clients as ``CardService``: ``card_client`` for the card product,
    ``money_client`` for the money lock's Master lookups and the wallet."""

    def __init__(
        self,
        db: Session,
        *,
        card_client: Any,
        money_client: Any,
        redis: Any,
        now: Any = None,
    ) -> None:
        self._db = db
        self._cards = card_client
        self._clock = now or _now
        self._money = AnchorMoneyService(db, money_client, redis, now=self._clock)
        self._tx = TransactionService(db=db)
        self._wallet = WalletService(db=db)

    # ── helpers ──────────────────────────────────────────────────────────

    def _own(self, user_id: UUID, card_id: UUID) -> Card:
        card = self._db.get(Card, card_id)
        if card is None or card.user_id != user_id:
            raise CardNotFound()
        return card

    def _lock_card(self, card_id: UUID) -> Card:
        return self._db.execute(
            select(Card)
            .where(Card.id == card_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one()

    def _lock_row(self, row_id: UUID) -> CardTransfer | None:
        return self._db.execute(
            select(CardTransfer)
            .where(CardTransfer.id == row_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()

    def _lock_tx(self, tx_id: UUID) -> Transaction:
        return self._db.execute(
            select(Transaction)
            .where(Transaction.id == tx_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one()

    @staticmethod
    def _require_fundable(card: Card) -> None:
        if card.status == "compliance_frozen":
            raise CardUnavailable()
        if card.status != "active" or card.user_frozen_at is not None:
            raise CardNotActive()

    @staticmethod
    def _require_unfundable(card: Card) -> None:
        # A user freeze never traps money (plan 4.3 path 3); a compliance
        # freeze does (C15: only an approved admin action empties it).
        if card.status == "compliance_frozen" or card.compliance_frozen_at is not None:
            raise CardUnavailable()
        if card.status not in ("active", "frozen") or not card.anchor_card_id:
            raise CardNotActive()

    async def _fresh_card(self, card: Card) -> AnchorCard:
        """The card at Anchor now; caches its balance. Fails closed."""
        try:
            ac = await self._cards.get_card(card.anchor_card_id)
        except AnchorError as exc:
            log.warning("card_balance_unknown card=%s err=%s", card.id, _error_code(exc))
            raise CardProviderUnavailable() from None
        if ac is None or ac.available_kobo is None:
            raise CardProviderUnavailable()
        self._store_balance(card.id, ac)
        return ac

    def _store_balance(self, card_id: UUID, ac: AnchorCard) -> None:
        if ac.available_kobo is None:
            return
        self._db.execute(
            Card.__table__.update()
            .where(Card.id == card_id)
            .values(
                balance_cached=naira_from_kobo(ac.available_kobo),
                balance_checked_at=self._clock(),
            )
        )
        self._db.commit()

    async def refresh_balance(self, card_id: UUID) -> None:
        """Best effort, after a move finished: never raises."""
        card = self._db.get(Card, card_id)
        if card is None or not card.anchor_card_id:
            return
        try:
            ac = await self._cards.get_card(card.anchor_card_id)
        except AnchorError as exc:
            log.warning("card_balance_refresh_failed card=%s err=%s", card_id, _error_code(exc))
            return
        if ac is not None:
            self._store_balance(card_id, ac)

    async def _locked(self, user_id: UUID, work):
        try:
            async with self._money.money_lock(user_id):
                return await work()
        except _LockBusy:
            raise CardBusy() from None
        except _LockUnavailable:
            raise PaymentsUnavailable("money lock unavailable") from None

    # ── add money to the card ────────────────────────────────────────────

    async def fund(self, user: User, card_id: UUID, amount: Decimal | str) -> CardTransfer:
        """Plan 4.3 path 2. Returns the outbox row (completed, pending or
        failed). Refusals raise before anything is written."""
        cfg = card_settings.load(self._db)
        if not cfg.enabled:
            raise CardsDisabled()
        amount = _naira(amount)
        card = self._own(user.id, card_id)
        self._require_fundable(card)
        if amount < cfg.min_funding:
            raise CardAmountTooLow({"min_funding": str(cfg.min_funding)})
        # The Anchor rollout and the money out kill switch.
        self._money.guard_enabled(user)

        async def work() -> CardTransfer:
            ac = await self._fresh_card(self._db.get(Card, card_id))
            row_id = self._write_fund(user.id, card_id, amount, cfg, ac)
            await self._send(row_id)
            return self._row(row_id)

        return await self._locked(user.id, work)

    def _write_fund(
        self, user_id: UUID, card_id: UUID, amount: Decimal, cfg: CardSettings, ac: AnchorCard
    ) -> UUID:
        """Every check, then the transaction and the outbox row in one commit.
        Runs inside the money lock."""
        self._wallet.raise_if_spend_locked(user_id=user_id)
        card = self._lock_card(card_id)
        self._require_fundable(card)
        user = self._db.get(User, user_id)
        if self._money.spendable_now(user_id) < amount:
            raise CardInsufficientBalance()
        OutboundLimitService(self._db, now=self._clock).check(user, amount)
        funded = funded_this_month(self._db, user_id, self._clock())
        if funded + amount > cfg.monthly_funding_limit:
            left = max(cfg.monthly_funding_limit - funded, Decimal("0.00"))
            raise CardMonthlyLimit({"monthly_funding_left": str(left)})
        # Decision C9: money on the card counts toward the tier balance limit.
        # Adding money moves it from the balance to the card, so the total is
        # the same before and after: a user already over the limit (money that
        # landed while it was parked on the card) cannot keep parking it.
        cap = balance_cap_for(user.kyc_level)
        if cap is not None:
            balance = self._db.query(Wallet.balance).filter(Wallet.user_id == user_id).scalar()
            on_card = naira_from_kobo(ac.available_kobo) or Decimal("0.00")
            if Decimal(balance or 0) + on_card > cap:
                raise CardBalanceLimit({"limit": str(cap)})
        # The AML checkpoint, last, before anything is written (held: nothing
        # moves; a step up answers 428 and the app resends the same request).
        TransactionGate(self._db, now=self._clock()).enforce(
            user_id=user_id,
            rail=CARD_RAIL,
            amount=amount,
            counterparty_key=card_counterparty(card_id).key,
            counterparty_name=card_counterparty(card_id).name,
        )
        return self._write_row(card, "fund", amount)

    def _write_row(
        self, card: Card, direction: str, amount: Decimal, *, origin: str | None = None
    ) -> UUID:
        meta: dict[str, Any] = {
            "card_id": str(card.id),
            "last4": card.last4,
            "title": TITLES[direction],
        }
        if origin is not None:
            # ``admin``: an approved admin unfund (Task C8). A failure is for ops,
            # never a push to the user (who did not ask for it). Internal: stripped
            # from every customer view (``INTERNAL_META_KEYS``, no tipping off).
            meta["card_move_origin"] = origin
        tx = self._tx.create(
            user_id=card.user_id,
            type=(
                TransactionType.card_funding
                if direction == "fund"
                else TransactionType.card_unfunding
            ),
            amount=amount,
            meta=meta,
            commit=False,
            counterparty=card_counterparty(card.id),
        )
        row_id = uuid4()
        self._db.add(
            CardTransfer(
                id=row_id,
                card_id=card.id,
                user_id=card.user_id,
                transaction_id=tx.id,
                direction=direction,
                status="pending",
                amount_kobo=_kobo(amount),
                reference=transfer_reference(row_id),
                # This request holds the row; the sweeper takes it only after.
                attempts=1,
                next_attempt_at=self._clock() + FUND_LEASE,
            )
        )
        self._db.commit()
        log.info(
            "card_transfer_started row=%s card=%s direction=%s kobo=%s",
            row_id,
            card.id,
            direction,
            _kobo(amount),
        )
        return row_id

    def _row(self, row_id: UUID) -> CardTransfer:
        self._db.expire_all()
        return self._db.get(CardTransfer, row_id)

    # ── move money back to the balance ───────────────────────────────────

    async def unfund(self, user: User, card_id: UUID, amount: Decimal | str) -> CardTransfer:
        """Plan 4.3 path 3. No limit and no gate. Allowed while the cards flag
        is off (plan 9: emptying a card never stops)."""
        amount = _naira(amount)
        if amount <= 0:
            raise CardAmountTooLow({"min_funding": "0.01"})
        card = self._own(user.id, card_id)
        self._require_unfundable(card)
        if user.access_state in NO_MONEY_OUT_STATES:
            # A restricted user's card is frozen for compliance (Task C6); it is
            # emptied only by an approved admin action. Same neutral answer.
            raise CardUnavailable()

        async def work() -> CardTransfer:
            ac = await self._fresh_card(self._db.get(Card, card_id))
            row_id = self._write_unfund(card_id, amount, ac)
            await self._send(row_id)
            return self._row(row_id)

        return await self._locked(user.id, work)

    def _write_unfund(self, card_id: UUID, amount: Decimal, ac: AnchorCard) -> UUID:
        card = self._lock_card(card_id)
        self._require_unfundable(card)
        state = self._db.query(User.access_state).filter(User.id == card.user_id).scalar()
        if state in NO_MONEY_OUT_STATES:
            raise CardUnavailable()
        on_card = int(ac.available_kobo or 0) - open_unfund_kobo(self._db, card_id)
        if _kobo(amount) > on_card:
            raise CardBalanceTooLow({"card_balance": str(naira_from_kobo(max(on_card, 0)))})
        return self._write_row(card, "unfund", amount)

    async def unfund_for_close(self, card_id: UUID) -> CardTransfer | None:
        """Plan 4.3 path 5: move everything on a closing card back to the
        balance. Only for a ``terminating`` card (the close step calls it). No
        access check, limit or gate: the user's own money comes home, and a
        compliance hold stays on the balance, where it belongs. None when there
        is nothing to move (or a move is already open)."""
        card = self._db.get(Card, card_id)
        if card is None or card.status != "terminating" or not card.anchor_card_id:
            return None
        user_id = card.user_id

        async def work() -> CardTransfer | None:
            ac = await self._fresh_card(self._db.get(Card, card_id))
            row_id = self._write_close_unfund(card_id, ac)
            if row_id is None:
                return None
            await self._send(row_id)
            return self._row(row_id)

        return await self._locked(user_id, work)

    def _write_close_unfund(self, card_id: UUID, ac: AnchorCard) -> UUID | None:
        card = self._lock_card(card_id)
        if card.status != "terminating" or open_unfund_kobo(self._db, card_id) > 0:
            self._db.commit()
            return None
        on_card = int(ac.available_kobo or 0)
        if on_card <= 0:
            self._db.commit()
            return None
        return self._write_row(card, "unfund", naira_from_kobo(on_card))

    # ── an approved admin unfund (Task C8) ───────────────────────────────

    async def unfund_for_admin(self, card_id: UUID) -> CardTransfer | None:
        """Run an approved admin unfund (``admin_unfund_at`` set by the
        ``card.unfund`` approval): move everything on the card back to the
        balance. For a card held for compliance, the only way its money comes
        home (C15). No access check, limit or gate, like the close path: the
        user's own money returns to the balance, where any hold still applies.
        None when there is nothing to do; the marker stays while a move is
        open, so the sweep tries again after it settles."""
        card = self._db.get(Card, card_id)
        if card is None or card.admin_unfund_at is None:
            return None
        if card.status not in ADMIN_UNFUNDABLE or not card.anchor_card_id:
            # Closing (terminate moves the money) or never active: nothing to run.
            self._clear_admin_unfund(card_id)
            return None
        user_id = card.user_id

        async def work() -> CardTransfer | None:
            ac = await self._fresh_card(self._db.get(Card, card_id))
            row_id = self._write_admin_unfund(card_id, ac)
            if row_id is None:
                return None
            await self._send(row_id)
            return self._row(row_id)

        return await self._locked(user_id, work)

    def _clear_admin_unfund(self, card_id: UUID) -> None:
        card = self._lock_card(card_id)
        card.admin_unfund_at = None
        self._db.commit()

    def _write_admin_unfund(self, card_id: UUID, ac: AnchorCard) -> UUID | None:
        card = self._lock_card(card_id)
        if card.admin_unfund_at is None:
            self._db.commit()
            return None
        if card.status not in ADMIN_UNFUNDABLE or card.compliance_frozen_at is None:
            # Closing, or no longer held (C15 scope): the user moves their own
            # money from a card they can use.
            card.admin_unfund_at = None
            self._db.commit()
            log.info("card_admin_unfund_dropped card=%s status=%s", card_id, card.status)
            return None
        if open_unfund_kobo(self._db, card_id) > 0:
            # A move back is still open: keep the marker and look again later.
            self._db.commit()
            return None
        on_card = int(ac.available_kobo or 0)
        card.admin_unfund_at = None
        if on_card <= 0:
            self._db.commit()
            return None
        # One commit: the marker clears with the row it produced.
        return self._write_row(card, "unfund", naira_from_kobo(on_card), origin="admin")

    def alert_if_admin_unfund_stuck(self, card_id: UUID) -> None:
        """Hourly while an approved unfund cannot run: alert, then restart the
        clock (the marker's time), so ops hears once an hour, not every minute."""
        card = self._lock_card(card_id)
        since = _aware(card.admin_unfund_at)
        if since is None or self._clock() - since < ADMIN_UNFUND_STUCK_AFTER:
            self._db.commit()
            return
        card.admin_unfund_at = self._clock()
        self._db.commit()
        card_alert(
            "card_admin_unfund_stuck",
            f"card={card_id} waiting since {since.isoformat()}",
            hint="An approved admin unfund has not run for an hour. Check the card at Anchor.",
        )

    def admin_unfund_due(self, limit: int = 50) -> list[UUID]:
        return [
            cid
            for (cid,) in self._db.query(Card.id)
            .filter(Card.admin_unfund_at.isnot(None))
            .order_by(Card.admin_unfund_at)
            .limit(limit)
            .all()
        ]

    # ── the Anchor call ──────────────────────────────────────────────────

    def _send_args(self, row_id: UUID) -> _Send | None:
        row = self._db.get(CardTransfer, row_id)
        if row is None or row.status != "pending":
            return None
        card = self._db.get(Card, row.card_id)
        args = _Send(
            row_id=row.id,
            direction=row.direction,
            anchor_card_id=card.anchor_card_id,
            deposit_account_id=card.deposit_account_id,
            amount_kobo=int(row.amount_kobo),
            reference=row.reference,
        )
        # End the read before the HTTP call.
        self._db.commit()
        return args

    async def _send(self, row_id: UUID) -> str:
        """The one create call for a row. Never repeated: a lost answer is
        looked up by reference, never sent again."""
        args = self._send_args(row_id)
        if args is None:
            return "skipped"
        try:
            result = await self._cards.create_card_transfer(
                args.direction,
                args.anchor_card_id,
                args.deposit_account_id,
                args.amount_kobo,
                args.reference,
            )
        except (AnchorUnavailable, AnchorDuplicateReference, AnchorReferenceConflict) as exc:
            # Timeout, 5xx, or "already exists": it may have happened.
            self._mark_unknown(row_id, _error_code(exc))
            return "unknown"
        except AnchorError as exc:
            if _maybe_landed(exc):
                # A 500 or 408 may sit behind a committed transfer (the book
                # path's rule, safe_send): unknown, never "nothing moved".
                self._mark_unknown(row_id, _error_code(exc))
                return "unknown"
            # Refused (any other 4xx): nothing moved.
            log.warning("card_transfer_refused row=%s status=%s", row_id, exc.status)
            self._fail(row_id, f"refused_{exc.status}")
            return "failed"
        except Exception as exc:  # noqa: BLE001 - never assume nothing moved
            self._db.rollback()
            log.error("card_transfer_send_error row=%s err=%s", row_id, type(exc).__name__)
            self._mark_unknown(row_id, _error_code(exc))
            return "unknown"
        return await self.apply(row_id, result)

    def _mark_unknown(self, row_id: UUID, code: str) -> None:
        row = self._lock_row(row_id)
        if row is not None and row.status in OPEN:
            row.status = "submitted"
            row.last_error = code
            row.next_attempt_at = self._clock() + POLL_EVERY
        self._db.commit()
        log.warning("card_transfer_unknown row=%s err=%s", row_id, code)

    # ── applying Anchor's answer (request, webhook, sweeper) ─────────────

    async def apply(self, row_id: UUID, result: CardTransferResult) -> str:
        """Record what Anchor says about one move, under the row lock. Moves
        the mirror only on COMPLETED, and only once."""
        outcome, notify = self._apply_locked(row_id, result)
        if notify is not None:
            event, user_id, card_id, ctx = notify
            _notify(self._db, user_id, event, ctx)
            await self.refresh_balance(card_id)
        return outcome

    def _matches(self, row: CardTransfer, card: Card, r: CardTransferResult) -> bool:
        return (
            r.reference == row.reference
            and int(r.amount_kobo) == int(row.amount_kobo)
            and (r.direction is None or r.direction == row.direction)
            and (r.card_id is None or r.card_id == card.anchor_card_id)
        )

    def _apply_locked(self, row_id: UUID, r: CardTransferResult) -> tuple[str, tuple | None]:
        row = self._lock_row(row_id)
        if row is None:
            self._db.rollback()
            return "missing", None
        if row.status == "completed":
            self._db.rollback()
            return "already_applied", None
        card = self._db.get(Card, row.card_id)
        if not self._matches(row, card, r):
            first = row.alerted_at is None
            row.alerted_at = row.alerted_at or self._clock()
            row.last_error = "mismatch"
            # Fail closed: the row stays open (money set aside) for ops.
            row.next_attempt_at = self._clock() + REVISIT_EVERY
            self._db.commit()
            if not first:
                return "mismatch", None
            card_alert(
                "card_transfer_mismatch",
                f"row={row_id} transfer={r.id} status={r.status} does not match our row",
                hint="Compare the card transfer at Anchor with the card_transfers row.",
            )
            return "mismatch", None
        if row.status == "failed":
            if row.failure_reason == ABSENT_REASON and r.status in ("PENDING", "COMPLETED"):
                # Committed on its own, so a booking that cannot finish (mirror
                # short) never undoes it: the row stays open and set aside.
                self._reopen(row)
                self._db.commit()
                card_alert(
                    "card_transfer_found_after_absent",
                    f"row={row_id} transfer={r.id} status={r.status} reopened after absent",
                    hint="The mirror now follows Anchor; the user was told it failed.",
                )
                return self._apply_locked(row_id, r)
            else:
                self._db.rollback()
                if r.status == "COMPLETED":
                    card_alert(
                        "card_transfer_completed_after_fail",
                        f"row={row_id} transfer={r.id} failed here, completed at Anchor",
                        hint="The mirror does not follow this move. Reconcile by hand.",
                    )
                    return "conflict", None
                return "already_failed", None
        if r.id and not row.anchor_transfer_id:
            row.anchor_transfer_id = r.id
        if r.status == "PENDING":
            row.status = "submitted"
            row.last_error = None
            row.next_attempt_at = self._clock() + POLL_EVERY
            self._db.commit()
            return "pending", None
        tx = self._lock_tx(row.transaction_id)
        if r.status == "FAILED":
            return self._fail_locked(row, tx, (r.failure_reason or "FAILED")[:60])
        return self._complete_locked(row, tx, r)

    def _reopen(self, row: CardTransfer) -> None:
        """A move failed as absent shows up at Anchor after all. Anchor holds
        the money, so the mirror follows: back to ``submitted`` and its
        transaction back to ``pending`` (the state machine has no reopen; the
        event records it, as the NIP path does)."""
        tx = self._lock_tx(row.transaction_id)
        if tx.status == TransactionStatus.failed:
            self._db.add(
                TransactionEvent(
                    transaction_id=tx.id,
                    from_status=tx.status,
                    to_status=TransactionStatus.pending,
                    reason="card_transfer_found_after_absent",
                    context={},
                )
            )
            tx.status = TransactionStatus.pending
        row.status = "submitted"
        row.failure_reason = None
        # A fresh count of absent lookups: a lagging lookup must not fail it again at once.
        row.attempts = 1
        row.next_attempt_at = self._clock() + POLL_EVERY
        # Flushed: the row and tx locks that follow reload with populate_existing.
        self._db.flush()
        log.error("card_transfer_found_after_absent row=%s", row.id)

    def _complete_locked(
        self, row: CardTransfer, tx: Transaction, r: CardTransferResult
    ) -> tuple[str, tuple | None]:
        amount = _amount(row)
        key = f"card_transfer:{row.id}"
        user_id, card_id, direction = row.user_id, row.card_id, row.direction
        if direction == "fund":
            try:
                # Anchor already moved it: the mirror must follow (forced past
                # pockets; the pre check under the money lock kept it rare).
                self._wallet.debit(
                    user_id=user_id,
                    amount=amount,
                    idempotency_key=key,
                    commit=False,
                    forced=ForcedDebit.anchor_mirror,
                )
            except WalletKeyAlreadyApplied:
                self._db.rollback()
                return "already_applied", None
            except InsufficientBalance:
                self._db.rollback()
                self._note(row.id, "mirror_short", retry_in=POLL_EVERY)
                self._lock_spending(user_id)
                card_alert(
                    "card_funding_mirror_short",
                    f"row={row.id} kobo={row.amount_kobo} completed at Anchor, mirror too low",
                    hint="The sweeper retries; check the wallet against Anchor.",
                )
                return "mirror_short", None
        else:
            if self._db.query(WalletCreditKey.id).filter(WalletCreditKey.key == key).first():
                self._db.rollback()
                return "already_applied", None
            # The user's own money coming back: never refused over the cap.
            self._wallet.credit(
                user_id=user_id,
                amount=amount,
                over_cap=OverCapPolicy.LOCK,
                idempotency_key=key,
                commit=False,
            )
        row.status = "completed"
        row.completed_at = self._clock()
        row.next_attempt_at = None
        row.failure_reason = None
        row.last_error = None
        if tx.status in (TransactionStatus.pending, TransactionStatus.processing):
            self._tx.transition(
                tx,
                to_status=TransactionStatus.success,
                reason=f"card_{direction}_completed",
                commit=False,
            )
        self._db.commit()
        log.info("card_transfer_completed row=%s direction=%s", row.id, direction)
        event = "card_funded" if direction == "fund" else "card_unfunded"
        return "completed", (event, user_id, card_id, {"amount": str(amount)})

    def _fail_locked(
        self, row: CardTransfer, tx: Transaction, reason: str
    ) -> tuple[str, tuple | None]:
        if row.status not in OPEN:
            self._db.rollback()
            return "already_failed", None
        row.status = "failed"
        row.failure_reason = reason[:60]
        row.next_attempt_at = self._clock() + REVISIT_EVERY if reason == ABSENT_REASON else None
        if tx.status in (TransactionStatus.pending, TransactionStatus.processing):
            self._tx.transition(
                tx,
                to_status=TransactionStatus.failed,
                reason=f"card_{row.direction}_failed",
                commit=False,
            )
        user_id, card_id, direction, amount = row.user_id, row.card_id, row.direction, _amount(row)
        admin_origin = (tx.meta or {}).get("card_move_origin") == "admin"
        row_id = row.id
        self._db.commit()
        log.info("card_transfer_failed row=%s reason=%s", row_id, reason[:60])
        if admin_origin:
            card_alert(
                "card_admin_unfund_failed",
                f"card={card_id} row={row_id} reason={reason[:60]}",
                hint="An approved admin unfund did not move. The money is still on the held "
                "card. Ask for a new card.unfund once the cause is fixed.",
            )
            return "failed", None
        event = "card_funding_failed" if direction == "fund" else "card_unfunding_failed"
        return "failed", (event, user_id, card_id, {"amount": str(amount)})

    def _fail(self, row_id: UUID, reason: str) -> None:
        row = self._lock_row(row_id)
        if row is None:
            self._db.rollback()
            return
        tx = self._lock_tx(row.transaction_id)
        _outcome, notify = self._fail_locked(row, tx, reason)
        if notify is not None:
            event, user_id, _card_id, ctx = notify
            _notify(self._db, user_id, event, ctx)

    def _lock_spending(self, user_id: UUID) -> None:
        """Anchor moved money the mirror cannot follow yet: stop the user
        widening the gap (the NIP path's rule). A balance move in flight keeps
        its own lock reason."""
        w = self._db.query(Wallet).filter(Wallet.user_id == user_id).with_for_update().first()
        if w is not None:
            if not (w.spend_locked and w.spend_locked_reason == SpendLockReason.migrating):
                w.spend_locked_reason = SpendLockReason.over_cap
            w.spend_locked = True
        self._db.commit()

    def _note(self, row_id: UUID, code: str, *, retry_in: timedelta) -> None:
        row = self._lock_row(row_id)
        if row is not None:
            row.last_error = code[:120]
            row.next_attempt_at = self._clock() + retry_in
        self._db.commit()

    # ── webhook ──────────────────────────────────────────────────────────

    async def on_transfer_event(self, anchor_transfer_id: str) -> str:
        """``cardTransfer.*``: confirm with a GET, then apply."""
        r = await self._cards.get_card_transfer(anchor_transfer_id)
        if r is None:
            return "not_found"
        row = (
            self._db.query(CardTransfer)
            .filter(
                or_(
                    CardTransfer.anchor_transfer_id == r.id,
                    CardTransfer.reference == r.reference,
                )
            )
            .first()
        )
        if row is None:
            card_alert("card_transfer_unmatched", f"transfer={r.id} matches no row of ours")
            return "unmatched"
        return await self.apply(row.id, r)

    # ── sweeper ──────────────────────────────────────────────────────────

    def claim_due(self, limit: int = 50) -> list[UUID]:
        """Open rows whose lease is over, plus rows failed as absent that are
        due a second look. SKIP LOCKED keeps two sweepers apart."""
        now = self._clock()
        rows = (
            self._db.execute(
                select(CardTransfer)
                .where(
                    or_(
                        CardTransfer.status.in_(OPEN),
                        (CardTransfer.status == "failed")
                        & (CardTransfer.failure_reason == ABSENT_REASON)
                        & CardTransfer.next_attempt_at.is_not(None),
                    ),
                    or_(
                        CardTransfer.next_attempt_at.is_(None),
                        CardTransfer.next_attempt_at <= now,
                    ),
                )
                .order_by(CardTransfer.created_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
            .scalars()
            .all()
        )
        out = []
        for row in rows:
            if row.status in OPEN:
                row.next_attempt_at = now + FUND_LEASE
            out.append(row.id)
        self._db.commit()
        return out

    async def sweep_one(self, row_id: UUID) -> str:
        row = self._db.get(CardTransfer, row_id)
        if row is None:
            return "skipped"
        if row.status == "failed":
            return await self._revisit_absent(row_id)
        if row.status not in OPEN:
            return "skipped"
        transfer_id, reference = row.anchor_transfer_id, row.reference
        self._db.commit()
        try:
            if transfer_id:
                r = await self._cards.get_card_transfer(transfer_id)
            else:
                r = await self._cards.get_card_transfer_by_reference(reference)
        except AnchorError as exc:
            self._note(row_id, _error_code(exc), retry_in=POLL_EVERY)
            self._alert_if_stuck(row_id)
            return "anchor_error"
        if r is None:
            if transfer_id:
                # Anchor gave us this id: it exists. Look again later.
                self._note(row_id, "lookup_missing", retry_in=POLL_EVERY)
                self._alert_if_stuck(row_id)
                return "lookup_missing"
            return self._absent(row_id)
        outcome = await self.apply(row_id, r)
        if outcome == "pending":
            self._alert_if_stuck(row_id)
        return outcome

    def _absent(self, row_id: UUID) -> str:
        """One lookup by reference found nothing. ``attempts`` counts the
        create (1) plus each absent lookup."""
        row = self._lock_row(row_id)
        if row is None or row.status not in OPEN:
            self._db.rollback()
            return "skipped"
        row.attempts += 1
        age = self._clock() - _aware(row.created_at)
        if row.attempts - 1 >= ABSENT_LOOKUPS and age >= ABSENT_AFTER:
            if not settings.ANCHOR_CARD_TRANSFER_LOOKUP_CONFIRMED:
                # The by reference lookup is not proven (C11): "not found" may
                # be a broken route. Keep the money set aside; ops decides.
                first = row.alerted_at is None
                row.alerted_at = row.alerted_at or self._clock()
                row.last_error = "absent_unconfirmed"
                row.next_attempt_at = self._clock() + REVISIT_EVERY
                self._db.commit()
                if first:
                    card_alert(
                        "card_transfer_unresolved",
                        f"row={row_id} direction={row.direction} answer lost and not found"
                        " by reference",
                        hint="Money stays set aside. Check the transfer at Anchor by reference.",
                    )
                return "unresolved"
            tx = self._lock_tx(row.transaction_id)
            _outcome, notify = self._fail_locked(row, tx, ABSENT_REASON)
            if notify is not None:
                event, user_id, _card_id, ctx = notify
                _notify(self._db, user_id, event, ctx)
            log.warning("card_transfer_absent_failed row=%s", row_id)
            card_alert(
                "card_transfer_absent_failed",
                f"row={row_id} failed as absent after {ABSENT_LOOKUPS} lookups",
                hint="Looked up again for 24 hours; reopened if Anchor shows it.",
            )
            return "failed_absent"
        row.last_error = "absent"
        row.next_attempt_at = self._clock() + POLL_EVERY
        self._db.commit()
        return "absent"

    async def _revisit_absent(self, row_id: UUID) -> str:
        row = self._db.get(CardTransfer, row_id)
        if row is None or row.failure_reason != ABSENT_REASON:
            return "skipped"
        created, reference = _aware(row.created_at), row.reference
        self._db.commit()
        try:
            r = await self._cards.get_card_transfer_by_reference(reference)
        except AnchorError:
            r = None
        if r is not None and r.status in ("PENDING", "COMPLETED"):
            return await self.apply(row_id, r)
        locked = self._lock_row(row_id)
        if locked is not None and locked.status == "failed":
            done = self._clock() - created >= REVISIT_FOR
            locked.next_attempt_at = None if done else self._clock() + REVISIT_EVERY
        self._db.commit()
        return "revisited"

    def _alert_if_stuck(self, row_id: UUID) -> None:
        row = self._lock_row(row_id)
        if (
            row is None
            or row.status not in OPEN
            or row.alerted_at is not None
            or self._clock() - _aware(row.created_at) < STUCK_ALERT_AFTER
        ):
            self._db.rollback()
            return
        row.alerted_at = self._clock()
        self._db.commit()
        card_alert(
            "card_transfer_stuck",
            f"row={row_id} direction={row.direction} not finished at Anchor after an hour",
            hint="The money stays set aside until Anchor answers. Check the transfer at Anchor.",
        )


async def sweep_admin_unfunds(service: CardFundingService, limit: int = 50) -> dict[str, int]:
    """Approved admin unfunds the queued task did not finish (lost task, card
    busy, Anchor down). Runs with the transfer sweep, every minute."""
    counts: dict[str, int] = {}
    ids = service.admin_unfund_due(limit)
    service._db.commit()
    for card_id in ids:
        try:
            row = await service.unfund_for_admin(card_id)
            outcome = "admin_unfund_started" if row is not None else "admin_unfund_nothing"
        except CardError as exc:
            service._db.rollback()
            outcome = f"admin_unfund_{exc.code.lower()}"
        except Exception as exc:  # noqa: BLE001 - one card never stops the sweep
            service._db.rollback()
            log.error("card_admin_unfund_failed card=%s err=%s", card_id, type(exc).__name__)
            outcome = "admin_unfund_error"
        if outcome not in ("admin_unfund_started", "admin_unfund_nothing"):
            try:
                service.alert_if_admin_unfund_stuck(card_id)
            except Exception:  # noqa: BLE001
                service._db.rollback()
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts


def enqueue_admin_unfund(card_id: Any) -> None:
    """Queue an approved admin unfund. Never raises: the marker on the card
    is durable and the transfer sweep picks it up within a minute."""
    try:
        from app.workers.tasks.card_tasks import admin_unfund_card  # noqa: PLC0415

        admin_unfund_card.delay(str(card_id))
    except Exception as exc:  # noqa: BLE001
        log.warning("card admin unfund not queued card=%s err=%s", card_id, type(exc).__name__)


def card_funding_service_for(db: Session, redis: Any) -> CardFundingService:
    from app.integrations.anchor.factory import (  # noqa: PLC0415
        select_anchor_card_client,
        select_anchor_client,
    )

    return CardFundingService(
        db,
        card_client=select_anchor_card_client(),
        money_client=select_anchor_client(),
        redis=redis,
    )


async def sweep_card_transfers(service: CardFundingService, limit: int = 50) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row_id in service.claim_due(limit):
        try:
            outcome = await service.sweep_one(row_id)
        except Exception as exc:  # noqa: BLE001 - one row never stops the sweep
            service._db.rollback()
            log.error("card_transfer_sweep_failed row=%s err=%s", row_id, type(exc).__name__)
            outcome = "error"
        counts[outcome] = counts.get(outcome, 0) + 1
        await asyncio.sleep(0)
    return counts

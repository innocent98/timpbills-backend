"""Virtual cards: eligibility, create with the fee, activation, the view.

Plan 2026-12-10-virtual-cards, section 4.3 path 1 (Task C3). Funding is in
``card_funding_service`` (C4); freezing and closing are in
``card_freeze_service`` and ``card_terminate_service`` (C6).

Create, in order:

1. Checks: flag, tier (C3), Anchor wallet, standing, no live card (C4), the
   product name, and the fee against the spendable balance.
2. The ``cards`` row (``creating``) and the ``card_fee`` transaction commit
   together. The row takes the user's one live card slot first (partial unique
   index), so two taps can never both pay a fee.
3. The fee is an ordinary purchase debit (``debit_for_purchase``: the money
   lock, the spend lock and a book transfer to Master; the mirror moves only on
   ``COMPLETED``). Failed: the card fails, nothing was taken. Unknown: the
   sweeper waits for the book sweep to settle it.
4. ``POST /cards`` at Anchor with ``tb:<card uuid>`` as the description. Every
   call is claimed first (``attempts`` compare and increment under the row
   lock, plus a lease in ``next_attempt_at``), and any call after the first
   looks the card up by description before creating, so a create that timed
   out is found, never repeated.
5. ``ACTIVE`` now or later (webhook or sweeper, always confirmed with a GET):
   the fee transaction becomes ``success``. Refused, or not active after 30
   minutes: the card fails and the fee is refunded through ``refund_router``
   exactly once, under the card row lock, never for a card that went active
   (Review Focus 4).

Logs ids and enums only; never a card number (we never have one), a body or
a token.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models._enums import (
    BookDirection,
    TransactionStatus,
    TransactionType,
    WalletProvider,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.card import LIVE_CARD_STATUSES, Card, CardPayment
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.anchor.errors import AnchorError, AnchorUnavailable
from app.integrations.anchor.schemas import AnchorCard
from app.services import card_settings
from app.services.anchor_money_errors import (
    AccountFrozen,
    PaymentDeclined,
    PaymentsUnavailable,
    PurchaseInFlight,
)
from app.services.anchor_money_service import (
    CODE_DECLINED,
    CODE_FROZEN,
    CODE_INSUFFICIENT,
    AnchorMoneyService,
    DebitOutcome,
)
from app.services.anchor_rollout import anchor_enabled_for
from app.services.card_alerts import card_alert
from app.services.card_errors import (
    CardExists,
    CardInsufficientBalance,
    CardNotEligible,
    CardNotFound,
    CardProviderUnavailable,
    CardsDisabled,
)
from app.services.card_settings import CardSettings
from app.services.refund_router import credit_refund_ex
from app.services.transaction_service import TransactionService
from app.services.user_access_errors import NO_MONEY_OUT_STATES
from app.services.wallet_service import WalletService, WalletSpendLocked

LAGOS = ZoneInfo("Africa/Lagos")
# A claimed Anchor call holds the card this long (the HTTP timeout is 20 s).
CREATE_LEASE = timedelta(minutes=5)
# PENDING at Anchor, or a create we could not confirm: poll this often.
POLL_EVERY = timedelta(minutes=1)
# Not active this long after the request: give up and refund (plan 4.3 step 5).
GIVE_UP_AFTER = timedelta(minutes=30)

# What the app sees. ``compliance_frozen`` is never shown as such (tipping off).
USER_STATUS = {
    "creating": "creating",
    "active": "active",
    "frozen": "frozen",
    "compliance_frozen": "unavailable",
    "terminating": "closing",
    "terminated": "closed",
    "failed": "failed",
}
FAILED_REFUNDING = "We could not create your card. Your fee is on its way back to your balance."
FAILED_REFUNDED = "We could not create your card. Your fee has been returned to your balance."
FAILED_NOTHING_TAKEN = (
    "We could not create your card. No money left your balance. You can try again."
)
UNAVAILABLE_MESSAGE = "Your card is not available right now. Please contact support."

# Payment statuses whose authorised amount is still held on the card.
_HELD = {"AUTHORIZED"}
_SETTLED = {"SETTLED", "REFUND_REQUESTED", "REFUNDED", "REVERSED"}
_ZERO = Decimal("0.00")


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def naira_from_kobo(kobo: int | None) -> Decimal | None:
    if kobo is None:
        return None
    return (Decimal(kobo) / 100).quantize(Decimal("0.01"))


def month_start(now: datetime | None = None) -> datetime:
    """Start of the current calendar month in Lagos time, as UTC."""
    local = (now or _now()).astimezone(LAGOS)
    return local.replace(day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)


def spendable_balance(db: Session, user_id: UUID) -> Decimal:
    """What the user may spend: AML Task 6b's ``available_balance`` (balance
    minus holds, and minus pockets once that plan lands) when it exists on
    ``WalletService``, else the wallet balance. Read only; the debit itself
    re-checks under the money lock."""
    fn = getattr(WalletService(db=db), "available_balance", None)
    if callable(fn):
        return Decimal(fn(user_id=user_id))
    row = db.query(Wallet.balance).filter(Wallet.user_id == user_id).first()
    return Decimal(row[0]) if row is not None else _ZERO


@dataclass
class Eligibility:
    eligible: bool
    reasons: list[str] = field(default_factory=list)


def _anchor_account(db: Session, user_id: UUID) -> AnchorAccount | None:
    acct = db.query(AnchorAccount).filter(AnchorAccount.user_id == user_id).first()
    if acct is None or acct.status != AnchorAccountStatus.active:
        return None
    if not acct.customer_id or not acct.deposit_account_id:
        return None
    return acct


def eligibility(db: Session, user: User, cfg: CardSettings) -> Eligibility:
    """Why a user cannot hold a card, in the plan's words (4.4):
    ``tier``, ``wallet_not_anchor``, ``account_restricted``, and
    ``unavailable`` when this environment has no Anchor card product or the
    Anchor rollout does not include the user yet."""
    reasons: list[str] = []
    if not cfg.tier_allows(user.kyc_level):
        reasons.append("tier")
    wallet = db.query(Wallet).filter(Wallet.user_id == user.id).first()
    if (
        wallet is None
        or wallet.provider != WalletProvider.anchor
        or _anchor_account(db, user.id) is None
    ):
        reasons.append("wallet_not_anchor")
    if user.access_state in NO_MONEY_OUT_STATES or (wallet is not None and wallet.spend_locked):
        reasons.append("account_restricted")
    if cfg.product_name is None or not anchor_enabled_for(db, user):
        reasons.append("unavailable")
    return Eligibility(not reasons, reasons)


def live_card(db: Session, user_id: UUID) -> Card | None:
    return (
        db.query(Card).filter(Card.user_id == user_id, Card.status.in_(LIVE_CARD_STATUSES)).first()
    )


def card_for_display(db: Session, user_id: UUID) -> Card | None:
    """The live card, else the latest card if it failed (the app shows the
    failed state and "create again"), else none."""
    card = live_card(db, user_id)
    if card is not None:
        return card
    latest = db.query(Card).filter(Card.user_id == user_id).order_by(Card.created_at.desc()).first()
    return latest if latest is not None and latest.status == "failed" else None


def payment_spend(p: CardPayment) -> Decimal:
    """What one card payment costs the user now: held authorisations, plus
    settled amounts minus refunds and reversals. Declined and voided: zero."""
    if p.status in _HELD:
        return Decimal(p.amount_authorized)
    if p.status not in _SETTLED:
        return _ZERO
    if p.status == "REVERSED" and p.amount_reversed is None:
        return _ZERO
    settled = Decimal(p.amount_settled if p.amount_settled is not None else p.amount_authorized)
    back = Decimal(p.amount_refunded or 0) + Decimal(p.amount_reversed or 0)
    return max(settled - back, _ZERO)


def spent_this_month(db: Session, card_id: UUID, now: datetime | None = None) -> Decimal:
    rows = (
        db.query(CardPayment)
        .filter(CardPayment.card_id == card_id, CardPayment.transaction_date >= month_start(now))
        .all()
    )
    return sum((payment_spend(p) for p in rows), _ZERO).quantize(Decimal("0.01"))


def funded_this_month(db: Session, user_id: UUID, now: datetime | None = None) -> Decimal:
    """Money added to the card this calendar month (decision C6). Open and
    successful fundings count, so a pending one cannot be repeated past it."""
    total = (
        db.query(func.coalesce(func.sum(Transaction.amount), 0))
        .filter(
            Transaction.user_id == user_id,
            Transaction.type == TransactionType.card_funding,
            Transaction.status.in_(
                (TransactionStatus.pending, TransactionStatus.processing, TransactionStatus.success)
            ),
            Transaction.created_at >= month_start(now),
        )
        .scalar()
    )
    return Decimal(total or 0).quantize(Decimal("0.01"))


def card_view(db: Session, card: Card, cfg: CardSettings) -> dict[str, Any]:
    """The card as the app sees it (plan 4.4). Never a card number."""
    status = USER_STATUS[card.status]
    funded = funded_this_month(db, card.user_id)
    view: dict[str, Any] = {
        "id": str(card.id),
        "status": status,
        "frozen_by_user": card.user_frozen_at is not None,
        "last4": card.last4,
        "masked_pan": card.masked_pan,
        "currency": card.currency,
        "balance": str(Decimal(card.balance_cached).quantize(Decimal("0.01"))),
        "spent_this_month": str(spent_this_month(db, card.id)),
        "monthly_limit": str(cfg.monthly_funding_limit),
        "monthly_funding_left": str(max(cfg.monthly_funding_limit - funded, _ZERO)),
        "created_at": _aware(card.created_at).isoformat() if card.created_at else None,
        "activated_at": _aware(card.activated_at).isoformat() if card.activated_at else None,
        "message": None,
    }
    if status == "failed":
        view["message"] = _failed_message(db, card)
    elif status == "unavailable":
        view["message"] = UNAVAILABLE_MESSAGE
    return view


def _fee_refund(db: Session, card: Card) -> Transaction | None:
    """The fee's refund row: ours (on the card), or one the money service's
    late path made (linked by ``meta.original_reference``, as refund_router does)."""
    if card.fee_refund_transaction_id is not None:
        return db.get(Transaction, card.fee_refund_transaction_id)
    if card.fee_transaction_id is None:
        return None
    fee = db.get(Transaction, card.fee_transaction_id)
    if fee is None:
        return None
    for row in db.query(Transaction).filter(
        Transaction.user_id == card.user_id, Transaction.type == TransactionType.refund
    ):
        if row.meta and row.meta.get("original_reference") == fee.reference:
            return row
    return None


def _failed_message(db: Session, card: Card) -> str:
    """Say where the fee is, from the refund row's own state."""
    refund = _fee_refund(db, card)
    if refund is None:
        return FAILED_NOTHING_TAKEN
    if refund.status == TransactionStatus.success:
        return FAILED_REFUNDED
    return FAILED_REFUNDING


def _notify(db: Session, user_id: UUID, event_name: str, context: dict[str, Any]) -> None:
    """Queue a push after commit. Never raises."""
    try:
        from app.services.notification_service import (  # noqa: PLC0415
            NotificationEvent,
            _dispatch_safely,
        )

        _dispatch_safely(user_id, None, NotificationEvent(event_name), context)
    except Exception as exc:  # noqa: BLE001
        log.warning("card notify failed event=%s err=%s", event_name, type(exc).__name__)


def _error_code(exc: Exception) -> str:
    status = getattr(exc, "status", None)
    return f"{type(exc).__name__}:{status}"[:120]


class CardService:
    """``money_client`` moves wallet money (the real Anchor client on
    staging); ``card_client`` talks to Anchor's card product (the fake when
    ``ANCHOR_CARDS_FAKE`` is on). In dev and tests both are the one fake."""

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
        self._redis = redis
        self._clock = now or _now
        self._money = AnchorMoneyService(db, money_client, redis, now=self._clock)
        self._tx = TransactionService(db=db)
        self._wallet = WalletService(db=db)

    # ── reads ────────────────────────────────────────────────────────────

    def get_own(self, user_id: UUID, card_id: UUID) -> Card:
        card = self._db.get(Card, card_id)
        if card is None or card.user_id != user_id:
            raise CardNotFound()
        return card

    # ── create ───────────────────────────────────────────────────────────

    async def create(self, user: User) -> Card:
        cfg = card_settings.load(self._db)
        if not cfg.enabled:
            raise CardsDisabled()
        elig = eligibility(self._db, user, cfg)
        if not elig.eligible:
            if elig.reasons == ["unavailable"]:
                raise CardProviderUnavailable()
            raise CardNotEligible({"reasons": elig.reasons})
        if live_card(self._db, user.id) is not None:
            raise CardExists()
        # Refuses a restricted user, a locked wallet, or paused Anchor payments
        # (the money-out kill switch) before anything is written.
        self._wallet.raise_if_spend_locked(user_id=user.id)
        self._money.guard_enabled(user)
        fee = cfg.creation_fee
        if fee > 0 and spendable_balance(self._db, user.id) < fee:
            raise CardInsufficientBalance()

        acct = _anchor_account(self._db, user.id)
        assert acct is not None  # eligibility checked it
        now = self._clock()
        card = Card(
            id=uuid4(),
            user_id=user.id,
            status="creating",
            anchor_customer_id=acct.customer_id,
            deposit_account_id=acct.deposit_account_id,
            product_name=cfg.product_name,
            currency="NGN",
            # Held by this request; the sweeper only takes rows past this.
            next_attempt_at=now + CREATE_LEASE,
        )
        fee_tx: Transaction | None = None
        if fee > 0:
            fee_tx = self._tx.create(
                user_id=user.id,
                type=TransactionType.card_fee,
                amount=fee,
                meta={"card_id": str(card.id), "title": "Virtual card fee"},
                commit=False,
            )
            card.fee_transaction_id = fee_tx.id
        self._db.add(card)
        try:
            self._db.commit()
        except IntegrityError:
            self._db.rollback()
            raise CardExists() from None
        card_id = card.id
        log.info("card_create_started card=%s user=%s fee=%s", card_id, user.id, fee)

        if fee_tx is not None and not await self._take_fee(card_id, fee_tx):
            # Debit outcome unknown: the book sweep settles it, then our sweeper
            # carries on. The app polls the card.
            return self._db.get(Card, card_id)
        await self.create_at_anchor(card_id, seen_attempts=0)
        self._db.expire_all()
        return self._db.get(Card, card_id)

    async def _take_fee(self, card_id: UUID, fee_tx: Transaction) -> bool:
        """True when the fee is taken; False when the outcome is unknown.
        Raises the purchase error when it failed (the card is failed first;
        nothing was taken, so there is nothing to refund)."""
        try:
            debit = await self._money.debit_for_purchase(fee_tx)
        except (PurchaseInFlight, WalletSpendLocked):
            # Raised before anything is sent, after the money service failed
            # the fee transaction: nothing was taken.
            self._mark_failed_unpaid(card_id, "fee_refused")
            raise
        except Exception as exc:
            # Anything else may have come after the send: never call it
            # "nothing taken". Leave the card creating; the fee transaction and
            # its book row decide, and the sweeper follows them.
            self._db.rollback()
            card_alert(
                "card_fee_unexpected_error",
                f"card={card_id} fee_tx={fee_tx.id} error={type(exc).__name__}",
                hint="The card sweeper will follow the fee transaction.",
            )
            self._release_lease(card_id)
            return False
        if debit.outcome is DebitOutcome.completed:
            return True
        if debit.outcome is DebitOutcome.unknown:
            self._release_lease(card_id)
            return False
        self._mark_failed_unpaid(card_id, f"fee_{debit.code or 'failed'}")
        if debit.code == CODE_INSUFFICIENT:
            raise CardInsufficientBalance()
        if debit.code == CODE_FROZEN:
            raise AccountFrozen()
        if debit.code == CODE_DECLINED:
            raise PaymentDeclined()
        raise PaymentsUnavailable()

    def _release_lease(self, card_id: UUID) -> None:
        card = self._lock(card_id)
        if card is not None and card.status == "creating":
            card.next_attempt_at = self._clock()
        self._db.commit()

    def _lock(self, card_id: UUID) -> Card | None:
        return self._db.execute(
            select(Card)
            .where(Card.id == card_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()

    def _mark_failed_unpaid(self, card_id: UUID, reason: str) -> None:
        """The fee was never ours (refused, failed, or refunded by the money
        service itself): fail the card, refund nothing."""
        card = self._lock(card_id)
        if card is not None and card.status == "creating":
            card.status = "failed"
            card.failure_reason = reason[:60]
            card.failed_at = self._clock()
            card.next_attempt_at = None
        self._db.commit()
        log.info("card_create_failed card=%s reason=%s refund=none", card_id, reason[:60])

    async def create_at_anchor(self, card_id: UUID, *, seen_attempts: int) -> None:
        """One claimed Anchor create (or lookup). ``seen_attempts`` is the
        ``attempts`` value the caller saw when it took the card: a caller that
        lost a race sees a different value and does nothing."""
        card = self._lock(card_id)
        if (
            card is None
            or card.status != "creating"
            or card.anchor_card_id is not None
            or card.attempts != seen_attempts
        ):
            self._db.rollback()
            return
        first = card.attempts == 0
        card.attempts += 1
        card.next_attempt_at = self._clock() + CREATE_LEASE
        customer, deposit = card.anchor_customer_id, card.deposit_account_id
        product, description = card.product_name, card.anchor_description
        self._db.commit()

        anchor_card = None
        if not first:
            # An earlier call may have made the card: find it, never repeat it.
            # Any lookup error means "cannot tell": wait, never create blind.
            try:
                anchor_card = await self._cards.find_card_by_description(customer, description)
            except AnchorError as exc:
                self._note_error(card_id, _error_code(exc), retry_in=POLL_EVERY)
                log.warning("card_lookup_unknown card=%s err=%s", card_id, _error_code(exc))
                return
        if anchor_card is None:
            try:
                anchor_card = await self._cards.create_card(customer, deposit, product, description)
            except AnchorUnavailable as exc:
                self._note_error(card_id, _error_code(exc), retry_in=POLL_EVERY)
                log.warning("card_create_unknown card=%s err=%s", card_id, _error_code(exc))
                return
            except AnchorError as exc:
                log.warning("card_create_refused card=%s status=%s", card_id, exc.status)
                await self.fail_and_refund(card_id, f"anchor_refused_{exc.status}")
                if not first:
                    await self._cancel_earlier_create(card_id, customer, description)
                return
        await self.apply_anchor_card(card_id, anchor_card)

    async def _cancel_earlier_create(self, card_id: UUID, customer: str, description: str) -> None:
        """After a refused retry: a card an earlier timed out create made must not
        stay live for a refunded fee. Best effort; the webhook path also cancels."""
        try:
            found = await self._cards.find_card_by_description(customer, description)
        except AnchorError:
            card_alert(
                "card_create_unconfirmed",
                f"card={card_id} refused on retry; could not check for an earlier card",
                hint="Check Anchor for a card with this description and cancel it.",
            )
            return
        if found is not None:
            # Through apply_anchor_card, never a blind cancel: it cancels only
            # when our card is failed or terminated (or this is a duplicate of
            # the card we hold), and adopts the card if ours is still creating
            # (a webhook or another worker may have moved it meanwhile).
            await self.apply_anchor_card(card_id, found)

    def _note_error(self, card_id: UUID, code: str, *, retry_in: timedelta) -> None:
        card = self._lock(card_id)
        if card is not None:
            card.last_error = code
            card.next_attempt_at = self._clock() + retry_in
        self._db.commit()

    async def apply_anchor_card(self, card_id: UUID, ac: AnchorCard) -> None:
        """Record what Anchor says about our card; activate on ``ACTIVE``."""
        card = self._lock(card_id)
        if card is None:
            self._db.rollback()
            return
        if card.anchor_card_id not in (None, ac.id):
            ours = ac.description == card.anchor_description
            self._db.rollback()
            card_alert(
                "card_anchor_id_mismatch",
                f"card={card_id} has a different Anchor card than the one reported"
                f" (duplicate={ours})",
                hint="A duplicate made by a timed out create is cancelled automatically.",
            )
            if ours:
                await self._cancel_orphan(card_id, ac.id)
            return
        if card.status in ("failed", "terminated"):
            # We gave up (and refunded) before Anchor made it: do not keep a
            # card the user did not pay for.
            self._db.rollback()
            await self._cancel_orphan(card_id, ac.id)
            return
        card.anchor_card_id = ac.id
        card.last4 = ac.last4 or card.last4
        card.masked_pan = ac.masked_pan or card.masked_pan
        card.currency = (ac.currency or card.currency or "NGN")[:3]
        if ac.available_kobo is not None:
            card.balance_cached = naira_from_kobo(ac.available_kobo)
            card.balance_checked_at = self._clock()
        activated = False
        if card.status == "creating" and ac.status == "ACTIVE":
            card.status = "active"
            card.activated_at = self._clock()
            card.next_attempt_at = None
            card.last_error = None
            self._settle_fee(card)
            activated = True
        elif card.status == "creating":
            card.next_attempt_at = self._clock() + POLL_EVERY
        user_id = card.user_id
        try:
            self._db.commit()
        except IntegrityError:
            # The same Anchor card is already on another row: never reuse it.
            self._db.rollback()
            card_alert("card_anchor_id_duplicate", f"card={card_id} anchor id already used")
            return
        if activated:
            log.info("card_activated card=%s", card_id)
            _notify(self._db, user_id, "card_ready", {"card_id": str(card_id)})
            state = self._db.query(User.access_state).filter(User.id == user_id).scalar()
            if state in NO_MONEY_OUT_STATES:
                # Restricted while the card was being made: freeze it now (C6).
                from app.services.card_freeze_service import enqueue_sync  # noqa: PLC0415

                enqueue_sync(user_id)

    def _settle_fee(self, card: Card) -> None:
        if card.fee_transaction_id is None:
            return
        tx = self._db.execute(
            select(Transaction).where(Transaction.id == card.fee_transaction_id).with_for_update()
        ).scalar_one()
        if tx.status == TransactionStatus.processing:
            self._tx.transition(
                tx, to_status=TransactionStatus.success, reason="card_activated", commit=False
            )

    async def fail_and_refund(self, card_id: UUID, reason: str) -> bool:
        """Fail a card that never went active and refund a fee we took, once.

        Under the card row lock: an active card is never failed (so its fee is
        never refunded); a fee whose debit is still unknown is left alone (the
        book sweep has not decided whose money it is yet); ``refund_router``
        is idempotent per original and ``fee_refund_transaction_id`` is
        unique, so a second call refunds nothing. Returns True when this call
        failed the card."""
        card = self._lock(card_id)
        if card is None or card.status != "creating":
            self._db.rollback()
            return False
        fee_tx = None
        if card.fee_transaction_id is not None:
            fee_tx = self._db.execute(
                select(Transaction)
                .where(Transaction.id == card.fee_transaction_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalar_one()
            if fee_tx.status == TransactionStatus.pending:
                self._db.rollback()
                return False
        card.status = "failed"
        card.failure_reason = reason[:60]
        card.failed_at = self._clock()
        card.next_attempt_at = None
        refunded = False
        if (
            fee_tx is not None
            and fee_tx.status == TransactionStatus.processing
            and card.fee_refund_transaction_id is None
        ):
            self._tx.transition(
                fee_tx, to_status=TransactionStatus.failed, reason="card_not_created", commit=False
            )
            credit = credit_refund_ex(
                self._db,
                original_tx=fee_tx,
                amount=Decimal(fee_tx.amount),
                reason="card_not_created",
                tx_svc=self._tx,
                wallet_svc=self._wallet,
                commit=False,
            )
            card.fee_refund_transaction_id = credit.refund.id
            refunded = True
        user_id, anchor_card_id = card.user_id, card.anchor_card_id
        fee = Decimal(fee_tx.amount) if refunded and fee_tx is not None else None
        self._db.commit()
        log.info(
            "card_create_failed card=%s reason=%s refund=%s",
            card_id,
            reason[:60],
            "staged" if refunded else "none",
        )
        _notify(
            self._db,
            user_id,
            "card_creation_failed",
            {"card_id": str(card_id), "fee": str(fee) if fee is not None else None},
        )
        if anchor_card_id is not None:
            await self._cancel_orphan(card_id, anchor_card_id)
        return True

    async def _cancel_orphan(self, card_id: UUID, anchor_card_id: str) -> None:
        try:
            await self._cards.cancel_card(anchor_card_id)
        except AnchorError as exc:
            card_alert(
                "card_orphan_cancel_failed",
                f"card={card_id} anchor_card={anchor_card_id} err={_error_code(exc)}",
                hint="Cancel the card at Anchor by hand; the user was refunded.",
            )

    # ── sweeper ──────────────────────────────────────────────────────────

    def claim_due(self, limit: int = 50) -> list[tuple[UUID, int]]:
        """Take ``creating`` cards whose lease is over: bump the lease and
        return ``(card id, attempts seen)``. SKIP LOCKED keeps two sweepers
        apart."""
        now = self._clock()
        rows = (
            self._db.execute(
                select(Card)
                .where(
                    Card.status == "creating",
                    or_(Card.next_attempt_at.is_(None), Card.next_attempt_at <= now),
                )
                .order_by(Card.created_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
            .scalars()
            .all()
        )
        out = []
        for card in rows:
            card.next_attempt_at = now + CREATE_LEASE
            out.append((card.id, card.attempts))
        self._db.commit()
        return out

    def _has_fee_debit_row(self, fee_tx_id: UUID) -> bool:
        return (
            self._db.query(AnchorBookTransfer.id)
            .filter(
                AnchorBookTransfer.transaction_id == fee_tx_id,
                AnchorBookTransfer.direction == BookDirection.debit,
            )
            .first()
            is not None
        )

    def _fail_unsent_fee(self, fee_tx_id: UUID) -> bool:
        """Fail a fee that was never sent. True only when this call failed it.

        Under the fee transaction's row lock: still ``pending`` and no debit
        book row. The money service commits that row before the send, and the
        request that owns the fee cannot still be before that point 30 minutes
        on (its HTTP calls and the worker timeout bound it), so no row then
        means nothing moved. Anything else is left to the normal path."""
        tx = self._db.execute(
            select(Transaction)
            .where(Transaction.id == fee_tx_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if tx is None or tx.status != TransactionStatus.pending or self._has_fee_debit_row(tx.id):
            self._db.rollback()
            return False
        self._tx.transition(tx, to_status=TransactionStatus.failed, reason="card_fee_not_sent")
        self._db.commit()
        return True

    async def sweep_one(self, card_id: UUID, seen_attempts: int) -> str:
        """Move one ``creating`` card on. Returns what it did (for logs)."""
        card = self._db.get(Card, card_id)
        if card is None or card.status != "creating":
            return "skipped"
        now = self._clock()
        fee_tx = (
            self._db.get(Transaction, card.fee_transaction_id) if card.fee_transaction_id else None
        )
        if fee_tx is not None and fee_tx.status == TransactionStatus.pending:
            if _aware(card.created_at) + GIVE_UP_AFTER <= now and self._fail_unsent_fee(fee_tx.id):
                # Nothing was sent (see _fail_unsent_fee): take nothing.
                self._mark_failed_unpaid(card_id, "fee_not_sent")
                return "failed_unpaid"
            # The fee debit is still unknown; the book sweep decides it.
            self._note_error(card_id, "fee_pending", retry_in=POLL_EVERY)
            return "fee_pending"
        if fee_tx is not None and fee_tx.status == TransactionStatus.failed:
            # Refused, or refunded by the money service's late path: not ours.
            self._mark_failed_unpaid(card_id, "fee_not_taken")
            return "failed_unpaid"
        anchor_card_id = card.anchor_card_id
        overdue = _aware(card.created_at) + GIVE_UP_AFTER <= now
        try:
            if anchor_card_id is not None:
                ac = await self._cards.get_card(anchor_card_id)
                if ac is not None:
                    await self.apply_anchor_card(card_id, ac)
                    self._db.expire_all()
                    if self._db.get(Card, card_id).status != "creating":
                        return "applied"
            elif not overdue:
                await self.create_at_anchor(card_id, seen_attempts=seen_attempts)
                return "create_attempted"
        except AnchorError as exc:
            self._note_error(card_id, _error_code(exc), retry_in=POLL_EVERY)
            if not overdue:
                return "anchor_error"
        if overdue:
            if anchor_card_id is None and card.attempts > 0:
                # A create may have reached Anchor: look once more before giving up.
                try:
                    found = await self._cards.find_card_by_description(
                        card.anchor_customer_id, card.anchor_description
                    )
                except AnchorError:
                    found = None
                    card_alert(
                        "card_create_unconfirmed",
                        f"card={card_id} gave up without confirming the card at Anchor",
                        hint="Check Anchor for a card with this description and cancel it.",
                    )
                if found is not None:
                    await self.apply_anchor_card(card_id, found)
                    self._db.expire_all()
                    if self._db.get(Card, card_id).status != "creating":
                        return "applied"
            return "refunded" if await self.fail_and_refund(card_id, "not_activated") else "skipped"
        return "polled"

    # ── webhook ──────────────────────────────────────────────────────────

    async def on_card_event(self, anchor_card_id: str) -> str:
        """``card.created`` (or any card event): confirm with a GET, then apply."""
        ac = await self._cards.get_card(anchor_card_id)
        if ac is None:
            return "not_found"
        card = self._db.query(Card).filter(Card.anchor_card_id == ac.id).first()
        if card is None and ac.description and ac.description.startswith("tb:"):
            try:
                card = self._db.get(Card, UUID(ac.description[3:]))
            except ValueError:
                card = None
        if card is None:
            card_alert("card_event_unmatched", f"anchor_card={ac.id} matches no card of ours")
            return "unmatched"
        await self.apply_anchor_card(card.id, ac)
        return "applied"


def card_service_for(db: Session, redis: Any) -> CardService:
    """A service with the clients this environment selects."""
    from app.integrations.anchor.factory import (  # noqa: PLC0415
        select_anchor_card_client,
        select_anchor_client,
    )

    return CardService(
        db,
        card_client=select_anchor_card_client(),
        money_client=select_anchor_client(),
        redis=redis,
    )


async def sweep_creating_cards(service: CardService, limit: int = 50) -> dict[str, int]:
    counts: dict[str, int] = {}
    for card_id, seen in service.claim_due(limit):
        try:
            outcome = await service.sweep_one(card_id, seen)
        except Exception as exc:  # noqa: BLE001 - one card never stops the sweep
            service._db.rollback()
            log.error("card_sweep_failed card=%s err=%s", card_id, type(exc).__name__)
            outcome = "error"
        counts[outcome] = counts.get(outcome, 0) + 1
        await asyncio.sleep(0)
    return counts

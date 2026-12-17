# mypy: disable-error-code="arg-type,assignment"
# (legacy untyped Column models: every attribute reads as Column[...] without a plugin)
"""Every Anchor book transfer that touches a user account goes through here.

* Purchases are debited SYNCHRONOUSLY (``debit_for_purchase``): Anchor first,
  the ``wallets.balance`` mirror only after Anchor says COMPLETED.
* Refunds, rewards and clawbacks are STAGED in the caller's DB transaction
  (``stage_credit`` / ``stage_debit``) as an outbox row, sent right after the
  commit by a Celery task, and finished by ``settle`` (the only place a row is
  finished). ``settle`` is idempotent: the mirror write is keyed on the Anchor
  transfer id (``wallet_credit_keys.key = anchor_bk:<id>``).

Rules kept everywhere here: no DB row lock is held across an Anchor call; the
mirror never changes before Anchor confirms; a credit is never abandoned;
never log Anchor bodies, keys, account numbers or PII (ids, outcome, kobo).
"""

from __future__ import annotations

import enum
import re
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from redis.exceptions import RedisError, WatchError
from sqlalchemy import case, event, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models._enums import (
    BookDirection,
    BookPurpose,
    BookStatus,
    MigrationStatus,
    MoneyRequestStatus,
    NipStatus,
    SpendLockReason,
    TransactionStatus,
    TransactionType,
    WalletProvider,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.anchor_nip_transfer import AnchorNipTransfer
from app.db.models.anchor_wallet_migration import AnchorWalletMigration
from app.db.models.money_request import MoneyRequest
from app.db.models.payment import Payment, PaymentStatus
from app.db.models.transaction import Transaction
from app.db.models.transaction_event import TransactionEvent
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.db.models.wallet_credit_key import WalletCreditKey
from app.integrations.anchor.errors import AnchorError, AnchorSendUnknown, AnchorUnavailable
from app.integrations.anchor.safe_send import send_book_transfer_safely
from app.integrations.anchor.schemas import TransferResult
from app.services import transaction_facts_service as facts
from app.services.anchor_inbound_service import (
    InboundOutcome,
    InboundResult,
    dispatch_money_received,
)
from app.services.anchor_master import get_master_account_id
from app.services.anchor_money_errors import (
    AccountFrozen,
    AmountTooLow,
    BookRaceLost,
    PaymentDeclined,
    PaymentsUnavailable,
    PurchaseInFlight,
    RequestNotOpen,
    SelfTransfer,
)
from app.services.anchor_rollout import anchor_enabled_for
from app.services.app_setting_service import AppSettingService
from app.services.narration import clean_narration
from app.services.outbound_limit_service import MIN_TRANSFER, OutboundLimitService
from app.services.p2p_errors import AccountNotReady, RecipientNotFound
from app.services.p2p_recipient_service import display_name
from app.services.recall_reference import RETURN_PREFIX, is_return
from app.services.transaction_gate import TransactionGate
from app.services.transaction_service import InvalidStateTransition, TransactionService
from app.services.wallet_service import (
    ForcedDebit,
    InsufficientBalance,
    OverCapPolicy,
    WalletKeyAlreadyApplied,
    WalletService,
    WalletSpendLocked,
    _resolve_cap,
)

if TYPE_CHECKING:
    from app.services.anchor_bank_transfer_service import BankResult
    from app.services.bank_transfer_lookup_service import BeneficiaryRef

__all__ = [
    "AccountFrozen",
    "AnchorMoneyService",
    "BookRaceLost",
    "DebitOutcome",
    "DebitResult",
    "P2POutcome",
    "P2PResult",
    "PaymentDeclined",
    "PaymentsUnavailable",
    "PurchaseInFlight",
    "SettleOutcome",
    "book_reference",
    "credit_backoff",
    "p2p_reason",
]

# Worst case of one send (lookup + create + follow-up lookup) is ~104 s.
LOCK_TTL_SECONDS = 180
PURCHASE_GRACE = timedelta(minutes=2)
_LEASE = timedelta(seconds=60)
_UNKNOWN_BACKOFF = timedelta(seconds=60)
_CREDIT_BACKOFF_SECONDS = (30, 60, 120, 300)
_CREDIT_BACKOFF_FOREVER = timedelta(minutes=15)
_STUCK_AT_FAILURES = 5
_ALERT_EVERY = timedelta(hours=1)
_OUTBOX_KEY = "anchor_outbox"
_KILL_SWITCH = "anchor_money_out_enabled"
_P2P_SWITCH = "anchor_p2p_enabled"
_REASON_MAX_BYTES = 100  # Task 0: Anchor's `reason` limit

# A fee debit (phase 6) is a purchase debit in every sweep branch (L5): the same
# lookup-only settle, the same late-completion refund.
PURCHASE_LIKE: tuple[BookPurpose, ...] = (BookPurpose.purchase, BookPurpose.fee)

CODE_INSUFFICIENT = "insufficient_balance"
CODE_FROZEN = "account_frozen"
CODE_DECLINED = "payment_declined"
CODE_UNAVAILABLE = "payments_unavailable"


def _kobo(amount: Decimal) -> int:
    return int((Decimal(amount) * 100).to_integral_value())


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


_ATTEMPT_SUFFIX = re.compile(r"-a(\d+)$")


def split_reference(reference: str) -> tuple[str, int | None]:
    """The one parser for a book transfer reference: ``<base>-a<n>`` gives
    ``(base, n)``; anything else (a dashboard reference such as ``comp-alice``)
    is its own base with no attempt."""
    m = _ATTEMPT_SUFFIX.search(reference)
    if m is None:
        return reference, None
    return reference[: m.start()], int(m.group(1))


def book_reference(tx_reference: str, direction: BookDirection) -> str:
    """Base reference of a book transfer. Anchor rejects uppercase (R10), so
    it is lowercased; the attempt suffix ``-a<n>`` is added by the safe sender."""
    suffix = {
        BookDirection.debit: "d",
        BookDirection.credit: "c",
        BookDirection.transfer: "t",
    }[direction]
    return f"{tx_reference.lower()}-{suffix}"


def p2p_reason(tx_reference: str, narration: str | None) -> str:
    """The `reason` sent to Anchor (R4): ``Timpbills transfer <ref>`` or
    ``Timpbills transfer <ref>: <narration>``. Anchor caps `reason` at 100
    bytes of what we send, so only the NARRATION is ever cut (on a character
    boundary, trailing space stripped); the prefix and reference always
    survive. Nothing of the narration left means the fixed text. No names."""
    prefix = f"Timpbills transfer {tx_reference}"
    if not narration:
        return prefix
    head = f"{prefix}: "
    budget = _REASON_MAX_BYTES - len(head.encode("utf-8"))
    if budget <= 0:
        return prefix
    cut = narration.encode("utf-8")[:budget].decode("utf-8", errors="ignore").rstrip()
    if not cut:
        return prefix
    reason = head + cut
    if len(reason.encode("utf-8")) > _REASON_MAX_BYTES:
        raise ValueError("p2p reason exceeds Anchor's limit")
    return reason


def credit_backoff(failed_attempts: int) -> timedelta:
    """L8: 30 s, 1, 2, 5 min, then every 15 min forever."""
    idx = max(failed_attempts, 1) - 1
    if idx < len(_CREDIT_BACKOFF_SECONDS):
        return timedelta(seconds=_CREDIT_BACKOFF_SECONDS[idx])
    return _CREDIT_BACKOFF_FOREVER


class DebitOutcome(str, enum.Enum):
    completed = "completed"
    failed = "failed"
    unknown = "unknown"


@dataclass(frozen=True)
class DebitResult:
    outcome: DebitOutcome
    code: str | None = None  # set when failed
    transfer_id: str | None = None


class P2POutcome(str, enum.Enum):
    completed = "completed"
    pending = "pending"
    failed = "failed"


@dataclass(frozen=True)
class P2PResult:
    outcome: P2POutcome
    tx_reference: str | None = None
    # failed only: insufficient_balance, account_frozen, payment_declined,
    # payments_unavailable, recipient_unavailable
    code: str | None = None


CODE_RECIPIENT_UNAVAILABLE = "recipient_unavailable"


class SettleOutcome(str, enum.Enum):
    completed = "completed"
    late_completed = "late_completed"  # debit landed late: tx failed, refund staged
    failed = "failed"
    rescheduled = "rescheduled"  # definite failure, retry later
    pending = "pending"  # outcome unknown, left for a later pass
    already_applied = "already_applied"
    not_found = "not_found"
    not_due = "not_due"
    too_young = "too_young"
    matched_outbox = "matched_outbox"
    not_completed = "not_completed"
    not_master_source = "not_master_source"
    unknown_account = "unknown_account"


# ── after_commit enqueue (L7) ───────────────────────────────────────────────


def _enqueue_outbox(session: Session) -> None:
    ids = session.info.pop(_OUTBOX_KEY, None)
    if not ids:
        return
    try:
        from app.workers.tasks.anchor_tasks import send_anchor_book_transfer

        for row_id in ids:
            send_anchor_book_transfer.delay(str(row_id))
    except Exception as exc:  # noqa: BLE001 - the sweep is the backstop
        log.warning("anchor_outbox: enqueue failed err=%s", type(exc).__name__)


def _clear_outbox(session: Session) -> None:
    session.info.pop(_OUTBOX_KEY, None)


event.listen(Session, "after_commit", _enqueue_outbox)
event.listen(Session, "after_rollback", _clear_outbox)


def notify_reward_credited(
    *,
    user_id: UUID,
    tx_reference: str,
    amount: Decimal,
    new_balance: Decimal,
    db: Session | None = None,
) -> None:
    """The reward push, called by settle after the commit that credited the
    mirror ("Referral reward" / "₦X referral reward is in your account.")."""
    try:
        from app.db.models.user import User  # noqa: PLC0415
        from app.db.session import SessionLocal  # noqa: PLC0415
        from app.services.notification_service import (  # noqa: PLC0415
            NotificationEvent,
            build_referral_reward_context,
        )
        from app.workers.tasks.notification_tasks import dispatch_delay  # noqa: PLC0415

        if db is not None:
            user = db.query(User).filter(User.id == user_id).first()
            email = user.email if user is not None else None
        else:
            with SessionLocal() as s:
                user = s.query(User).filter(User.id == user_id).first()
                email = user.email if user is not None else None
        dispatch_delay(
            user_id=str(user_id),
            user_email=email,
            event=NotificationEvent.referral_reward_credited,
            context=build_referral_reward_context(amount=amount, reference=tx_reference),
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("anchor reward notify failed user=%s err=%s", user_id, type(exc).__name__)


class _LockBusy(Exception):
    """Another movement holds this user's money lock (internal)."""


class _LockUnavailable(Exception):
    """Redis could not give the money lock (internal)."""


@dataclass
class _Claim:
    row_id: UUID
    user_id: UUID
    tx_id: UUID
    direction: BookDirection
    purpose: BookPurpose
    amount_kobo: int
    base_reference: str
    last_attempt: int
    had_failure: bool
    created_at: datetime | None
    tx_reference: str


class AnchorMoneyService:
    def __init__(
        self,
        db: Session,
        client: Any,
        redis: Any,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._db = db
        self._client = client
        self._redis = redis
        self._now = now or (lambda: datetime.now(UTC))
        self._settings = AppSettingService(db=db)
        self._tx = TransactionService(db=db)
        self._wallet = WalletService(db=db)

    # ── routing and switches ────────────────────────────────────────────────

    def uses_anchor(self, user_id: UUID) -> bool:
        w = self._db.query(Wallet.provider).filter(Wallet.user_id == user_id).first()
        return w is not None and w[0] == WalletProvider.anchor

    def guard_enabled(self, user: User) -> None:
        """Per-user rollout gate (phase 7 L2) plus the money-out kill switch."""
        if not anchor_enabled_for(self._db, user) or not self._settings.get_bool(
            _KILL_SWITCH, default=True
        ):
            raise PaymentsUnavailable("anchor money out is disabled")

    def guard_p2p_enabled(self, sender: User, recipient: User | None = None) -> None:
        """P2P needs BOTH parties through the gate. ``recipient`` is None only
        where it is not known yet (request creation); send_p2p re-checks it in
        the recipient resolution."""
        self.guard_enabled(sender)
        if recipient is not None and not anchor_enabled_for(self._db, recipient):
            raise PaymentsUnavailable("anchor disabled for recipient")
        if not self._settings.get_bool(_P2P_SWITCH, default=True):
            raise PaymentsUnavailable("p2p is disabled")

    # ── debit (purchases): synchronous ──────────────────────────────────────

    def _fail_tx(self, tx: Transaction, reason: str) -> None:
        try:
            self._tx.transition(tx, to_status=TransactionStatus.failed, reason=reason)
        except InvalidStateTransition:
            self._db.rollback()

    async def _release_lock(self, key: str, token: str) -> None:
        async with self._redis.pipeline(transaction=True) as pipe:
            try:
                await pipe.watch(key)
                if await pipe.get(key) == token:
                    pipe.multi()
                    pipe.delete(key)
                    await pipe.execute()
            except WatchError:
                pass

    async def debit_for_purchase(self, tx: Transaction) -> DebitResult:
        try:
            owner = self._db.get(User, tx.user_id)
            if owner is None:
                raise PaymentsUnavailable("unknown user")
            self.guard_enabled(owner)
        except PaymentsUnavailable:
            self._fail_tx(tx, "anchor_payments_unavailable")
            return DebitResult(DebitOutcome.failed, CODE_UNAVAILABLE)

        try:
            async with self._money_lock(tx.user_id):
                return await self._debit_locked(tx)
        except _LockUnavailable:
            self._fail_tx(tx, "anchor_lock_unavailable")
            return DebitResult(DebitOutcome.failed, CODE_UNAVAILABLE)
        except _LockBusy:
            self._fail_tx(tx, "anchor_lock_busy")
            raise PurchaseInFlight() from None

    async def _debit_locked(
        self, tx: Transaction, purpose: BookPurpose = BookPurpose.purchase
    ) -> DebitResult:
        user_id, tx_id, tx_ref = tx.user_id, tx.id, tx.reference
        amount = Decimal(tx.amount)
        if self._p2p_in_flight(user_id, include_purchases=False):
            # L8: an unresolved user to user send owns the account's money.
            self._fail_tx(tx, "anchor_p2p_in_flight")
            raise PurchaseInFlight()
        try:
            self._wallet.raise_if_spend_locked(user_id=user_id)
        except WalletSpendLocked:
            self._fail_tx(tx, "wallet_spend_locked_before_anchor")
            raise

        wallet = self._db.query(Wallet).filter(Wallet.user_id == user_id).first()
        if wallet is None or self.spendable_now(user_id) < amount:
            self._fail_tx(tx, "insufficient_balance_before_anchor")
            return DebitResult(DebitOutcome.failed, CODE_INSUFFICIENT)

        deposit_id = self._deposit_account_id(user_id)
        if deposit_id is None:
            log.error("anchor_debit_no_account user_id=%s", user_id)
            self._fail_tx(tx, "anchor_no_account")
            return DebitResult(DebitOutcome.failed, CODE_UNAVAILABLE)
        # End the read transaction before the Master lookup (an HTTP call).
        self._db.commit()
        try:
            master_id = await get_master_account_id(self._client, self._redis)
        except PaymentsUnavailable:
            self._fail_tx(tx, "anchor_master_unavailable")
            return DebitResult(DebitOutcome.failed, CODE_UNAVAILABLE)

        # Re-check under the tx row lock: the commit above ended the read, so a
        # sweeper or another path may have failed the tx during the lookup.
        # The debit row is inserted in this same locked transaction, so a
        # failer that locks the tx afterwards sees the sending row. Only the
        # tx row is locked here (no wallet), so no lock order inversion.
        locked_tx = self._db.execute(
            select(Transaction)
            .where(Transaction.id == tx_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        existing = (
            self._db.query(AnchorBookTransfer)
            .filter(
                AnchorBookTransfer.transaction_id == tx_id,
                AnchorBookTransfer.direction == BookDirection.debit,
            )
            .first()
        )
        if existing is not None:
            res = self._result_for_existing(existing)
            self._db.rollback()
            return res
        if locked_tx is None or locked_tx.status != TransactionStatus.pending:
            status = None if locked_tx is None else locked_tx.status.value
            self._db.rollback()
            log.warning("anchor_debit_tx_not_pending tx=%s status=%s", tx_ref, status)
            return DebitResult(DebitOutcome.failed, CODE_UNAVAILABLE)

        row = AnchorBookTransfer(
            id=uuid4(),
            user_id=user_id,
            transaction_id=tx_id,
            direction=BookDirection.debit,
            purpose=purpose,
            status=BookStatus.sending,
            amount_kobo=_kobo(amount),
            base_reference=book_reference(tx_ref, BookDirection.debit),
            last_attempt=1,
        )
        self._db.add(row)
        self._db.commit()
        row_id = row.id

        try:
            result = await send_book_transfer_safely(
                self._client,
                base_reference=book_reference(tx_ref, BookDirection.debit),
                source_account_id=deposit_id,
                destination_account_id=master_id,
                amount_kobo=_kobo(amount),
                reason=f"Timpbills {purpose.value} {tx_ref}",
                max_attempts=1,
            )
        except AnchorSendUnknown:
            self._mark_row(row_id, last_error="send_unknown")
            return DebitResult(DebitOutcome.unknown)
        except (AnchorUnavailable, AnchorError) as exc:
            # Nothing was sent (lookup failed, or Anchor rejected the request).
            log.error("anchor_debit_not_sent tx=%s err=%s", tx_ref, type(exc).__name__)
            self._fail_debit(row_id, tx_id, "not_sent", "anchor_unavailable_before_send")
            return DebitResult(DebitOutcome.failed, CODE_UNAVAILABLE)

        if result.status == "COMPLETED":
            try:
                done = self._complete_purchase_debit(row_id, tx_id, result)
            except (BookRaceLost, IntegrityError):
                self._db.rollback()
                return DebitResult(DebitOutcome.unknown, transfer_id=result.id)
            except InsufficientBalance:
                log.error("anchor_mirror_debit_short tx=%s transfer=%s", tx_ref, result.id)
                self._mark_row(row_id, last_error="mirror_short", transfer_id=result.id)
                return DebitResult(DebitOutcome.unknown, transfer_id=result.id)
            if done is SettleOutcome.completed:
                return DebitResult(DebitOutcome.completed, transfer_id=result.id)
            if done is SettleOutcome.late_completed:
                # The sweep already gave up on this row: the debit is mirrored,
                # the purchase is failed and a refund is staged. Money left
                # Anchor, so never claim "nothing moved": report pending (the
                # tx then reads failed and the refund lands).
                return DebitResult(DebitOutcome.unknown, transfer_id=result.id)
            return DebitResult(DebitOutcome.unknown, transfer_id=result.id)
        if result.status == "PENDING":
            self._mark_row(row_id, last_error="pending", transfer_id=result.id)
            return DebitResult(DebitOutcome.unknown, transfer_id=result.id)

        # FAILED (or REVERSED: net nothing moved).
        reason = result.failure_reason or result.status
        code = CODE_DECLINED
        if reason == "INSUFFICIENT_BALANCE":
            code = CODE_INSUFFICIENT
            log.error("anchor_mirror_above_available tx=%s", tx_ref)
        elif reason == "ACCOUNT_FROZEN":
            code = CODE_FROZEN
        elif reason == "ACCOUNT_FROZEN_DESTINATION":
            code = CODE_UNAVAILABLE
            log.error("anchor_master_frozen tx=%s", tx_ref)
        else:
            log.warning("anchor_debit_declined tx=%s reason=%s", tx_ref, str(reason)[:60])
        self._fail_debit(row_id, tx_id, str(reason)[:60], "anchor_debit_failed", result)
        return DebitResult(DebitOutcome.failed, code, transfer_id=result.id)

    def _result_for_existing(self, row: AnchorBookTransfer) -> DebitResult:
        if row.status == BookStatus.completed:
            return DebitResult(DebitOutcome.completed, transfer_id=row.anchor_transfer_id)
        if row.status in (BookStatus.failed, BookStatus.late_completed):
            return DebitResult(DebitOutcome.failed, CODE_DECLINED)
        return DebitResult(DebitOutcome.unknown, transfer_id=row.anchor_transfer_id)

    def _mark_row(self, row_id: UUID, *, last_error: str, transfer_id: str | None = None) -> None:
        row = self._db.get(AnchorBookTransfer, row_id)
        if row is None:
            return
        row.last_error = last_error
        if transfer_id and not row.anchor_transfer_id:
            row.anchor_transfer_id = transfer_id
        self._db.commit()

    def _fail_debit(
        self,
        row_id: UUID,
        tx_id: UUID,
        failure_reason: str,
        tx_reason: str,
        result: TransferResult | None = None,
        *,
        release_request: bool = False,
    ) -> None:
        row = self._db.get(AnchorBookTransfer, row_id)
        tx = self._db.get(Transaction, tx_id)
        if row is not None:
            row.status = BookStatus.failed
            row.failure_reason = failure_reason
            row.next_attempt_at = None
            if result is not None:
                row.anchor_transfer_id = result.id
                row.last_attempt = result.attempt or row.last_attempt
        if tx is not None and tx.status in (
            TransactionStatus.pending,
            TransactionStatus.processing,
        ):
            self._tx.transition(
                tx, to_status=TransactionStatus.failed, reason=tx_reason, commit=False
            )
        if release_request:
            self._release_request(tx_id)
        self._db.commit()

    def _deposit_account_id(self, user_id: UUID) -> str | None:
        r = (
            self._db.query(AnchorAccount.deposit_account_id)
            .filter(AnchorAccount.user_id == user_id)
            .first()
        )
        return r[0] if r else None

    def _key_applied(self, key: str) -> bool:
        return (
            self._db.query(WalletCreditKey.id).filter(WalletCreditKey.key == key).first()
            is not None
            or self._db.query(Payment.id).filter(Payment.provider_reference == key).first()
            is not None
        )

    def _add_payment(self, tx_id: UUID, key: str) -> Payment:
        payment = Payment(
            transaction_id=tx_id,
            provider="anchor",
            provider_reference=key,
            status=PaymentStatus.success,
        )
        self._db.add(payment)
        return payment

    def _lock_row_and_tx(self, row_id: UUID, tx_id: UUID) -> tuple[AnchorBookTransfer, Transaction]:
        row = self._db.execute(
            select(AnchorBookTransfer)
            .where(AnchorBookTransfer.id == row_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one()
        tx = self._db.execute(
            select(Transaction)
            .where(Transaction.id == tx_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one()
        return row, tx

    def _complete_purchase_debit(
        self, row_id: UUID, tx_id: UUID, result: TransferResult
    ) -> SettleOutcome:
        """Mirror debit + Payment + tx ``processing`` + row ``completed``, one
        commit, under the row lock. If the sweep already finished the row (the
        request outlived the 2 minute grace) the debit is booked the late way:
        mirror debit, row ``late_completed``, refund staged."""
        row, tx = self._lock_row_and_tx(row_id, tx_id)
        n = result.attempt or row.last_attempt
        if row.status in (BookStatus.completed, BookStatus.late_completed):
            self._db.rollback()
            return SettleOutcome.already_applied
        if row.status != BookStatus.sending or tx.status != TransactionStatus.pending:
            return self._late_debit_core(row, tx, result, n)
        key = f"anchor_bk:{result.id}"
        user_id, amount = tx.user_id, Decimal(tx.amount)
        if self._key_applied(key):
            raise BookRaceLost(key)
        payment = self._add_payment(tx_id, key)
        try:
            self._wallet.debit(
                user_id=user_id,
                amount=amount,
                idempotency_key=key,
                commit=False,
                forced=ForcedDebit.anchor_mirror,
            )
        except InsufficientBalance:
            self._db.rollback()
            raise
        except WalletKeyAlreadyApplied as exc:
            raise BookRaceLost(key) from exc
        if payment not in self._db:
            raise BookRaceLost(key)
        row.status = BookStatus.completed
        row.anchor_transfer_id = result.id
        row.last_attempt = n
        row.completed_at = self._now()
        row.failure_reason = None
        row.next_attempt_at = None
        tx.meta = {**(tx.meta or {}), "paid_from": "anchor"}
        self._tx.transition(
            tx, to_status=TransactionStatus.processing, reason="anchor_debit", commit=False
        )
        self._db.commit()
        return SettleOutcome.completed

    def complete_late_purchase_debit(
        self, row_id: UUID, tx_id: UUID, result: TransferResult
    ) -> SettleOutcome:
        """Public entry for a purchase debit found COMPLETED after the row was
        finished (webhook or revisit sweep): books it late (keyed mirror debit,
        refund staged once). The caller has already verified parties and amount."""
        return self._complete_purchase_debit(row_id, tx_id, result)

    # ── user to user transfers (phase 5) ────────────────────────────────────

    def _p2p_in_flight(self, user_id: UUID, *, include_purchases: bool = True) -> bool:
        """L8: the user has an unresolved movement in ``sending``. A new send
        or request payment is refused while ANY P2P row or purchase debit row is
        open (``include_purchases``); a new purchase is refused only while a
        P2P row is open (phase 4 purchase-vs-purchase behaviour is unchanged).
        Credits (refunds, rewards) never count: they are the system's."""
        open_kinds = AnchorBookTransfer.direction == BookDirection.transfer
        if include_purchases:
            open_kinds = open_kinds | (
                (AnchorBookTransfer.direction == BookDirection.debit)
                & AnchorBookTransfer.purpose.in_(PURCHASE_LIKE)
            )
        if (
            self._db.query(AnchorBookTransfer.id)
            .filter(
                AnchorBookTransfer.user_id == user_id,
                AnchorBookTransfer.status == BookStatus.sending,
                open_kinds,
            )
            .first()
            is not None
        ):
            return True
        # L14: a NIP transfer whose create outcome is unknown owns the money.
        # An accepted (pending) one is not ambiguous and blocks nothing.
        return (
            self._db.query(AnchorNipTransfer.id)
            .filter(
                AnchorNipTransfer.user_id == user_id,
                AnchorNipTransfer.status == NipStatus.sending,
            )
            .first()
            is not None
        )

    def in_flight_outbound_total(self, user_id: UUID) -> Decimal:
        """Money already promised to Anchor that the mirror has not debited yet
        (savings pockets plan 4.3, Review Focus 1): book debits and user to user
        sends still ``queued`` or ``sending`` (the mirror is debited when they
        complete), card fundings not yet completed, and NIP transfers still ``sending`` (an accepted one is
        already debited, with its stamp duty). A NIP row's fee is left out: the
        fee is its own book debit, paid and mirrored before the NIP row exists
        (while it is still in flight, its book row counts). A balance move
        between Paystack and Anchor is not money out. Counted by the pocket
        deposit and ``spendable_now`` so a send whose outcome is unknown and a
        new move cannot together promise more than the account holds."""
        book = (
            self._db.query(func.coalesce(func.sum(AnchorBookTransfer.amount_kobo), 0))
            .filter(
                AnchorBookTransfer.user_id == user_id,
                AnchorBookTransfer.direction.in_((BookDirection.debit, BookDirection.transfer)),
                AnchorBookTransfer.status.in_((BookStatus.queued, BookStatus.sending)),
                AnchorBookTransfer.purpose != BookPurpose.migration,
            )
            .scalar()
        )
        nip = (
            self._db.query(
                func.coalesce(
                    func.sum(
                        AnchorNipTransfer.amount_kobo
                        # A collected duty has its own book debit already.
                        + case(
                            (
                                AnchorNipTransfer.levy_transaction_id.is_(None),
                                AnchorNipTransfer.levy_kobo,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                )
            )
            .filter(
                AnchorNipTransfer.user_id == user_id,
                AnchorNipTransfer.status == NipStatus.sending,
            )
            .scalar()
        )
        # Virtual cards (plan 4.3 path 2): money being added to the card. The
        # mirror is debited only when Anchor says COMPLETED, so until then the
        # amount is promised and must not be spent again (Review Focus 2).
        from app.db.models.card import CardTransfer  # noqa: PLC0415

        card = (
            self._db.query(func.coalesce(func.sum(CardTransfer.amount_kobo), 0))
            .filter(
                CardTransfer.user_id == user_id,
                CardTransfer.direction == "fund",
                CardTransfer.status.in_(("pending", "submitted")),
            )
            .scalar()
        )
        # Merchant QR (business plan 4.6): a payment into a business account.
        # The payer's mirror is debited only on COMPLETED, so until then the
        # amount is promised the same way.
        from app.db.models.business_payment import (  # noqa: PLC0415
            OPEN_STATUSES as BUSINESS_PAYMENT_OPEN,
        )
        from app.db.models.business_payment import BusinessPayment  # noqa: PLC0415

        business = (
            self._db.query(func.coalesce(func.sum(BusinessPayment.amount_kobo), 0))
            .filter(
                BusinessPayment.payer_user_id == user_id,
                BusinessPayment.status.in_(BUSINESS_PAYMENT_OPEN),
            )
            .scalar()
        )
        total = int(book or 0) + int(nip or 0) + int(card or 0) + int(business or 0)
        return (Decimal(total) / 100).quantize(Decimal("0.01"))

    def spendable_now(self, user_id: UUID) -> Decimal:
        """What a new outbound may take: ``available_balance`` (balance minus
        holds minus pockets) minus money already promised to Anchor that the
        mirror has not debited yet. Anchor cannot see holds or pockets, so its
        own balance check no longer backs ours: without the in flight part, a
        purchase started while another is still ``sending`` could spend held
        or pocket money (pockets P2 review, finding 1)."""
        return self._wallet.available_balance(user_id=user_id) - self.in_flight_outbound_total(
            user_id
        )

    @asynccontextmanager
    async def _money_lock(self, user_id: UUID):
        """The per-user money lock (``anchor:money:<user>``), shared by
        purchases, clawbacks and P2P. Raises ``_LockBusy`` /
        ``_LockUnavailable`` on entry only."""
        lock_key = f"anchor:money:{user_id}"
        token = uuid4().hex
        try:
            acquired = await self._redis.set(lock_key, token, nx=True, ex=LOCK_TTL_SECONDS)
        except RedisError as exc:
            log.error("anchor money lock unavailable err=%s", type(exc).__name__)
            raise _LockUnavailable() from exc
        if not acquired:
            raise _LockBusy()
        try:
            yield
        except BaseException:
            # An unexpected error may leave FOR UPDATE row locks held: drop them
            # BEFORE awaiting Redis, so no coroutine blocks the loop on them.
            self._db.rollback()
            raise
        finally:
            try:
                await self._release_lock(lock_key, token)
            except RedisError as exc:
                log.warning("anchor money lock release failed err=%s", type(exc).__name__)

    def money_lock(self, user_id: UUID):
        """The per-user money lock for callers outside this service (the
        balance migration). Same lock, same errors as ``_money_lock``."""
        return self._money_lock(user_id)

    def _p2p_parties(self, sender_id: UUID, recipient_id: UUID) -> tuple[User, User]:
        """Sender readiness and recipient re-validation (same predicate as the
        lookup, Task 2). Every recipient failure is the one neutral error."""
        from app.services.p2p_recipient_service import P2PRecipientService  # noqa: PLC0415

        sender = self._db.get(User, sender_id)
        if sender is None:
            raise AccountNotReady()
        acct = (
            self._db.query(AnchorAccount.status).filter(AnchorAccount.user_id == sender_id).first()
        )
        if acct is not None and acct[0] == AnchorAccountStatus.frozen:
            raise AccountFrozen()
        lookup = P2PRecipientService(self._db, self._redis)
        lookup.ensure_ready(sender)
        recipient = lookup.resolve_by_id(recipient_id, sender_id)
        return sender, recipient

    async def send_p2p(
        self,
        *,
        sender_id: UUID,
        recipient_id: UUID,
        amount: Decimal,
        narration: str | None,
        idem_key: str | None,
        request_id: UUID | None = None,
    ) -> P2PResult:
        """L6 to L8, L10. Raises (nothing created, nothing moved):
        PaymentsUnavailable, NarrationTooLong, SelfTransfer, AccountNotReady,
        AccountFrozen, RecipientNotFound, PurchaseInFlight, WalletSpendLocked,
        AmountTooLow, LimitExceeded, InsufficientBalance. Once the sender tx
        exists it returns a ``P2PResult`` (completed, pending or failed+code)."""
        sender_user = self._db.get(User, sender_id)
        if sender_user is None:
            raise AccountNotReady()
        self.guard_p2p_enabled(sender_user)
        note = clean_narration(narration)
        amount = Decimal(amount)
        if amount != amount.quantize(Decimal("0.01")):
            raise ValueError("amount must be a whole number of kobo")
        if sender_id == recipient_id:
            raise SelfTransfer()
        _sender, recipient = self._p2p_parties(sender_id, recipient_id)
        recipient_name = display_name(recipient)
        try:
            async with self._money_lock(sender_id):
                return await self._send_p2p_locked(
                    sender_id=sender_id,
                    recipient_id=recipient_id,
                    amount=amount,
                    note=note,
                    idem_key=idem_key,
                    request_id=request_id,
                    recipient_name=recipient_name,
                )
        except _LockBusy:
            raise PurchaseInFlight() from None
        except _LockUnavailable:
            raise PaymentsUnavailable("lock unavailable") from None

    async def _send_p2p_locked(
        self,
        *,
        sender_id: UUID,
        recipient_id: UUID,
        amount: Decimal,
        note: str | None,
        idem_key: str | None,
        request_id: UUID | None,
        recipient_name: str,
    ) -> P2PResult:
        if self._p2p_in_flight(sender_id):
            raise PurchaseInFlight()
        self._wallet.raise_if_spend_locked(user_id=sender_id)
        if amount < MIN_TRANSFER:
            raise AmountTooLow()
        sender = self._db.get(User, sender_id)
        OutboundLimitService(self._db, now=self._now).check(sender, amount)
        wallet = self._db.query(Wallet).filter(Wallet.user_id == sender_id).first()
        if wallet is None or self.spendable_now(sender_id) < amount:
            raise InsufficientBalance()
        # AML 6b: the last check before anything is written (held: nothing moves).
        TransactionGate(self._db, now=self._now()).enforce(
            user_id=sender_id,
            rail="p2p",
            amount=amount,
            counterparty_key=facts.user_counterparty(recipient_id).key,
            counterparty_name=recipient_name,
        )
        src_id = self._deposit_account_id(sender_id)
        dst_id = self._deposit_account_id(recipient_id)
        if src_id is None:
            raise AccountNotReady()
        if dst_id is None:
            raise RecipientNotFound()

        req = None
        if request_id is not None:
            # Defence in depth (Task 7 checks too): never trust the caller.
            req = self._request_for_update(request_id)
            self._require_payable_request(req, sender_id, recipient_id, amount)

        meta: dict[str, Any] = {
            "recipient_name": recipient_name,
            "paid_from": "anchor",
        }
        if note:
            meta["narration"] = note
        if request_id is not None:
            meta["request_id"] = str(request_id)
        if idem_key:
            meta["idempotency_key"] = idem_key
        tx = self._tx.create(
            user_id=sender_id,
            type=TransactionType.p2p_sent,
            amount=amount,
            meta=meta,
            commit=False,
            reference_prefix="TMPT",
            counterparty=facts.user_counterparty(recipient_id, name=recipient_name),
        )
        tx_id, tx_ref = tx.id, tx.reference
        row = AnchorBookTransfer(
            id=uuid4(),
            user_id=sender_id,
            counterparty_user_id=recipient_id,
            transaction_id=tx_id,
            direction=BookDirection.transfer,
            purpose=BookPurpose.p2p,
            status=BookStatus.sending,
            amount_kobo=_kobo(amount),
            base_reference=book_reference(tx_ref, BookDirection.transfer),
            last_attempt=1,
        )
        self._db.add(row)
        if req is not None:
            req.pay_transaction_id = tx_id
        self._db.commit()
        return await self.deliver_p2p(
            row_id=row.id,
            tx_id=tx_id,
            tx_ref=tx_ref,
            base_reference=row.base_reference,
            source_account_id=src_id,
            destination_account_id=dst_id,
            amount=amount,
            note=note,
        )

    async def deliver_p2p(
        self,
        *,
        row_id: UUID,
        tx_id: UUID,
        tx_ref: str,
        base_reference: str,
        source_account_id: str,
        destination_account_id: str,
        amount: Decimal,
        note: str | None,
    ) -> P2PResult:
        """Send a committed ``sending`` transfer row once and record the answer.
        The one send path for a customer transfer and a forced reversal (AML
        Task 9). The caller holds the debited user's money lock."""
        try:
            result = await send_book_transfer_safely(
                self._client,
                base_reference=base_reference,
                source_account_id=source_account_id,
                destination_account_id=destination_account_id,
                amount_kobo=_kobo(amount),
                reason=p2p_reason(tx_ref, note),
                max_attempts=1,
            )
        except AnchorSendUnknown:
            self._mark_row(row_id, last_error="send_unknown")
            return P2PResult(P2POutcome.pending, tx_ref)
        except (AnchorUnavailable, AnchorError) as exc:
            log.error("anchor_p2p_not_sent tx=%s err=%s", tx_ref, type(exc).__name__)
            self._fail_debit(
                row_id, tx_id, "not_sent", "anchor_unavailable_before_send", release_request=True
            )
            return P2PResult(P2POutcome.failed, tx_ref, CODE_UNAVAILABLE)

        if result.status == "COMPLETED":
            try:
                done = self._complete_p2p(row_id, tx_id, result)
            except (BookRaceLost, IntegrityError):
                self._db.rollback()
                return self._p2p_state_result(tx_id, tx_ref)
            except InsufficientBalance:
                log.error("anchor_mirror_debit_short tx=%s transfer=%s", tx_ref, result.id)
                self._mark_row(row_id, last_error="mirror_short", transfer_id=result.id)
                return self._p2p_state_result(tx_id, tx_ref)
            if done is SettleOutcome.completed:
                self.notify_p2p_completed(tx_id)
                return P2PResult(P2POutcome.completed, tx_ref)
            if done is SettleOutcome.already_applied:
                return P2PResult(P2POutcome.completed, tx_ref)
            return self._p2p_state_result(tx_id, tx_ref)
        if result.status == "PENDING":
            self._mark_row(row_id, last_error="pending", transfer_id=result.id)
            return P2PResult(P2POutcome.pending, tx_ref)

        # FAILED (or REVERSED): nothing moved.
        reason = result.failure_reason or result.status
        code = CODE_DECLINED
        if reason == "INSUFFICIENT_BALANCE":
            code = CODE_INSUFFICIENT
            log.error("anchor_mirror_above_available tx=%s", tx_ref)
        elif reason == "ACCOUNT_FROZEN":
            code = CODE_FROZEN
        elif reason == "ACCOUNT_FROZEN_DESTINATION":
            code = CODE_RECIPIENT_UNAVAILABLE
        else:
            log.warning("anchor_p2p_declined tx=%s reason=%s", tx_ref, str(reason)[:60])
        self._fail_debit(
            row_id, tx_id, str(reason)[:60], "anchor_p2p_failed", result, release_request=True
        )
        return P2PResult(P2POutcome.failed, tx_ref, code)

    def _p2p_state_result(self, tx_id: UUID, tx_ref: str) -> P2PResult:
        """The real state of a send whose completion did not finish here: a
        tx the sweep already closed is ``failed`` (never report pending)."""
        self._db.expire_all()
        tx = self._db.get(Transaction, tx_id)
        if tx is not None and tx.status == TransactionStatus.success:
            return P2PResult(P2POutcome.completed, tx_ref)
        if tx is not None and tx.status == TransactionStatus.failed:
            return P2PResult(P2POutcome.failed, tx_ref, CODE_DECLINED)
        return P2PResult(P2POutcome.pending, tx_ref)

    def _require_payable_request(
        self, req: MoneyRequest | None, sender_id: UUID, recipient_id: UUID, amount: Decimal
    ) -> None:
        if (
            req is None
            or req.payee_id != sender_id
            or req.requester_id != recipient_id
            or Decimal(req.amount) != amount
            or req.status != MoneyRequestStatus.pending
        ):
            self._db.rollback()
            raise RequestNotOpen()
        expires = _aware(req.expires_at)
        if expires is not None and expires <= self._now():
            self._db.rollback()
            raise RequestNotOpen()
        if req.pay_transaction_id is not None:
            prior = self._db.get(Transaction, req.pay_transaction_id)
            if prior is None or prior.status != TransactionStatus.failed:
                self._db.rollback()
                raise RequestNotOpen()

    def _request_for_update(self, request_id: UUID) -> MoneyRequest | None:
        return self._db.execute(
            select(MoneyRequest)
            .where(MoneyRequest.id == request_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()

    def _release_request(self, tx_id: UUID) -> None:
        """Task 7 hook: a failed payment frees its request to be paid again."""
        reqs = self._db.query(MoneyRequest).filter(MoneyRequest.pay_transaction_id == tx_id).all()
        for req in reqs:
            req.pay_transaction_id = None

    def _complete_p2p(self, row_id: UUID, tx_id: UUID, result: TransferResult) -> SettleOutcome:
        """L7: the ONE commit after Anchor says COMPLETED. Both wallet rows are
        locked in ascending user id order; sender mirror debit, recipient
        credit (``OverCapPolicy.LOCK``), recipient tx ``success``, two
        Payments, sender tx ``success``, outbox ``completed`` and a paid
        request all land together or not at all. Keys ``anchor_bk:<id>:out`` /
        ``:in`` make a replay a no-op (``already_applied``). Never credits the
        recipient without the sender debit: ``InsufficientBalance`` rolls back
        and propagates."""
        returning = is_return(
            self._db.query(Transaction.reference).filter(Transaction.id == tx_id).scalar()
        )
        if returning:
            # The report row first: the lock order every recall write uses.
            from app.services.recall_reversal import lock_report_for_return  # noqa: PLC0415

            lock_report_for_return(self._db, tx_id)
        row, tx = self._lock_row_and_tx(row_id, tx_id)
        if row.status in (BookStatus.completed, BookStatus.late_completed):
            self._db.rollback()
            return SettleOutcome.already_applied
        if row.status not in (BookStatus.sending, BookStatus.failed) or tx.status not in (
            TransactionStatus.pending,
            TransactionStatus.failed,
        ):
            log.error("anchor_p2p_unexpected_state row=%s transfer=%s", row_id, result.id)
            self._db.rollback()
            return SettleOutcome.pending
        closed = row.status == BookStatus.failed or tx.status == TransactionStatus.failed
        if closed:
            # Anchor landed this transfer after the sweep closed it as not sent:
            # the money sits with the recipient, so the mirror must follow.
            log.error("anchor_p2p_completed_after_close row=%s transfer=%s", row_id, result.id)
        sender_id = tx.user_id
        recipient_id = row.counterparty_user_id
        amount = Decimal(tx.amount)
        key_out = f"anchor_bk:{result.id}:out"
        key_in = f"anchor_bk:{result.id}:in"
        if self._key_applied(key_out) or self._key_applied(key_in):
            raise BookRaceLost(key_out)
        self._wallet.ensure_wallet(recipient_id)
        self._wallet.lock_wallets((sender_id, recipient_id))
        out_payment = self._add_payment(tx.id, key_out)
        try:
            self._wallet.debit(
                user_id=sender_id,
                amount=amount,
                idempotency_key=key_out,
                commit=False,
                forced=ForcedDebit.anchor_mirror,
            )
        except InsufficientBalance:
            self._db.rollback()
            raise
        except WalletKeyAlreadyApplied as exc:
            raise BookRaceLost(key_out) from exc
        if out_payment not in self._db:
            raise BookRaceLost(key_out)
        tx_meta = dict(tx.meta or {})
        sender_user = self._db.get(User, sender_id)
        sender_name = display_name(sender_user) if sender_user is not None else "Timpbills user"
        recipient_meta: dict[str, Any] = {
            "sender_name": sender_name,
            "counterparty_reference": tx.reference,
        }
        if tx_meta.get("narration"):
            recipient_meta["narration"] = tx_meta["narration"]
        if tx_meta.get("request_id"):
            recipient_meta["request_id"] = tx_meta["request_id"]
        got = self._tx.create_p2p_received(
            user_id=recipient_id,
            amount=amount,
            meta=recipient_meta,
            counterparty=facts.user_counterparty(sender_id, name=sender_name),
            # Both legs of a reversal carry the return prefix.
            reference_prefix=RETURN_PREFIX if returning else "TMPI",
        )
        in_payment = self._add_payment(got.id, key_in)
        self._wallet.credit(
            user_id=recipient_id,
            amount=amount,
            over_cap=OverCapPolicy.LOCK,
            idempotency_key=key_in,
            commit=False,
        )
        if in_payment not in self._db:
            raise BookRaceLost(key_in)
        tx_meta["counterparty_reference"] = got.reference
        tx_meta["paid_from"] = "anchor"
        tx.meta = tx_meta
        row.status = BookStatus.completed
        row.anchor_transfer_id = result.id
        row.last_attempt = result.attempt or row.last_attempt
        row.completed_at = self._now()
        row.failure_reason = None
        row.last_error = None
        row.next_attempt_at = None
        row.recipient_transaction_id = got.id
        if tx.status == TransactionStatus.failed:
            # failed -> success is not a legal transition: record it explicitly.
            self._db.add(
                TransactionEvent(
                    transaction_id=tx.id,
                    from_status=TransactionStatus.failed,
                    to_status=TransactionStatus.success,
                    reason="anchor_p2p_late_completed",
                    context={"anchor_transfer_id": result.id},
                )
            )
            tx.status = TransactionStatus.success
        else:
            self._tx.transition(
                tx, to_status=TransactionStatus.success, reason="anchor_p2p_completed", commit=False
            )
        request_id = tx_meta.get("request_id")
        if request_id:
            self._mark_request_paid(UUID(request_id), tx.id, tx.user_id, recipient_id, closed)
        if returning:
            from app.services.recall_reversal import complete_reversal  # noqa: PLC0415

            complete_reversal(self._db, tx.id, self._now())
        self._db.commit()
        return SettleOutcome.completed

    def _mark_request_paid(
        self,
        request_id: UUID,
        sender_tx_id: UUID,
        payee_id: UUID,
        requester_id: UUID,
        late: bool = False,
    ) -> None:
        req = self._request_for_update(request_id)
        if req is None or req.payee_id != payee_id or req.requester_id != requester_id:
            log.error("anchor_p2p_request_mismatch request=%s", request_id)
            return
        if late and (
            req.status != MoneyRequestStatus.pending
            or req.pay_transaction_id not in (None, sender_tx_id)
        ):
            # Paid by another tx, cancelled, expired, or a newer payment is in
            # flight: leave it and let ops reconcile.
            log.error("anchor_p2p_late_request_conflict request=%s", request_id)
            return
        if req.status != MoneyRequestStatus.pending:
            log.error("anchor_p2p_request_not_open request=%s", request_id)
            return
        req.status = MoneyRequestStatus.paid
        req.paid_transaction_id = sender_tx_id
        req.resolved_at = self._now()

    def notify_p2p_completed(self, sender_tx_id: UUID) -> bool:
        """After the L7 commit, from send_p2p and the sweep. Safe to call any
        number of times: ``meta.notified`` is claimed on the recipient tx in
        its own small commit and only the call that set it dispatches. Never
        raises (a notification fault never undoes money)."""
        try:
            row = (
                self._db.query(AnchorBookTransfer)
                .filter(
                    AnchorBookTransfer.transaction_id == sender_tx_id,
                    AnchorBookTransfer.direction == BookDirection.transfer,
                    AnchorBookTransfer.status == BookStatus.completed,
                )
                .first()
            )
            if row is None or row.recipient_transaction_id is None:
                return False
            recipient_tx_id = row.recipient_transaction_id
            got = self._db.execute(
                select(Transaction)
                .where(Transaction.id == recipient_tx_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalar_one()
            if (got.meta or {}).get("notified"):
                self._db.rollback()
                return False
            got.meta = {**(got.meta or {}), "notified": True}
            self._db.commit()
            self._dispatch_p2p_notifications(sender_tx_id, recipient_tx_id)
            return True
        except Exception as exc:  # noqa: BLE001
            self._db.rollback()
            log.warning("anchor_p2p notify failed err=%s", type(exc).__name__)
            return False

    def _dispatch_p2p_notifications(self, sender_tx_id: UUID, recipient_tx_id: UUID) -> None:
        """The one place that sends the sender push and email and the
        recipient push and email (L13), after the L7 commit. When the transfer
        paid a request the requester (the recipient) gets money_request_paid
        instead of the p2p_received push; the email still goes. Reads the
        recipient wallet's spend_locked AFTER the commit (N8). Never raises
        and never logs names, amounts or narration."""
        try:
            from app.services.notification_service import (  # noqa: PLC0415
                NotificationEvent,
                _dispatch_safely,
                build_money_request_paid_context,
                build_p2p_received_context,
                build_p2p_sent_context,
            )

            self._db.expire_all()
            sent = self._db.get(Transaction, sender_tx_id)
            got = self._db.get(Transaction, recipient_tx_id)
            if sent is None or got is None:
                return
            if is_return(sent.reference):
                from app.services.recall_reversal import notify_return  # noqa: PLC0415

                notify_return(self._db, sender_tx_id, recipient_tx_id)
                return
            sent_meta: dict[str, Any] = dict(sent.meta or {})
            got_meta: dict[str, Any] = dict(got.meta or {})
            amount = Decimal(sent.amount)
            narration = sent_meta.get("narration")
            sender_wallet = self._db.query(Wallet).filter(Wallet.user_id == sent.user_id).first()
            recipient_wallet = self._db.query(Wallet).filter(Wallet.user_id == got.user_id).first()
            sender_user = self._db.get(User, sent.user_id)
            recipient_user = self._db.get(User, got.user_id)
            over_cap = bool(
                recipient_wallet is not None
                and recipient_wallet.spend_locked
                and recipient_wallet.spend_locked_reason == SpendLockReason.over_cap
            )
            paid_request = bool(got_meta.get("request_id") or sent_meta.get("request_id"))

            _dispatch_safely(
                sent.user_id,
                sender_user.email if sender_user is not None else None,
                NotificationEvent.p2p_sent,
                build_p2p_sent_context(
                    amount=amount,
                    balance=Decimal(sender_wallet.balance) if sender_wallet else Decimal("0"),
                    reference=sent.reference,
                    recipient_name=sent_meta.get("recipient_name") or "Timpbills user",
                    narration=narration,
                ),
            )
            recipient_balance = (
                Decimal(recipient_wallet.balance) if recipient_wallet else Decimal("0")
            )
            sender_name = got_meta.get("sender_name") or "Timpbills user"
            _dispatch_safely(
                got.user_id,
                recipient_user.email if recipient_user is not None else None,
                NotificationEvent.p2p_received,
                build_p2p_received_context(
                    amount=amount,
                    balance=recipient_balance,
                    reference=got.reference,
                    sender_name=sender_name,
                    narration=narration,
                    over_cap=over_cap,
                    suppress_push=paid_request,
                ),
            )
            if paid_request:
                _dispatch_safely(
                    got.user_id,
                    None,
                    NotificationEvent.money_request_paid,
                    build_money_request_paid_context(
                        amount=amount,
                        balance=recipient_balance,
                        payee_name=sender_name,
                        reference=got.reference,
                        over_cap=over_cap,
                    ),
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("anchor_p2p dispatch failed err=%s", type(exc).__name__)

    async def _settle_transfer_claimed(self, claim: _Claim, start: int) -> SettleOutcome:
        """L11d: lookup only, never create."""
        try:
            self._db.rollback()  # no DB transaction open across the Anchor call
            result = await self._client.get_transfer_by_reference(
                f"{claim.base_reference}-a{start}"
            )
            if result is not None:
                result = result.model_copy(update={"attempt": start})
        except (AnchorSendUnknown, AnchorUnavailable, AnchorError) as exc:
            log.warning("anchor_settle_deferred row=%s err=%s", claim.row_id, type(exc).__name__)
            return self._defer(claim.row_id, type(exc).__name__[:40], _UNKNOWN_BACKOFF)
        if result is not None and result.amount_kobo != claim.amount_kobo:
            log.error("anchor_p2p_amount_mismatch row=%s", claim.row_id)
            return self._defer(claim.row_id, "amount_mismatch", _UNKNOWN_BACKOFF)
        for _ in range(2):
            try:
                return self._finish(claim, result, start)
            except (BookRaceLost, IntegrityError):
                self._db.rollback()
            except InsufficientBalance:
                log.error("anchor_mirror_debit_short row=%s", claim.row_id)
                return self._defer(claim.row_id, "mirror_short", _UNKNOWN_BACKOFF)
        return self._defer(claim.row_id, "race_lost", _UNKNOWN_BACKOFF)

    async def book_attempt_status(self, base_reference: str, attempt: int | None) -> str | None:
        """Anchor's status for one attempt of a book row, ``None`` when Anchor
        has no record of it. Lookup only."""
        found = await self._client.get_transfer_by_reference(f"{base_reference}-a{attempt or 1}")
        return found.status if found is not None else None

    async def revisit_failed_transfer(self, row_id: UUID, now: datetime) -> SettleOutcome | None:
        """M4 for P2P: a transfer the sweep closed as not sent can still land at
        Anchor. Look it up by its own reference (lookup only, at most every 10
        minutes per row via ``next_attempt_at``); if COMPLETED between the two
        deposit accounts for the right amount, finish it through the same L7
        commit (sender tx failed -> success) and notify. None when nothing."""
        row = self._db.get(AnchorBookTransfer, row_id)
        if (
            row is None
            or row.status != BookStatus.failed
            or row.direction != BookDirection.transfer
        ):
            return None
        row.next_attempt_at = now + timedelta(minutes=10)
        attempt = row.last_attempt or 1
        reference = f"{row.base_reference}-a{attempt}"
        tx_id, amount_kobo = row.transaction_id, row.amount_kobo
        src = self._deposit_account_id(row.user_id)
        dst = self._deposit_account_id(row.counterparty_user_id)
        self._db.commit()
        transfer = await self._client.get_transfer_by_reference(reference)
        if transfer is None or transfer.status != "COMPLETED":
            return None
        if (
            transfer.kind != "BOOK"
            or transfer.amount_kobo != amount_kobo
            or (transfer.source_account_id, transfer.destination_account_id) != (src, dst)
        ):
            log.error("anchor_p2p_revisit_mismatch row=%s", row_id)
            return None
        transfer = transfer.model_copy(update={"attempt": attempt})
        try:
            done = self._complete_p2p(row_id, tx_id, transfer)
        except (BookRaceLost, IntegrityError):
            self._db.rollback()
            return None
        except InsufficientBalance:
            log.error("anchor_mirror_debit_short row=%s transfer=%s", row_id, transfer.id)
            return None
        if done is SettleOutcome.completed:
            self.notify_p2p_completed(tx_id)
        return done

    def _finish_late_transfer(self, claim: _Claim, result: TransferResult) -> SettleOutcome:
        """COMPLETED found by the sweep: the money already sits with the
        recipient at Anchor, so the mirror follows (never a refund)."""
        done = self._complete_p2p(claim.row_id, claim.tx_id, result)
        if done is SettleOutcome.completed:
            self.notify_p2p_completed(claim.tx_id)
        return done

    # ── bank transfers out (phase 6): the logic lives in its own module ─────

    async def send_bank_transfer(
        self,
        *,
        user_id: UUID,
        beneficiary: BeneficiaryRef,
        amount: Decimal,
        narration: str | None,
        expected_fee: Decimal,
        idem_key: str | None,
    ) -> BankResult:
        """Wallet to bank account by NIP. See ``anchor_bank_transfer_service``."""
        from app.services.anchor_bank_transfer_service import (  # noqa: PLC0415
            AnchorBankTransferService,
        )

        return await AnchorBankTransferService(self).send(
            user_id=user_id,
            beneficiary=beneficiary,
            amount=amount,
            narration=narration,
            expected_fee=expected_fee,
            idem_key=idem_key,
        )

    def _after_nip_accepted(self, row_id: UUID, result: TransferResult) -> None:
        """Called once, after the PENDING commit of a NIP create that Anchor
        accepted, still inside the sender's money lock. A create answered
        COMPLETED settles now; PENDING is left to the webhook and the sweep.
        Exceptions are logged and swallowed by the caller."""
        if result.status == "COMPLETED":
            self.settle_nip(row_id, result)

    def _nip(self):
        from app.services.anchor_bank_transfer_service import (  # noqa: PLC0415
            AnchorBankTransferService,
        )

        return AnchorBankTransferService(self)

    def settle_nip(self, row_id: UUID, result: TransferResult):
        """The one idempotent settle path for a NIP transfer (L16). Sync; commits
        its own work and notifies after the commit. Returns a ``NipSettleOutcome``."""
        return self._nip().settle_nip(row_id, result)

    def notify_bank_transfer(self, tx_id: UUID, state: str, refund: Decimal | None = None) -> bool:
        return self._nip().notify_bank_transfer(tx_id, state, refund)

    async def revisit_nip_absent(self, row_id: UUID):
        return await self._nip().revisit_absent(row_id)

    async def sweep_nip_row(self, row_id: UUID):
        return await self._nip().sweep_row(row_id)

    async def sweep_nip_orphans(self) -> int:
        return await self._nip().sweep_orphans()

    # ── staging (credits, clawbacks): never commits ─────────────────────────

    def _stage(
        self,
        *,
        direction: BookDirection,
        user_id: UUID,
        tx: Transaction,
        purpose: BookPurpose,
        amount: Decimal,
    ) -> AnchorBookTransfer:
        existing = (
            self._db.query(AnchorBookTransfer)
            .filter(
                AnchorBookTransfer.transaction_id == tx.id,
                AnchorBookTransfer.direction == direction,
            )
            .first()
        )
        if existing is not None:
            return existing
        row = AnchorBookTransfer(
            id=uuid4(),
            user_id=user_id,
            transaction_id=tx.id,
            direction=direction,
            purpose=purpose,
            status=BookStatus.queued,
            amount_kobo=_kobo(amount),
            base_reference=book_reference(tx.reference, direction),
            last_attempt=0,
        )
        self._db.add(row)
        self._db.flush()
        self._db.info.setdefault(_OUTBOX_KEY, []).append(str(row.id))
        return row

    def forward_dva_credit(self, tx: Transaction) -> bool:
        """Phase 7 L11: a late Paystack account credit for a wallet that now
        lives on Anchor. The money sits in our Paystack balance, so it reaches
        the customer by a Master -> user book transfer; the mirror is credited
        only when Anchor confirms (``_finish_credit``).

        Takes the wallet row lock and decides on the provider UNDER it, so a
        migration cannot flip the wallet between the decision and the credit
        (the lock is held until the caller's commit on the False branch). On
        True the tx is ``processing``, the outbox row is staged, and one commit
        has happened (the send follows it). ``tx`` must be ``pending``."""
        wallet = self._db.execute(
            select(Wallet)
            .where(Wallet.user_id == tx.user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if wallet is None or wallet.provider != WalletProvider.anchor:
            return False
        tx.meta = {**(tx.meta or {}), "forwarded_to_anchor": True}
        self._tx.transition(
            tx,
            to_status=TransactionStatus.processing,
            reason="dva_forward_staged",
            commit=False,
        )
        self.stage_credit(
            user_id=tx.user_id, tx=tx, purpose=BookPurpose.dva_forward, amount=tx.amount
        )
        self._db.commit()  # the after_commit hook enqueues the send
        return True

    def stage_credit(
        self, *, user_id: UUID, tx: Transaction, purpose: BookPurpose, amount: Decimal
    ) -> AnchorBookTransfer:
        return self._stage(
            direction=BookDirection.credit, user_id=user_id, tx=tx, purpose=purpose, amount=amount
        )

    def stage_debit(
        self, *, user_id: UUID, tx: Transaction, purpose: BookPurpose, amount: Decimal
    ) -> AnchorBookTransfer:
        return self._stage(
            direction=BookDirection.debit, user_id=user_id, tx=tx, purpose=purpose, amount=amount
        )

    # ── settle: the only place a row is finished ────────────────────────────

    def _claim(self, row_id: UUID) -> _Claim | SettleOutcome:
        row = self._db.execute(
            select(AnchorBookTransfer)
            .where(AnchorBookTransfer.id == row_id)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if row is None:
            self._db.rollback()
            return SettleOutcome.not_found
        now = self._now()
        if row.status not in (BookStatus.queued, BookStatus.sending):
            self._db.rollback()
            return SettleOutcome.already_applied
        due = _aware(row.next_attempt_at)
        if due is not None and due > now:
            self._db.rollback()
            return SettleOutcome.not_due
        created = _aware(row.created_at)
        if (
            (
                row.direction == BookDirection.transfer
                or (row.direction == BookDirection.debit and row.purpose in PURCHASE_LIKE)
            )
            and created is not None
            and now - created < PURCHASE_GRACE
        ):
            # The synchronous request still owns it.
            self._db.rollback()
            return SettleOutcome.too_young
        tx = self._db.get(Transaction, row.transaction_id)
        assert tx is not None
        claim = _Claim(
            row_id=row.id,
            user_id=row.user_id,
            tx_id=row.transaction_id,
            direction=row.direction,
            purpose=row.purpose,
            amount_kobo=row.amount_kobo,
            base_reference=row.base_reference,
            last_attempt=row.last_attempt or 0,
            had_failure=row.failure_reason is not None,
            created_at=created,
            tx_reference=tx.reference,
        )
        row.status = BookStatus.sending
        row.next_attempt_at = now + _LEASE  # lease: a concurrent settle backs off
        self._db.commit()
        return claim

    async def settle(self, row_id: UUID | str) -> SettleOutcome:
        rid = row_id if isinstance(row_id, UUID) else UUID(str(row_id))
        claim = self._claim(rid)
        if isinstance(claim, SettleOutcome):
            return claim
        if claim.direction == BookDirection.debit and claim.purpose == BookPurpose.clawback:
            return await self._settle_clawback_locked(claim)
        return await self._settle_claimed(claim)

    async def _settle_clawback_locked(self, claim: _Claim) -> SettleOutcome:
        """M12: a clawback debit takes the same per-user lock a purchase debit
        takes, so the two never race on one deposit account. Busy -> try again
        on the next pass."""
        try:
            async with self._money_lock(claim.user_id):
                return await self._settle_claimed(claim)
        except _LockUnavailable:
            return self._defer(claim.row_id, "lock_unavailable", _UNKNOWN_BACKOFF)
        except _LockBusy:
            return self._defer_quiet(claim.row_id, _UNKNOWN_BACKOFF)

    async def _settle_claimed(self, claim: _Claim) -> SettleOutcome:
        # Which attempt number to look up or send. A definite failure recorded
        # for attempt n moves on to n + 1 (R8); otherwise re-check attempt n.
        if claim.had_failure:
            start = claim.last_attempt + 1
        else:
            start = max(claim.last_attempt, 1)

        is_purchase_debit = (
            claim.direction == BookDirection.debit and claim.purpose in PURCHASE_LIKE
        )
        if claim.direction == BookDirection.transfer:
            return await self._settle_transfer_claimed(claim, start)
        try:
            deposit_id = self._deposit_account_id(claim.user_id)
            self._db.rollback()  # no DB transaction open across the Anchor calls
            if deposit_id is None:
                log.error("anchor_settle_no_account row=%s", claim.row_id)
                return self._defer(claim.row_id, "no_account", _UNKNOWN_BACKOFF)
            master_id = await get_master_account_id(self._client, self._redis)
            if is_purchase_debit:
                # Never create here: only look up what the request attempted.
                result = await self._client.get_transfer_by_reference(
                    f"{claim.base_reference}-a{start}"
                )
                if result is not None:
                    result = result.model_copy(update={"attempt": start})
            else:
                src, dst = (
                    (deposit_id, master_id)
                    if claim.direction == BookDirection.debit
                    else (master_id, deposit_id)
                )
                result = await send_book_transfer_safely(
                    self._client,
                    base_reference=claim.base_reference,
                    source_account_id=src,
                    destination_account_id=dst,
                    amount_kobo=claim.amount_kobo,
                    reason=f"Timpbills {claim.purpose.value} {claim.tx_reference}",
                    max_attempts=1,
                    start_attempt=start,
                )
        except PaymentsUnavailable:
            return self._defer(claim.row_id, "master_unavailable", _UNKNOWN_BACKOFF)
        except (AnchorSendUnknown, AnchorUnavailable, AnchorError) as exc:
            log.warning("anchor_settle_deferred row=%s err=%s", claim.row_id, type(exc).__name__)
            return self._defer(claim.row_id, type(exc).__name__[:40], _UNKNOWN_BACKOFF)

        for _ in range(2):
            try:
                return self._finish(claim, result, start)
            except (BookRaceLost, IntegrityError):
                self._db.rollback()
        return self._defer(claim.row_id, "race_lost", _UNKNOWN_BACKOFF)

    def _count_stuck(self, row: AnchorBookTransfer, error: str, delay: timedelta) -> None:
        """Bump the consecutive counter kept in ``last_error`` (``<code>#<n>``),
        schedule the next pass, and alert from the 5th (then hourly per row)."""
        now = self._now()
        m = re.search(r"#(\d+)$", row.last_error or "")
        count = (int(m.group(1)) if m else 0) + 1
        row.last_error = f"{error[:40]}#{count}"
        row.next_attempt_at = now + delay
        if count < _STUCK_AT_FAILURES:
            return
        alerted = _aware(row.alerted_at)
        if alerted is None or now - alerted >= _ALERT_EVERY:
            if row.purpose == BookPurpose.migration:
                event_name = "anchor_migration_stuck"
            elif row.direction == BookDirection.credit:
                event_name = "anchor_book_credit_stuck"
            else:
                event_name = "anchor_book_debit_stuck"
            log.error(
                "%s row=%s purpose=%s deferrals=%s error=%s kobo=%s",
                event_name,
                row.id,
                row.purpose.value,
                count,
                error[:40],
                row.amount_kobo,
            )
            row.alerted_at = now

    def _defer_quiet(self, row_id: UUID, delay: timedelta) -> SettleOutcome:
        """Busy per-user lock: not a stuck transfer, so no counter and no alert."""
        self._db.rollback()
        row = self._db.get(AnchorBookTransfer, row_id)
        if row is not None and row.status in (BookStatus.queued, BookStatus.sending):
            row.status = BookStatus.sending
            row.next_attempt_at = self._now() + delay
            self._db.commit()
        return SettleOutcome.pending

    def _defer(self, row_id: UUID, error: str, delay: timedelta) -> SettleOutcome:
        """Leave a row for a later pass. Consecutive deferrals are counted in
        ``last_error`` as ``<code>#<n>``; from the 5th the row alerts (ERROR,
        at most hourly per row) exactly like a stuck credit."""
        self._db.rollback()
        row = self._db.get(AnchorBookTransfer, row_id)
        if row is not None and row.status in (BookStatus.queued, BookStatus.sending):
            row.status = BookStatus.sending
            self._count_stuck(row, error, delay)
            self._db.commit()
        return SettleOutcome.pending

    def _finish(self, claim: _Claim, result: TransferResult | None, attempt: int) -> SettleOutcome:
        row = self._db.execute(
            select(AnchorBookTransfer)
            .where(AnchorBookTransfer.id == claim.row_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one()
        if row.status not in (BookStatus.queued, BookStatus.sending):
            self._db.rollback()
            return SettleOutcome.already_applied
        tx = self._db.execute(
            select(Transaction)
            .where(Transaction.id == claim.tx_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one()
        is_credit = claim.direction == BookDirection.credit
        is_purchase = claim.purpose in PURCHASE_LIKE and not is_credit
        is_transfer = claim.direction == BookDirection.transfer

        if result is None:
            if is_transfer:
                return self._finish_unconfirmed_purchase(
                    claim, row, tx, None, tx_reason="anchor_p2p_not_sent", release_request=True
                )
            # Only a purchase debit looks up without creating.
            return self._finish_unconfirmed_purchase(claim, row, tx, None)
        n = result.attempt or attempt
        if result.status == "COMPLETED":
            if is_transfer:
                return self._finish_late_transfer(claim, result)
            if is_credit:
                return self._finish_credit(claim, row, tx, result, n)
            if is_purchase:
                return self._finish_late_debit(claim, row, tx, result, n)
            return self._finish_clawback(claim, row, tx, result, n)
        if result.status == "PENDING":
            row.anchor_transfer_id = row.anchor_transfer_id or result.id
            row.last_attempt = n
            # The attempt now known is live (not failed): the next pass must
            # re-check attempt n, never open n + 1 beside it.
            row.failure_reason = None
            self._count_stuck(row, "pending", _UNKNOWN_BACKOFF)
            self._db.commit()
            return SettleOutcome.pending

        # FAILED or REVERSED: nothing moved at Anchor.
        reason = str(result.failure_reason or result.status)[:60]
        if is_transfer:
            return self._finish_unconfirmed_purchase(
                claim,
                row,
                tx,
                reason,
                result,
                tx_reason="anchor_p2p_not_sent",
                release_request=True,
            )
        if is_credit:
            return self._reschedule_credit(claim, row, n, reason)
        if is_purchase:
            return self._finish_unconfirmed_purchase(claim, row, tx, reason, result)
        row.status = BookStatus.failed
        row.failure_reason = reason
        row.last_attempt = n
        row.anchor_transfer_id = row.anchor_transfer_id or result.id
        row.next_attempt_at = None
        if reason.startswith("INSUFFICIENT_BALANCE"):
            # The sweep only stages a clawback when the mirror covers it, so
            # Anchor saying "short" means the mirror is above Anchor: drift.
            log.error("anchor_mirror_above_available tx=%s", tx.reference)
        self._tx.transition(
            tx, to_status=TransactionStatus.failed, reason="anchor_clawback_failed", commit=False
        )
        self._db.commit()
        return SettleOutcome.failed

    # credits ---------------------------------------------------------------

    def _reschedule_credit(
        self, claim: _Claim, row: AnchorBookTransfer, n: int, reason: str
    ) -> SettleOutcome:
        now = self._now()
        row.status = BookStatus.queued
        row.failure_reason = reason
        row.last_attempt = n
        row.last_error = "failed"
        row.next_attempt_at = now + credit_backoff(n)
        if n >= _STUCK_AT_FAILURES:
            alerted = _aware(row.alerted_at)
            if alerted is None or now - alerted >= _ALERT_EVERY:
                log.error(
                    "%s row=%s purpose=%s attempts=%s reason=%s kobo=%s",
                    "anchor_migration_stuck"
                    if claim.purpose == BookPurpose.migration
                    else "anchor_book_credit_stuck",
                    row.id,
                    claim.purpose.value,
                    n,
                    reason,
                    claim.amount_kobo,
                )
                row.alerted_at = now
        self._db.commit()
        return SettleOutcome.rescheduled

    def _finish_credit(
        self,
        claim: _Claim,
        row: AnchorBookTransfer,
        tx: Transaction,
        result: TransferResult,
        n: int,
    ) -> SettleOutcome:
        if claim.purpose == BookPurpose.migration:
            return self._finish_migration(claim, row, tx, result, n)
        key = f"anchor_bk:{result.id}"
        amount = Decimal(claim.amount_kobo) / 100
        user_id = claim.user_id
        new_balance: Decimal | None = None
        outcome = SettleOutcome.completed
        if self._key_applied(key):
            log.error("anchor_bk_key_collision row=%s", row.id)
            outcome = SettleOutcome.already_applied
        else:
            self._wallet.ensure_wallet(user_id)
            payment = None
            if self._db.query(Payment.id).filter(Payment.transaction_id == tx.id).first() is None:
                payment = self._add_payment(tx.id, key)
            new_balance = self._wallet.credit(
                user_id=user_id,
                amount=amount,
                over_cap=OverCapPolicy.LOCK,
                idempotency_key=key,
                commit=False,
            )
            if payment is not None and payment not in self._db:
                raise BookRaceLost(key)
        row.status = BookStatus.completed
        row.anchor_transfer_id = result.id
        row.last_attempt = n
        row.completed_at = self._now()
        row.failure_reason = None
        row.last_error = None
        row.next_attempt_at = None
        if tx.status == TransactionStatus.processing:
            self._tx.transition(
                tx,
                to_status=TransactionStatus.success,
                reason="anchor_book_completed",
                commit=False,
            )
        tx_reference, meta = tx.reference, dict(tx.meta or {})
        self._walk_original_to_refunded(claim.purpose, meta)
        if new_balance is None:
            new_balance = self._wallet.balance(user_id=user_id)
        self._db.commit()
        if outcome is SettleOutcome.completed:
            self._notify_credit(claim.purpose, user_id, tx_reference, meta, amount, new_balance)
        return outcome

    def _finish_migration(
        self,
        claim: _Claim,
        row: AnchorBookTransfer,
        tx: Transaction,
        result: TransferResult,
        n: int,
    ) -> SettleOutcome:
        """L8: Anchor now holds the user's balance. The mirror already did, so
        ``wallets.balance`` is NOT touched (crediting it again would double the
        balance). Writes the audit link, finishes the migration row, and lifts
        the ``migrating`` spend lock (only that reason: an ``over_cap`` lock is
        someone else's). Caller holds the row and tx locks."""
        key = f"anchor_bk:{result.id}"
        outcome = SettleOutcome.completed
        if self._key_applied(key):
            log.error("anchor_bk_key_collision row=%s", row.id)
            outcome = SettleOutcome.already_applied
        elif self._db.query(Payment.id).filter(Payment.transaction_id == tx.id).first() is None:
            self._add_payment(tx.id, key)
        now = self._now()
        row.status = BookStatus.completed
        row.anchor_transfer_id = result.id
        row.last_attempt = n
        row.completed_at = now
        row.failure_reason = None
        row.last_error = None
        row.next_attempt_at = None
        if tx.status == TransactionStatus.processing:
            self._tx.transition(
                tx,
                to_status=TransactionStatus.success,
                reason="anchor_migration_completed",
                commit=False,
            )
        migration = self._db.execute(
            select(AnchorWalletMigration)
            .where(AnchorWalletMigration.user_id == claim.user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if migration is not None and migration.status != MigrationStatus.completed:
            migration.status = MigrationStatus.completed
            migration.completed_at = now
        self._lift_migrating_lock(claim.user_id)
        self._db.commit()
        if outcome is SettleOutcome.completed:
            self._notify_migration_completed(claim.user_id)
        return outcome

    def _lift_migrating_lock(self, user_id: UUID) -> None:
        wallet = self._db.execute(
            select(Wallet)
            .where(Wallet.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if (
            wallet is None
            or not wallet.spend_locked
            or wallet.spend_locked_reason != SpendLockReason.migrating
        ):
            return
        wallet.spend_locked = False
        wallet.spend_locked_reason = None
        # Credits that landed over the cap while the lock was `migrating` kept
        # that reason; hand the lock back to the cap rule if it still applies.
        user = self._db.get(User, user_id)
        cap = _resolve_cap(user.kyc_level) if user is not None else None
        if cap is not None and wallet.balance > cap:
            wallet.spend_locked = True
            wallet.spend_locked_reason = SpendLockReason.over_cap

    def _notify_migration_completed(self, user_id: UUID) -> None:
        """After the commit. A notification fault never undoes a migration."""
        from app.services.wallet_migration_service import notify_account_moved  # noqa: PLC0415

        try:
            notify_account_moved(self._db, user_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("anchor_migration: notify failed err=%s", type(exc).__name__)

    def _walk_original_to_refunded(self, purpose: BookPurpose, refund_meta: dict) -> None:
        """An admin manual refund leaves the original ``refund_pending`` until the
        money lands; this is that landing (same end state as the Paystack path).
        Ordinary bill refunds leave the original ``failed`` / ``success``, as
        they always have."""
        if purpose != BookPurpose.refund:
            return
        original = (
            self._db.query(Transaction)
            .filter(Transaction.reference == refund_meta.get("original_reference"))
            .first()
        )
        if original is not None and original.status == TransactionStatus.refund_pending:
            self._tx.transition(
                original,
                to_status=TransactionStatus.refunded,
                reason="anchor_refund_completed",
                commit=False,
            )

    # Refund reasons whose Paystack-wallet path pushes "back in your wallet" today
    # (failed purchases). A partial shortfall (the success push already says it),
    # an admin manual refund and Paystack card refunds send none, so neither
    # does settle for them.
    _PUSHING_REFUND_REASONS = (
        "provider_failed_code_",
        "provider_permanent_failure",
        "sogo_",
        "anchor_debit_late",
    )

    def _refund_pushes(self, refund_reference: str) -> bool:
        ev = (
            self._db.query(TransactionEvent.reason)
            .join(Transaction, Transaction.id == TransactionEvent.transaction_id)
            .filter(
                Transaction.reference == refund_reference,
                TransactionEvent.from_status.is_(None),  # the creation event
            )
            .first()
        )
        reason = (ev[0] if ev else "") or ""
        return reason.startswith(self._PUSHING_REFUND_REASONS)

    def _notify_credit(
        self,
        purpose: BookPurpose,
        user_id: UUID,
        tx_reference: str,
        meta: dict,
        amount: Decimal,
        new_balance: Decimal,
    ) -> None:
        """After the commit. A notification fault never undoes a credit."""
        try:
            if purpose == BookPurpose.refund:
                from app.services.bill_service import (
                    _CUSTOMER_FAILURE_REASON,
                    _safe_notify_failure_refund,
                )

                original = (
                    self._db.query(Transaction)
                    .filter(Transaction.reference == meta.get("original_reference"))
                    .first()
                )
                if original is not None and self._refund_pushes(tx_reference):
                    _safe_notify_failure_refund(
                        db=self._db,
                        tx=original,
                        amount=amount,
                        reason=_CUSTOMER_FAILURE_REASON,
                    )
            elif purpose == BookPurpose.dva_forward:
                self._notify_wallet_funded(user_id, tx_reference, amount, new_balance)
            elif purpose == BookPurpose.reward and meta.get("kind") != "earnings_move":
                # An Earn move is the user's own tap: the app shows the result,
                # and the referral push copy would be wrong for it.
                notify_reward_credited(
                    user_id=user_id,
                    tx_reference=tx_reference,
                    amount=amount,
                    new_balance=new_balance,
                    db=self._db,
                )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "anchor_settle: notify failed tx=%s err=%s", tx_reference, type(exc).__name__
            )

    def _notify_wallet_funded(
        self, user_id: UUID, tx_reference: str, amount: Decimal, new_balance: Decimal
    ) -> None:
        """The same ``wallet_funded`` push the Paystack-path DVA credit sends."""
        from app.db.models.user import User  # noqa: PLC0415
        from app.services.notification_service import (  # noqa: PLC0415
            NotificationEvent,
            build_wallet_funded_context,
        )
        from app.workers.tasks.notification_tasks import dispatch_delay  # noqa: PLC0415

        user = self._db.query(User).filter(User.id == user_id).first()
        if user is None:
            return
        dispatch_delay(
            user_id=str(user_id),
            user_email=user.email,
            event=NotificationEvent.wallet_funded,
            context=build_wallet_funded_context(
                amount=amount,
                balance=new_balance,
                reference=tx_reference,
                channel="transfer",
            ),
        )

    # purchase debits found by the sweep -----------------------------------

    def _finish_late_debit(
        self,
        claim: _Claim,
        row: AnchorBookTransfer,
        tx: Transaction,
        result: TransferResult,
        n: int,
    ) -> SettleOutcome:
        """COMPLETED long after the request gave up (R9): mirror the debit, fail
        the purchase, stage a refund for the same amount."""
        return self._late_debit_core(row, tx, result, n)

    def _late_debit_core(
        self, row: AnchorBookTransfer, tx: Transaction, result: TransferResult, n: int
    ) -> SettleOutcome:
        key = f"anchor_bk:{result.id}"
        amount = Decimal(row.amount_kobo) / 100
        user_id, row_id = row.user_id, row.id
        if self._key_applied(key):
            # The mirror already moved for this transfer: never debit twice, but
            # still finish the row and make sure the refund is staged once.
            log.warning("anchor_late_debit_key_applied row=%s", row_id)
        else:
            payment = None
            if self._db.query(Payment.id).filter(Payment.transaction_id == tx.id).first() is None:
                payment = self._add_payment(tx.id, key)
            try:
                self._wallet.debit(
                    user_id=user_id,
                    amount=amount,
                    idempotency_key=key,
                    commit=False,
                    forced=ForcedDebit.anchor_correction,
                )
            except InsufficientBalance:
                self._db.rollback()
                log.error("anchor_mirror_debit_short row=%s transfer=%s", row_id, result.id)
                return self._defer(row_id, "mirror_short", _UNKNOWN_BACKOFF)
            except WalletKeyAlreadyApplied as exc:
                raise BookRaceLost(key) from exc
            if payment is not None and payment not in self._db:
                raise BookRaceLost(key)
        row.status = BookStatus.late_completed
        row.anchor_transfer_id = result.id
        row.last_attempt = n
        row.completed_at = self._now()
        row.failure_reason = None
        row.next_attempt_at = None
        if tx.status in (TransactionStatus.pending, TransactionStatus.processing):
            self._tx.transition(
                tx, to_status=TransactionStatus.failed, reason="anchor_debit_late", commit=False
            )
        elif tx.status == TransactionStatus.failed:
            # Already failed by the sweep (unconfirmed): audit that the money did
            # land, so ops see why a refund follows.
            self._db.add(
                TransactionEvent(
                    transaction_id=tx.id,
                    from_status=TransactionStatus.failed,
                    to_status=TransactionStatus.failed,
                    reason="anchor_debit_late",
                    context={"anchor_transfer_id": result.id},
                )
            )
        refund, created = self._tx.create_refund(
            original_tx=tx,
            amount=amount,
            reason="anchor_debit_late",
            status=TransactionStatus.processing,
        )
        if created or refund.status == TransactionStatus.processing:
            self.stage_credit(user_id=user_id, tx=refund, purpose=BookPurpose.refund, amount=amount)
        else:
            log.error("anchor_late_debit_refund_exists row=%s", row_id)
        self._db.commit()
        return SettleOutcome.late_completed

    def _finish_unconfirmed_purchase(
        self,
        claim: _Claim,
        row: AnchorBookTransfer,
        tx: Transaction,
        reason: str | None,
        result: TransferResult | None = None,
        *,
        tx_reason: str = "anchor_debit_unconfirmed",
        release_request: bool = False,
    ) -> SettleOutcome:
        """Absent or FAILED more than the grace after creation: nothing moved.
        Shared by purchase debits and P2P transfers (which also free a linked
        money request)."""
        created = _aware(row.created_at)
        if created is not None and self._now() - created < PURCHASE_GRACE:
            self._db.rollback()
            return SettleOutcome.too_young
        row.status = BookStatus.failed
        row.failure_reason = reason or "not_found"
        row.next_attempt_at = None
        if result is not None:
            row.anchor_transfer_id = row.anchor_transfer_id or result.id
        if tx.status in (TransactionStatus.pending, TransactionStatus.processing):
            self._tx.transition(
                tx,
                to_status=TransactionStatus.failed,
                reason=tx_reason,
                commit=False,
            )
        if release_request:
            self._release_request(tx.id)
        self._db.commit()
        return SettleOutcome.failed

    def _finish_clawback(
        self,
        claim: _Claim,
        row: AnchorBookTransfer,
        tx: Transaction,
        result: TransferResult,
        n: int,
    ) -> SettleOutcome:
        key = f"anchor_bk:{result.id}"
        amount = Decimal(claim.amount_kobo) / 100
        if self._key_applied(key):
            # Mirror already moved for this transfer: finish the row, no second debit.
            log.warning("anchor_clawback_key_applied row=%s", claim.row_id)
        else:
            payment = None
            if self._db.query(Payment.id).filter(Payment.transaction_id == tx.id).first() is None:
                payment = self._add_payment(tx.id, key)
            try:
                self._wallet.debit(
                    user_id=claim.user_id,
                    amount=amount,
                    idempotency_key=key,
                    commit=False,
                    forced=ForcedDebit.anchor_correction,
                )
            except InsufficientBalance:
                self._db.rollback()
                log.error("anchor_mirror_debit_short row=%s transfer=%s", claim.row_id, result.id)
                return self._defer(claim.row_id, "mirror_short", _UNKNOWN_BACKOFF)
            except WalletKeyAlreadyApplied as exc:
                raise BookRaceLost(key) from exc
            if payment is not None and payment not in self._db:
                raise BookRaceLost(key)
        row.status = BookStatus.completed
        row.anchor_transfer_id = result.id
        row.last_attempt = n
        row.completed_at = self._now()
        row.failure_reason = None
        row.next_attempt_at = None
        if tx.status in (TransactionStatus.pending, TransactionStatus.processing):
            self._tx.transition(
                tx, to_status=TransactionStatus.success, reason="anchor_clawback", commit=False
            )
        self._db.commit()
        return SettleOutcome.completed

    # ── external credit (L12) ───────────────────────────────────────────────

    async def apply_external_credit(self, transfer: TransferResult) -> SettleOutcome:
        if transfer.status != "COMPLETED":
            return SettleOutcome.not_completed
        master_id = await get_master_account_id(self._client, self._redis)
        if transfer.source_account_id != master_id:
            return SettleOutcome.not_master_source
        acct = (
            self._db.query(AnchorAccount)
            .filter(AnchorAccount.deposit_account_id == transfer.destination_account_id)
            .first()
        )
        if acct is None:
            return SettleOutcome.unknown_account
        user_id = acct.user_id
        key = f"anchor_bk:{transfer.id}"
        for _ in range(2):
            try:
                return self._apply_external(transfer, user_id, key)
            except (BookRaceLost, IntegrityError):
                self._db.rollback()
        raise BookRaceLost(key)

    def _apply_external(self, transfer: TransferResult, user_id: UUID, key: str) -> SettleOutcome:
        if self._key_applied(key):
            return SettleOutcome.already_applied
        base, _attempt = split_reference(transfer.reference)
        if (
            self._db.query(AnchorBookTransfer.id)
            .filter(
                (AnchorBookTransfer.anchor_transfer_id == transfer.id)
                | (AnchorBookTransfer.base_reference == base)
            )
            .first()
            is not None
        ):
            return SettleOutcome.matched_outbox
        amount = Decimal(transfer.amount_kobo) / 100
        self._wallet.ensure_wallet(user_id)
        tx = self._tx.create(
            user_id=user_id,
            type=TransactionType.wallet_funding,
            amount=amount,
            meta={
                "funding_channel": "anchor_book",
                "anchor_transfer_id": transfer.id,
                "sender_name": "Timpbills",
            },
            commit=False,
        )
        payment = self._add_payment(tx.id, key)
        new_balance = self._wallet.credit(
            user_id=user_id,
            amount=amount,
            over_cap=OverCapPolicy.LOCK,
            idempotency_key=key,
            commit=False,
        )
        if payment not in self._db:
            raise BookRaceLost(key)
        self._tx.transition(
            tx, to_status=TransactionStatus.success, reason="anchor_book_external", commit=False
        )
        tx_reference = tx.reference
        self._db.commit()
        dispatch_money_received(
            InboundResult(
                InboundOutcome.credited,
                tx_reference=tx_reference,
                user_id=user_id,
                amount=amount,
                new_balance=new_balance,
                sender_name="Timpbills",
            )
        )
        return SettleOutcome.completed

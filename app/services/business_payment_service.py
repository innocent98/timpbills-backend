"""Paying a verified business by merchant QR (business plan 4.6, Task B8).

``POST /transfers/p2p`` with a merchant ``recipient_ref`` lands here. The payer
side is the P2P one, unchanged: Anchor rollout and P2P switch, the money lock,
the in flight rule, the spend lock, the minimum, the daily limit and shared
total (a ``p2p_sent`` row), ``spendable_now`` and the AML gate (counterparty
``business:<uuid>``). The receiving side is the business's own: every
receiving rule (``payable_business``) and the business limits (B10), checked
under a lock on the business account so two payers cannot pass the limit
together.

The money moves by one Anchor book transfer from the payer's deposit account
to the business CURRENT account, recorded first in ``business_payments`` (the
card funding outbox pattern). Only when Anchor says COMPLETED, in one commit
keyed by the row: the payer's mirror is debited, the business ledger gets its
``in`` entry, the business side fact is written and the payer's transaction
succeeds. Nothing here ever touches the owner's personal wallet (Review Focus
3); the P2P settle paths, which credit a recipient's wallet, never see these
transfers.

A lost answer is never sent again: the sweeper looks it up by reference. Logs
carry ids, statuses and kobo only.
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

from app.core.logger import log
from app.db.models._enums import (
    BusinessAccountStatus,
    SpendLockReason,
    TransactionStatus,
    TransactionType,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.business import Business
from app.db.models.business_account import BusinessAccount
from app.db.models.business_ledger_entry import BusinessLedgerEntry
from app.db.models.business_payment import OPEN_STATUSES, BusinessPayment, BusinessPaymentFact
from app.db.models.transaction import Transaction
from app.db.models.transaction_event import TransactionEvent
from app.db.models.transaction_fact import TransactionFact
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.anchor.errors import (
    AnchorDuplicateReference,
    AnchorError,
    AnchorReferenceConflict,
    AnchorUnavailable,
)
from app.integrations.anchor.fake import FakeAnchorClient
from app.integrations.anchor.fake_business import FakeAnchorBusinessClient
from app.integrations.anchor.schemas import TransferResult
from app.services import business_settings
from app.services.anchor_money_errors import (
    AccountFrozen,
    AmountTooLow,
    PaymentsUnavailable,
    PurchaseInFlight,
)
from app.services.anchor_money_service import (
    AnchorMoneyService,
    P2POutcome,
    P2PResult,
    _LockBusy,
    _LockUnavailable,
)
from app.services.business_account_service import account_for, credit
from app.services.business_state import RECEIVING
from app.services.narration import clean_narration
from app.services.outbound_limit_service import MIN_TRANSFER, OutboundLimitService
from app.services.p2p_errors import (
    AccountNotReady,
    RecipientCannotReceive,
    RecipientNotFound,
)
from app.services.p2p_recipient_service import P2PRecipientService, display_name
from app.services.transaction_facts_service import business_counterparty, user_counterparty
from app.services.transaction_gate import TransactionGate
from app.services.transaction_service import TransactionService
from app.services.user_access_errors import NO_SIGN_IN_STATES
from app.services.wallet_service import (
    ForcedDebit,
    InsufficientBalance,
    WalletKeyAlreadyApplied,
    WalletService,
)

SOURCE = "qr_merchant"  # meta.source on the payer's p2p_sent row
LEDGER_SOURCE = "merchant_qr"  # business_ledger_entries.source
RAIL = "p2p"  # the payer side is the P2P rail for limits and the AML gate
PAY_LEASE = timedelta(minutes=5)  # the request holds a new row; the sweeper waits
POLL_EVERY = timedelta(minutes=1)
ABSENT_LOOKUPS = 3
ABSENT_AFTER = timedelta(minutes=10)
ABSENT_REASON = "absent"
REVISIT_EVERY = timedelta(hours=1)
REVISIT_FOR = timedelta(hours=24)
STUCK_ALERT_AFTER = timedelta(hours=1)


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(dt: datetime | None) -> datetime:
    assert dt is not None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _kobo(amount: Decimal) -> int:
    return int((Decimal(amount) * 100).to_integral_value())


def _naira(kobo: int) -> Decimal:
    return (Decimal(int(kobo)) / 100).quantize(Decimal("0.01"))


def payment_reference(tx_reference: str) -> str:
    """The one reference sent to Anchor. Lower case (Anchor refuses upper),
    ``-m`` so it never collides with a P2P book reference of the same row."""
    return f"{tx_reference.lower()}-m"


def payment_reason(tx_reference: str) -> str:
    """The ``reason`` sent to Anchor: no names, no narration."""
    return f"Timpbills payment {tx_reference}"


def business_alert(kind: str, detail: str, hint: str = "") -> None:
    """ERROR log (Sentry) plus a best effort ops email. Ids and kobo only."""
    log.error("ops_alert kind=%s detail=%s", kind, detail)
    try:
        from app.workers.tasks.ops_tasks import send_ops_email  # noqa: PLC0415

        send_ops_email.delay(
            subject=f"[Timpbills ops] Business payments: {kind}",
            body=(
                "A business payment needs attention.\n\n"
                f"kind: {kind}\n{detail}\n\n"
                f"{hint or 'Check the payment in the admin console and at Anchor.'}"
            ),
        )
    except Exception as exc:  # noqa: BLE001 - an alert must never fail the caller
        log.warning("business payment ops email not queued: %s", type(exc).__name__)


# ── who can receive ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class Payee:
    business_id: UUID
    account_id: UUID
    deposit_account_id: str
    owner_user_id: UUID
    name: str  # the registered name (B15); never the owner's


def _owner_can_receive(db: Session, owner_id: UUID) -> bool:
    owner = db.get(User, owner_id)
    return (
        owner is not None
        and bool(owner.is_active)
        and owner.access_state not in NO_SIGN_IN_STATES
        and owner.deleted_at is None
        and owner.anonymized_at is None
    )


def payable_business(db: Session, business_id: UUID) -> Payee | None:
    """The business if it may be paid now, else None. Every rule of 4.6: the
    merchant QR switch, a receiving business (``active``, or ``under_review``
    per B18), an ``active`` account (not frozen, not closed) and an owner who
    is not suspended or closed (a restricted owner's business keeps receiving,
    4.7)."""
    if not business_settings.business_qr_enabled(db):
        return None
    b = db.get(Business, business_id)
    if b is None or b.status not in RECEIVING:
        return None
    acct = account_for(db, b.id)
    if acct is None or acct.status != BusinessAccountStatus.active.value:
        return None
    if not _owner_can_receive(db, b.owner_user_id):
        return None
    return Payee(
        business_id=b.id,
        account_id=acct.id,
        deposit_account_id=acct.anchor_deposit_account_id,
        owner_user_id=b.owner_user_id,
        name=b.legal_name,
    )


def open_payments_kobo(db: Session, *, account_id: UUID | None = None, payer_id=None) -> int:
    """Money promised into a business account (or by a payer) that has not
    settled: ``pending`` and ``submitted`` rows."""
    q = db.query(func.coalesce(func.sum(BusinessPayment.amount_kobo), 0)).filter(
        BusinessPayment.status.in_(OPEN_STATUSES)
    )
    if account_id is not None:
        q = q.filter(BusinessPayment.business_account_id == account_id)
    if payer_id is not None:
        q = q.filter(BusinessPayment.payer_user_id == payer_id)
    return int(q.scalar() or 0)


def _received_since(db: Session, account_id: UUID, since: datetime) -> Decimal:
    total = (
        db.query(func.coalesce(func.sum(BusinessLedgerEntry.amount), 0))
        .filter(
            BusinessLedgerEntry.business_account_id == account_id,
            BusinessLedgerEntry.created_at >= since,
        )
        .scalar()
    )
    return Decimal(total or 0).quantize(Decimal("0.01"))


@dataclass(frozen=True)
class _Send:
    row_id: UUID
    source_account_id: str
    destination_account_id: str
    amount_kobo: int
    reference: str
    reason: str


class BusinessPaymentService:
    def __init__(
        self,
        db: Session,
        *,
        transfer_client: Any,
        money_client: Any,
        redis: Any,
        now: Any = None,
    ) -> None:
        """``transfer_client`` moves the money (the Anchor business client:
        the fake unless ``business_anchor_mode`` allows more, so no live
        business call happens in fake mode). ``money_client`` backs the payer
        side checks only."""
        self._db = db
        self._transfers = transfer_client
        self._money_client = money_client
        self._redis = redis
        self._clock = now or _now
        self._money = AnchorMoneyService(db, money_client, redis, now=self._clock)
        self._tx = TransactionService(db=db)
        self._wallet = WalletService(db=db)

    # ── helpers ──────────────────────────────────────────────────────────

    def _lock_row(self, row_id: UUID) -> BusinessPayment | None:
        return self._db.execute(
            select(BusinessPayment)
            .where(BusinessPayment.id == row_id)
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

    def _lock_account(self, account_id: UUID) -> BusinessAccount:
        return self._db.execute(
            select(BusinessAccount)
            .where(BusinessAccount.id == account_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one()

    def _payer_deposit_id(self, payer_id: UUID) -> str | None:
        row = (
            self._db.query(AnchorAccount.deposit_account_id)
            .filter(
                AnchorAccount.user_id == payer_id,
                AnchorAccount.status == AnchorAccountStatus.active,
            )
            .first()
        )
        return row[0] if row else None

    def _check_receive_limits(self, payee: Payee, amount: Decimal, balance: Decimal) -> None:
        """B10: today's money in plus what is already on its way plus this
        payment within the daily limit; the balance after it within the
        balance limit. Neutral refusal either way."""
        open_naira = _naira(open_payments_kobo(self._db, account_id=payee.account_id))
        day_start = OutboundLimitService(self._db, now=self._clock).day_start()
        today = _received_since(self._db, payee.account_id, day_start)
        if today + open_naira + amount > business_settings.daily_receive_limit(self._db):
            raise RecipientCannotReceive()
        if Decimal(balance) + open_naira + amount > business_settings.balance_limit(self._db):
            raise RecipientCannotReceive()

    def _result(self, tx_id: UUID, tx_ref: str) -> P2PResult:
        self._db.expire_all()
        tx = self._db.get(Transaction, tx_id)
        if tx is not None and tx.status == TransactionStatus.success:
            return P2PResult(P2POutcome.completed, tx_ref)
        if tx is not None and tx.status == TransactionStatus.failed:
            return P2PResult(P2POutcome.failed, tx_ref, self._failed_code(tx_id))
        return P2PResult(P2POutcome.pending, tx_ref)

    def _failed_code(self, tx_id: UUID) -> str:
        reason = (
            self._db.query(BusinessPayment.failure_reason)
            .filter(BusinessPayment.transaction_id == tx_id)
            .scalar()
        ) or ""
        if reason == "INSUFFICIENT_BALANCE":
            return "insufficient_balance"
        if reason == "ACCOUNT_FROZEN":
            return "account_frozen"
        if reason == "ACCOUNT_FROZEN_DESTINATION":
            return "recipient_unavailable"
        if reason in ("not_sent", "refused_503"):
            return "payments_unavailable"
        return "declined"

    # ── paying ───────────────────────────────────────────────────────────

    async def pay(
        self,
        *,
        payer_id: UUID,
        business_id: UUID,
        amount: Decimal,
        narration: str | None,
        idem_key: str | None,
        qr_request_id: UUID | None = None,
    ) -> P2PResult:
        """Raises before anything is written (nothing moved): PaymentsUnavailable,
        NarrationTooLong, AccountNotReady, AccountFrozen, RecipientNotFound,
        RecipientCannotReceive, PurchaseInFlight, WalletSpendLocked (and the
        gate's refusals), AmountTooLow, LimitExceeded, InsufficientBalance.
        Once the payer's transaction exists it returns a ``P2PResult``."""
        payer = self._db.get(User, payer_id)
        if payer is None:
            raise AccountNotReady()
        self._money.guard_p2p_enabled(payer)
        if fake_transfer_with_real_money(self._transfers, self._money_client):
            # The fake business client moves no real money: completing would
            # debit the payer's mirror while their naira stays at Anchor.
            log.error("business_payment_refused fake business client with a real money client")
            raise PaymentsUnavailable("business fake with real money")
        note = clean_narration(narration)
        amount = Decimal(amount)
        if amount != amount.quantize(Decimal("0.01")):
            raise ValueError("amount must be a whole number of kobo")
        acct = (
            self._db.query(AnchorAccount.status).filter(AnchorAccount.user_id == payer_id).first()
        )
        if acct is not None and acct[0] == AnchorAccountStatus.frozen:
            raise AccountFrozen()
        P2PRecipientService(self._db, self._redis).ensure_ready(payer)
        if payable_business(self._db, business_id) is None:
            raise RecipientNotFound()
        try:
            async with self._money.money_lock(payer_id):
                row_id = self._write(payer_id, business_id, amount, note, idem_key, qr_request_id)
                await self._send(row_id)
        except _LockBusy:
            raise PurchaseInFlight() from None
        except _LockUnavailable:
            raise PaymentsUnavailable("lock unavailable") from None
        row = self._db.get(BusinessPayment, row_id)
        tx = self._db.get(Transaction, row.transaction_id)
        return self._result(tx.id, tx.reference)

    def _write(
        self,
        payer_id: UUID,
        business_id: UUID,
        amount: Decimal,
        note: str | None,
        idem_key: str | None,
        qr_request_id: UUID | None,
    ) -> UUID:
        """Every check, then the transaction and the outbox row in one commit.
        Runs inside the payer's money lock."""
        if self._money._p2p_in_flight(payer_id):
            raise PurchaseInFlight()
        self._wallet.raise_if_spend_locked(user_id=payer_id)
        if amount < MIN_TRANSFER:
            raise AmountTooLow()
        payer = self._db.get(User, payer_id)
        OutboundLimitService(self._db, now=self._clock).check(payer, amount)
        if self._money.spendable_now(payer_id) < amount:
            raise InsufficientBalance()
        src = self._payer_deposit_id(payer_id)
        if src is None:
            raise AccountNotReady()
        payee = payable_business(self._db, business_id)
        if payee is None:
            raise RecipientNotFound()
        acct = self._db.get(BusinessAccount, payee.account_id)
        # Early, unlocked: no AML hold is opened for a payment the business
        # could never take. Checked again under the lock below.
        self._check_receive_limits(payee, amount, acct.balance)
        # The AML checkpoint, the last check of the payer side (held: nothing
        # moves; a step up answers 428 and the app resends the same request).
        cp = business_counterparty(payee.business_id, name=payee.name)
        TransactionGate(self._db, now=self._clock()).enforce(
            user_id=payer_id,
            rail=RAIL,
            amount=amount,
            counterparty_key=cp.key,
            counterparty_name=cp.name,
        )
        # Under the account lock until the commit: two payers cannot pass the
        # business limits together, and a freeze since the check is seen.
        acct = self._lock_account(payee.account_id)
        if acct.status != BusinessAccountStatus.active.value:
            self._db.rollback()
            raise RecipientNotFound()
        try:
            self._check_receive_limits(payee, amount, acct.balance)
        except RecipientCannotReceive:
            self._db.rollback()  # free the account lock now, not at session close
            raise
        meta: dict[str, Any] = {
            "recipient_name": payee.name,
            "paid_from": "anchor",
            "source": SOURCE,
            "business_id": str(payee.business_id),
        }
        if note:
            meta["narration"] = note
        if idem_key:
            meta["idempotency_key"] = idem_key
        if qr_request_id is not None:
            meta["qr_request_id"] = str(qr_request_id)
        tx = self._tx.create(
            user_id=payer_id,
            type=TransactionType.p2p_sent,
            amount=amount,
            meta=meta,
            commit=False,
            reference_prefix="TMPT",
            counterparty=cp,
        )
        self._db.flush()
        row_id = uuid4()
        owner_payment = payer_id == payee.owner_user_id
        self._db.add(
            BusinessPayment(
                id=row_id,
                payer_user_id=payer_id,
                business_id=payee.business_id,
                business_account_id=payee.account_id,
                transaction_id=tx.id,
                qr_request_id=qr_request_id,
                status="pending",
                amount_kobo=_kobo(amount),
                reference=payment_reference(tx.reference),
                owner_payment=owner_payment,
                attempts=1,
                next_attempt_at=self._clock() + PAY_LEASE,
            )
        )
        self._db.commit()
        log.info(
            "business_payment_started row=%s business=%s kobo=%s owner=%s",
            row_id,
            payee.business_id,
            _kobo(amount),
            owner_payment,
        )
        return row_id

    # ── the Anchor call ──────────────────────────────────────────────────

    def _send_args(self, row_id: UUID) -> _Send | None:
        row = self._db.get(BusinessPayment, row_id)
        if row is None or row.status != "pending":
            self._db.commit()
            return None
        acct = self._db.get(BusinessAccount, row.business_account_id)
        tx = self._db.get(Transaction, row.transaction_id)
        src = self._payer_deposit_id(row.payer_user_id)
        args = (
            _Send(
                row_id=row.id,
                source_account_id=src,
                destination_account_id=acct.anchor_deposit_account_id,
                amount_kobo=int(row.amount_kobo),
                reference=row.reference,
                reason=payment_reason(tx.reference),
            )
            if src
            else None
        )
        # End the read before the HTTP call.
        self._db.commit()
        if args is None:
            self._fail(row_id, "payer_account_gone")
        return args

    async def _send(self, row_id: UUID) -> str:
        """The one create call for a row. Never repeated: a lost answer is
        looked up by reference, never sent again."""
        args = self._send_args(row_id)
        if args is None:
            return "skipped"
        try:
            result = await self._transfers.create_book_transfer(
                source_account_id=args.source_account_id,
                destination_account_id=args.destination_account_id,
                amount_kobo=args.amount_kobo,
                reference=args.reference,
                reason=args.reason,
            )
        except (AnchorUnavailable, AnchorDuplicateReference, AnchorReferenceConflict) as exc:
            # Timeout, 5xx, or "already exists": it may have happened.
            self._mark_unknown(row_id, type(exc).__name__)
            return "unknown"
        except AnchorError as exc:
            if exc.status >= 500 or exc.status == 408:
                self._mark_unknown(row_id, f"http_{exc.status}")
                return "unknown"
            # Refused (any other 4xx): nothing moved.
            log.warning("business_payment_refused row=%s status=%s", row_id, exc.status)
            self._fail(row_id, f"refused_{exc.status}")
            return "failed"
        except Exception as exc:  # noqa: BLE001 - never assume nothing moved
            self._db.rollback()
            log.error("business_payment_send_error row=%s err=%s", row_id, type(exc).__name__)
            self._mark_unknown(row_id, type(exc).__name__)
            return "unknown"
        return self.apply(row_id, result)

    def _mark_unknown(self, row_id: UUID, code: str) -> None:
        row = self._lock_row(row_id)
        if row is not None and row.status in OPEN_STATUSES:
            row.status = "submitted"
            row.last_error = code[:120]
            row.next_attempt_at = self._clock() + POLL_EVERY
        self._db.commit()
        log.warning("business_payment_unknown row=%s err=%s", row_id, code[:60])

    # ── applying Anchor's answer (request, webhook, sweeper) ─────────────

    def _matches(self, row: BusinessPayment, r: TransferResult) -> bool:
        acct = self._db.get(BusinessAccount, row.business_account_id)
        return (
            r.reference == row.reference
            and int(r.amount_kobo) == int(row.amount_kobo)
            and (
                r.destination_account_id is None
                or r.destination_account_id == acct.anchor_deposit_account_id
            )
        )

    def apply(self, row_id: UUID, r: TransferResult) -> str:
        """Record what Anchor says about one payment, under the row lock.
        Moves money on our side only on COMPLETED, and only once."""
        row = self._lock_row(row_id)
        if row is None:
            self._db.rollback()
            return "missing"
        if row.status == "completed":
            self._db.rollback()
            if r.status == "REVERSED":
                business_alert(
                    "business_payment_reversed_after_complete",
                    f"row={row_id} transfer={r.id} reversed at Anchor after we completed it",
                    hint="The payer's mirror stays debited and the business ledger credited."
                    " Reconcile by hand from the Anchor statement.",
                )
                return "reversed_after_complete"
            return "already_applied"
        if not self._matches(row, r):
            first = row.alerted_at is None
            row.alerted_at = row.alerted_at or self._clock()
            row.last_error = "mismatch"
            # Fail closed: the row stays open (the payer's money set aside).
            row.next_attempt_at = self._clock() + REVISIT_EVERY
            self._db.commit()
            if first:
                business_alert(
                    "business_payment_mismatch",
                    f"row={row_id} transfer={r.id} status={r.status} does not match our row",
                    hint="Compare the transfer at Anchor with the business_payments row.",
                )
            return "mismatch"
        if row.status == "failed":
            if row.failure_reason == ABSENT_REASON and r.status in ("PENDING", "COMPLETED"):
                self._reopen(row)
                self._db.commit()
                request_note = (
                    f" request={row.qr_request_id} may have been paid again meanwhile"
                    if row.qr_request_id
                    else ""
                )
                business_alert(
                    "business_payment_found_after_absent",
                    f"row={row_id} transfer={r.id} status={r.status} reopened after absent"
                    + request_note,
                    hint="The payer was told it failed; the payment now follows Anchor.",
                )
                return self.apply(row_id, r)
            self._db.rollback()
            if r.status == "COMPLETED":
                business_alert(
                    "business_payment_completed_after_fail",
                    f"row={row_id} transfer={r.id} failed here, completed at Anchor",
                    hint="Neither the payer's mirror nor the business ledger follows it."
                    " Reconcile by hand.",
                )
                return "conflict"
            return "already_failed"
        if r.id and not row.anchor_transfer_id:
            row.anchor_transfer_id = r.id
        if r.status == "PENDING":
            row.status = "submitted"
            row.last_error = None
            row.next_attempt_at = self._clock() + POLL_EVERY
            self._db.commit()
            return "pending"
        tx = self._lock_tx(row.transaction_id)
        if r.status in ("FAILED", "REVERSED"):
            return self._fail_locked(row, tx, (r.failure_reason or r.status)[:60])
        return self._complete_locked(row, tx, r)

    def _reopen(self, row: BusinessPayment) -> None:
        """A payment failed as absent shows up at Anchor after all: back to
        ``submitted`` and its transaction back to ``pending`` (recorded by an
        event; the state machine has no reopen)."""
        tx = self._lock_tx(row.transaction_id)
        if tx.status == TransactionStatus.failed:
            self._db.add(
                TransactionEvent(
                    transaction_id=tx.id,
                    from_status=tx.status,
                    to_status=TransactionStatus.pending,
                    reason="business_payment_found_after_absent",
                    context={},
                )
            )
            tx.status = TransactionStatus.pending
        row.status = "submitted"
        row.failure_reason = None
        row.attempts = 1
        row.next_attempt_at = self._clock() + POLL_EVERY
        self._db.flush()

    def _complete_locked(self, row: BusinessPayment, tx: Transaction, r: TransferResult) -> str:
        """The ONE commit after COMPLETED: payer mirror debit, business ledger
        entry and balance, business side fact, payer transaction success."""
        amount = _naira(row.amount_kobo)
        key = f"business_payment:{row.id}"
        payer_id = row.payer_user_id
        try:
            # Anchor already moved it: the mirror must follow (forced past
            # pockets; the check under the money lock kept it rare).
            self._wallet.debit(
                user_id=payer_id,
                amount=amount,
                idempotency_key=key,
                commit=False,
                forced=ForcedDebit.anchor_mirror,
            )
        except WalletKeyAlreadyApplied:
            self._db.rollback()
            return "already_applied"
        except InsufficientBalance:
            self._db.rollback()
            self._note(row.id, "mirror_short", retry_in=POLL_EVERY)
            self._lock_spending(payer_id)
            business_alert(
                "business_payment_mirror_short",
                f"row={row.id} kobo={row.amount_kobo} completed at Anchor, payer mirror too low",
                hint="The sweeper retries; check the payer's wallet against Anchor.",
            )
            return "mirror_short"
        entry = credit(
            self._db,
            account_id=row.business_account_id,
            amount=amount,
            source=LEDGER_SOURCE,
            payer_user_id=payer_id,
            payer_transaction_id=tx.id,
            anchor_transfer_id=r.id or row.anchor_transfer_id,
        )
        self._write_business_fact(row, tx, entry)
        row.status = "completed"
        row.completed_at = self._clock()
        row.next_attempt_at = None
        row.failure_reason = None
        row.last_error = None
        if tx.status == TransactionStatus.failed:
            # A late completion after a fail (found after absent is reopened
            # first, so this is a safety net): record it explicitly.
            self._db.add(
                TransactionEvent(
                    transaction_id=tx.id,
                    from_status=TransactionStatus.failed,
                    to_status=TransactionStatus.success,
                    reason="business_payment_late_completed",
                    context={"anchor_transfer_id": r.id},
                )
            )
            tx.status = TransactionStatus.success
        elif tx.status in (TransactionStatus.pending, TransactionStatus.processing):
            self._tx.transition(
                tx,
                to_status=TransactionStatus.success,
                reason="business_payment_completed",
                commit=False,
            )
        row_id = row.id
        self._db.commit()
        log.info("business_payment_completed row=%s", row_id)
        return "completed"

    def _write_business_fact(
        self, row: BusinessPayment, tx: Transaction, entry: BusinessLedgerEntry
    ) -> None:
        payer = self._db.get(User, row.payer_user_id)
        payer_fact = self._db.get(TransactionFact, tx.id)
        cp = user_counterparty(row.payer_user_id, name=display_name(payer) if payer else None)
        self._db.add(
            BusinessPaymentFact(
                ledger_entry_id=entry.id,
                business_id=row.business_id,
                payer_transaction_id=tx.id,
                direction="in",
                counterparty_key=cp.key,
                counterparty_name=cp.name,
                owner_payment=bool(row.owner_payment),
                device_id=payer_fact.device_id if payer_fact else None,
                ip_address=payer_fact.ip_address if payer_fact else None,
                created_at=self._clock(),
            )
        )

    def _fail_locked(self, row: BusinessPayment, tx: Transaction, reason: str) -> str:
        if row.status not in OPEN_STATUSES:
            self._db.rollback()
            return "already_failed"
        row.status = "failed"
        row.failure_reason = reason[:60]
        row.next_attempt_at = self._clock() + REVISIT_EVERY if reason == ABSENT_REASON else None
        if tx.status in (TransactionStatus.pending, TransactionStatus.processing):
            self._tx.transition(
                tx,
                to_status=TransactionStatus.failed,
                reason="business_payment_failed",
                commit=False,
            )
        row_id = row.id
        self._db.commit()
        log.info("business_payment_failed row=%s reason=%s", row_id, reason[:60])
        return "failed"

    def _fail(self, row_id: UUID, reason: str) -> None:
        row = self._lock_row(row_id)
        if row is None:
            self._db.rollback()
            return
        self._fail_locked(row, self._lock_tx(row.transaction_id), reason)

    def _lock_spending(self, user_id: UUID) -> None:
        """Anchor moved money the payer's mirror cannot follow yet: stop the
        payer widening the gap (the NIP and card rule)."""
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

    def row_for_transfer(self, r: TransferResult) -> UUID | None:
        """Our row for a fetched book transfer (by Anchor id, then reference)."""
        conds = [BusinessPayment.reference == r.reference]
        if r.id:
            conds.append(BusinessPayment.anchor_transfer_id == r.id)
        found = self._db.query(BusinessPayment.id).filter(or_(*conds)).first()
        return found[0] if found else None

    # ── sweeper ──────────────────────────────────────────────────────────

    def claim_due(self, limit: int = 50) -> list[UUID]:
        """Open rows whose lease is over, plus rows failed as absent that are
        due a second look. SKIP LOCKED keeps two sweepers apart."""
        now = self._clock()
        rows = (
            self._db.execute(
                select(BusinessPayment)
                .where(
                    or_(
                        BusinessPayment.status.in_(OPEN_STATUSES),
                        (BusinessPayment.status == "failed")
                        & (BusinessPayment.failure_reason == ABSENT_REASON)
                        & BusinessPayment.next_attempt_at.is_not(None),
                    ),
                    or_(
                        BusinessPayment.next_attempt_at.is_(None),
                        BusinessPayment.next_attempt_at <= now,
                    ),
                )
                .order_by(BusinessPayment.created_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
            .scalars()
            .all()
        )
        out = []
        for row in rows:
            if row.status in OPEN_STATUSES:
                row.next_attempt_at = now + PAY_LEASE
            out.append(row.id)
        self._db.commit()
        return out

    async def sweep_one(self, row_id: UUID) -> str:
        row = self._db.get(BusinessPayment, row_id)
        if row is None:
            return "skipped"
        if row.status == "failed":
            return await self._revisit_absent(row_id)
        if row.status not in OPEN_STATUSES:
            return "skipped"
        transfer_id, reference = row.anchor_transfer_id, row.reference
        self._db.commit()
        try:
            if transfer_id:
                r = await self._transfers.get_transfer(transfer_id)
            else:
                r = await self._transfers.get_transfer_by_reference(reference)
        except AnchorError as exc:
            self._note(row_id, f"lookup_{exc.status}", retry_in=POLL_EVERY)
            self._alert_if_stuck(row_id)
            return "anchor_error"
        if r is None:
            if transfer_id:
                # Anchor gave us this id: it exists. Look again later.
                self._note(row_id, "lookup_missing", retry_in=POLL_EVERY)
                self._alert_if_stuck(row_id)
                return "lookup_missing"
            return self._absent(row_id)
        outcome = self.apply(row_id, r)
        if outcome in ("pending", "mirror_short"):
            self._alert_if_stuck(row_id)
        return outcome

    def _absent(self, row_id: UUID) -> str:
        """One lookup by reference found nothing. ``attempts`` counts the
        create (1) plus each absent lookup."""
        row = self._lock_row(row_id)
        if row is None or row.status not in OPEN_STATUSES:
            self._db.rollback()
            return "skipped"
        row.attempts += 1
        age = self._clock() - _aware(row.created_at)
        if row.attempts - 1 >= ABSENT_LOOKUPS and age >= ABSENT_AFTER:
            self._fail_locked(row, self._lock_tx(row.transaction_id), ABSENT_REASON)
            log.warning("business_payment_absent_failed row=%s", row_id)
            return "failed_absent"
        row.last_error = "absent"
        row.next_attempt_at = self._clock() + POLL_EVERY
        self._db.commit()
        return "absent"

    async def _revisit_absent(self, row_id: UUID) -> str:
        row = self._db.get(BusinessPayment, row_id)
        if row is None or row.failure_reason != ABSENT_REASON:
            return "skipped"
        created, reference = _aware(row.created_at), row.reference
        self._db.commit()
        try:
            r = await self._transfers.get_transfer_by_reference(reference)
        except AnchorError:
            r = None
        if r is not None and r.status in ("PENDING", "COMPLETED"):
            return self.apply(row_id, r)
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
            or row.status not in OPEN_STATUSES
            or row.alerted_at is not None
            or self._clock() - _aware(row.created_at) < STUCK_ALERT_AFTER
        ):
            self._db.rollback()
            return
        row.alerted_at = self._clock()
        self._db.commit()
        business_alert(
            "business_payment_stuck",
            f"row={row_id} not finished at Anchor after an hour",
            hint="The payer's money stays set aside until Anchor answers.",
        )


def fake_transfer_with_real_money(transfer_client: Any, money_client: Any) -> bool:
    """True when the business fake would answer for a real payer account.
    The fake never touches the payer's Anchor deposit, so a payment must
    only complete against it when the money side is the money fake too."""
    return isinstance(transfer_client, FakeAnchorBusinessClient) and not isinstance(
        money_client, FakeAnchorClient
    )


def business_payment_service_for(db: Session, redis: Any) -> BusinessPaymentService:
    from app.integrations.anchor.business import select_anchor_business_client  # noqa: PLC0415
    from app.integrations.anchor.factory import select_anchor_client  # noqa: PLC0415

    return BusinessPaymentService(
        db,
        transfer_client=select_anchor_business_client(db),
        money_client=select_anchor_client(),
        redis=redis,
    )


async def sweep_business_payments(service: BusinessPaymentService, limit: int = 50) -> dict:
    counts: dict[str, int] = {}
    for row_id in service.claim_due(limit):
        try:
            outcome = await service.sweep_one(row_id)
        except Exception as exc:  # noqa: BLE001 - one row never stops the sweep
            service._db.rollback()
            log.error("business_payment_sweep_failed row=%s err=%s", row_id, type(exc).__name__)
            outcome = "error"
        counts[outcome] = counts.get(outcome, 0) + 1
        await asyncio.sleep(0)
    return counts

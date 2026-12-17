"""Bank transfers out by NIP (phase 6, Task 3): the money path.

``AnchorMoneyService.send_bank_transfer`` delegates here. The order inside the
sender's per-user money lock is fixed (L5, L6, L11 to L14):

1. pre-checks: in-flight, spend lock, minimum, shared daily limit, the fee
   quote against ``expected_fee`` (``FeeChanged``), balance for
   amount + fee + stamp duty. Nothing has moved if any of them raises.
2. the bank transfer ``Transaction`` (pending).
3. the FEE (from the 4th transfer of the day): a book debit through the phase 4
   purchase core (``_debit_locked(purpose=fee)``). If it does not complete the
   transfer fails and NO NIP is sent.
4. the Anchor counterparty (create once, cached globally).
4b. the STAMP DUTY (from 10,000 naira, ``anchor_nip_stamp_duty_mode`` =
   ``we_collect``): a second book debit, sender to Master, because Anchor takes
   the duty from OUR account. Same rules as the fee: if it does not complete,
   the fee is refunded and NO NIP is sent. It is refunded with the fee whenever
   the transfer fails or comes back.
5. the NIP outbox row (``sending``), then ``send_nip_transfer_safely``
   (lookup before create, one attempt, never re-created).
6. outcome. ``PENDING`` (or ``COMPLETED``): ONE commit with the mirror debit of
   the amount, tx ``processing``, row ``pending`` (in ``anchor_deducts`` mode
   also a mirror only ``levy`` tx: Anchor takes the duty from the sender
   itself); then the
   ``_after_nip_accepted`` hook. ``FAILED``: nothing moved, the fee is
   refunded. Unknown: row ``sending``, no mirror change, the sweep looks it up
   by reference and never re-creates.

Never logged: account numbers, account names, narrations, Anchor bodies.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.logger import log
from app.db.models._enums import (
    BookDirection,
    BookPurpose,
    NipStatus,
    SpendLockReason,
    TransactionStatus,
    TransactionType,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.anchor_counterparty import AnchorCounterparty
from app.db.models.anchor_nip_transfer import AnchorNipTransfer
from app.db.models.transaction import Transaction
from app.db.models.transaction_event import TransactionEvent
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.anchor.errors import AnchorError, AnchorSendUnknown, AnchorUnavailable
from app.integrations.anchor.safe_send import send_nip_transfer_safely
from app.integrations.anchor.schemas import TransferResult
from app.services import transaction_facts_service as facts
from app.services.anchor_money_errors import (
    AccountFrozen,
    AmountTooLow,
    BookRaceLost,
    PaymentsUnavailable,
    PurchaseInFlight,
    SelfTransfer,
)
from app.services.anchor_money_service import (
    CODE_DECLINED,
    CODE_FROZEN,
    CODE_INSUFFICIENT,
    CODE_UNAVAILABLE,
    PURCHASE_GRACE,
    DebitOutcome,
    DebitResult,
    _aware,
    _kobo,
    _LockBusy,
    _LockUnavailable,
)
from app.services.bank_out_gate import guard_bank_out
from app.services.bank_transfer_fee_service import BankTransferFeeService, Quote
from app.services.bank_transfer_lookup_service import BeneficiaryRef
from app.services.narration import clean_narration
from app.services.outbound_limit_service import MIN_TRANSFER, OutboundLimitService
from app.services.own_bank import find_own_account
from app.services.p2p_errors import (
    AccountNotReady,
    BankAccountNotFound,
    BankUnavailable,
    BeneficiaryExpired,
    FeeChanged,
    http_error,
    p2p_failed_error,
)
from app.services.p2p_recipient_service import P2PRecipientService
from app.services.transaction_gate import TransactionGate
from app.services.wallet_service import (
    ForcedDebit,
    InsufficientBalance,
    OverCapPolicy,
    WalletKeyAlreadyApplied,
    WalletSpendLocked,
)

if TYPE_CHECKING:
    from app.services.anchor_money_service import AnchorMoneyService

NIP_SLOW_AFTER = timedelta(minutes=30)
NIP_STUCK_AFTER = timedelta(hours=1)
NIP_ORPHAN_AFTER = timedelta(minutes=10)
# S1 (R7-p6): a sending row fails on absence only after this many absent
# lookups AND this much age; a failed-from-absent row is still looked up by
# reference for NIP_REVISIT_WINDOW and booked if Anchor has it after all.
NIP_ABSENT_LOOKUPS = 3
NIP_ABSENT_AFTER = timedelta(minutes=10)
NIP_REVISIT_WINDOW = timedelta(hours=24)
NIP_ABSENT_REASON = "absent"
# Delay after the 1st, 2nd, 3rd and later pending checks (the first check is
# NIP_FIRST_CHECK_AFTER after acceptance): 5, 10, 30 minutes, then hourly.
_PENDING_BACKOFF = (timedelta(minutes=5), timedelta(minutes=10), timedelta(minutes=30))
_PENDING_BACKOFF_LAST = timedelta(minutes=60)

__all__ = [
    "NIP_ABSENT_AFTER",
    "NIP_ABSENT_LOOKUPS",
    "NIP_ABSENT_REASON",
    "NIP_REVISIT_WINDOW",
    "NIP_ORPHAN_AFTER",
    "NIP_SLOW_AFTER",
    "NIP_STUCK_AFTER",
    "NipSettleOutcome",
    "CODE_BANK_ACCOUNT_NOT_FOUND",
    "CODE_BANK_UNAVAILABLE",
    "NIP_FIRST_CHECK_AFTER",
    "AnchorBankTransferService",
    "BankOutcome",
    "BankResult",
    "bank_failed_error",
    "bank_failure_code",
]

CODE_BANK_ACCOUNT_NOT_FOUND = "bank_account_not_found"
CODE_BANK_UNAVAILABLE = "bank_unavailable"
NIP_FIRST_CHECK_AFTER = timedelta(minutes=2)
_REASON_MAX_CHARS = 100
_FIXED_REASON = "Timpbills transfer"


class NipSettleOutcome(str, enum.Enum):
    successful = "successful"  # this call finished it as a success
    failed = "failed"  # this call failed it and refunded
    reversed = "reversed"  # this call reversed it and refunded
    pending = "pending"  # Anchor still says PENDING: nothing changed
    noop = "noop"  # already in that state (a replay)
    conflict = "conflict"  # a move that must never happen: logged, no money
    too_young = "too_young"  # a young sending row belongs to the request path
    unbooked = "unbooked"  # Anchor accepted but the mirror is short: retried
    not_found = "not_found"


class BankOutcome(str, enum.Enum):
    processing = "processing"  # accepted by Anchor, money held, settling later
    pending = "pending"  # outcome unknown, looked up by reference by the sweep
    failed = "failed"  # nothing moved (or the fee was refunded)


@dataclass(frozen=True)
class BankResult:
    outcome: BankOutcome
    tx_reference: str | None = None
    # failed only: insufficient_balance, account_frozen, payment_declined,
    # payments_unavailable, bank_account_not_found, bank_unavailable
    code: str | None = None
    quote: Quote | None = None


def bank_failure_code(reason: str | None, tx_reference: str = "") -> str:
    """L15 and R2-p6: an Anchor FAILED ``failureReason`` to a result code.
    Logs the reason code (an enum word, never PII) where ops need to act."""
    word = (reason or "").strip()
    if word == "INSUFFICIENT_BALANCE":
        log.error("anchor_mirror_above_available tx=%s", tx_reference)
        return CODE_INSUFFICIENT
    if word == "ACCOUNT_FROZEN":
        return CODE_FROZEN
    if word == "INVALID_ACCOUNT":
        return CODE_BANK_ACCOUNT_NOT_FOUND
    if word in ("BENEFICIARY_BANK_NOT_AVAILABLE", "SYSTEM_UNAVAILABLE"):
        return CODE_BANK_UNAVAILABLE
    if word == "INSUFFICIENT_BALANCE_IN_MASTER_ACCOUNT":
        log.error("anchor_master_short_for_fees tx=%s", tx_reference)
        return CODE_UNAVAILABLE
    log.warning("anchor_nip_declined tx=%s reason=%s", tx_reference, word[:60])
    return CODE_DECLINED


def bank_failed_error(code: str | None) -> HTTPException:
    """HTTP error for a ``BankResult`` that came back ``failed``."""
    if code == CODE_BANK_ACCOUNT_NOT_FOUND:
        return http_error(BankAccountNotFound())
    if code == CODE_BANK_UNAVAILABLE:
        return http_error(BankUnavailable())
    return p2p_failed_error(code)


class AnchorBankTransferService:
    """Thin collaborator of ``AnchorMoneyService``: it reuses the money
    service's lock, debit core, staging and mirror helpers."""

    def __init__(self, money: AnchorMoneyService) -> None:
        self._m = money
        self._db = money._db

    # ── entry ───────────────────────────────────────────────────────────────

    async def send(
        self,
        *,
        user_id: UUID,
        beneficiary: BeneficiaryRef,
        amount: Decimal,
        narration: str | None,
        expected_fee: Decimal,
        idem_key: str | None,
    ) -> BankResult:
        """Raises (nothing created, nothing moved): PaymentsUnavailable,
        NarrationTooLong, AccountNotReady, AccountFrozen, SelfTransfer,
        BeneficiaryExpired, PurchaseInFlight, WalletSpendLocked, AmountTooLow,
        LimitExceeded, FeeChanged, InsufficientBalance. Once the transfer tx
        exists it returns a ``BankResult``."""
        sender = self._db.get(User, user_id)
        if sender is None:
            raise AccountNotReady()
        guard_bank_out(self._db, sender)
        note = clean_narration(narration)
        amount = Decimal(amount)
        if amount != amount.quantize(Decimal("0.01")):
            raise ValueError("amount must be a whole number of kobo")
        expected_fee = Decimal(expected_fee)
        acct = (
            self._db.query(AnchorAccount.status).filter(AnchorAccount.user_id == user_id).first()
        )
        if acct is not None and acct[0] == AnchorAccountStatus.frozen:
            raise AccountFrozen()
        lookup = P2PRecipientService(self._db, self._m._redis)
        lookup.ensure_ready(sender)
        self._guard_destination(lookup, sender, beneficiary)
        try:
            async with self._m._money_lock(user_id):
                return await self._send_locked(
                    user_id=user_id,
                    beneficiary=beneficiary,
                    amount=amount,
                    note=note,
                    expected_fee=expected_fee,
                    idem_key=idem_key,
                )
        except _LockBusy:
            raise PurchaseInFlight() from None
        except _LockUnavailable:
            raise PaymentsUnavailable("lock unavailable") from None

    def _guard_destination(
        self, lookup: P2PRecipientService, sender: User, beneficiary: BeneficiaryRef
    ) -> None:
        """Defence in depth for review focus 5: a number that is one of our
        accounts at that bank never goes over NIP, whatever its status (a
        frozen or out-of-rollout account included). Bank aware: the same ten
        digits at another bank are someone else's and go out as normal."""
        row = find_own_account(self._db, beneficiary.bank_code, beneficiary.account_number)
        if row is None:
            return
        if row.user_id == sender.id:
            raise SelfTransfer()
        raise BeneficiaryExpired()

    # ── the locked part ─────────────────────────────────────────────────────

    async def _send_locked(
        self,
        *,
        user_id: UUID,
        beneficiary: BeneficiaryRef,
        amount: Decimal,
        note: str | None,
        expected_fee: Decimal,
        idem_key: str | None,
    ) -> BankResult:
        m = self._m
        if m._p2p_in_flight(user_id):
            raise PurchaseInFlight()
        m._wallet.raise_if_spend_locked(user_id=user_id)
        if amount < MIN_TRANSFER:
            raise AmountTooLow()
        sender = self._db.get(User, user_id)
        OutboundLimitService(self._db, now=m._now).check(sender, amount)
        fees = BankTransferFeeService(self._db, now=m._now)
        quote = fees.quote(sender, amount)
        # Read once: the setting must not change between the quote and the debit.
        collect_duty = quote.stamp_duty > 0 and fees.collects_duty()
        if quote.fee != expected_fee:
            raise FeeChanged(quote.as_preview())
        wallet = self._db.query(Wallet).filter(Wallet.user_id == user_id).first()
        if wallet is None or m.spendable_now(user_id) < quote.total:
            raise InsufficientBalance()
        # AML 6b: the last check before anything is written (held: nothing moves).
        TransactionGate(self._db, now=m._now()).enforce(
            user_id=user_id, rail="bank", amount=amount,
            counterparty_key=facts.bank_key(beneficiary.account_number),
            counterparty_name=beneficiary.account_name,
            # The release matches the bank too, not only the 10 digits.
            match_key=f"{facts.bank_key(beneficiary.account_number)}@{beneficiary.bank_code}",
        )
        src_id = m._deposit_account_id(user_id)
        if src_id is None:
            raise AccountNotReady()

        meta: dict = {
            "bank_name": beneficiary.bank_name,
            "bank_code": beneficiary.bank_code,
            "account_name": beneficiary.account_name,
            "account_number": beneficiary.account_number,
            "fee": format(quote.fee, "f"),
            "stamp_duty": format(quote.stamp_duty, "f"),
            "paid_from": "anchor",
        }
        if note:
            meta["narration"] = note
        if idem_key:
            meta["idempotency_key"] = idem_key
        tx = m._tx.create(
            user_id=user_id,
            type=TransactionType.bank_transfer,
            amount=amount,
            meta=meta,
            commit=False,
            reference_prefix="TMPB",
        )
        tx_id, tx_ref = tx.id, tx.reference
        self._db.commit()

        fee_tx_id: UUID | None = None
        if quote.fee > 0:
            try:
                taken = await self._pay_charge(
                    tx_id=tx_id,
                    user_id=user_id,
                    type_=TransactionType.transfer_fee,
                    amount=quote.fee,
                    prefix="TMPF",
                    meta_key="fee_reference",
                )
            except (PurchaseInFlight, WalletSpendLocked):
                self._fail_tx(tx_id, "anchor_fee_blocked")
                raise
            if taken is None:
                return BankResult(BankOutcome.failed, tx_ref, CODE_UNAVAILABLE, quote)
            fee_tx_id, paid = taken
            if paid.outcome is not DebitOutcome.completed:
                # failed: nothing moved. unknown: the sweep refunds the fee if
                # it lands late. Either way no NIP is sent (L5).
                self._fail_tx(tx_id, "anchor_fee_not_paid")
                code = paid.code if paid.outcome is DebitOutcome.failed else CODE_DECLINED
                return BankResult(BankOutcome.failed, tx_ref, code or CODE_DECLINED, quote)

        try:
            counterparty = await self._counterparty_for(beneficiary)
        except AnchorUnavailable:
            counterparty = None
            cp_code = CODE_UNAVAILABLE
        except AnchorError:
            counterparty = None
            cp_code = CODE_DECLINED  # Anchor rejected it (4xx), not an outage
        if counterparty is None:
            self._fail_before_nip(tx_id, fee_tx_id, "anchor_counterparty_failed")
            return BankResult(BankOutcome.failed, tx_ref, cp_code, quote)
        counterparty_row_id, anchor_counterparty_id = counterparty

        duty_tx_id: UUID | None = None
        if collect_duty:
            try:
                taken = await self._pay_charge(
                    tx_id=tx_id,
                    user_id=user_id,
                    type_=TransactionType.levy,
                    amount=quote.stamp_duty,
                    prefix="TMPL",
                    meta_key="levy_reference",
                )
            except (PurchaseInFlight, WalletSpendLocked):
                self._fail_before_nip(tx_id, fee_tx_id, "anchor_duty_blocked")
                raise
            if taken is None:
                return BankResult(BankOutcome.failed, tx_ref, CODE_UNAVAILABLE, quote)
            duty_tx_id, paid = taken
            if paid.outcome is not DebitOutcome.completed:
                # failed: nothing moved. unknown: the sweep refunds the duty if
                # it lands late. Either way the fee goes back and no NIP is sent.
                self._fail_before_nip(tx_id, fee_tx_id, "anchor_duty_not_paid")
                code = paid.code if paid.outcome is DebitOutcome.failed else CODE_DECLINED
                return BankResult(BankOutcome.failed, tx_ref, code or CODE_DECLINED, quote)

        row = AnchorNipTransfer(
            id=uuid4(),
            user_id=user_id,
            transaction_id=tx_id,
            fee_transaction_id=fee_tx_id,
            # Set now only when the duty was collected above; ``anchor_deducts``
            # sets it when the NIP is accepted.
            levy_transaction_id=duty_tx_id,
            counterparty_id=counterparty_row_id,
            amount_kobo=_kobo(amount),
            fee_kobo=_kobo(quote.fee),
            levy_kobo=_kobo(quote.stamp_duty),
            base_reference=f"{tx_ref.lower()}-n",
            last_attempt=1,
            status=NipStatus.sending,
        )
        row_id, base_ref = row.id, row.base_reference
        # The orphan sweep fails a pending tx that has no NIP row; take the tx
        # lock and re-check it before the row exists so the two cannot cross.
        locked = self._lock_tx(tx_id)
        if locked is None or locked.status != TransactionStatus.pending:
            self._db.rollback()
            return BankResult(BankOutcome.failed, tx_ref, CODE_UNAVAILABLE, quote)
        self._db.add(row)
        self._db.commit()

        reason = note or _FIXED_REASON
        if len(reason) > _REASON_MAX_CHARS:
            raise ValueError("nip reason exceeds Anchor's limit")
        try:
            result = await send_nip_transfer_safely(
                m._client,
                base_reference=base_ref,
                source_account_id=src_id,
                counterparty_id=anchor_counterparty_id,
                amount_kobo=_kobo(amount),
                reason=reason,
                max_attempts=1,
            )
        except AnchorSendUnknown:
            log.warning("anchor_nip_send_unknown tx=%s", tx_ref)
            return BankResult(BankOutcome.pending, tx_ref, None, quote)
        except (AnchorUnavailable, AnchorError) as exc:
            # Nothing was sent (lookup failed, or Anchor rejected the request).
            log.error("anchor_nip_not_sent tx=%s err=%s", tx_ref, type(exc).__name__)
            self._fail_nip(row_id, tx_id, "not_sent", "anchor_unavailable_before_send")
            code = CODE_UNAVAILABLE if isinstance(exc, AnchorUnavailable) else CODE_DECLINED
            return BankResult(BankOutcome.failed, tx_ref, code, quote)

        if result.status in ("PENDING", "COMPLETED"):
            return await self._accept(row_id, tx_id, tx_ref, result, quote)

        # FAILED (or REVERSED, never seen at create): nothing moved.
        failure = str(result.failure_reason or result.status).strip()[:60]
        code = bank_failure_code(failure, tx_ref)
        self._fail_nip(row_id, tx_id, failure, "anchor_nip_failed", result)
        return BankResult(BankOutcome.failed, tx_ref, code, quote)

    async def _pay_charge(
        self,
        *,
        tx_id: UUID,
        user_id: UUID,
        type_: TransactionType,
        amount: Decimal,
        prefix: str,
        meta_key: str,
    ) -> tuple[UUID, DebitResult] | None:
        """Take a charge (the fee or the stamp duty) from the sender's account
        into Master: its own transaction and book debit, before any NIP. Its
        reference is committed on the transfer tx before the debit, so the
        orphan sweep can find it. None, and nothing taken, when the transfer is
        no longer pending: the sweep closed a slow request and returned what it
        had paid, so a later charge would have nothing to give it back."""
        m = self._m
        parent = self._lock_tx(tx_id)  # held until the charge is committed
        if parent is None or parent.status != TransactionStatus.pending:
            self._db.rollback()
            return None
        charge = m._tx.create(
            user_id=user_id,
            type=type_,
            amount=amount,
            meta={"parent_reference": parent.reference, "paid_from": "anchor"},
            commit=False,
            reference_prefix=prefix,
        )
        charge_id = charge.id
        parent.meta = {**(parent.meta or {}), meta_key: charge.reference}
        self._db.commit()
        charge = self._db.get(Transaction, charge_id)
        return charge_id, await m._debit_locked(charge, purpose=BookPurpose.fee)

    # ── counterparty (L11) ──────────────────────────────────────────────────

    async def _counterparty_for(self, ben: BeneficiaryRef) -> tuple[UUID, str] | None:
        """(row id, Anchor id) of the cached counterparty, created at Anchor on
        a miss (``verifyName`` is false: the enquiry was done). Raises the
        AnchorError of a failed create (the caller fails the transfer and
        refunds the fee); None only when a concurrent cache write vanished."""

        def cached() -> AnchorCounterparty | None:
            return (
                self._db.query(AnchorCounterparty)
                .filter(
                    AnchorCounterparty.bank_code == ben.bank_code,
                    AnchorCounterparty.account_number == ben.account_number,
                )
                .first()
            )

        hit = cached()
        if hit is not None:
            return hit.id, hit.anchor_counterparty_id
        self._db.commit()  # no DB transaction open across the Anchor call
        try:
            made = await self._m._client.create_counterparty(
                ben.bank_code, ben.account_number, ben.account_name
            )
        except AnchorError as exc:
            log.error("anchor_counterparty_failed err=%s", type(exc).__name__)
            raise
        row = AnchorCounterparty(
            id=uuid4(),
            bank_code=ben.bank_code,
            account_number=ben.account_number,
            account_name=ben.account_name,
            anchor_counterparty_id=made.id,
        )
        self._db.add(row)
        try:
            self._db.commit()
        except IntegrityError:
            self._db.rollback()  # a concurrent send cached it first
            hit = cached()
            if hit is None:
                return None
            return hit.id, hit.anchor_counterparty_id
        return row.id, made.id

    # ── accepted: the ONE commit (L13) ──────────────────────────────────────

    async def _accept(
        self, row_id: UUID, tx_id: UUID, tx_ref: str, result: TransferResult, quote: Quote
    ) -> BankResult:
        try:
            done = self._commit_accepted(row_id, tx_id, result)
        except (BookRaceLost, IntegrityError):
            self._db.rollback()
            return self._state_result(row_id, tx_id, tx_ref, quote)
        except InsufficientBalance:
            log.error("anchor_mirror_debit_short tx=%s transfer=%s", tx_ref, result.id)
            self._mark_accepted_unbooked(row_id, result)
            return BankResult(BankOutcome.pending, tx_ref, None, quote)
        if not done:
            return self._state_result(row_id, tx_id, tx_ref, quote)
        try:
            self._m._after_nip_accepted(row_id, result)
        except Exception as exc:  # noqa: BLE001 - the sweep is the backstop
            log.warning("anchor_nip_after_accept_failed tx=%s err=%s", tx_ref, type(exc).__name__)
        return BankResult(BankOutcome.processing, tx_ref, None, quote)

    def _commit_accepted(self, row_id: UUID, tx_id: UUID, result: TransferResult) -> bool:
        """Mirror debit of the amount (and, in ``anchor_deducts`` mode, the
        stamp duty reservation), tx ``processing``, row ``pending``: one commit
        under the row lock. False when another writer already moved the row."""
        m = self._m
        row = self._db.execute(
            select(AnchorNipTransfer)
            .where(AnchorNipTransfer.id == row_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one()
        tx = self._db.execute(
            select(Transaction)
            .where(Transaction.id == tx_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one()
        if row.status != NipStatus.sending or tx.status != TransactionStatus.pending:
            self._db.rollback()
            return False
        user_id, amount = tx.user_id, Decimal(tx.amount)
        key_out = f"anchor_nip:{row.id}:out"
        key_levy = f"anchor_nip:{row.id}:levy"
        if m._key_applied(key_out) or m._key_applied(key_levy):
            raise BookRaceLost(key_out)
        payment = m._add_payment(tx.id, key_out)
        try:
            m._wallet.debit(
                user_id=user_id,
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
        if payment not in self._db:
            raise BookRaceLost(key_out)
        tx_meta = {**(tx.meta or {}), "paid_from": "anchor"}
        # Already set: the duty was collected by its own book debit at send time.
        if row.levy_kobo > 0 and row.levy_transaction_id is None:
            duty = Decimal(row.levy_kobo) / 100
            levy_tx = m._tx.create(
                user_id=user_id,
                type=TransactionType.levy,
                amount=duty,
                meta={"parent_reference": tx.reference, "paid_from": "anchor"},
                commit=False,
                reference_prefix="TMPL",
            )
            levy_payment = m._add_payment(levy_tx.id, key_levy)
            try:
                m._wallet.debit(
                    user_id=user_id,
                    amount=duty,
                    idempotency_key=key_levy,
                    commit=False,
                    forced=ForcedDebit.anchor_mirror,
                )
            except InsufficientBalance:
                self._db.rollback()
                raise
            except WalletKeyAlreadyApplied as exc:
                raise BookRaceLost(key_levy) from exc
            if levy_payment not in self._db:
                raise BookRaceLost(key_levy)
            m._tx.transition(
                levy_tx, to_status=TransactionStatus.processing, reason="anchor_nip_levy",
                commit=False,
            )
            row.levy_transaction_id = levy_tx.id
            tx_meta["levy_reference"] = levy_tx.reference
        tx.meta = tx_meta
        row.status = NipStatus.pending
        row.anchor_transfer_id = result.id
        row.session_id = result.session_id or row.session_id
        row.next_check_at = m._now() + NIP_FIRST_CHECK_AFTER
        row.checks = 0
        row.failure_reason = None
        m._tx.transition(
            tx, to_status=TransactionStatus.processing, reason="anchor_nip_accepted", commit=False
        )
        self._db.commit()
        return True

    def _mark_accepted_unbooked(self, row_id: UUID, result: TransferResult) -> None:
        """Anchor holds the money but the mirror could not follow: keep the id
        so the sweep finds it (row stays ``sending``, tx ``pending``)."""
        row = self._lock_row(row_id)
        if row is not None and not row.anchor_transfer_id:
            row.anchor_transfer_id = result.id
        self._db.commit()

    def _state_result(
        self, row_id: UUID, tx_id: UUID, tx_ref: str, quote: Quote
    ) -> BankResult:
        """The real state when another writer got to the row first."""
        self._db.expire_all()
        row = self._db.get(AnchorNipTransfer, row_id)
        tx = self._db.get(Transaction, tx_id)
        if row is not None and row.status in (NipStatus.pending, NipStatus.successful):
            return BankResult(BankOutcome.processing, tx_ref, None, quote)
        if tx is not None and tx.status in (TransactionStatus.failed, TransactionStatus.refunded):
            return BankResult(BankOutcome.failed, tx_ref, CODE_DECLINED, quote)
        return BankResult(BankOutcome.pending, tx_ref, None, quote)

    # ── failures that moved nothing ─────────────────────────────────────────

    def _fail_tx(self, tx_id: UUID, reason: str) -> None:
        tx = self._db.get(Transaction, tx_id)
        if tx is not None:
            self._m._fail_tx(tx, reason)

    def refund_fee(self, fee_tx_id: UUID | None, user_id: UUID, reason: str) -> None:
        """Stage the refund of a charge (the fee or the collected stamp duty)
        that was debited for a transfer that did not go through. Its tx fails, a refund tx is created (idempotent
        per fee tx) and a Master-to-user credit is staged on it. Never commits:
        the caller commits it with its own state change (the outbox is sent
        after that commit). Shared with ``settle_nip`` (Task 4)."""
        if fee_tx_id is None:
            return
        m = self._m
        fee_tx = self._db.get(Transaction, fee_tx_id)
        if fee_tx is None:
            return
        if fee_tx.status in (TransactionStatus.pending, TransactionStatus.processing):
            m._tx.transition(fee_tx, to_status=TransactionStatus.failed, reason=reason, commit=False)
        refund, created = m._tx.create_refund(
            original_tx=fee_tx,
            amount=Decimal(fee_tx.amount),
            reason=reason,
            status=TransactionStatus.processing,
        )
        if created or refund.status == TransactionStatus.processing:
            m.stage_credit(
                user_id=user_id, tx=refund, purpose=BookPurpose.refund, amount=Decimal(fee_tx.amount)
            )

    def _fail_before_nip(self, tx_id: UUID, fee_tx_id: UUID | None, reason: str) -> None:
        """The transfer failed after the fee step and before any NIP row."""
        tx = self._db.get(Transaction, tx_id)
        if tx is None:
            return
        if tx.status in (TransactionStatus.pending, TransactionStatus.processing):
            self._m._tx.transition(
                tx, to_status=TransactionStatus.failed, reason=reason, commit=False
            )
        self.refund_fee(fee_tx_id, tx.user_id, reason)
        self._db.commit()

    def _lock_row(self, row_id: UUID) -> AnchorNipTransfer | None:
        return self._db.execute(
            select(AnchorNipTransfer)
            .where(AnchorNipTransfer.id == row_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()

    def _lock_tx(self, tx_id: UUID) -> Transaction | None:
        return self._db.execute(
            select(Transaction)
            .where(Transaction.id == tx_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()

    def _duty_collected(self, row: AnchorNipTransfer) -> bool:
        """True when the duty left the sender's account by our book debit (not
        only a mirror reservation), so it has to be sent back the same way.
        Decided by what happened, not by the current setting."""
        if row.levy_transaction_id is None:
            return False
        return (
            self._db.query(AnchorBookTransfer.id)
            .filter(
                AnchorBookTransfer.transaction_id == row.levy_transaction_id,
                AnchorBookTransfer.direction == BookDirection.debit,
            )
            .first()
            is not None
        )

    def _fail_nip(
        self,
        row_id: UUID,
        tx_id: UUID,
        failure: str,
        tx_reason: str,
        result: TransferResult | None = None,
    ) -> bool:
        """A create that moved nothing: row and tx failed, the fee refunded.
        Locks the NIP row, then the tx (same order as ``_commit_accepted``) and
        acts only while the row is still ``sending``, so a webhook and the sync
        request can never both refund the fee. True when this call failed it."""
        row = self._lock_row(row_id)
        tx = self._lock_tx(tx_id)
        if row is None or row.status != NipStatus.sending:
            self._db.rollback()
            return False
        row.status = NipStatus.failed
        row.failure_reason = failure[:60]
        row.settled_at = self._m._now()
        row.next_check_at = None
        if result is not None:
            row.anchor_transfer_id = row.anchor_transfer_id or result.id
        fee_tx_id = row.fee_transaction_id
        duty_tx_id = row.levy_transaction_id  # set while sending only if collected
        user_id = tx.user_id if tx is not None else None
        if tx is not None and tx.status in (
            TransactionStatus.pending,
            TransactionStatus.processing,
        ):
            self._m._tx.transition(
                tx, to_status=TransactionStatus.failed, reason=tx_reason, commit=False
            )
        if user_id is not None:
            self.refund_fee(fee_tx_id, user_id, tx_reason)
            self.refund_fee(duty_tx_id, user_id, tx_reason)
        self._db.commit()
        return True


    # ── settle_nip (L16): the one idempotent settle path ────────────────────
    #
    # NOTE: the shape of an Anchor RETURN (failed-after-pending or reversed
    # credit back to the deposit account) is UNVERIFIED: the sandbox cannot
    # produce one. settle_nip owns that money; the inbound service ignores it
    # (anchor_nip_return_ignored, R5-p6).

    def settle_nip(self, row_id: UUID, result: TransferResult) -> NipSettleOutcome:
        """Apply Anchor's current state of a NIP transfer. Locks the NIP row,
        then the tx, then the wallet. Every replay and every writer (webhook,
        sweep, simulator, the create answering COMPLETED) converges here; keys
        and the status guard make a repeat move nothing. Commits its own work
        and sends the push and email after the commit."""
        row = self._lock_row(row_id)
        if row is None:
            self._db.rollback()
            return NipSettleOutcome.not_found
        tx = self._lock_tx(row.transaction_id)
        if tx is None:
            self._db.rollback()
            return NipSettleOutcome.not_found
        anchor = result.status
        state = row.status
        if (
            result.kind != "NIP"
            or result.amount_kobo != row.amount_kobo
            or (row.anchor_transfer_id and result.id != row.anchor_transfer_id)
        ):
            return self._conflict(row, anchor)
        if (
            state is NipStatus.failed
            and row.failure_reason == NIP_ABSENT_REASON
            and not row.anchor_transfer_id
            and anchor in ("PENDING", "COMPLETED")
        ):
            return self._reopen_after_absent(row, tx, result)
        if state is NipStatus.sending:
            return self._settle_sending(row, tx, result)
        if state is NipStatus.pending:
            if anchor == "PENDING":
                self._db.rollback()
                return NipSettleOutcome.pending
            if anchor == "COMPLETED":
                return self._finish_success(row, tx, result)
            return self._finish_refund(row, tx, result)
        if state is NipStatus.successful:
            if anchor == "COMPLETED":
                self._db.rollback()
                return NipSettleOutcome.noop
            if anchor == "REVERSED":
                return self._finish_refund(row, tx, result)
        elif state is NipStatus.failed:
            if anchor in ("FAILED", "PENDING"):
                self._db.rollback()
                return NipSettleOutcome.noop
        elif state is NipStatus.reversed and anchor in ("REVERSED", "PENDING"):
            self._db.rollback()
            return NipSettleOutcome.noop
        return self._conflict(row, anchor)

    def _conflict(self, row: AnchorNipTransfer, anchor: str) -> NipSettleOutcome:
        log.error(
            "anchor_nip_state_conflict row=%s state=%s anchor=%s", row.id, row.status.value, anchor
        )
        self._db.rollback()
        return NipSettleOutcome.conflict

    def _settle_sending(
        self, row: AnchorNipTransfer, tx: Transaction, result: TransferResult
    ) -> NipSettleOutcome:
        """The create's outcome was unknown (or the mirror was short). A row
        younger than the purchase grace still belongs to the request path."""
        m = self._m
        created = _aware(row.created_at)
        if created is not None and m._now() - created < PURCHASE_GRACE:
            self._db.rollback()
            return NipSettleOutcome.too_young
        row_id, tx_id, anchor = row.id, tx.id, result.status
        fee_back = self._charges_back(row)
        if anchor in ("PENDING", "COMPLETED"):
            self._db.rollback()  # _commit_accepted takes its own locks
            try:
                done = self._commit_accepted(row_id, tx_id, result)
            except (BookRaceLost, IntegrityError):
                self._db.rollback()
                return NipSettleOutcome.noop
            except InsufficientBalance:
                log.error("anchor_mirror_debit_short transfer=%s row=%s", result.id, row_id)
                self._mark_accepted_unbooked(row_id, result)
                return NipSettleOutcome.unbooked
            if not done:
                # Recurse only when the row really left ``sending``; otherwise
                # (the tx is not pending) this would loop.
                self._db.expire_all()
                cur = self._db.get(AnchorNipTransfer, row_id)
                if cur is None or cur.status is NipStatus.sending:
                    log.error("anchor_nip_state_conflict row=%s state=sending_stuck", row_id)
                    self._db.rollback()
                    return NipSettleOutcome.conflict
                return self.settle_nip(row_id, result)
            if anchor == "COMPLETED":
                return self.settle_nip(row_id, result)  # the row is pending now
            return NipSettleOutcome.pending
        failure = str(result.failure_reason or anchor).strip()[:60]
        self._db.rollback()
        reason = "anchor_nip_failed" if anchor == "FAILED" else "anchor_nip_reversed"
        if self._fail_nip(row_id, tx_id, failure, reason, result):
            self.notify_bank_transfer(tx_id, "failed", fee_back)
            return NipSettleOutcome.failed
        return NipSettleOutcome.noop

    @staticmethod
    def _fee_amount(row: AnchorNipTransfer) -> Decimal:
        """What a fee refund brings back (0 for a free transfer)."""
        return Decimal(row.fee_kobo) / 100 if row.fee_transaction_id else Decimal("0")

    def _charges_back(self, row: AnchorNipTransfer) -> Decimal:
        """For a row still ``sending``: the fee plus any duty already collected."""
        duty = Decimal(row.levy_kobo) / 100 if row.levy_transaction_id else Decimal("0")
        return self._fee_amount(row) + duty

    def _reopen_after_absent(
        self, row: AnchorNipTransfer, tx: Transaction, result: TransferResult
    ) -> NipSettleOutcome:
        """S1: a row failed because Anchor never showed the transfer, and now it
        does. Anchor holds the money, so the mirror must follow: reopen the row
        and tx and book it through the accepted path (never re-send). The fee and
        any collected duty were refunded at close; they stay refunded (the user
        keeps that credit)."""
        m = self._m
        row_id, tx_id = row.id, tx.id
        if tx.status != TransactionStatus.failed:
            return self._conflict(row, result.status)
        self._db.add(
            TransactionEvent(
                transaction_id=tx.id,
                from_status=tx.status,
                to_status=TransactionStatus.pending,
                reason="anchor_nip_completed_after_close",
                context={},
            )
        )
        tx.status = TransactionStatus.pending  # the state machine has no reopen
        row.status = NipStatus.sending
        row.failure_reason = None
        row.settled_at = None
        self._db.commit()
        log.error("anchor_nip_completed_after_close row=%s transfer=%s", row_id, result.id)
        try:
            done = self._commit_accepted(row_id, tx_id, result)
        except (BookRaceLost, IntegrityError):
            self._db.rollback()
            return NipSettleOutcome.noop
        except InsufficientBalance:
            # The mirror cannot follow yet: keep the id so the sweep retries,
            # and lock spending so the user cannot widen the gap.
            log.error("anchor_mirror_debit_short transfer=%s row=%s", result.id, row_id)
            self._mark_accepted_unbooked(row_id, result)
            w = self._db.query(Wallet).filter(Wallet.user_id == tx.user_id).with_for_update().first()
            if w is not None:
                if not (w.spend_locked and w.spend_locked_reason == SpendLockReason.migrating):
                    # a balance move to Anchor in flight keeps its own reason
                    w.spend_locked_reason = SpendLockReason.over_cap
                w.spend_locked = True
                self._db.commit()
            return NipSettleOutcome.unbooked
        if not done:
            return NipSettleOutcome.noop
        if result.status == "COMPLETED":
            return self.settle_nip(row_id, result)
        return NipSettleOutcome.pending

    @staticmethod
    def _walk_refunded(m: AnchorMoneyService, tx: Transaction, reason: str) -> None:
        """processing/success -> (failed) -> refund_pending -> refunded."""
        if tx.status in (TransactionStatus.pending, TransactionStatus.processing):
            m._tx.transition(tx, to_status=TransactionStatus.failed, reason=reason, commit=False)
        if tx.status in (TransactionStatus.failed, TransactionStatus.success):
            m._tx.transition(
                tx, to_status=TransactionStatus.refund_pending, reason=reason, commit=False
            )
        if tx.status == TransactionStatus.refund_pending:
            m._tx.transition(tx, to_status=TransactionStatus.refunded, reason=reason, commit=False)

    def _finish_success(
        self, row: AnchorNipTransfer, tx: Transaction, result: TransferResult
    ) -> NipSettleOutcome:
        m = self._m
        tx_id = tx.id
        m._tx.transition(tx, to_status=TransactionStatus.success, reason="anchor_nip_completed", commit=False)
        for extra_id in (row.levy_transaction_id, row.fee_transaction_id):
            extra = self._db.get(Transaction, extra_id) if extra_id else None
            if extra is not None and extra.status in (
                TransactionStatus.pending,
                TransactionStatus.processing,
            ):
                m._tx.transition(
                    extra, to_status=TransactionStatus.success, reason="anchor_nip_completed",
                    commit=False,
                )
        row.status = NipStatus.successful
        row.session_id = result.session_id or row.session_id
        row.failure_reason = None
        row.settled_at = m._now()
        row.next_check_at = None
        self._db.commit()
        self.notify_bank_transfer(tx_id, "successful")
        return NipSettleOutcome.successful

    def _finish_refund(
        self, row: AnchorNipTransfer, tx: Transaction, result: TransferResult
    ) -> NipSettleOutcome:
        """FAILED after pending, or REVERSED (after pending or success): the
        money Anchor returned is credited to the mirror (amount, then the duty
        reservation), the fee is refunded, the txs walk to refunded. The
        credits are over-cap safe (LOCK) and keyed, so a repeat is a no-op."""
        m = self._m
        new = NipStatus.failed if result.status == "FAILED" else NipStatus.reversed
        reason = f"anchor_nip_{new.value}"
        row_id, tx_id, user_id = row.id, tx.id, tx.user_id
        key_a = f"anchor_nip:{row_id}:refund"
        key_l = f"anchor_nip:{row_id}:levy_refund"
        if m._key_applied(key_a) or (row.levy_kobo > 0 and m._key_applied(key_l)):
            log.error("anchor_nip_refund_key_applied row=%s", row_id)
            self._db.rollback()
            return NipSettleOutcome.noop
        before = row.status
        m._wallet.ensure_wallet(user_id)
        m._wallet.credit(
            user_id=user_id,
            amount=Decimal(row.amount_kobo) / 100,
            over_cap=OverCapPolicy.LOCK,
            idempotency_key=key_a,
            commit=False,
        )
        levy_tx = self._db.get(Transaction, row.levy_transaction_id) if row.levy_transaction_id else None
        collected = self._duty_collected(row)
        if row.levy_kobo > 0 and not collected:
            m._wallet.credit(
                user_id=user_id,
                amount=Decimal(row.levy_kobo) / 100,
                over_cap=OverCapPolicy.LOCK,
                idempotency_key=key_l,
                commit=False,
            )
        # Unreachable today (row lock + the key pre-check above); a key collision
        # would roll the session back and this check could not see it.
        if row.status != before:
            self._db.rollback()
            return NipSettleOutcome.noop
        self._walk_refunded(m, tx, reason)
        if levy_tx is not None:
            self._walk_refunded(m, levy_tx, reason)
        self.refund_fee(row.fee_transaction_id, user_id, reason)
        if collected:
            self.refund_fee(row.levy_transaction_id, user_id, reason)
        row.status = new
        row.session_id = result.session_id or row.session_id
        row.failure_reason = str(result.failure_reason or result.status).strip()[:60]
        row.settled_at = m._now()
        row.next_check_at = None
        refund = Decimal(row.amount_kobo) / 100 + Decimal(row.levy_kobo) / 100
        refund += self._fee_amount(row)
        self._db.commit()
        self.notify_bank_transfer(tx_id, new.value, refund)
        return NipSettleOutcome.failed if new is NipStatus.failed else NipSettleOutcome.reversed

    # ── notifications (L23) ─────────────────────────────────────────────────

    def notify_bank_transfer(
        self, tx_id: UUID, state: str, refund: Decimal | None = None
    ) -> bool:
        """Push and email for ``successful`` / ``failed`` / ``reversed``, after
        the settle commit. ``meta.notified_<state>`` is claimed in its own small
        commit and only the call that set it dispatches. Never raises, never
        includes the account number or the narration."""
        try:
            tx = self._lock_tx(tx_id)
            if tx is None:
                self._db.rollback()
                return False
            marker = f"notified_{state}"
            if (tx.meta or {}).get(marker):
                self._db.rollback()
                return False
            tx.meta = {**(tx.meta or {}), marker: True}
            self._db.commit()
            from app.services.notification_service import (  # noqa: PLC0415
                NotificationEvent,
                _dispatch_safely,
                build_bank_transfer_context,
            )

            self._db.expire_all()
            tx = self._db.get(Transaction, tx_id)
            meta = dict(tx.meta or {})
            amount = Decimal(tx.amount)
            if state == "successful":
                refund = None  # ``refund`` is what actually came back, from the caller
            event = {
                "successful": NotificationEvent.bank_transfer_successful,
                "failed": NotificationEvent.bank_transfer_failed,
                "reversed": NotificationEvent.bank_transfer_reversed,
            }[state]
            user = self._db.get(User, tx.user_id)
            _dispatch_safely(
                tx.user_id,
                user.email if user is not None else None,
                event,
                build_bank_transfer_context(
                    amount=amount,
                    reference=tx.reference,
                    account_name=meta.get("account_name") or "the account",
                    bank_name=meta.get("bank_name") or "your bank",
                    refund=refund,
                ),
            )
            return True
        except Exception as exc:  # noqa: BLE001
            self._db.rollback()
            log.warning("anchor_nip notify failed err=%s", type(exc).__name__)
            return False

    # ── sweep (L18, R6-p6) ──────────────────────────────────────────────────

    async def sweep_row(self, row_id: UUID) -> NipSettleOutcome | None:
        """One due NIP row. ``sending``: look up by reference only, never
        create; absent after the grace means failed and the fee refunded.
        ``pending``: ``verify_transfer`` then ``settle_nip``; still pending
        reschedules on the backoff, flags slow at 30 minutes and alerts once at
        1 hour. A pending row is never failed on time alone."""
        m = self._m
        row = self._db.get(AnchorNipTransfer, row_id)
        if row is None or row.status not in (NipStatus.sending, NipStatus.pending):
            return None
        status, anchor_id, tx_id = row.status, row.anchor_transfer_id, row.transaction_id
        fee_back = self._charges_back(row)
        reference = f"{row.base_reference}-a{row.last_attempt or 1}"
        created = _aware(row.created_at)
        self._db.rollback()  # no DB transaction open across the Anchor call
        if status is NipStatus.sending and created and m._now() - created < PURCHASE_GRACE:
            return None
        try:
            if status is NipStatus.pending and anchor_id:
                result = await m._client.verify_transfer(anchor_id)
            else:
                result = await m._client.get_transfer_by_reference(reference)
        except AnchorError as exc:
            log.warning("anchor_nip_sweep_lookup_failed row=%s err=%s", row_id, type(exc).__name__)
            return None
        if result is None:
            if status is NipStatus.sending and not anchor_id:
                return self._absent_lookup(row_id, tx_id, fee_back)
            log.error("anchor_nip_missing_at_anchor row=%s", row_id)
            self._after_pending_check(row_id)
            return None
        outcome = self.settle_nip(row_id, result)
        if outcome is NipSettleOutcome.pending:
            self._after_pending_check(row_id)
        return outcome

    def _absent_lookup(self, row_id: UUID, tx_id: UUID, fee_back: Decimal) -> NipSettleOutcome:
        """S1 (R7-p6): one absent lookup of a ``sending`` row. A single "not
        found" proves nothing (Anchor's read can lag the write), so the row
        fails only after NIP_ABSENT_LOOKUPS absent lookups and NIP_ABSENT_AFTER
        of age. It is revisited for 24 hours afterwards (``revisit_absent``)."""
        m = self._m
        row = self._lock_row(row_id)
        if row is None or row.status is not NipStatus.sending or row.anchor_transfer_id:
            self._db.rollback()
            return NipSettleOutcome.noop
        row.checks = (row.checks or 0) + 1
        created = _aware(row.created_at) or m._now()
        due = row.checks >= NIP_ABSENT_LOOKUPS and m._now() - created >= NIP_ABSENT_AFTER
        self._db.commit()
        if not due:
            return NipSettleOutcome.noop
        if self._fail_nip(row_id, tx_id, NIP_ABSENT_REASON, "anchor_nip_absent"):
            self.notify_bank_transfer(tx_id, "failed", fee_back)
            return NipSettleOutcome.failed
        return NipSettleOutcome.noop

    async def revisit_absent(self, row_id: UUID) -> NipSettleOutcome | None:
        """S1: a row that failed as absent is looked up by reference only (never
        created) for 24 hours, at most every 10 minutes. Found PENDING or
        COMPLETED -> ``settle_nip`` reopens and books it (ERROR
        ``anchor_nip_completed_after_close``). Never re-sends."""
        m = self._m
        row = self._lock_row(row_id)
        if (
            row is None
            or row.status is not NipStatus.failed
            or row.failure_reason != NIP_ABSENT_REASON
            or row.anchor_transfer_id
        ):
            self._db.rollback()
            return None
        created = _aware(row.created_at) or m._now()
        if m._now() - created > NIP_REVISIT_WINDOW:
            row.next_check_at = None
            self._db.commit()
            return None
        reference = f"{row.base_reference}-a{row.last_attempt or 1}"
        row.next_check_at = m._now() + timedelta(minutes=10)
        self._db.commit()
        try:
            result = await m._client.get_transfer_by_reference(reference)
        except AnchorError as exc:
            log.warning("anchor_nip_revisit_failed row=%s err=%s", row_id, type(exc).__name__)
            return None
        if result is None or result.status not in ("PENDING", "COMPLETED"):
            return None
        return self.settle_nip(row_id, result)

    def _after_pending_check(self, row_id: UUID) -> None:
        m = self._m
        row = self._lock_row(row_id)
        if row is None or row.status is not NipStatus.pending:
            self._db.rollback()
            return
        now = m._now()
        row.checks = (row.checks or 0) + 1
        delay = (
            _PENDING_BACKOFF[row.checks - 1]
            if row.checks <= len(_PENDING_BACKOFF)
            else _PENDING_BACKOFF_LAST
        )
        created = _aware(row.created_at) or now
        age = now - created
        tx = self._lock_tx(row.transaction_id)
        slow = bool((tx.meta or {}).get("slow")) if tx is not None else True
        if age >= NIP_SLOW_AFTER and not slow and tx is not None:
            tx.meta = {**(tx.meta or {}), "slow": True}
            slow = True
        if age >= NIP_STUCK_AFTER and row.stuck_alerted_at is None:
            row.stuck_alerted_at = now
            log.error("anchor_nip_stuck row=%s", row.id)  # once; never auto-failed
        # Never sleep past a milestone that has not fired yet (slow at 30 min,
        # stuck at 1 h), so the flag and the alert are on time.
        nxt = now + delay
        if not slow:
            nxt = min(nxt, created + NIP_SLOW_AFTER)
        if row.stuck_alerted_at is None:
            nxt = min(nxt, created + NIP_STUCK_AFTER)
        row.next_check_at = nxt
        self._db.commit()

    def _has_debit(self, tx_id: UUID) -> bool:
        return (
            self._db.query(AnchorBookTransfer.id)
            .filter(
                AnchorBookTransfer.transaction_id == tx_id,
                AnchorBookTransfer.direction == BookDirection.debit,
            )
            .first()
            is not None
        )

    async def sweep_orphans(self) -> int:
        """R6-p6: a ``bank_transfer`` tx still ``pending`` after 10 minutes with
        NO NIP row (a crash between a charge commit and the row commit) is
        failed, and the fee and collected duty are refunded when taken. Frees the free slot
        and the daily limit. Returns how many were failed."""
        m = self._m
        cutoff = m._now() - NIP_ORPHAN_AFTER
        ids = [
            r[0]
            for r in self._db.query(Transaction.id)
            .filter(
                Transaction.type == TransactionType.bank_transfer,
                Transaction.status == TransactionStatus.pending,
                Transaction.created_at < cutoff,
                ~Transaction.id.in_(select(AnchorNipTransfer.transaction_id)),
            )
            .limit(100)
            .all()
        ]
        self._db.rollback()
        failed = 0
        for tx_id in ids:
            tx = self._lock_tx(tx_id)
            has_row = (
                self._db.query(AnchorNipTransfer.id)
                .filter(AnchorNipTransfer.transaction_id == tx_id)
                .first()
            )
            if tx is None or tx.status != TransactionStatus.pending or has_row:
                self._db.rollback()
                continue
            charges = []
            for key in ("fee_reference", "levy_reference"):
                ref = (tx.meta or {}).get(key)
                if ref:
                    charge = self._db.execute(
                        select(Transaction)
                        .where(Transaction.reference == ref, Transaction.user_id == tx.user_id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    ).scalar_one_or_none()
                    if charge is not None:
                        charges.append(charge)
            unresolved = [c for c in charges if c.status == TransactionStatus.pending]
            if any(self._has_debit(c.id) for c in unresolved):
                # A charge's debit is still unresolved (its book row is open): a
                # late debit would go unrefunded. Wait for it to settle.
                self._db.rollback()
                continue
            for c in unresolved:
                # No book row, so nothing was ever sent for it.
                m._tx.transition(
                    c, to_status=TransactionStatus.failed, reason="anchor_nip_orphan", commit=False
                )
            tx.meta = {**(tx.meta or {}), "failure_code": "anchor_nip_orphan"}
            m._tx.transition(
                tx, to_status=TransactionStatus.failed, reason="anchor_nip_orphan", commit=False
            )
            for c in charges:
                if c.status in (TransactionStatus.processing, TransactionStatus.success):
                    self.refund_fee(c.id, tx.user_id, "anchor_nip_orphan")
            self._db.commit()
            log.error("anchor_nip_orphan_failed tx=%s", tx.reference)
            failed += 1
        return failed

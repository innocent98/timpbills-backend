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
5. the NIP outbox row (``sending``), then ``send_nip_transfer_safely``
   (lookup before create, one attempt, never re-created).
6. outcome. ``PENDING`` (or ``COMPLETED``): ONE commit with the mirror debit of
   the amount, the stamp duty reservation (a ``levy`` tx, mirror only, Anchor
   takes the duty itself), tx ``processing``, row ``pending``; then the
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
    BookPurpose,
    NipStatus,
    TransactionStatus,
    TransactionType,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_counterparty import AnchorCounterparty
from app.db.models.anchor_nip_transfer import AnchorNipTransfer
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.anchor.errors import AnchorError, AnchorSendUnknown, AnchorUnavailable
from app.integrations.anchor.safe_send import send_nip_transfer_safely
from app.integrations.anchor.schemas import TransferResult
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
    DebitOutcome,
    _kobo,
    _LockBusy,
    _LockUnavailable,
)
from app.services.bank_out_gate import guard_bank_out
from app.services.bank_transfer_fee_service import BankTransferFeeService, Quote
from app.services.bank_transfer_lookup_service import PROVIDUS_CODE, BeneficiaryRef
from app.services.narration import clean_narration
from app.services.outbound_limit_service import MIN_TRANSFER, OutboundLimitService
from app.services.p2p_errors import (
    AccountNotReady,
    BankAccountNotFound,
    BankUnavailable,
    BeneficiaryExpired,
    FeeChanged,
    RecipientNotFound,
    http_error,
    p2p_failed_error,
)
from app.services.p2p_recipient_service import P2PRecipientService
from app.services.wallet_service import (
    InsufficientBalance,
    WalletKeyAlreadyApplied,
    WalletSpendLocked,
)

if TYPE_CHECKING:
    from app.services.anchor_money_service import AnchorMoneyService

__all__ = [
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
        guard_bank_out(self._db)
        note = clean_narration(narration)
        amount = Decimal(amount)
        if amount != amount.quantize(Decimal("0.01")):
            raise ValueError("amount must be a whole number of kobo")
        expected_fee = Decimal(expected_fee)
        sender = self._db.get(User, user_id)
        if sender is None:
            raise AccountNotReady()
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
        """Defence in depth for review focus 5: a Providus number that is (or
        has since become) a Timpbills account never goes over NIP."""
        if beneficiary.bank_code != PROVIDUS_CODE:
            return
        own = sender.anchor_account
        if own is not None and own.account_number == beneficiary.account_number:
            raise SelfTransfer()
        try:
            lookup.resolve_by_account_number(beneficiary.account_number, sender.id)
        except RecipientNotFound:
            return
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
        quote = BankTransferFeeService(self._db, now=m._now).quote(sender, amount)
        if quote.fee != expected_fee:
            raise FeeChanged(quote.as_preview())
        wallet = self._db.query(Wallet).filter(Wallet.user_id == user_id).first()
        if wallet is None or wallet.balance < quote.total:
            raise InsufficientBalance()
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
            fee_tx = m._tx.create(
                user_id=user_id,
                type=TransactionType.transfer_fee,
                amount=quote.fee,
                meta={"parent_reference": tx_ref, "paid_from": "anchor"},
                commit=False,
                reference_prefix="TMPF",
            )
            fee_tx_id, fee_ref = fee_tx.id, fee_tx.reference
            tx = self._db.get(Transaction, tx_id)
            tx.meta = {**(tx.meta or {}), "fee_reference": fee_ref}
            self._db.commit()
            fee_tx = self._db.get(Transaction, fee_tx_id)
            try:
                paid = await m._debit_locked(fee_tx, purpose=BookPurpose.fee)
            except (PurchaseInFlight, WalletSpendLocked):
                self._fail_tx(tx_id, "anchor_fee_blocked")
                raise
            if paid.outcome is not DebitOutcome.completed:
                # failed: nothing moved. unknown: the sweep refunds the fee if
                # it lands late. Either way no NIP is sent (L5).
                self._fail_tx(tx_id, "anchor_fee_not_paid")
                code = paid.code if paid.outcome is DebitOutcome.failed else CODE_DECLINED
                return BankResult(BankOutcome.failed, tx_ref, code or CODE_DECLINED, quote)

        counterparty = await self._counterparty_for(beneficiary)
        if counterparty is None:
            self._fail_before_nip(tx_id, fee_tx_id, "anchor_counterparty_failed")
            return BankResult(BankOutcome.failed, tx_ref, CODE_UNAVAILABLE, quote)
        counterparty_row_id, anchor_counterparty_id = counterparty

        row = AnchorNipTransfer(
            id=uuid4(),
            user_id=user_id,
            transaction_id=tx_id,
            fee_transaction_id=fee_tx_id,
            counterparty_id=counterparty_row_id,
            amount_kobo=_kobo(amount),
            fee_kobo=_kobo(quote.fee),
            levy_kobo=_kobo(quote.stamp_duty),
            base_reference=f"{tx_ref.lower()}-n",
            last_attempt=1,
            status=NipStatus.sending,
        )
        self._db.add(row)
        self._db.commit()
        row_id, base_ref = row.id, row.base_reference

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
            return BankResult(BankOutcome.failed, tx_ref, CODE_UNAVAILABLE, quote)

        if result.status in ("PENDING", "COMPLETED"):
            return await self._accept(row_id, tx_id, tx_ref, result, quote)

        # FAILED (or REVERSED, never seen at create): nothing moved.
        failure = str(result.failure_reason or result.status).strip()[:60]
        code = bank_failure_code(failure, tx_ref)
        self._fail_nip(row_id, tx_id, failure, "anchor_nip_failed", result)
        return BankResult(BankOutcome.failed, tx_ref, code, quote)

    # ── counterparty (L11) ──────────────────────────────────────────────────

    async def _counterparty_for(self, ben: BeneficiaryRef) -> tuple[UUID, str] | None:
        """(row id, Anchor id) of the cached counterparty, created at Anchor on
        a miss (``verifyName`` is false: the enquiry was done). None when the
        create failed: the caller fails the transfer and refunds the fee."""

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
            return None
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
        """Mirror debit of the amount, the stamp duty reservation, tx
        ``processing``, row ``pending``: one commit under the row lock. False
        when another writer already moved the row."""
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
            m._wallet.debit(user_id=user_id, amount=amount, idempotency_key=key_out, commit=False)
        except InsufficientBalance:
            self._db.rollback()
            raise
        except WalletKeyAlreadyApplied as exc:
            raise BookRaceLost(key_out) from exc
        if payment not in self._db:
            raise BookRaceLost(key_out)
        tx_meta = {**(tx.meta or {}), "paid_from": "anchor"}
        if row.levy_kobo > 0:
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
                    user_id=user_id, amount=duty, idempotency_key=key_levy, commit=False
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
        row = self._db.get(AnchorNipTransfer, row_id)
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
        """Stage the refund of a fee that was debited for a transfer that did
        not go through. The fee tx fails, a refund tx is created (idempotent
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

    def _fail_nip(
        self,
        row_id: UUID,
        tx_id: UUID,
        failure: str,
        tx_reason: str,
        result: TransferResult | None = None,
    ) -> None:
        """A create that moved nothing: row and tx failed, the fee refunded."""
        row = self._db.get(AnchorNipTransfer, row_id)
        tx = self._db.get(Transaction, tx_id)
        fee_tx_id: UUID | None = None
        user_id = tx.user_id if tx is not None else None
        if row is not None:
            row.status = NipStatus.failed
            row.failure_reason = failure[:60]
            row.settled_at = self._m._now()
            row.next_check_at = None
            if result is not None:
                row.anchor_transfer_id = row.anchor_transfer_id or result.id
            fee_tx_id = row.fee_transaction_id
        if tx is not None and tx.status in (
            TransactionStatus.pending,
            TransactionStatus.processing,
        ):
            self._m._tx.transition(
                tx, to_status=TransactionStatus.failed, reason=tx_reason, commit=False
            )
        if user_id is not None:
            self.refund_fee(fee_tx_id, user_id, tx_reason)
        self._db.commit()

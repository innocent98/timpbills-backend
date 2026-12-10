"""Confirm an Anchor inbound transfer with Anchor, then credit the wallet once.

The webhook payload is only a pointer: amount, status, account and sender come
from ``GET /inbound-transfers/{id}`` (``apply``), or, for a bank transfer into
a virtual NUBAN, from ``GET /transactions/{id}`` and ``GET /payments/{id}``
(``apply_transaction`` / ``apply_payment``). Each stages everything on the
session and never commits; the caller commits (and then calls
``dispatch_money_received``).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal
from urllib.parse import urlparse
from uuid import UUID

from sqlalchemy import literal
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.anchor_account import AnchorAccount
from app.db.models.anchor_nip_transfer import AnchorNipTransfer
from app.db.models.payment import Payment, PaymentStatus
from app.db.models.wallet_credit_key import WalletCreditKey
from app.integrations.anchor.schemas import redact_digits
from app.services import transaction_facts_service as facts
from app.services.transaction_service import TransactionService
from app.services.wallet_service import OverCapPolicy, WalletService

Source = Literal["webhook", "replay", "reconcile"]

_NIP_TYPE = "InboundNIPTransfer"
_SANDBOX_TYPE = "SandboxFundingTransfer"
_SANDBOX_HOST = "api.sandbox.getanchor.co"
_NIP_TXN_TYPE = "NIPTransaction"
_SETTLEMENT = "Settlement"
_CREDIT = "Credit"


class InboundOutcome(str, enum.Enum):
    credited = "credited"
    already_applied = "already_applied"
    unknown_account = "unknown_account"
    not_completed = "not_completed"
    not_found = "not_found"
    rejected_type = "rejected_type"
    not_payment_settlement = "not_payment_settlement"
    amount_mismatch = "amount_mismatch"
    nip_return_ignored = "nip_return_ignored"


# Outcomes the webhook dispatcher marks processed with an "ignored:<outcome>"
# note: retrying cannot change them.
IGNORED_OUTCOMES = frozenset(
    {
        InboundOutcome.unknown_account,
        InboundOutcome.not_found,
        InboundOutcome.not_payment_settlement,
        InboundOutcome.amount_mismatch,
        InboundOutcome.nip_return_ignored,
    }
)


class InboundNotReady(Exception):
    """Raised by callers for not_completed / not_found so the event is retried."""

    def __init__(self, outcome: InboundOutcome) -> None:
        super().__init__(outcome.value)
        self.outcome = outcome


class InboundRaceLost(Exception):
    """A concurrent apply won the credit-key race inside WalletService.credit.

    That branch rolls back the WHOLE session, so nothing we staged survives.
    Callers must retry (the fast path then sees the winner's payment row).
    """


@dataclass(frozen=True)
class InboundResult:
    outcome: InboundOutcome
    tx_reference: str | None = None
    user_id: UUID | None = None
    amount: Decimal | None = None
    new_balance: Decimal | None = None
    sender_name: str | None = None


def _is_sandbox_host() -> bool:
    return urlparse(settings.ANCHOR_BASE_URL).hostname == _SANDBOX_HOST


def _type_allowed(t_type: str) -> bool:
    if t_type == _NIP_TYPE:
        return True
    return t_type == _SANDBOX_TYPE and _is_sandbox_host()


def _mask_account(number: str | None) -> str | None:
    digits = "".join(ch for ch in (number or "") if ch.isdigit())
    return f"****{digits[-4:]}" if len(digits) >= 4 else None


class AnchorInboundService:
    def __init__(self, db: Session, client) -> None:
        self._db = db
        self._client = client

    def _ensure_wallet(self, user_id: UUID) -> None:
        WalletService(db=self._db).ensure_wallet(user_id)

    def _is_nip_return(
        self,
        account_id: str | None,
        ids: list[str | None],
        references: list[str | None],
        sessions: list[str | None] | None = None,
    ) -> bool:
        """R5-p6: a credit that points at one of OUR outbound NIP transfers (by
        Anchor transfer id, NIBSS session id, or a reference that starts with a
        base reference of ours) AND lands on that transfer's own sender deposit
        account is the money Anchor returned for a failed or reversed transfer.
        ``settle_nip`` owns that credit, so it must never also be credited as
        inbound money. A credit to ANY other account is never suppressed: a
        Timpbills user can NIP-pay another Timpbills user's NUBAN (L9 falls
        through to NIP for a non-active account), and that recipient's credit
        carries the same session id and must still be credited. NOTE: the shape
        of a return is UNVERIFIED (the sandbox cannot produce one), so this
        matches on every id and reference we can see."""
        if not account_id:
            return False  # cannot tie it to a sender; the payment-level check runs with its account
        own = (
            self._db.query(AnchorNipTransfer.id)
            .join(AnchorAccount, AnchorAccount.user_id == AnchorNipTransfer.user_id)
            .filter(AnchorAccount.deposit_account_id == account_id)
        )
        found = [i for i in ids if i]
        if found and own.filter(AnchorNipTransfer.anchor_transfer_id.in_(found)).first():
            return True
        sess = [x for x in (sessions or []) if x]
        if sess and own.filter(AnchorNipTransfer.session_id.in_(sess)).first():
            return True
        for ref in references:
            if ref and own.filter(
                literal(ref.lower()).like(AnchorNipTransfer.base_reference + "%")
            ).first():
                return True
        return False

    async def apply(self, inbound_id: str, *, source: Source) -> InboundResult:
        t = await self._client.get_inbound_transfer(inbound_id)
        if t is None:
            return InboundResult(InboundOutcome.not_found)
        if self._is_nip_return(t.account_id, [t.id], [t.reference], [t.session_id]):
            log.info("anchor_nip_return_ignored inbound=%s", t.id)
            return InboundResult(InboundOutcome.nip_return_ignored)
        if not _type_allowed(t.type) or t.amount_kobo <= 0:
            log.warning(
                "anchor inbound: rejected id=%s type=%r amount_ok=%s",
                t.id,
                t.type,
                t.amount_kobo > 0,
            )
            return InboundResult(InboundOutcome.rejected_type)
        if t.status != "COMPLETED":
            return InboundResult(InboundOutcome.not_completed)

        acct = (
            self._db.query(AnchorAccount)
            .filter(AnchorAccount.deposit_account_id == t.account_id)
            .first()
        )
        if acct is None:
            log.error("anchor_inbound_unmapped id=%s account=%s", t.id, t.account_id)
            return InboundResult(InboundOutcome.unknown_account)

        # Fast path: already applied (payment row or credit key present).
        # Checked before staging anything because a credit-key collision inside
        # WalletService.credit rolls back the whole session.
        ref = f"anchor:{t.id}"
        key = f"anchor_in:{t.id}"
        if (
            self._db.query(Payment.id).filter(Payment.provider_reference == ref).first()
            or self._db.query(WalletCreditKey.id).filter(WalletCreditKey.key == key).first()
        ):
            return InboundResult(InboundOutcome.already_applied)

        self._ensure_wallet(acct.user_id)
        return self._credit(
            user_id=acct.user_id,
            amount=Decimal(t.amount_kobo) / 100,
            ref=ref,
            key=key,
            meta={
                "funding_channel": "anchor_nip",
                "sender_name": t.source_account_name,
                "sender_bank": t.source_bank_name,
                "sender_account_masked": _mask_account(t.source_account_number),
                "session_id": t.session_id,
                "narration": redact_digits(t.description or ""),
                "anchor_inbound_id": t.id,
                "credit_source": source,
            },
            source=source,
            context={"anchor_inbound_id": t.id},
            race_id=t.id,
            # AML Task 6a: the full number is keyed (hashed), never stored.
            counterparty=facts.bank_counterparty(
                t.source_account_number, name=t.source_account_name
            ),
        )

    def _credit(
        self,
        *,
        user_id: UUID,
        amount: Decimal,
        ref: str,
        key: str,
        meta: dict,
        source: Source,
        context: dict,
        race_id: str,
        counterparty: facts.Counterparty | None = None,
    ) -> InboundResult:
        """Stage the funding transaction, payment row and wallet credit (never
        commits). ``ref`` and ``key`` are the two unique idempotency keys; the
        wallet must already exist (flush-only ``_ensure_wallet``)."""
        tx_svc = TransactionService(db=self._db)
        try:
            with self._db.begin_nested():
                tx = tx_svc.create(
                    user_id=user_id,
                    type=TransactionType.wallet_funding,
                    amount=amount,
                    meta=meta,
                    commit=False,
                    counterparty=counterparty,
                )
                self._db.add(
                    Payment(
                        transaction_id=tx.id,
                        provider="anchor",
                        provider_reference=ref,
                        status=PaymentStatus.success,
                        method="bank_transfer",
                        bank_name=meta.get("sender_bank"),
                    )
                )
                self._db.flush()
        except IntegrityError:
            # Savepoint already rolled back. Only a payment row for THIS
            # transfer proves it was applied; any other integrity error
            # (reference collision, FK, not-null) must surface, not be swallowed.
            if self._db.query(Payment.id).filter(Payment.provider_reference == ref).first():
                return InboundResult(InboundOutcome.already_applied)
            raise

        new_balance = WalletService(db=self._db).credit(
            user_id=user_id,
            amount=amount,
            over_cap=OverCapPolicy.LOCK,
            idempotency_key=key,
            commit=False,
        )
        if tx not in self._db:
            # credit()'s key-collision branch rolled the whole session back.
            raise InboundRaceLost(race_id)
        tx_svc.transition(
            tx,
            to_status=TransactionStatus.success,
            reason=f"anchor.inbound.{source}",
            context=context,
            commit=False,
        )
        return InboundResult(
            InboundOutcome.credited,
            tx_reference=tx.reference,
            user_id=user_id,
            amount=amount,
            new_balance=new_balance,
            sender_name=meta.get("sender_name"),
        )

    # ── bank transfer into a virtual NUBAN: transaction -> payment ───────
    async def apply_transaction(self, transaction_id: str, *, source: Source) -> InboundResult:
        """``transaction.created`` pointer: only a NIP settlement credit with a
        payment relationship can move money; anything else is ignored."""
        txn = await self._client.get_transaction(transaction_id)
        if txn is None:
            log.warning("anchor_payment_not_found transaction=%s", transaction_id)
            return InboundResult(InboundOutcome.not_found)
        if self._is_nip_return(
            txn.account_id, [txn.id, txn.transfer_id], [txn.reference], [txn.session_id]
        ):
            log.info("anchor_nip_return_ignored transaction=%s", txn.id)
            return InboundResult(InboundOutcome.nip_return_ignored)
        if not (
            txn.type == _NIP_TXN_TYPE
            and txn.transaction_type == _SETTLEMENT
            and txn.direction == _CREDIT
            and txn.payment_id
        ):
            log.info(
                "anchor_payment_ignored transaction=%s type=%r transaction_type=%r direction=%r",
                txn.id,
                txn.type,
                txn.transaction_type,
                txn.direction,
            )
            return InboundResult(InboundOutcome.not_payment_settlement)
        return await self.apply_payment(
            txn.payment_id, source=source, expected_account_id=txn.account_id
        )

    async def apply_payment(
        self, payment_id: str, *, source: Source, expected_account_id: str | None = None
    ) -> InboundResult:
        p = await self._client.get_payment(payment_id)
        if p is None:
            log.warning("anchor_payment_not_found payment=%s", payment_id)
            return InboundResult(InboundOutcome.not_found)
        if self._is_nip_return(p.account_id, [p.id], [p.reference], [p.session_id]):
            log.info("anchor_nip_return_ignored payment=%s", p.id)
            return InboundResult(InboundOutcome.nip_return_ignored)

        acct = (
            self._db.query(AnchorAccount)
            .filter(AnchorAccount.deposit_account_id == p.account_id)
            .first()
        )
        if acct is None:
            # Not ours (e.g. sandbox probe accounts): ignore, never retry.
            log.warning("anchor_payment_unknown_account payment=%s account=%s", p.id, p.account_id)
            return InboundResult(InboundOutcome.unknown_account)

        # Fast path before staging anything: a credit-key collision inside
        # WalletService.credit rolls back the whole session.
        ref = f"anchor_py:{p.id}"
        if (
            self._db.query(Payment.id).filter(Payment.provider_reference == ref).first()
            or self._db.query(WalletCreditKey.id).filter(WalletCreditKey.key == ref).first()
        ):
            return InboundResult(InboundOutcome.already_applied)

        if expected_account_id is not None and expected_account_id != p.account_id:
            log.error(
                "anchor_payment_account_mismatch payment=%s transaction_account=%s "
                "payment_account=%s",
                p.id,
                expected_account_id,
                p.account_id,
            )
            return InboundResult(InboundOutcome.amount_mismatch)
        if p.currency not in (None, "NGN"):
            log.error(
                "anchor_payment_currency_unsupported payment=%s currency=%s", p.id, p.currency
            )
            return InboundResult(InboundOutcome.amount_mismatch)

        # Settles about 30 s after creation: not ready until every settlement
        # is listed and COMPLETED.
        if (
            not p.settlement_ids
            or len(p.settlements) != len(p.settlement_ids)
            or any(s.status != "COMPLETED" for s in p.settlements)
        ):
            return InboundResult(InboundOutcome.not_completed)

        settled = sum(s.settled_amount_kobo for s in p.settlements)
        if settled <= 0 or settled != p.amount_kobo - p.fee_kobo:
            log.error(
                "anchor_payment_amount_mismatch payment=%s amount_kobo=%s fee_kobo=%s "
                "settled_kobo=%s",
                p.id,
                p.amount_kobo,
                p.fee_kobo,
                settled,
            )
            return InboundResult(InboundOutcome.amount_mismatch)

        self._ensure_wallet(acct.user_id)
        return self._credit(
            user_id=acct.user_id,
            amount=Decimal(settled) / 100,
            ref=ref,
            key=ref,
            meta={
                "funding_channel": "anchor_nip",
                "sender_name": p.counter_party_name,
                "sender_bank": p.counter_party_bank,
                "sender_account_masked": _mask_account(p.counter_party_account),
                "session_id": None,
                "narration": redact_digits(p.narration or ""),
                "anchor_payment_id": p.id,
                "payment_reference": p.reference,
                "credit_source": source,
            },
            source=source,
            context={"anchor_payment_id": p.id},
            race_id=p.id,
            counterparty=facts.bank_counterparty(
                p.counter_party_account, name=p.counter_party_name
            ),
        )


def dispatch_money_received(result: InboundResult) -> None:
    """Best-effort notification, called by the caller AFTER its commit."""
    if result.outcome is not InboundOutcome.credited:
        return
    try:
        from app.db.models.user import User  # noqa: PLC0415
        from app.db.session import SessionLocal  # noqa: PLC0415
        from app.services.notification_service import (  # noqa: PLC0415
            NotificationEvent,
            build_money_received_context,
        )
        from app.workers.tasks.notification_tasks import dispatch_delay  # noqa: PLC0415

        with SessionLocal() as s:
            user = s.query(User).filter(User.id == result.user_id).first()
            email = user.email if user is not None else None
        dispatch_delay(
            user_id=str(result.user_id),
            user_email=email,
            event=NotificationEvent.anchor_money_received,
            context=build_money_received_context(
                amount=result.amount,
                balance=result.new_balance,
                reference=result.tx_reference,
                sender_name=result.sender_name,
            ),
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("anchor inbound: notify failed user=%s err=%s", result.user_id, exc)

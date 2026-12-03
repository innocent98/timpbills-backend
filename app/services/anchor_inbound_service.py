"""Confirm an Anchor inbound transfer with Anchor, then credit the wallet once.

The webhook payload is only a pointer: amount, status, account and sender come
from ``GET /inbound-transfers/{id}``. ``apply`` stages everything on the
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

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.anchor_account import AnchorAccount
from app.db.models.payment import Payment, PaymentStatus
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.db.models.wallet_credit_key import WalletCreditKey
from app.integrations.anchor.schemas import redact_digits
from app.services.transaction_service import TransactionService
from app.services.wallet_service import (
    _UNLIMITED_CAP,
    OverCapPolicy,
    WalletService,
    _resolve_cap,
)

Source = Literal["webhook", "replay", "reconcile"]

_NIP_TYPE = "InboundNIPTransfer"
_SANDBOX_TYPE = "SandboxFundingTransfer"
_SANDBOX_HOST = "api.sandbox.getanchor.co"


class InboundOutcome(str, enum.Enum):
    credited = "credited"
    already_applied = "already_applied"
    unknown_account = "unknown_account"
    not_completed = "not_completed"
    not_found = "not_found"
    rejected_type = "rejected_type"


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
        if self._db.query(Wallet.id).filter(Wallet.user_id == user_id).first():
            return
        user = self._db.query(User).filter(User.id == user_id).first()
        cap = _resolve_cap(user.kyc_level) if user else Decimal("50000.00")
        self._db.add(
            Wallet(
                user_id=user_id,
                balance=Decimal("0.00"),
                balance_cap=cap if cap is not None else _UNLIMITED_CAP,
            )
        )
        self._db.flush()

    async def apply(self, inbound_id: str, *, source: Source) -> InboundResult:
        t = await self._client.get_inbound_transfer(inbound_id)
        if t is None:
            return InboundResult(InboundOutcome.not_found)
        if not _type_allowed(t.type) or t.amount_kobo <= 0:
            log.warning(
                "anchor inbound: rejected id={} type={!r} amount_ok={}",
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
            log.warning("anchor inbound: unknown account id={} account={}", t.id, t.account_id)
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

        # Wallets are created lazily and get_or_create COMMITS. Make sure the
        # wallet exists (flush only) so credit() never commits our staged rows.
        self._ensure_wallet(acct.user_id)

        amount = Decimal(t.amount_kobo) / 100
        sender_name = t.source_account_name
        meta = {
            "funding_channel": "anchor_nip",
            "sender_name": sender_name,
            "sender_bank": t.source_bank_name,
            "sender_account_masked": _mask_account(t.source_account_number),
            "session_id": t.session_id,
            "narration": redact_digits(t.description or ""),
            "anchor_inbound_id": t.id,
            "credit_source": source,
        }
        tx_svc = TransactionService(db=self._db)
        try:
            with self._db.begin_nested():
                tx = tx_svc.create(
                    user_id=acct.user_id,
                    type=TransactionType.wallet_funding,
                    amount=amount,
                    meta=meta,
                    commit=False,
                )
                self._db.add(
                    Payment(
                        transaction_id=tx.id,
                        provider="anchor",
                        provider_reference=ref,
                        status=PaymentStatus.success,
                        method="bank_transfer",
                        bank_name=t.source_bank_name,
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
            user_id=acct.user_id,
            amount=amount,
            over_cap=OverCapPolicy.LOCK,
            idempotency_key=key,
            commit=False,
        )
        if tx not in self._db:
            # credit()'s key-collision branch rolled the whole session back.
            raise InboundRaceLost(t.id)
        tx_svc.transition(
            tx,
            to_status=TransactionStatus.success,
            reason=f"anchor.inbound.{source}",
            context={"anchor_inbound_id": t.id},
            commit=False,
        )
        return InboundResult(
            InboundOutcome.credited,
            tx_reference=tx.reference,
            user_id=acct.user_id,
            amount=amount,
            new_balance=new_balance,
            sender_name=sender_name,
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
        log.warning("anchor inbound: notify failed user={} err={}", result.user_id, exc)

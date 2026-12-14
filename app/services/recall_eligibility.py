"""Which transfer a report is about, and whether it can be reversed (AML Task 9).

One set of checks, used by every admin route and again by the reversal
executor. When in doubt the answer is a blocker.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.db.models._enums import (
    BookDirection,
    BookPurpose,
    BookStatus,
    SpendLockReason,
    TransactionStatus,
    TransactionType,
    WalletProvider,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.money_request import MoneyRequest
from app.db.models.transaction import Transaction
from app.db.models.transfer_report import TransferReport
from app.db.models.transfer_reversal import TransferReversal
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.db.models.wallet_hold import WalletHold
from app.services.anchor_book_events import REVISIT_WINDOW
from app.services.app_setting_service import AppSettingService
from app.services.recall_reference import is_return
from app.services.user_access_errors import NO_SIGN_IN_STATES
from app.services.wallet_hold_service import is_active
from app.services.wallet_service import WalletService

FORCED_SETTING = "recall_forced_reversal_enabled"
_COMPLETED = (BookStatus.completed, BookStatus.late_completed)
_UNRESOLVED = (BookStatus.queued, BookStatus.sending)
ZERO = Decimal("0.00")

# Plain admin text for every reason a recall is refused.
BLOCKED_MESSAGES = {
    "external_bank": "This went to another bank. Raise it with the bank or our provider.",
    "no_money_moved": "No money moved for this money request.",
    "not_a_person_transfer": "This is not a transfer between two Timpbills users.",
    "transfer_not_completed": "The transfer has not completed.",
    "already_a_return": "This is itself a returned transfer and cannot be reversed.",
    "forced_disabled": "Forced reversal is switched off.",
    "already_reversed": "This transfer has already been reversed.",
    "reversal_in_progress": "A reversal of this transfer is being sent.",
    "previous_attempt_unconfirmed": (
        "An earlier attempt is not confirmed yet. Wait up to 24 hours before trying again."
    ),
    "sender_unavailable": "The sender's account cannot receive money.",
    "recipient_unavailable": "The recipient's account cannot send money.",
    "recipient_account_frozen": "The recipient's account is frozen at our provider.",
    "recipient_balance_moving": "The recipient's balance is being moved. Try again later.",
    "funds_spent": "The recipient no longer has enough money.",
    "money_in_savings_pockets": "The recipient's money is in savings pockets.",
}


@dataclass(frozen=True)
class Transfer:
    """The SENDER side of the reported transfer. ``blocked`` is set when it is
    not a completed user to user transfer at all."""

    blocked: str | None
    sender_tx: Transaction | None = None
    row: AnchorBookTransfer | None = None

    @property
    def sender_id(self) -> UUID | None:
        return self.sender_tx.user_id if self.sender_tx is not None else None

    @property
    def recipient_id(self) -> UUID | None:
        return self.row.counterparty_user_id if self.row is not None else None


def forced_enabled(db: Session) -> bool:
    return AppSettingService(db=db, ttl_seconds=0).get_bool(FORCED_SETTING, default=False)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def find_transfer(db: Session, report: TransferReport, *, lock: bool = False) -> Transfer:
    """``lock`` takes the sender transaction row ``FOR UPDATE``: every write on
    the same transfer, from any of its reports, then goes one at a time."""
    if report.money_request_id is not None:
        req = db.get(MoneyRequest, report.money_request_id)
        if req is None or req.pay_transaction_id is None:
            return Transfer("no_money_moved")
        sender_tx = db.get(Transaction, req.pay_transaction_id)
    else:
        sender_tx = db.get(Transaction, report.transaction_id)
        if sender_tx is not None and sender_tx.type == TransactionType.bank_transfer:
            return Transfer("external_bank", sender_tx)
        if sender_tx is not None and sender_tx.type == TransactionType.p2p_received:
            received = sender_tx
            ref = (received.meta or {}).get("counterparty_reference")
            sender_tx = (
                db.query(Transaction).filter(Transaction.reference == ref).first() if ref else None
            )
    if sender_tx is None or sender_tx.type != TransactionType.p2p_sent:
        return Transfer("not_a_person_transfer")
    if lock:
        sender_tx = (
            db.query(Transaction)
            .filter(Transaction.id == sender_tx.id)
            .with_for_update()
            .populate_existing()
            .one()
        )
    if is_return(sender_tx.reference):
        return Transfer("already_a_return", sender_tx)
    row = (
        db.query(AnchorBookTransfer)
        .filter(
            AnchorBookTransfer.transaction_id == sender_tx.id,
            AnchorBookTransfer.direction == BookDirection.transfer,
            AnchorBookTransfer.purpose == BookPurpose.p2p,
        )
        .populate_existing()
        .first()
    )
    if row is None:
        return Transfer("not_a_person_transfer", sender_tx)
    if row.status not in _COMPLETED or sender_tx.status != TransactionStatus.success:
        return Transfer("transfer_not_completed", sender_tx)
    if row.counterparty_user_id is None or row.recipient_transaction_id is None:
        return Transfer("not_a_person_transfer", sender_tx)
    return Transfer(None, sender_tx, row)


# ── earlier attempts ────────────────────────────────────────────────────────


def attempts(
    db: Session, original_tx_id: UUID
) -> list[tuple[TransferReversal, AnchorBookTransfer]]:
    """Every reversal attempt of a transfer with its outbox row, newest first."""
    return (
        db.query(TransferReversal, AnchorBookTransfer)
        .join(
            AnchorBookTransfer,
            (AnchorBookTransfer.transaction_id == TransferReversal.reversal_transaction_id)
            & (AnchorBookTransfer.direction == BookDirection.transfer),
        )
        .filter(TransferReversal.original_transaction_id == original_tx_id)
        .order_by(TransferReversal.created_at.desc(), TransferReversal.id)
        .populate_existing()
        .all()
    )


def certainly_not_sent(attempt: TransferReversal, row: AnchorBookTransfer, now: datetime) -> bool:
    """A failed attempt may be replaced only when no money can still move: Anchor
    answered for it, we never sent it, or the late completion window is over."""
    return row.status == BookStatus.failed and (
        row.anchor_transfer_id is not None
        or row.failure_reason == "not_sent"
        or now - _aware(attempt.created_at) >= REVISIT_WINDOW
    )


def attempt_blocker(db: Session, original_tx_id: UUID, now: datetime) -> str | None:
    found = attempts(db, original_tx_id)
    if any(row.status in _COMPLETED for _attempt, row in found):
        return "already_reversed"
    live = [(a, row) for a, row in found if a.dead_at is None]
    if any(row.status in _UNRESOLVED for _attempt, row in live):
        return "reversal_in_progress"
    if any(not certainly_not_sent(a, row, now) for a, row in live):
        return "previous_attempt_unconfirmed"
    return None


# ── the two people ──────────────────────────────────────────────────────────


def _account(db: Session, user_id: UUID) -> tuple[User | None, AnchorAccount | None, Wallet | None]:
    return (
        db.get(User, user_id),
        db.query(AnchorAccount).filter(AnchorAccount.user_id == user_id).first(),
        db.query(Wallet).filter(Wallet.user_id == user_id).first(),
    )


def _gone(user: User | None) -> bool:
    return user is None or user.deleted_at is not None or user.anonymized_at is not None


def sender_blocker(db: Session, user_id: UUID) -> str | None:
    """The original sender gets the money back, so their account must take it."""
    user, account, wallet = _account(db, user_id)
    if (
        _gone(user)
        or not user.is_active
        or user.access_state in NO_SIGN_IN_STATES
        or account is None
        or not account.deposit_account_id
        or account.status != AnchorAccountStatus.active
        or account.compliance_frozen_at is not None
        or wallet is None
        or wallet.provider != WalletProvider.anchor
    ):
        return "sender_unavailable"
    return None


def recipient_blocker(db: Session, user_id: UUID) -> str | None:
    """A restricted or suspended recipient does not block by itself (this is a
    compliance action); a freeze at Anchor does, because the money cannot move."""
    user, account, wallet = _account(db, user_id)
    if (
        _gone(user)
        or account is None
        or not account.deposit_account_id
        or account.status not in (AnchorAccountStatus.active, AnchorAccountStatus.frozen)
        or wallet is None
        or wallet.provider != WalletProvider.anchor
    ):
        return "recipient_unavailable"
    if account.status == AnchorAccountStatus.frozen or account.compliance_frozen_at is not None:
        return "recipient_account_frozen"
    if wallet.spend_locked and wallet.spend_locked_reason == SpendLockReason.migrating:
        return "recipient_balance_moving"
    return None


# ── money ───────────────────────────────────────────────────────────────────


def recall_hold(db: Session, report: TransferReport, now: datetime) -> WalletHold | None:
    """This report's recall hold, while it is still active."""
    if report.hold_id is None:
        return None
    hold = db.query(WalletHold).filter(WalletHold.id == report.hold_id).populate_existing().first()
    return hold if hold is not None and is_active(hold, now) else None


def transfer_holds(db: Session, transfer: Transfer) -> list[WalletHold]:
    """Recall holds placed from ANY report on this transfer, released or not.
    ``transfer`` must not be blocked."""
    paid_requests = select(MoneyRequest.id).where(
        MoneyRequest.pay_transaction_id == transfer.sender_tx.id
    )
    return (
        db.query(WalletHold)
        .join(TransferReport, TransferReport.hold_id == WalletHold.id)
        .filter(
            or_(
                TransferReport.transaction_id.in_(
                    [transfer.sender_tx.id, transfer.row.recipient_transaction_id]
                ),
                TransferReport.money_request_id.in_(paid_requests),
            )
        )
        .populate_existing()
        .all()
    )


def recipient_funds(
    db: Session, money, report: TransferReport, recipient_id: UUID, now: datetime
) -> tuple[Decimal, Decimal]:
    """(what a reversal may take, what sits in pockets). Not from
    ``available_balance``: that clamps at zero and counts this report's own
    hold, which exists to keep the money for exactly this."""
    wallet = db.query(Wallet).filter(Wallet.user_id == recipient_id).populate_existing().first()
    if wallet is None:
        return ZERO, ZERO
    own = recall_hold(db, report, now)
    others = WalletService(db=db).held_total(user_id=recipient_id, now=now) - (
        Decimal(own.amount) if own is not None else ZERO
    )
    pockets = Decimal(wallet.pockets_total or 0)
    free = (
        Decimal(wallet.balance)
        - others
        - pockets
        - Decimal(money.in_flight_outbound_total(recipient_id))
    )
    return free.quantize(ZERO), pockets.quantize(ZERO)


def default_amount(report: TransferReport, transfer: Transfer) -> Decimal | None:
    if report.disputed_amount is not None:
        return Decimal(report.disputed_amount)
    return Decimal(transfer.sender_tx.amount) if transfer.sender_tx is not None else None


def forced_blocker(
    db: Session,
    money,
    report: TransferReport,
    transfer: Transfer,
    amount: Decimal | None,
    now: datetime | None = None,
) -> str | None:
    """Why a forced reversal of ``amount`` cannot go ahead right now, or None."""
    now = now or datetime.now(UTC)
    if transfer.blocked:
        return transfer.blocked
    if not forced_enabled(db):
        return "forced_disabled"
    blocker = (
        attempt_blocker(db, transfer.sender_tx.id, now)
        or sender_blocker(db, transfer.sender_id)
        or recipient_blocker(db, transfer.recipient_id)
    )
    if blocker:
        return blocker
    free, pockets = recipient_funds(db, money, report, transfer.recipient_id, now)
    if free < amount:
        return "money_in_savings_pockets" if free + pockets >= amount else "funds_spent"
    return None

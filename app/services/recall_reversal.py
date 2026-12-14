"""Forced reversal of a user to user transfer (AML Task 9).

This moves a customer's money without their consent, so it runs only through a
two-person approval (``recall.forced_reversal``), under the recipient's money
lock, with every check repeated inside the approval's transaction.

Lock order for staff writes and approval: money lock, report row, original
sender transaction, wallets, audit chain (which ``approve`` takes before the
executor runs, so every row is locked first). The sweep holds the reversal's
outbox row and transaction before it takes the report lock; that cannot cycle
because nothing holding a report lock waits for a live reversal row.

The send itself is the ordinary P2P one (``AnchorMoneyService.deliver_p2p``), so
an unknown outcome, the sweep and webhooks behave as for any transfer. The sweep
only ever looks a transfer up; it never sends one again.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models._enums import (
    BookDirection,
    BookPurpose,
    BookStatus,
    TransactionType,
    TransferReportStatus,
)
from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_user import AdminUser
from app.db.models.anchor_account import AnchorAccount
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.transaction import Transaction
from app.db.models.transfer_report import TransferReport
from app.db.models.transfer_reversal import TransferReversal
from app.db.models.user import User
from app.integrations.anchor.errors import AnchorError, AnchorUnavailable
from app.services import transaction_facts_service as facts
from app.services.admin_approval_service import (
    AdminApprovalError,
    AdminApprovalService,
    ExecContext,
)
from app.services.admin_audit_service import AdminAuditService
from app.services.anchor_money_errors import PaymentsUnavailable
from app.services.anchor_money_service import (
    AnchorMoneyService,
    _LockBusy,
    _LockUnavailable,
    book_reference,
)
from app.services.p2p_recipient_service import display_name
from app.services.recall_eligibility import (
    BLOCKED_MESSAGES,
    Transfer,
    attempts,
    certainly_not_sent,
    find_transfer,
    forced_enabled,
    recipient_blocker,
    recipient_funds,
    recoverable,
    recovery_blocker,
    sender_blocker,
    transfer_holds,
    window_over,
)
from app.services.recall_reference import RETURN_PREFIX
from app.services.transaction_service import TransactionService
from app.services.wallet_hold_service import (
    WalletHoldError,
    WalletHoldService,
    is_active,
    notify_user,
)
from app.services.wallet_service import WalletService

ACTION = "recall.forced_reversal"
NARRATION = "Returned transfer"
RELEASED_BY_REVERSAL = "Released: the transfer was reversed"
_STATE = {
    BookStatus.queued: "sending",
    BookStatus.sending: "sending",
    BookStatus.completed: "completed",
    BookStatus.late_completed: "completed",
    BookStatus.failed: "failed",
}


@dataclass(frozen=True)
class PendingSend:
    """What the route sends once the approval has committed."""

    row_id: UUID
    tx_id: UUID
    tx_ref: str
    base_reference: str
    source_account_id: str
    destination_account_id: str
    amount: Decimal


def _refuse(code: str, message: str, details: dict | None = None, status: int = 409):
    return AdminApprovalError(code, status, message, details)


def not_possible(reason: str) -> AdminApprovalError:
    if reason == "forced_disabled":
        return _refuse("RECALL_FORCED_DISABLED", BLOCKED_MESSAGES[reason])
    return _refuse("RECALL_NOT_POSSIBLE", BLOCKED_MESSAGES[reason], {"reason": reason})


def too_high(cap: Decimal) -> AdminApprovalError:
    return _refuse(
        "RECALL_AMOUNT_TOO_HIGH",
        "The amount is more than can still be recovered.",
        {"recoverable": str(cap)},
    )


def check_recovery(db: Session, transfer: Transfer) -> None:
    blocker = recovery_blocker(db, transfer)
    if blocker:
        raise not_possible(blocker)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def lock_report(db: Session, report_id: UUID) -> TransferReport | None:
    return (
        db.query(TransferReport)
        .filter(TransferReport.id == report_id)
        .with_for_update()
        .populate_existing()
        .first()
    )


def _open_report(db: Session, report_id: str) -> TransferReport:
    try:
        rid = UUID(str(report_id))
    except ValueError:
        raise _refuse("REPORT_NOT_FOUND", "Report not found", status=404) from None
    report = lock_report(db, rid)
    if report is None:
        raise _refuse("REPORT_NOT_FOUND", "Report not found", status=404)
    if report.status is TransferReportStatus.resolved:
        raise _refuse("REPORT_NOT_OPEN", "Only an open report can be reversed.")
    return report


def check_amount(db: Session, report: TransferReport, transfer: Transfer, raw: Any) -> Decimal:
    """Above zero, two decimals, no more than is still recoverable or than the
    disputed sum."""
    try:
        amount = Decimal(str(raw))
    except InvalidOperation:
        amount = Decimal("NaN")
    if not amount.is_finite() or amount <= 0 or amount.as_tuple().exponent < -2:  # type: ignore[operator]
        raise _refuse(
            "RECALL_AMOUNT_INVALID",
            "Enter an amount above zero with at most two decimal places.",
            status=422,
        )
    cap = recoverable(db, transfer)
    if amount > cap:
        raise too_high(cap)
    ceiling = Decimal(transfer.sender_tx.amount)
    if report.disputed_amount is not None:
        ceiling = min(ceiling, Decimal(report.disputed_amount))
    if amount > ceiling:
        raise _refuse(
            "RECALL_AMOUNT_TOO_HIGH",
            "The amount is more than the disputed transfer.",
            {"maximum": str(ceiling.quantize(Decimal("0.01")))},
        )
    return amount.quantize(Decimal("0.01"))


def pending_approval(db: Session, report: TransferReport, now: datetime) -> AdminApproval | None:
    """The reversal request still waiting for a second person, if any."""
    if report.reversal_approval_id is None:
        return None
    approval = db.get(AdminApproval, report.reversal_approval_id)
    if approval is None or approval.status != "pending" or _aware(approval.expires_at) <= now:
        return None
    return approval


# ── the approval action ─────────────────────────────────────────────────────


def validate(db: Session, payload: dict, actor: AdminUser) -> dict:
    if set(payload) != {"report_id", "amount", "original_reference"}:
        raise _refuse(
            "APPROVAL_PAYLOAD_INVALID",
            "Payload must have exactly: amount, original_reference, report_id.",
            status=422,
        )
    report = _open_report(db, payload["report_id"])
    transfer = find_transfer(db, report)
    if transfer.blocked:
        raise not_possible(transfer.blocked)
    if not forced_enabled(db):
        raise not_possible("forced_disabled")
    check_recovery(db, transfer)
    amount = check_amount(db, report, transfer, payload["amount"])
    return {
        "report_id": str(report.id),
        "amount": str(amount),
        "original_reference": transfer.sender_tx.reference,
    }


def on_requested(db: Session, approval: AdminApproval) -> None:
    """Link the request to its report in the request's own commit."""
    report = _open_report(db, approval.payload["report_id"])
    report.reversal_approval_id = approval.id
    report.first_response_at = report.first_response_at or approval.requested_at
    db.flush()


def summarize(payload: dict) -> dict:
    return {
        "report_id": payload["report_id"],
        "amount": payload["amount"],
        "original_reference": payload["original_reference"],
    }


def execute(db: Session, approval: AdminApproval, approver: AdminUser, ctx: ExecContext) -> None:
    """Everything is re-checked here. Only ``AdminApprovalError`` leaves, so the
    request stays pending and nothing is written."""
    now = datetime.now(UTC)
    if not forced_enabled(db):
        raise not_possible("forced_disabled")
    report = _open_report(db, approval.payload["report_id"])
    transfer = find_transfer(db, report, lock=True)
    if transfer.blocked:
        raise not_possible(transfer.blocked)
    original = transfer.sender_tx
    if original.reference != approval.payload["original_reference"]:
        raise _refuse("RECALL_NOT_POSSIBLE", "The reported transfer has changed. Ask again.")
    check_recovery(db, transfer)
    amount = check_amount(db, report, transfer, approval.payload["amount"])
    _clear_earlier_attempts(db, original.id, now)

    sender_id, recipient_id = transfer.sender_id, transfer.recipient_id
    money: AnchorMoneyService | None = ctx.money
    if money is None or ctx.money_lock_user_id != recipient_id:
        raise _refuse(
            "APPROVAL_CONTEXT_MISSING",
            "This request can only be approved from the approvals screen.",
        )
    _lock_parties(db, sender_id, recipient_id)
    blocker = sender_blocker(db, sender_id) or recipient_blocker(db, recipient_id)
    if blocker:
        raise not_possible(blocker)
    sender, recipient = db.get(User, sender_id), db.get(User, recipient_id)
    try:
        money.guard_p2p_enabled(recipient, sender)
    except PaymentsUnavailable:
        raise _refuse(
            "RECALL_UNAVAILABLE", "Transfers are not available right now.", status=503
        ) from None

    wallets = WalletService(db=db)
    wallets.ensure_wallet(sender_id)
    wallets.ensure_wallet(recipient_id)
    wallets.lock_wallets((sender_id, recipient_id))
    free, _pockets = recipient_funds(db, money, report, recipient_id, now)
    if free < amount:
        raise _refuse(
            "RECALL_FUNDS_SPENT",
            "The recipient no longer has enough money.",
            {"available": str(max(free, Decimal("0.00")))},
        )

    name = display_name(sender)
    meta = {
        "recipient_name": name,
        "paid_from": "anchor",
        "narration": NARRATION,
        "recall_report_id": str(report.id),
        "reversal_of": original.reference,
    }
    tx = TransactionService(db=db).create(
        user_id=recipient_id,
        type=TransactionType.p2p_sent,
        amount=amount,
        meta=meta,
        commit=False,
        reference_prefix=RETURN_PREFIX,
        counterparty=facts.user_counterparty(sender_id, name=name),
    )
    row = AnchorBookTransfer(
        id=uuid4(),
        user_id=recipient_id,
        counterparty_user_id=sender_id,
        transaction_id=tx.id,
        direction=BookDirection.transfer,
        purpose=BookPurpose.p2p,
        status=BookStatus.sending,
        amount_kobo=int(amount * 100),
        base_reference=book_reference(tx.reference, BookDirection.transfer),
        last_attempt=1,
    )
    db.add(row)
    db.flush()
    try:
        with db.begin_nested():
            db.add(
                TransferReversal(
                    report_id=report.id,
                    original_transaction_id=original.id,
                    reversal_transaction_id=tx.id,
                    approval_id=approval.id,
                    amount=amount,
                    created_at=now,
                )
            )
            db.flush()
    except IntegrityError:
        raise _refuse("RECALL_ALREADY_REVERSED", BLOCKED_MESSAGES["already_reversed"]) from None
    report.first_response_at = report.first_response_at or now
    AdminAuditService.record(
        db,
        actor=approver,
        action="recall.reversal_started",
        target_type="transfer_report",
        target_id=str(report.id),
        after={
            "original_reference": original.reference,
            "reversal_reference": tx.reference,
            "amount": str(amount),
        },
        reason=approval.reason,
        approval_id=approval.id,
        request=ctx.request,
    )
    ctx.pending_send = PendingSend(
        row_id=row.id,
        tx_id=tx.id,
        tx_ref=tx.reference,
        base_reference=row.base_reference,
        source_account_id=_deposit(db, recipient_id),
        destination_account_id=_deposit(db, sender_id),
        amount=amount,
    )


def _lock_parties(db: Session, *user_ids: UUID) -> None:
    """Both user rows, before any wallet. Account deletion takes the user then
    the wallet, and the rows written here reference both users, so the other
    order deadlocks and a deletion could slip past ``sender_blocker``. ``FOR NO
    KEY UPDATE``: ordinary inserts for these users are not held up."""
    (
        db.query(User)
        .filter(User.id.in_(user_ids))
        .order_by(User.id)
        .with_for_update(key_share=True)
        .populate_existing()
        .all()
    )


def _deposit(db: Session, user_id: UUID) -> str:
    return (
        db.query(AnchorAccount.deposit_account_id).filter(AnchorAccount.user_id == user_id).scalar()
    )


def _clear_earlier_attempts(db: Session, original_tx_id: UUID, now: datetime) -> None:
    """Refuse while an earlier attempt could still move money; retire one that
    certainly cannot, so the unique index admits the new one. Sending rows are
    read, never locked: the sweep owns them."""
    found = attempts(db, original_tx_id)
    if any(row.status in (BookStatus.completed, BookStatus.late_completed) for _a, row in found):
        raise _refuse("RECALL_ALREADY_REVERSED", BLOCKED_MESSAGES["already_reversed"])
    for attempt, row in found:
        if attempt.dead_at is not None:
            continue
        if row.status in (BookStatus.queued, BookStatus.sending):
            raise _refuse("RECALL_REVERSAL_IN_PROGRESS", BLOCKED_MESSAGES["reversal_in_progress"])
        locked = (
            db.query(AnchorBookTransfer)
            .filter(AnchorBookTransfer.id == row.id)
            .with_for_update()
            .populate_existing()
            .one()
        )
        if not certainly_not_sent(attempt, locked, now):
            raise _refuse(
                "RECALL_PREVIOUS_UNCONFIRMED", BLOCKED_MESSAGES["previous_attempt_unconfirmed"]
            )
        attempt.dead_at = now
    db.flush()


# ── approve, then send, under one money lock ────────────────────────────────


async def _confirm_failed_attempts(db: Session, money: AnchorMoneyService, transfer: Transfer):
    """Ask Anchor about a failed attempt before replacing it: our row saying
    failed is not proof that nothing moved."""
    for attempt, row in attempts(db, transfer.sender_tx.id):
        if attempt.dead_at is not None or row.status != BookStatus.failed:
            continue
        try:
            status = await money.book_attempt_status(row.base_reference, row.last_attempt)
        except (AnchorUnavailable, AnchorError):
            raise _refuse("RECALL_UNAVAILABLE", "Try again in a moment.", status=503) from None
        # "No record" is only believed for a row we never sent, or once the
        # late completion window is over: a lookup can miss a live transfer.
        absent_ok = row.failure_reason == "not_sent" or window_over(attempt, datetime.now(UTC))
        if status not in ("FAILED", "REVERSED") and not (status is None and absent_ok):
            raise _refuse(
                "RECALL_PREVIOUS_UNCONFIRMED", BLOCKED_MESSAGES["previous_attempt_unconfirmed"]
            )


async def approve_and_send(
    db: Session,
    money: AnchorMoneyService,
    *,
    approver: AdminUser,
    approval: AdminApproval,
    reason: str | None,
    break_glass: bool,
    request: Any = None,
) -> tuple[AdminApproval, dict]:
    approval_id = approval.id
    report = db.get(TransferReport, UUID(approval.payload["report_id"]))
    transfer = find_transfer(db, report) if report is not None else None
    recipient_id = transfer.recipient_id if transfer and not transfer.blocked else None
    ctx = ExecContext(request=request, money=money, money_lock_user_id=recipient_id)

    def _approve() -> AdminApproval:
        return AdminApprovalService.approve(
            db,
            approver=approver,
            approval_id=approval_id,
            reason=reason,
            break_glass=break_glass,
            ctx=ctx,
        )

    if recipient_id is None:
        # Nothing to lock and nothing can execute: let the ordinary checks answer.
        return _approve(), {}
    try:
        async with money.money_lock(recipient_id):
            if approval.status == "pending":
                await _confirm_failed_attempts(db, money, transfer)
                # Report, transfer and wallet rows first, because approve()
                # takes the audit chain lock before it executes: completion and
                # holds lock rows then the chain, so this must too.
                lock_report(db, report.id)
                find_transfer(db, report, lock=True)
                _lock_parties(db, transfer.sender_id, recipient_id)
                WalletService(db=db).lock_wallets((transfer.sender_id, recipient_id))
            approval = _approve()
            send: PendingSend = ctx.pending_send
            try:
                await money.deliver_p2p(
                    row_id=send.row_id,
                    tx_id=send.tx_id,
                    tx_ref=send.tx_ref,
                    base_reference=send.base_reference,
                    source_account_id=send.source_account_id,
                    destination_account_id=send.destination_account_id,
                    amount=send.amount,
                    note=NARRATION,
                )
            except Exception as exc:  # noqa: BLE001
                # The approval has committed, so the approver must not get a
                # 500. The row stays for the sweep. Type only: a database error
                # message carries its parameters.
                db.rollback()
                log.error(
                    "recall_send_unfinished approval_id=%s reference=%s err=%s",
                    approval_id,
                    send.tx_ref,
                    type(exc).__name__,
                )
    except _LockBusy:
        raise _refuse(
            "PAYMENT_IN_PROGRESS",
            "A payment by this user is in progress. Try again in a moment.",
        ) from None
    except _LockUnavailable:
        raise _refuse("RECALL_UNAVAILABLE", "Try again in a moment.", status=503) from None
    db.expire_all()
    row = db.get(AnchorBookTransfer, send.row_id)
    state = _STATE[row.status]
    return approval, {
        "reversal": {
            "state": state,
            "reference": send.tx_ref,
            "failure_code": row.failure_reason if state == "failed" else None,
        }
    }


# ── completion (inside the money service's one commit) ──────────────────────


def lock_report_for_return(db: Session, reversal_tx_id: UUID) -> None:
    report_id = (
        db.query(TransferReversal.report_id)
        .filter(TransferReversal.reversal_transaction_id == reversal_tx_id)
        .scalar()
    )
    if report_id is not None:
        lock_report(db, report_id)


def complete_reversal(db: Session, reversal_tx_id: UUID, now: datetime) -> None:
    """Close the report and drop its hold, in the commit that moves the mirror.
    Never raises for a state it does not expect: the money has already moved."""
    attempt = (
        db.query(TransferReversal)
        .filter(TransferReversal.reversal_transaction_id == reversal_tx_id)
        .first()
    )
    if attempt is None:
        log.error("recall_completed_without_reversal tx_id=%s", reversal_tx_id)
        return
    if attempt.dead_at is not None:
        # An attempt we gave up on moved money after all: the recipient may have
        # been debited twice. A person has to look.
        from app.workers.tasks.aml_tasks import ops_alert  # noqa: PLC0415

        ops_alert(
            "recall_retired_attempt_landed",
            f"report_id={attempt.report_id} reversal_id={attempt.id} "
            f"reversal_transaction_id={reversal_tx_id}",
            hint="Check every reversal attempt for this report at Anchor for a double debit.",
        )
    report = lock_report(db, attempt.report_id)
    approval = db.get(AdminApproval, attempt.approval_id)
    decider = db.get(AdminUser, approval.decided_by)
    _release_recall_holds(db, report, decider, now)
    if report.status is TransferReportStatus.resolved:
        log.error("recall_completed_on_resolved_report report_id=%s", report.id)
        return
    report.status = TransferReportStatus.resolved
    report.resolution_code = "forced_reversal"
    report.resolution_note = approval.reason
    report.resolved_by = decider.id
    report.resolved_at = now
    report.first_response_at = report.first_response_at or now
    AdminAuditService.record(
        db,
        actor=decider,
        action="recall.reversal_completed",
        target_type="transfer_report",
        target_id=str(report.id),
        after={"resolution_code": "forced_reversal", "amount": str(attempt.amount)},
        approval_id=approval.id,
    )


def _release_recall_holds(
    db: Session, report: TransferReport, actor: AdminUser, now: datetime
) -> None:
    """The money has gone back, so no report on this transfer may keep holding
    the recipient's balance for it."""
    transfer = find_transfer(db, report)
    if transfer.blocked:
        log.error("recall_holds_not_released report_id=%s", report.id)
        return
    for hold in transfer_holds(db, transfer):
        if not is_active(hold, now):
            continue
        try:
            WalletHoldService.release(
                db, actor=actor, hold_id=hold.id, reason=RELEASED_BY_REVERSAL, now=now
            )
        except WalletHoldError as exc:
            # Released by someone else a moment ago; nothing was written.
            log.warning("recall_hold_release_skipped hold_id=%s code=%s", hold.id, exc.code)


def notify_return(db: Session, sender_tx_id: UUID, recipient_tx_id: UUID) -> None:
    """Instead of the ordinary sent and received notices. ``sender_tx`` here is
    the debit on the person who had received the money."""
    debit = db.get(Transaction, sender_tx_id)
    credit = db.get(Transaction, recipient_tx_id)
    notify_user(db, debit.user_id, "transfer_return_debited")
    notify_user(db, credit.user_id, "transfer_return_credited")
    attempt = (
        db.query(TransferReversal)
        .filter(TransferReversal.reversal_transaction_id == sender_tx_id)
        .first()
    )
    if attempt is None:
        return
    report = db.get(TransferReport, attempt.report_id)
    if report.reporter_user_id != credit.user_id:
        notify_user(db, report.reporter_user_id, "transfer_report_resolved")
    transfer = find_transfer(db, report)
    if transfer.blocked:
        return
    if any(
        hold.notify and hold.release_reason == RELEASED_BY_REVERSAL
        for hold in transfer_holds(db, transfer)
    ):
        notify_user(db, debit.user_id, "funds_hold_released")


def reversal_view(db: Session, report: TransferReport, transfer: Transfer, now: datetime) -> dict:
    view = {
        "state": "none",
        "reference": None,
        "amount": None,
        "failure_code": None,
        "approval_id": None,
    }
    waiting = pending_approval(db, report, now)
    if waiting is not None:
        view.update(
            state="pending_approval",
            amount=waiting.payload["amount"],
            approval_id=str(waiting.id),
        )
        return view
    found = attempts(db, transfer.sender_tx.id) if transfer.sender_tx is not None else []
    if not found:
        return view
    attempt, row = found[0]
    state = _STATE[row.status]
    view.update(
        state=state,
        reference=db.get(Transaction, attempt.reversal_transaction_id).reference,
        amount=str(Decimal(attempt.amount).quantize(Decimal("0.01"))),
        failure_code=row.failure_reason if state == "failed" else None,
        approval_id=str(attempt.approval_id),
    )
    return view

"""Staff actions on a transfer report (AML Task 9): view, status, contact the
recipient, hold the money, decide. Every write locks the report row, records
its audit row in the same transaction and commits once. Notices go out only
after the commit.

Refusals are ``AdminApprovalError`` (code, status, message, details), the same
shape the approval routes use.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.db.models._enums import (
    BookDirection,
    BookPurpose,
    BookStatus,
    RecallResolution,
    TransactionStatus,
    TransactionType,
    TransferReportStatus,
)
from app.db.models.admin_note import AdminNote
from app.db.models.admin_user import AdminUser
from app.db.models.aml_case import AmlCase
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.money_request import MoneyRequest
from app.db.models.transaction import Transaction
from app.db.models.transfer_report import TransferReport
from app.db.models.user import User
from app.db.models.wallet_hold import WalletHold
from app.services.admin_approval_service import (
    AdminApprovalError,
    AdminApprovalService,
)
from app.services.admin_audit_service import AdminAuditService
from app.services.admin_permissions import has_permission
from app.services.anchor_money_service import AnchorMoneyService
from app.services.p2p_recipient_service import display_name
from app.services.recall_eligibility import (
    BLOCKED_MESSAGES,
    Transfer,
    attempt_blocker,
    default_amount,
    find_transfer,
    forced_blocker,
    forced_enabled,
    recall_hold,
    recipient_funds,
    recoverable,
    reports_on,
    sent_back_payments,
    transfer_holds,
)
from app.services.recall_reference import is_return
from app.services.recall_reversal import (
    ACTION,
    check_amount,
    check_recovery,
    lock_report,
    not_possible,
    pending_approval,
    reversal_view,
    too_high,
)
from app.services.wallet_hold_service import (
    WalletHoldService,
    hold_dict,
    is_active,
    notify_user,
)

CONTACT_EVERY = timedelta(hours=24)
REVERSIBLE_MESSAGE = "This transfer can be reversed with a second approval."


def _refuse(code: str, message: str, status: int = 409, details: dict | None = None):
    return AdminApprovalError(code, status, message, details)


def _report_id(raw: str) -> UUID:
    try:
        return UUID(str(raw))
    except ValueError:
        raise _refuse("REPORT_NOT_FOUND", "Report not found", 404) from None


def get_report(db: Session, raw_id: str) -> TransferReport:
    report = db.get(TransferReport, _report_id(raw_id))
    if report is None:
        raise _refuse("REPORT_NOT_FOUND", "Report not found", 404)
    return report


def lock_open_report(db: Session, raw_id: str) -> TransferReport:
    report = lock_report(db, _report_id(raw_id))
    if report is None:
        raise _refuse("REPORT_NOT_FOUND", "Report not found", 404)
    if report.status is TransferReportStatus.resolved:
        raise _refuse("REPORT_NOT_OPEN", "Only an open report can be changed.")
    return report


def _audit(db, actor, report, action, after, *, reason=None, request=None, before=None):
    AdminAuditService.record(
        db,
        actor=actor,
        action=action,
        target_type="transfer_report",
        target_id=str(report.id),
        before=before,
        after=after,
        reason=reason,
        request=request,
    )


def _require_no_attempt_in_play(db: Session, transfer: Transfer, now: datetime) -> None:
    """Refuse while a reversal is being sent or is unconfirmed."""
    if transfer.sender_tx is None:
        return
    blocker = attempt_blocker(db, transfer.sender_tx.id, now)
    if blocker == "reversal_in_progress":
        raise _refuse("RECALL_REVERSAL_IN_PROGRESS", BLOCKED_MESSAGES[blocker])
    if blocker == "previous_attempt_unconfirmed":
        raise _refuse("RECALL_PREVIOUS_UNCONFIRMED", BLOCKED_MESSAGES[blocker])


def check_plain_resolve(db: Session, report: TransferReport, now: datetime) -> None:
    """The old note only resolve may not close a report that still has a hold,
    a waiting approval or a reversal behind it."""
    transfer = find_transfer(db, report, lock=True)
    if (
        recall_hold(db, report, now) is not None
        or pending_approval(db, report, now) is not None
        or (transfer.sender_tx is not None and attempt_blocker(db, transfer.sender_tx.id, now))
    ):
        raise _refuse(
            "RECALL_USE_DECISION",
            "This report has a recall in progress. Close it with a recall decision.",
        )


# ── view ────────────────────────────────────────────────────────────────────


def _person(db: Session, user_id: UUID | None) -> dict | None:
    user = db.get(User, user_id) if user_id else None
    if user is None:
        return None
    # ``email`` and ``phone`` are masked for roles without ``users.view``.
    return {
        "id": str(user.id),
        "name": display_name(user),
        "email": user.email,
        "phone": user.phone,
    }


def _people(db: Session, report: TransferReport, transfer: Transfer) -> tuple[dict | None, ...]:
    sender_id, recipient_id = transfer.sender_id, transfer.recipient_id
    if transfer.sender_tx is None and report.money_request_id is not None:
        req = db.get(MoneyRequest, report.money_request_id)
        sender_id, recipient_id = req.payee_id, req.requester_id
    return _person(db, sender_id), _person(db, recipient_id)


def _other_reports(db: Session, report: TransferReport, transfer: Transfer) -> list[dict]:
    """Other reports on the same original transfer, oldest first."""
    if not transfer.blocked:
        found = reports_on(db, transfer)
    else:
        column, value = (
            (TransferReport.money_request_id, report.money_request_id)
            if report.money_request_id is not None
            else (TransferReport.transaction_id, report.transaction_id)
        )
        found = db.query(TransferReport).filter(column == value).all()
    return [
        {
            "id": str(other.id),
            "status": other.status.value,
            "resolution_code": other.resolution_code,
            "created_at": other.created_at.isoformat(),
        }
        for other in found
        if other.id != report.id
    ]


def detail(
    db: Session, money: AnchorMoneyService, item: dict, report: TransferReport, viewer: AdminUser
) -> dict:
    """``item`` is the list row for this report; this adds the recall picture."""
    now = datetime.now(UTC)
    decides = has_permission(viewer.role, "recall.decide")
    transfer = find_transfer(db, report)
    tx = transfer.sender_tx
    if tx is None and report.transaction_id is not None:
        tx = db.get(Transaction, report.transaction_id)
    amount = default_amount(db, report, transfer)

    free = Decimal("0.00")
    hold = recall_hold(db, report, now)
    blocks_return = False
    if transfer.recipient_id is not None:
        free, _pockets = recipient_funds(db, money, report, transfer.recipient_id, now)
        if hold is not None:
            spendable = money.spendable_now(transfer.recipient_id)
            held = Decimal(hold.amount)
            blocks_return = spendable < held <= spendable + held and free >= held
    blocked = forced_blocker(db, money, report, transfer, amount, now)
    reversal = reversal_view(db, report, transfer, now)
    if not decides:
        # A freeze is a compliance action: support only learns "unavailable".
        if blocked == "recipient_account_frozen":
            blocked = "recipient_unavailable"
        if (reversal["failure_code"] or "").startswith("ACCOUNT_FROZEN"):
            reversal["failure_code"] = None
    recall = {
        "reversible": blocked is None,
        "blocked_reason": blocked,
        "message": BLOCKED_MESSAGES[blocked] if blocked else REVERSIBLE_MESSAGE,
        "recipient_can_cover": transfer.recipient_id is not None and 0 < amount <= free,
    }
    extra: dict = {}
    if decides:
        covered = min(free, amount) if transfer.recipient_id is not None else Decimal("0.00")
        recall["recoverable_amount"] = str(max(covered, Decimal("0.00")).quantize(Decimal("0.01")))
        recall["hold_blocks_voluntary_return"] = blocks_return
        back = [] if transfer.blocked else sent_back_payments(db, transfer)
        recall["sent_back_amount"] = (
            None
            if transfer.blocked
            else str(
                sum((Decimal(p.amount) for p in back), Decimal("0.00")).quantize(Decimal("0.01"))
            )
        )
        recall["sent_back_payments"] = [
            {
                "reference": p.reference,
                "amount": str(Decimal(p.amount).quantize(Decimal("0.01"))),
                "status": p.status.value,
                "created_at": p.created_at.isoformat(),
            }
            for p in back
        ]
        extra["earlier_reports"] = _other_reports(db, report, transfer)
    sender, recipient = _people(db, report, transfer)
    any_hold = db.get(WalletHold, report.hold_id) if decides and report.hold_id else None
    return {
        **item,
        "transfer": {
            "reference": tx.reference,
            "amount": str(Decimal(tx.amount).quantize(Decimal("0.01"))),
            "created_at": tx.created_at.isoformat(),
            "status": tx.status.value,
            "type": tx.type.value,
        }
        if tx is not None
        else None,
        "sender": sender,
        "recipient": recipient,
        "recall": recall,
        "hold": hold_dict(any_hold, now) if any_hold is not None else None,
        "reversal": reversal,
        **extra,
    }


# ── status and contact ──────────────────────────────────────────────────────


def set_status(
    db: Session,
    *,
    actor: AdminUser,
    report_id: str,
    status: TransferReportStatus,
    assigned_to: UUID | None,
    case_id: UUID | None,
    note: str | None,
    request: Any = None,
) -> TransferReport:
    now = datetime.now(UTC)
    report = lock_open_report(db, report_id)
    if case_id is not None and not has_permission(actor.role, "recall.decide"):
        raise _refuse(
            "ADMIN_FORBIDDEN",
            "Your role does not allow this action",
            403,
            {"permission": "recall.decide"},
        )
    if assigned_to is not None:
        assignee = db.get(AdminUser, assigned_to)
        if assignee is None or not assignee.is_active:
            raise _refuse("ASSIGNEE_NOT_FOUND", "Pick an active admin.", 422)
        report.assigned_to = assigned_to
    before = {"status": report.status.value}
    report.status = status
    if case_id is not None:
        if db.get(AmlCase, case_id) is None:
            raise _refuse("CASE_NOT_FOUND", "Case not found", 404)
        report.case_id = case_id
    report.first_response_at = report.first_response_at or now
    note = (note or "").strip()
    if note:
        entry = AdminNote(
            target_type="report",
            target_id=str(report.id),
            author_id=actor.id,
            body=note,
            created_at=now,
        )
        db.add(entry)
        db.flush()
        AdminAuditService.record(
            db,
            actor=actor,
            action="note.add",
            target_type="report",
            target_id=str(report.id),
            after={"note_id": str(entry.id)},
            request=request,
        )
    _audit(
        db,
        actor,
        report,
        "transfer_report.status",
        {
            "status": status.value,
            "assigned_to": str(assigned_to) if assigned_to else None,
            "case_id": str(case_id) if case_id else None,
        },
        before=before,
        request=request,
    )
    db.commit()
    return report


def contact_recipient(
    db: Session, *, actor: AdminUser, report_id: str, request: Any = None
) -> TransferReport:
    now = datetime.now(UTC)
    report = lock_open_report(db, report_id)
    transfer = find_transfer(db, report, lock=True)
    if transfer.blocked:
        raise not_possible(transfer.blocked)
    blocker = attempt_blocker(db, transfer.sender_tx.id, now)
    if blocker in ("already_reversed", "reversal_in_progress"):
        raise not_possible(blocker)
    last = report.recipient_contacted_at
    if last is not None:
        last = last if last.tzinfo else last.replace(tzinfo=UTC)
        if now - last < CONTACT_EVERY:
            raise _refuse(
                "RECALL_ALREADY_CONTACTED",
                "The recipient was contacted in the last 24 hours.",
            )
    before = {"status": report.status.value}
    report.recipient_contacted_at = now
    report.first_response_at = report.first_response_at or now
    report.status = TransferReportStatus.awaiting_recipient
    _audit(
        db,
        actor,
        report,
        "transfer_report.contact_recipient",
        {"status": report.status.value},
        before=before,
        request=request,
    )
    db.commit()
    notify_user(db, transfer.recipient_id, "transfer_review_recipient")
    return report


# ── hold ────────────────────────────────────────────────────────────────────


def place_hold(
    db: Session,
    *,
    actor: AdminUser,
    report_id: str,
    amount: Decimal | None,
    note: str,
    expires_in_days: int,
    request: Any = None,
) -> tuple[TransferReport, WalletHold]:
    """The caller holds the recipient's money lock and commits nothing: this
    commits. No hold is ever placed by anything but this."""
    now = datetime.now(UTC)
    report = lock_open_report(db, report_id)
    transfer = find_transfer(db, report, lock=True)
    if transfer.blocked:
        raise not_possible(transfer.blocked)
    # Holding stays possible while an earlier attempt is unconfirmed: the money
    # may well still be there.
    blocker = attempt_blocker(db, transfer.sender_tx.id, now)
    if blocker == "reversal_in_progress":
        raise _refuse("RECALL_REVERSAL_IN_PROGRESS", BLOCKED_MESSAGES[blocker])
    if blocker == "already_reversed":
        raise not_possible(blocker)
    check_recovery(db, transfer)
    value = amount if amount is not None else default_amount(db, report, transfer)
    cap = recoverable(db, transfer)
    if value > cap:
        raise too_high(cap)
    if any(is_active(h, now) for h in transfer_holds(db, transfer)):
        raise _refuse("RECALL_ALREADY_HELD", "Money for this transfer is already on hold.")
    hold = WalletHoldService.place(
        db,
        actor=actor,
        user_id=transfer.recipient_id,
        amount=value,
        reason_code="transfer_recall",
        note=note,
        expires_at=now + timedelta(days=expires_in_days),
        case_id=report.case_id,
        request=request,
        now=now,
    )
    report.hold_id = hold.id
    report.disputed_amount = hold.amount
    report.first_response_at = report.first_response_at or now
    _audit(
        db,
        actor,
        report,
        "transfer_report.hold",
        {
            "hold_id": str(hold.id),
            "amount": str(hold.amount),
            "confirmed_unintended_recipient": True,
        },
        reason=note,
        request=request,
    )
    db.commit()
    return report, hold


# ── decision ────────────────────────────────────────────────────────────────


def _check_return(
    db: Session, report: TransferReport, transfer: Transfer, reference: str | None
) -> Transaction:
    """The recipient's own later transfer back to the sender, not yet used."""
    bad = _refuse(
        "RECALL_RETURN_INVALID",
        "Give the reference of a completed transfer from the recipient back to the sender.",
        422,
    )
    reference = (reference or "").strip()
    if not reference or transfer.blocked or is_return(reference):
        raise bad
    tx = db.query(Transaction).filter(Transaction.reference == reference).first()
    if (
        tx is None
        or tx.type != TransactionType.p2p_sent
        or tx.status != TransactionStatus.success
        or tx.user_id != transfer.recipient_id
        or tx.created_at <= transfer.sender_tx.created_at
    ):
        raise bad
    back = (
        db.query(AnchorBookTransfer.id)
        .filter(
            AnchorBookTransfer.transaction_id == tx.id,
            AnchorBookTransfer.direction == BookDirection.transfer,
            AnchorBookTransfer.purpose == BookPurpose.p2p,
            AnchorBookTransfer.status.in_((BookStatus.completed, BookStatus.late_completed)),
            AnchorBookTransfer.counterparty_user_id == transfer.sender_id,
        )
        .first()
    )
    if back is None:
        raise bad
    used = (
        db.query(TransferReport.id)
        .filter(TransferReport.return_transaction_id == tx.id, TransferReport.id != report.id)
        .first()
    )
    if used is not None:
        raise _refuse("RECALL_RETURN_INVALID", "That transfer already closed another report.")
    return tx


def decide(
    db: Session,
    money: AnchorMoneyService,
    *,
    actor: AdminUser,
    report_id: str,
    code: RecallResolution,
    note: str,
    amount: Decimal | None,
    return_reference: str | None,
    request: Any = None,
):
    """Returns ``("approval", AdminApproval)`` for a forced reversal (nothing
    changes yet) or ``("resolved", TransferReport)``. No decision moves money."""
    now = datetime.now(UTC)
    report = lock_open_report(db, report_id)
    transfer = find_transfer(db, report, lock=True)
    if pending_approval(db, report, now) is not None:
        raise _refuse(
            "RECALL_APPROVAL_PENDING",
            "A reversal is waiting for approval. Reject it first.",
        )
    if code is RecallResolution.forced_reversal:
        return "approval", _request_reversal(
            db, money, actor, report, transfer, note, amount, request, now
        )
    _require_no_attempt_in_play(db, transfer, now)
    returned = (
        _check_return(db, report, transfer, return_reference)
        if code is RecallResolution.returned_by_recipient
        else None
    )
    hold = recall_hold(db, report, now)
    if hold is not None:
        WalletHoldService.release(
            db,
            actor=actor,
            hold_id=hold.id,
            reason=f"Report closed: {code.value}",
            request=request,
            now=now,
        )
    before = {"status": report.status.value}
    report.status = TransferReportStatus.resolved
    report.resolution_code = code.value
    report.resolution_note = note
    report.resolved_by = actor.id
    report.resolved_at = now
    report.first_response_at = report.first_response_at or now
    if returned is not None:
        report.return_transaction_id = returned.id
    _audit(
        db,
        actor,
        report,
        "transfer_report.decision",
        {
            "status": report.status.value,
            "resolution_code": code.value,
            "return_reference": returned.reference if returned is not None else None,
            "return_amount": str(returned.amount) if returned is not None else None,
        },
        reason=note,
        before=before,
        request=request,
    )
    db.commit()
    notify_user(db, report.reporter_user_id, "transfer_report_resolved")
    if hold is not None and hold.notify:
        notify_user(db, hold.user_id, "funds_hold_released")
    return "resolved", report


def _request_reversal(db, money, actor, report, transfer, note, amount, request, now):
    if transfer.blocked:
        raise not_possible(transfer.blocked)
    if not forced_enabled(db):
        raise not_possible("forced_disabled")
    check_recovery(db, transfer)
    value = check_amount(
        db,
        report,
        transfer,
        amount if amount is not None else default_amount(db, report, transfer),
    )
    blocker = forced_blocker(db, money, report, transfer, value, now)
    if blocker:
        raise not_possible(blocker)
    stale = report.reversal_approval_id
    if stale is not None:
        old = AdminApprovalService.get(db, stale)
        if old.status == "pending":
            # Past its expiry (checked above) but not yet swept: close it, or
            # an identical request would be refused as already pending.
            AdminApprovalService._expire_one(db, old, now)
            db.flush()
    return AdminApprovalService.request(
        db,
        actor=actor,
        action_type=ACTION,
        payload={
            "report_id": str(report.id),
            "amount": str(value),
            "original_reference": transfer.sender_tx.reference,
        },
        reason=note,
        request=request,
        now=now,
    )

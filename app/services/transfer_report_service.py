"""Transfer reports (N10 / L20): a sender, recipient or request payee flags a
P2P transfer or money request for ops.

Filing a report never touches wallets, balances, the outbox or transaction
status, and never places a hold. Staff act on it through the recall routes.
The note is cleaned like a narration (500 characters) and never logged; the
alert line carries ids and the reason enum only.
"""

import uuid
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models._enums import TransactionType, TransferReportReason, TransferReportStatus
from app.db.models.money_request import MoneyRequest
from app.db.models.transaction import Transaction
from app.db.models.transfer_report import TransferReport
from app.db.models.user import User
from app.services.narration import clean_note
from app.services.wallet_hold_service import notify_user
from app.utils.business_hours import add_business_hours

SLA_BUSINESS_HOURS = 4

REPORT_ALREADY_OPEN_MESSAGE = "You have already reported this. We are looking into it."
NOTE_TOO_LONG_MESSAGE = "Keep your note to 500 characters or fewer."
REQUEST_NOT_FOUND_MESSAGE = "We could not find that request."

_REPORTABLE = (
    TransactionType.p2p_sent,
    TransactionType.p2p_received,
    TransactionType.bank_transfer,
)


class ReportTargetNotFound(Exception):
    """Unknown, not owned, not a P2P or bank transfer (or not the payee of the request)."""


class ReportAlreadyOpen(Exception):
    """The caller already has an open report on this target."""


def _coded(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def note_too_long_error() -> HTTPException:
    return _coded(422, "NOTE_TOO_LONG", NOTE_TOO_LONG_MESSAGE)


def already_open_error() -> HTTPException:
    return _coded(409, "REPORT_ALREADY_OPEN", REPORT_ALREADY_OPEN_MESSAGE)


def transaction_not_found_error() -> HTTPException:
    return _coded(404, "TRANSACTION_NOT_FOUND", "Transaction not found")


def request_not_found_error() -> HTTPException:
    return _coded(404, "REQUEST_NOT_FOUND", REQUEST_NOT_FOUND_MESSAGE)


class TransferReportService:
    def __init__(self, db: Session) -> None:
        self._db = db

    def report_transaction(
        self, user: User, reference: str, reason: TransferReportReason, note: str | None
    ) -> TransferReport:
        cleaned = clean_note(note)  # may raise NoteTooLong
        tx = (
            self._db.query(Transaction)
            .filter(
                Transaction.user_id == user.id,
                Transaction.reference == reference,
                Transaction.type.in_(_REPORTABLE),
            )
            .first()
        )
        if tx is None:
            raise ReportTargetNotFound()
        return self._open(
            user, reason, cleaned, transaction_id=tx.id, target_col=TransferReport.transaction_id
        )

    def report_request(
        self, user: User, request_id: str, reason: TransferReportReason, note: str | None
    ) -> TransferReport:
        cleaned = clean_note(note)
        try:
            rid = uuid.UUID(request_id)
        except (TypeError, ValueError):
            raise ReportTargetNotFound() from None
        req = (
            self._db.query(MoneyRequest)
            .filter(MoneyRequest.id == rid, MoneyRequest.payee_id == user.id)
            .first()
        )
        if req is None:
            raise ReportTargetNotFound()
        return self._open(
            user,
            reason,
            cleaned,
            money_request_id=req.id,
            target_col=TransferReport.money_request_id,
        )

    def _open(
        self,
        user: User,
        reason: TransferReportReason,
        note: str | None,
        *,
        target_col,
        transaction_id: uuid.UUID | None = None,
        money_request_id: uuid.UUID | None = None,
    ) -> TransferReport:
        target_id = transaction_id or money_request_id
        existing = (
            self._db.query(TransferReport.id)
            .filter(
                TransferReport.reporter_user_id == user.id,
                target_col == target_id,
                TransferReport.status != TransferReportStatus.resolved,
            )
            .first()
        )
        if existing is not None:
            raise ReportAlreadyOpen()
        report = TransferReport(
            reporter_user_id=user.id,
            transaction_id=transaction_id,
            money_request_id=money_request_id,
            reason=reason,
            note=note,
            status=TransferReportStatus.open,
            sla_due_at=add_business_hours(datetime.now(UTC), SLA_BUSINESS_HOURS),
        )
        self._db.add(report)
        try:
            self._db.commit()
        except IntegrityError:
            self._db.rollback()
            raise ReportAlreadyOpen() from None
        self._db.refresh(report)
        self._alert(report)
        notify_user(self._db, user.id, "transfer_report_received")
        self._db.refresh(report)
        return report

    @staticmethod
    def _alert(report: TransferReport) -> None:
        """ERROR log that Sentry picks up (the drift alert pattern), plus an
        email to the compliance mailbox. Ids, the reason enum and the response
        due time only: no note, no names, no account numbers. The email is
        best effort and can never fail the report."""
        log.error(
            "transfer_report_opened report_id=%s reason=%s",
            report.id,
            report.reason.value,
        )
        try:
            from app.workers.tasks.ops_tasks import send_compliance_email  # noqa: PLC0415

            kind = "request" if report.money_request_id else "transaction"
            due = report.sla_due_at
            due = due if due.tzinfo else due.replace(tzinfo=UTC)
            send_compliance_email.delay(
                subject="[Timpbills ops] Transfer report opened",
                body=(
                    f"A transfer report was opened.\n\n"
                    f"report_id: {report.id}\n"
                    f"reason: {report.reason.value}\n"
                    f"target: {kind}\n"
                    f"respond_by: {due.isoformat()}\n\n"
                    f"Review it in the admin console under transfer reports."
                ),
            )
        except Exception as exc:  # noqa: BLE001 - the report is already saved
            log.warning("transfer report compliance email not queued: %s", exc)

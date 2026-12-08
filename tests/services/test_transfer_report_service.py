"""Transfer report service: ownership, targets, duplicates, note, alert."""

from decimal import Decimal
from uuid import uuid4

import pytest
from loguru import logger as log

from app.db.models._enums import (
    MoneyRequestStatus,
    TransactionStatus,
    TransactionType,
    TransferReportReason,
    TransferReportStatus,
)
from app.db.models.money_request import MoneyRequest
from app.db.models.transaction import Transaction
from app.db.models.transfer_report import TransferReport
from app.services.narration import NoteTooLong, clean_note
from app.services.transfer_report_service import (
    ReportAlreadyOpen,
    ReportTargetNotFound,
    TransferReportService,
)
from tests.services.test_p2p_recipient_service import make_user


def _tx(db, user, type_, ref, other_ref=None):
    tx = Transaction(
        user_id=user.id,
        reference=ref,
        type=type_,
        status=TransactionStatus.success,
        amount=Decimal("1000.00"),
        meta={"counterparty_reference": other_ref} if other_ref else {},
    )
    db.add(tx)
    db.commit()
    return tx


@pytest.fixture
def pair(db_session):
    a = make_user(db_session)
    b = make_user(db_session, first="Bola", last="Eze", account_name="BOLA EZE")
    _tx(db_session, a, TransactionType.p2p_sent, "TX-A", "TX-B")
    _tx(db_session, b, TransactionType.p2p_received, "TX-B", "TX-A")
    return a, b


@pytest.fixture
def logs():
    class Cap:
        text = ""

    cap = Cap()
    hid = log.add(lambda m: setattr(cap, "text", cap.text + str(m)), level="DEBUG")
    yield cap
    log.remove(hid)


def test_clean_note_limit_500():
    assert clean_note("a" * 500) == "a" * 500
    with pytest.raises(NoteTooLong):
        clean_note("a" * 501)
    assert clean_note("  hi \n there ") == "hi there"
    assert clean_note("  \n") is None


def test_sender_and_recipient_report_own_row(db_session, pair):
    a, b = pair
    svc = TransferReportService(db_session)
    ra = svc.report_transaction(a, "TX-A", TransferReportReason.wrong_person, None)
    rb = svc.report_transaction(b, "TX-B", TransferReportReason.suspicious, "odd")
    assert ra.reporter_user_id == a.id and rb.reporter_user_id == b.id
    assert ra.transaction_id != rb.transaction_id
    assert rb.note == "odd"


def test_other_user_and_unknown_and_non_p2p_not_found(db_session, pair):
    a, b = pair
    c = make_user(db_session, first="Cy", last="Ade", account_name="CY ADE")
    _tx(db_session, a, TransactionType.airtime, "TX-BILL")
    svc = TransferReportService(db_session)
    for user, ref in ((c, "TX-A"), (a, "TX-B"), (a, "NOPE"), (a, "TX-BILL")):
        with pytest.raises(ReportTargetNotFound):
            svc.report_transaction(user, ref, TransferReportReason.other, None)


def test_second_open_blocked_then_allowed_after_resolve(db_session, pair):
    a, _ = pair
    svc = TransferReportService(db_session)
    r1 = svc.report_transaction(a, "TX-A", TransferReportReason.other, None)
    with pytest.raises(ReportAlreadyOpen):
        svc.report_transaction(a, "TX-A", TransferReportReason.other, None)
    r1.status = TransferReportStatus.resolved
    db_session.commit()
    r2 = svc.report_transaction(a, "TX-A", TransferReportReason.other, None)
    assert r2.id != r1.id


def test_request_report_payee_only(db_session):
    requester = make_user(db_session)
    payee = make_user(db_session, first="Bola", last="Eze", account_name="BOLA EZE")
    from datetime import UTC, datetime, timedelta

    req = MoneyRequest(
        requester_id=requester.id,
        payee_id=payee.id,
        amount=Decimal("500.00"),
        status=MoneyRequestStatus.pending,
        expires_at=datetime.now(UTC) + timedelta(days=1),
    )
    db_session.add(req)
    db_session.commit()
    svc = TransferReportService(db_session)
    with pytest.raises(ReportTargetNotFound):
        svc.report_request(requester, str(req.id), TransferReportReason.other, None)
    with pytest.raises(ReportTargetNotFound):
        svc.report_request(payee, "not-a-uuid", TransferReportReason.other, None)
    with pytest.raises(ReportTargetNotFound):
        svc.report_request(payee, str(uuid4()), TransferReportReason.other, None)
    r = svc.report_request(payee, str(req.id), TransferReportReason.suspicious, None)
    assert r.money_request_id == req.id and r.transaction_id is None
    with pytest.raises(ReportAlreadyOpen):
        svc.report_request(payee, str(req.id), TransferReportReason.suspicious, None)


def test_alert_has_ids_and_reason_only(db_session, pair, logs):
    a, _ = pair
    r = TransferReportService(db_session).report_transaction(
        a, "TX-A", TransferReportReason.wrong_amount, "secret note text"
    )
    assert f"transfer_report_opened report_id={r.id} reason=wrong_amount" in logs.text
    assert "secret note text" not in logs.text
    assert "Ada" not in logs.text and a.email not in logs.text


def test_report_changes_nothing_else(db_session, pair):
    a, b = pair
    before = [(t.reference, t.status, t.amount) for t in db_session.query(Transaction).all()]
    TransferReportService(db_session).report_transaction(
        a, "TX-A", TransferReportReason.other, None
    )
    after = [(t.reference, t.status, t.amount) for t in db_session.query(Transaction).all()]
    assert before == after
    assert db_session.query(TransferReport).count() == 1

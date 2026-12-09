"""Ops alerts on transactions: a durable flag on the row (queryable by the admin
console) plus an ERROR log line that Sentry picks up. Raised once per kind."""

import uuid
from decimal import Decimal

from loguru import logger

from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.services.ops_alerts import (
    OpsAlertKind,
    flag_tx_for_ops,
    list_needs_review,
    resolve_review,
)


def _tx(db, *, meta=None, status=TransactionStatus.processing) -> Transaction:
    user = User(
        id=uuid.uuid4(),
        email=f"o-{uuid.uuid4().hex[:6]}@t.co",
        phone=f"+234{uuid.uuid4().int % 10**10:010d}",
        full_name="Ops Test",
        password_hash="x",
        is_active=True,
    )
    db.add(user)
    db.flush()
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=user.id,
        reference=f"TMP-OPS-{uuid.uuid4().hex[:8]}",
        type=TransactionType.airtime,
        status=status,
        amount=Decimal("500.00"),
        fee=Decimal("0.00"),
        currency="NGN",
        meta=meta or {"phone": "08012345678"},
    )
    db.add(tx)
    db.commit()
    return tx


def _capture_errors():
    errors: list[str] = []
    sink = logger.add(lambda m: errors.append(m.record["message"]), level="ERROR")
    return errors, sink


def test_flag_sets_row_flag_alert_record_and_error_log(db_session):
    tx = _tx(db_session)
    errors, sink = _capture_errors()
    try:
        raised = flag_tx_for_ops(db_session, tx, OpsAlertKind.requery_rejected, "vtpass 400")
    finally:
        logger.remove(sink)
    db_session.commit()
    assert raised is True
    db_session.expire_all()
    fresh = db_session.get(Transaction, tx.id)
    assert fresh.meta["needs_ops_review"] is True
    assert [a["kind"] for a in fresh.meta["ops_alerts"]] == ["requery_rejected"]
    assert fresh.meta["ops_alerts"][0]["detail"] == "vtpass 400"
    assert any("ops_alert" in m and "requery_rejected" in m and tx.reference in m for m in errors)


def test_flag_is_once_per_kind_but_records_each_new_kind(db_session):
    tx = _tx(db_session)
    assert flag_tx_for_ops(db_session, tx, OpsAlertKind.held_unresolved, "a") is True
    errors, sink = _capture_errors()
    try:
        assert flag_tx_for_ops(db_session, tx, OpsAlertKind.held_unresolved, "b") is False
    finally:
        logger.remove(sink)
    assert errors == []
    assert flag_tx_for_ops(db_session, tx, OpsAlertKind.delivered_after_finalized, "c") is True
    kinds = [a["kind"] for a in tx.meta["ops_alerts"]]
    assert kinds == ["held_unresolved", "delivered_after_finalized"]


def test_flag_keeps_existing_meta(db_session):
    tx = _tx(db_session, meta={"phone": "08012345678", "vtpass_acknowledged": True})
    flag_tx_for_ops(db_session, tx, OpsAlertKind.held_unresolved, "x")
    assert tx.meta["vtpass_acknowledged"] is True
    assert tx.meta["phone"] == "08012345678"


def test_review_queue_lists_only_flagged_filters_by_kind_and_pages(db_session):
    a = _tx(db_session)
    b = _tx(db_session, status=TransactionStatus.failed)
    _tx(db_session)  # unflagged
    flag_tx_for_ops(db_session, a, OpsAlertKind.held_unresolved, "x")
    flag_tx_for_ops(db_session, b, OpsAlertKind.delivered_after_finalized, "y")
    db_session.commit()

    out = list_needs_review(db_session, limit=50, offset=0)
    assert out["total"] == 2
    assert {i["reference"] for i in out["items"]} == {a.reference, b.reference}
    row = next(i for i in out["items"] if i["reference"] == b.reference)
    assert row["kinds"] == ["delivered_after_finalized"]
    assert row["status"] == "failed"
    assert row["amount"] == "500.00"

    only = list_needs_review(db_session, kind=OpsAlertKind.held_unresolved, limit=50, offset=0)
    assert [i["reference"] for i in only["items"]] == [a.reference]
    assert only["total"] == 1

    page = list_needs_review(db_session, limit=1, offset=1)
    assert page["total"] == 2 and len(page["items"]) == 1


def test_resolve_review_clears_the_flag_and_keeps_an_audit_record(db_session):
    tx = _tx(db_session)
    flag_tx_for_ops(db_session, tx, OpsAlertKind.held_unresolved, "x")
    db_session.commit()

    assert resolve_review(db_session, tx.reference, actor="ops@example.invalid", note="checked") is True
    db_session.expire_all()
    fresh = db_session.get(Transaction, tx.id)
    assert fresh.meta["needs_ops_review"] is False
    assert fresh.meta["ops_review_resolved"][0]["by"] == "ops@example.invalid"
    assert list_needs_review(db_session, limit=50, offset=0)["total"] == 0
    # unknown reference / nothing to resolve is a no-op
    assert resolve_review(db_session, "nope", actor="a", note="n") is False
    assert resolve_review(db_session, tx.reference, actor="a", note="n") is False


def test_a_new_alert_after_resolution_reopens_the_queue_entry(db_session):
    tx = _tx(db_session)
    flag_tx_for_ops(db_session, tx, OpsAlertKind.held_unresolved, "x")
    db_session.commit()
    resolve_review(db_session, tx.reference, actor="a", note="n")
    assert flag_tx_for_ops(db_session, tx, OpsAlertKind.delivered_after_finalized, "z") is True
    db_session.commit()
    assert list_needs_review(db_session, limit=50, offset=0)["total"] == 1


def test_same_kind_raises_again_after_resolution(db_session):
    """Resolving puts the row back in play; if it is still undecided the same
    kind must be able to alert again, or a flagged gift card re-enters the
    reconciler silently."""
    tx = _tx(db_session)
    assert flag_tx_for_ops(db_session, tx, OpsAlertKind.held_unresolved, "1") is True
    db_session.commit()
    resolve_review(db_session, tx.reference, actor="a", note="n")
    errors, sink = _capture_errors()
    try:
        assert flag_tx_for_ops(db_session, tx, OpsAlertKind.held_unresolved, "2") is True
    finally:
        logger.remove(sink)
    assert any("ops_alert" in m for m in errors)
    assert tx.meta["needs_ops_review"] is True
    assert [a["detail"] for a in tx.meta["ops_alerts"]] == ["1", "2"]

"""Ops alerts on transactions.

Two channels, one call:

* a durable flag on the row (``meta.needs_ops_review`` + ``meta.ops_alerts``)
  that the admin console can list through ``list_needs_review``, so an alert is
  not lost once the log scrolls away;
* an ERROR log line (``ops_alert kind=... ref=...``) that Sentry picks up, the
  same pattern as the Anchor drift alert.

Ids and the kind only: never a name, phone, note or delivered item.

The admin plan wires ``list_needs_review`` / ``resolve_review`` into the
transaction list (see docs/sop/2026-12-09-refund-and-requery-gaps.md).
"""

from __future__ import annotations

import enum
from datetime import UTC, datetime

from sqlalchemy import false, func, true
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models.transaction import Transaction


class OpsAlertKind(str, enum.Enum):
    # A bill sat unresolved past the alert window (still being requeried).
    held_unresolved = "held_unresolved"
    # VTPass keeps rejecting the requery call itself (4xx): says nothing about
    # the bill, so it is held for ops, never refunded or failed.
    requery_rejected = "requery_rejected"
    # VTPass reported delivery after the tx was failed/refunded: a free service
    # no automatic path can take back.
    delivered_after_finalized = "delivered_after_finalized"
    # A gift card order Sogo has not settled and the reconciler cannot decide.
    gift_card_unresolved = "gift_card_unresolved"
    # A Sogo bills order (betting, ePIN) the reconciler cannot decide.
    sogo_bill_unresolved = "sogo_bill_unresolved"
    # A debit we could not refuse went into money set aside in savings pockets
    # and the shortfall rule moved it back to the balance (pockets plan P12).
    pocket_shortfall = "pocket_shortfall"
    # Money left a pocket while pockets_total was already below that pocket's
    # balance: the pockets ledger is out of step (pockets P2 review).
    pocket_ledger_drift = "pocket_ledger_drift"


_MAX_DETAIL = 200


def flag_tx_for_ops(
    db: Session, tx: Transaction, kind: OpsAlertKind, detail: str = ""
) -> bool:
    """Raise ``kind`` on ``tx`` once. Flushes (never commits): the caller holds
    the row lock and commits. Returns True when this call raised the alert."""
    meta = dict(tx.meta or {})
    alerts = list(meta.get("ops_alerts") or [])
    # Once per kind while the flag is up; after ops resolves it, the same kind
    # may raise again (the row is back in play and still undecided).
    if meta.get("needs_ops_review") and any(a.get("kind") == kind.value for a in alerts):
        return False
    alerts.append(
        {
            "kind": kind.value,
            "at": datetime.now(UTC).isoformat(),
            "detail": detail[:_MAX_DETAIL],
        }
    )
    meta["ops_alerts"] = alerts
    meta["needs_ops_review"] = True
    tx.meta = meta
    db.flush()
    log.error(
        "ops_alert kind={} ref={} status={} detail={}",
        kind.value,
        tx.reference,
        tx.status.value,
        detail[:_MAX_DETAIL],
    )
    return True


def _flagged_query(db: Session):
    # as_boolean (not as_string) so SQLite's 1/0 and Postgres's true/false agree.
    return db.query(Transaction).filter(
        func.coalesce(Transaction.meta["needs_ops_review"].as_boolean(), false()) == true()
    )


def list_needs_review(
    db: Session, *, kind: OpsAlertKind | None = None, limit: int = 50, offset: int = 0
) -> dict:
    """Transactions flagged for ops, oldest first. The flagged set is small, so
    the ``kind`` filter and paging run in Python (JSON array containment has no
    portable SQL form across SQLite and Postgres)."""
    rows = _flagged_query(db).order_by(Transaction.created_at.asc()).all()
    items = []
    for tx in rows:
        kinds = [a.get("kind") for a in (tx.meta or {}).get("ops_alerts") or []]
        if kind is not None and kind.value not in kinds:
            continue
        items.append(
            {
                "reference": tx.reference,
                "type": tx.type.value,
                "status": tx.status.value,
                "amount": f"{tx.amount:.2f}",
                "user_id": str(tx.user_id),
                "kinds": kinds,
                "created_at": tx.created_at.isoformat(),
            }
        )
    return {
        "items": items[offset : offset + limit],
        "total": len(items),
        "limit": limit,
        "offset": offset,
    }


def resolve_review(db: Session, reference: str, *, actor: str, note: str) -> bool:
    """Clear the review flag after ops handled it, keeping an audit record. A
    later new alert kind raises the flag again. False when the reference is
    unknown or has nothing to resolve."""
    tx = (
        db.query(Transaction)
        .filter(Transaction.reference == reference)
        .with_for_update()
        .first()
    )
    if tx is None or not (tx.meta or {}).get("needs_ops_review"):
        return False
    meta = dict(tx.meta)
    meta["needs_ops_review"] = False
    resolved = list(meta.get("ops_review_resolved") or [])
    resolved.append(
        {"by": actor, "at": datetime.now(UTC).isoformat(), "note": note[:_MAX_DETAIL]}
    )
    meta["ops_review_resolved"] = resolved
    tx.meta = meta
    db.commit()
    return True

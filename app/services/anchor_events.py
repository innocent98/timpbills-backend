"""Anchor webhook handlers for KYC and account-number events.

These only look up the `anchor_accounts` row and enqueue `open_anchor_account`.
They never set status from the payload (the task re-reads Anchor) and never log
the body: Anchor customer payloads can carry a BVN. Unknown ids are no-ops.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models.anchor_account import AnchorAccount

KYC_EVENT_TYPES = (
    "customer.identification.approved",
    "customer.identification.rejected",
    "customer.identification.error",
    "customer.identification.manualReview",
    "customer.identification.reenter_information",
)
ACCOUNT_NUMBER_EVENT_TYPE = "accountNumber.created"


def _body(payload: dict) -> dict:
    """Anchor sends bare ({"id","relationships"}) and wrapped ({"data":{...}})."""
    data = payload.get("data")
    if isinstance(data, dict) and "relationships" in data and "relationships" not in payload:
        return data
    return payload


def _relationship_id(payload: dict, *names: str) -> str | None:
    rels = _body(payload).get("relationships")
    if not isinstance(rels, dict):
        return None
    for name in names:
        rel = rels.get(name)
        if not isinstance(rel, dict):
            continue
        inner = rel.get("data")
        node = inner if isinstance(inner, dict) else rel
        rid = node.get("id")
        if isinstance(rid, str) and rid:
            return rid
    return None


def _enqueue(acct: AnchorAccount | None, event_type: str, anchor_id: str | None) -> None:
    if acct is None:
        log.info("anchor event: no matching account type=%s id=%s", event_type, anchor_id)
        return
    from app.workers.tasks.anchor_tasks import open_anchor_account

    open_anchor_account.delay(str(acct.user_id))
    log.info("anchor event: enqueued advance type=%s id=%s", event_type, anchor_id)


def handle_kyc_event(db: Session, payload: dict) -> None:
    body = _body(payload)
    event_type = body.get("type") if isinstance(body.get("type"), str) else payload.get("type")
    customer_id = _relationship_id(payload, "customer")
    if customer_id is None:
        log.info("anchor event: kyc event without customer id type=%s", event_type)
        return
    acct = db.query(AnchorAccount).filter(AnchorAccount.customer_id == customer_id).first()
    _enqueue(acct, str(event_type), customer_id)


def handle_account_number_created(db: Session, payload: dict) -> None:
    body: Any = _body(payload)
    # Payload shape is undocumented: record only the top-level key names.
    log.info("anchor event: accountNumber.created keys=%s", sorted(body.keys())[:20])
    account_id = _relationship_id(payload, "settlementAccount", "account")
    if account_id is None:
        return
    acct = db.query(AnchorAccount).filter(AnchorAccount.deposit_account_id == account_id).first()
    _enqueue(acct, ACCOUNT_NUMBER_EVENT_TYPE, account_id)


EVENT_HANDLERS = {
    **dict.fromkeys(KYC_EVENT_TYPES, handle_kyc_event),
    ACCOUNT_NUMBER_EVENT_TYPE: handle_account_number_created,
}

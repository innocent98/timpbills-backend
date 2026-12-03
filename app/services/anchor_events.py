"""Anchor webhook handlers for KYC and account-number events.

These only look up the `anchor_accounts` row and enqueue `open_anchor_account`.
They never set status from the payload (the task re-reads Anchor) and never log
the body: Anchor customer payloads can carry a BVN. Unknown ids are no-ops.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Literal

from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models.anchor_account import AnchorAccount
from app.integrations.anchor.factory import select_anchor_client
from app.services.anchor_inbound_service import (
    AnchorInboundService,
    InboundNotReady,
    InboundOutcome,
    InboundResult,
)

KYC_EVENT_TYPES = (
    "customer.identification.approved",
    "customer.identification.rejected",
    "customer.identification.error",
    "customer.identification.manualReview",
    "customer.identification.reenter_information",
)
ACCOUNT_NUMBER_EVENT_TYPE = "accountNumber.created"
INBOUND_COMPLETED_EVENT_TYPE = "nip.inbound.completed"
# A bank transfer into a virtual NUBAN arrives as a Payment and sends only this
# pointer to the settlement transaction (no nip.inbound.* event).
TRANSACTION_CREATED_EVENT_TYPE = "transaction.created"
# Money-carrying types the replay sweep re-processes. "nip.inbound.received" is
# deliberately absent: it is stored, never credited.
ANCHOR_MONEY_EVENT_TYPES: frozenset[str] = frozenset(
    {INBOUND_COMPLETED_EVENT_TYPE, TRANSACTION_CREATED_EVENT_TYPE}
)


# Who is driving the handler: live deliveries use "webhook"; the replay sweep
# sets "replay" around its dispatch so the credit records where it came from.
anchor_credit_source: ContextVar[Literal["webhook", "replay"]] = ContextVar(
    "anchor_credit_source", default="webhook"
)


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


async def handle_inbound_completed(db: Session, payload: dict) -> InboundResult | None:
    """Credit a completed inbound transfer after confirming it with Anchor.

    The payload is only a pointer to the transfer id. Stages rows without
    committing (the dispatcher commits them together with ``processed``).
    """
    transfer_id = _relationship_id(payload, "transfer")
    if transfer_id is None:
        log.info("anchor event: inbound completed without transfer id")
        return None
    result = await AnchorInboundService(db, select_anchor_client()).apply(
        transfer_id, source=anchor_credit_source.get()
    )
    if result.outcome in (InboundOutcome.not_completed, InboundOutcome.not_found):
        # Anchor is behind (or the id is not visible yet): stay unprocessed so
        # a redelivery or the replay sweep retries.
        raise InboundNotReady(result.outcome)
    return result


async def handle_transaction_created(db: Session, payload: dict) -> InboundResult | None:
    """Credit a settled bank-transfer Payment after confirming it with Anchor.

    The payload only points at a transaction; the transaction, then its
    payment, are fetched and decide everything. Stages rows without committing
    (the dispatcher commits them together with ``processed``). Only an
    unsettled payment is retried; ignored outcomes (not a payment settlement,
    unknown account, not found, amount mismatch) are marked processed.
    """
    transaction_id = _relationship_id(payload, "transaction")
    if transaction_id is None:
        log.info("anchor event: transaction.created without transaction id")
        return None
    result = await AnchorInboundService(db, select_anchor_client()).apply_transaction(
        transaction_id, source=anchor_credit_source.get()
    )
    if result.outcome is InboundOutcome.not_completed:
        # Settles about 30 s after the payment: stay unprocessed so a
        # redelivery or the replay sweep retries.
        raise InboundNotReady(result.outcome)
    return result


EVENT_HANDLERS = {
    **dict.fromkeys(KYC_EVENT_TYPES, handle_kyc_event),
    ACCOUNT_NUMBER_EVENT_TYPE: handle_account_number_created,
    INBOUND_COMPLETED_EVENT_TYPE: handle_inbound_completed,
    TRANSACTION_CREATED_EVENT_TYPE: handle_transaction_created,
}

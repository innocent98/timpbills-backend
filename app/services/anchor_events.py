"""Anchor webhook handlers for KYC and account-number events.

Identification and document events for a business customer are routed to
``business_events`` first (Task B4, Review Focus 1): by Anchor's customer type
and our own ``businesses.anchor_customer_id`` map, never by a loose id match.

These only look up the `anchor_accounts` row and enqueue `open_anchor_account`.
They never set status from the payload (the task re-reads Anchor) and never log
the body: Anchor customer payloads can carry a BVN. Unknown ids are no-ops.
"""

from __future__ import annotations

import re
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
# Task B4: Anchor's KYB document review events (business customers only).
DOCUMENT_EVENT_TYPES = ("document.approved", "document.rejected")
ACCOUNT_NUMBER_EVENT_TYPE = "accountNumber.created"
# AML Task 5b: record, compare with the access state and alert; never change
# local state from these (the payload shape is not documented or captured).
ACCOUNT_FROZEN_EVENT_TYPE = "account.frozen"
ACCOUNT_UNFROZEN_EVENT_TYPE = "account.unfrozen"
ACCOUNT_CLOSED_EVENT_TYPE = "account.closed"
INBOUND_COMPLETED_EVENT_TYPE = "nip.inbound.completed"
# A bank transfer into a virtual NUBAN arrives as a Payment and sends only this
# pointer to the settlement transaction (no nip.inbound.* event).
TRANSACTION_CREATED_EVENT_TYPE = "transaction.created"
# Money-carrying types the replay sweep re-processes. "nip.inbound.received" is
# deliberately absent: it is stored, never credited.
BOOK_TRANSFER_SUCCESSFUL_EVENT_TYPE = "book.transfer.successful"
BOOK_TRANSFER_FAILED_EVENT_TYPE = "book.transfer.failed"
# "book.transfer.initiated" and "nip.transfer.initiated" are stored and never
# handled: they carry no money.
NIP_TRANSFER_SUCCESSFUL_EVENT_TYPE = "nip.transfer.successful"
NIP_TRANSFER_FAILED_EVENT_TYPE = "nip.transfer.failed"
NIP_TRANSFER_REVERSED_EVENT_TYPE = "nip.transfer.reversed"
ANCHOR_MONEY_EVENT_TYPES: frozenset[str] = frozenset(
    {
        INBOUND_COMPLETED_EVENT_TYPE,
        TRANSACTION_CREATED_EVENT_TYPE,
        BOOK_TRANSFER_SUCCESSFUL_EVENT_TYPE,
        BOOK_TRANSFER_FAILED_EVENT_TYPE,
        NIP_TRANSFER_SUCCESSFUL_EVENT_TYPE,
        NIP_TRANSFER_FAILED_EVENT_TYPE,
        NIP_TRANSFER_REVERSED_EVENT_TYPE,
    }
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


def _customer_ref(payload: dict) -> tuple[str | None, str | None]:
    """The customer's id and Anchor's type for it (``IndividualCustomer`` or
    ``BusinessCustomer``) from ``relationships.customer``."""
    rels = _body(payload).get("relationships")
    rel = rels.get("customer") if isinstance(rels, dict) else None
    if not isinstance(rel, dict):
        return None, None
    inner = rel.get("data")
    node = inner if isinstance(inner, dict) else rel
    rid, rtype = node.get("id"), node.get("type")
    return (
        rid if isinstance(rid, str) and rid else None,
        rtype if isinstance(rtype, str) and rtype else None,
    )


def _event_type(payload: dict) -> str | None:
    body = _body(payload)
    value = body.get("type") if isinstance(body.get("type"), str) else payload.get("type")
    return value if isinstance(value, str) else None


async def route_identification_event(db: Session, payload: dict) -> None:
    """A business customer's event goes to the business path, everything else
    to the individual one. Neither path ever sees the other's events."""
    from app.services import business_events as be  # noqa: PLC0415

    customer_id, customer_type = _customer_ref(payload)
    business = be.business_for(db, customer_id)
    if not be.is_business_event(customer_type, business):
        handle_kyc_event(db, payload)
        return
    if business is not None and customer_type not in (None, be.BUSINESS_CUSTOMER_TYPE):
        # Anchor calls it a person, our map says business: act on neither.
        log.warning("anchor event: customer type conflict type=%s", _event_type(payload))
        return
    await be.handle_business_event(db, business, event_type=_event_type(payload))


async def route_document_event(db: Session, payload: dict) -> None:
    """``document.*``: only business documents are handled (individual
    documents have no handler today)."""
    from app.services import business_events as be  # noqa: PLC0415

    customer_id, customer_type = _customer_ref(payload)
    business = be.business_for(db, customer_id)
    if not be.is_business_event(customer_type, business):
        log.info("anchor event: document event for a non business customer")
        return
    if business is not None and customer_type not in (None, be.BUSINESS_CUSTOMER_TYPE):
        log.warning("anchor event: customer type conflict type=%s", _event_type(payload))
        return
    await be.handle_business_event(db, business, event_type=_event_type(payload))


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


def _new_redis() -> Any:
    """Own Redis connection per handler run: the replay sweep runs each task in
    a fresh event loop, so the shared connection cannot be reused there."""
    from redis.asyncio import Redis

    from app.core.config import settings

    return Redis.from_url(settings.REDIS_URL, decode_responses=True)


async def handle_book_transfer(db: Session, payload: dict) -> None:
    """Act on a book transfer after confirming it with Anchor (L11).

    The payload is only a pointer (``relationships.transfer``). Fetches the
    transfer, then: our outbox row -> ``settle`` (a purchase debit row already
    marked failed whose transfer is COMPLETED takes the late-debit path); no
    row -> a COMPLETED Master to active-user transfer is credited as a confirmed
    external credit (L12), anything else touching our accounts raises the
    ``anchor_book_unmatched`` ERROR and moves no money.

    ``settle`` and ``apply_external_credit`` commit their own work; the
    dispatcher then marks the event processed. Every money commit is keyed on
    the Anchor transfer id and idempotent, so a crash between the two only
    replays a no-op. Unknown or PENDING transfers stay replayable.
    """
    from app.services.anchor_book_events import BookAction, apply_planned, plan_book_transfer
    from app.services.anchor_money_service import AnchorMoneyService, SettleOutcome

    transfer_id = _relationship_id(payload, "transfer")
    if transfer_id is None:
        log.info("anchor event: book transfer without transfer id")
        return None
    client = select_anchor_client()
    transfer = await client.get_transfer(transfer_id)
    if transfer is None:
        raise InboundNotReady(InboundOutcome.not_found)
    if transfer.status == "PENDING":
        raise InboundNotReady(InboundOutcome.not_completed)
    redis = _new_redis()
    try:
        # Merchant QR (business plan 4.6): a payer's transfer into a business
        # account is ours but never a P2P row; its own outbox applies it, so the
        # P2P settle paths (which credit a person's wallet) never see it.
        from app.services.business_payment_service import business_payment_service_for

        biz = business_payment_service_for(db, redis)
        biz_row = biz.row_for_transfer(transfer)
        if biz_row is not None:
            outcome_text = biz.apply(biz_row, transfer)
            log.info(
                "anchor event: book transfer id=%s action=business_payment outcome=%s",
                transfer_id,
                outcome_text,
            )
            if outcome_text == "mirror_short":
                raise InboundNotReady(InboundOutcome.not_completed)
            return None
        plan = await plan_book_transfer(db, client, redis, transfer)
        outcome = await apply_planned(db, AnchorMoneyService(db, client, redis), transfer, plan)
    finally:
        await redis.aclose()
    if plan.action is BookAction.late_purchase_debit and outcome is SettleOutcome.pending:
        # The late debit could not be booked yet (mirror short, race): retry.
        raise InboundNotReady(InboundOutcome.not_completed)
    log.info(
        "anchor event: book transfer id=%s action=%s outcome=%s",
        transfer_id,
        plan.action.value,
        outcome.value,
    )
    return None


async def handle_nip_transfer(db: Session, payload: dict) -> None:
    """Act on an outbound NIP transfer event after confirming it with Anchor
    (L17). The payload is only a pointer (``relationships.transfer``, with
    ``nipTransfer`` tolerated): its status is ignored and the fetched one wins.
    Our row is found by Anchor transfer id, else by reference. An unknown
    transfer from one of our accounts raises ERROR ``anchor_nip_unmatched`` and
    moves no money; one from an account that is not ours (staging probe
    accounts) is ignored. PENDING stays replayable. ``settle_nip`` commits its
    own work; every money move is keyed, so a replay is a no-op."""
    from app.db.models.anchor_nip_transfer import AnchorNipTransfer
    from app.services.anchor_bank_transfer_service import NipSettleOutcome
    from app.services.anchor_money_service import AnchorMoneyService, split_reference

    transfer_id = _relationship_id(payload, "transfer", "nipTransfer")
    if transfer_id is None:
        log.info("anchor event: nip transfer without transfer id")
        return None
    client = select_anchor_client()
    result = await client.verify_transfer(transfer_id)
    if result is None:
        raise InboundNotReady(InboundOutcome.not_found)
    row = (
        db.query(AnchorNipTransfer)
        .filter(AnchorNipTransfer.anchor_transfer_id == result.id)
        .first()
    )
    if row is None:
        base, _attempt = split_reference(result.reference)
        row = db.query(AnchorNipTransfer).filter(AnchorNipTransfer.base_reference == base).first()
    if row is None:
        ours = (
            result.source_account_id is not None
            and db.query(AnchorAccount.id)
            .filter(AnchorAccount.deposit_account_id == result.source_account_id)
            .first()
            is not None
        )
        if ours:
            log.error("anchor_nip_unmatched transfer=%s status=%s", result.id, result.status)
        else:
            log.info("anchor event: nip transfer from a non user account id=%s", result.id)
        return None
    if result.status == "PENDING":
        raise InboundNotReady(InboundOutcome.not_completed)
    redis = _new_redis()
    try:
        outcome = AnchorMoneyService(db, client, redis).settle_nip(row.id, result)
    finally:
        await redis.aclose()
    if outcome in (NipSettleOutcome.too_young, NipSettleOutcome.unbooked):
        # The request path owns a young sending row; a short mirror retries.
        raise InboundNotReady(InboundOutcome.not_completed)
    log.info("anchor event: nip transfer id=%s outcome=%s", result.id, outcome.value)
    return None


_PLAIN_KEY = re.compile(r"[A-Za-z0-9_.]{1,40}")


def _deposit_account_id(payload: dict) -> str | None:
    rid = _relationship_id(payload, "account", "depositAccount")
    if rid:
        return rid
    body = _body(payload)
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    rid = data.get("id") if isinstance(data, dict) else None
    return rid if isinstance(rid, str) and rid.endswith("-anc_acc") else None


def handle_account_freeze_event(db: Session, payload: dict) -> None:
    """``account.frozen|unfrozen|closed``: queue a compare of Anchor's flag with
    the user's access state (alerts on a mismatch). Changes nothing itself."""
    from app.services.anchor_freeze_service import ops_alert  # noqa: PLC0415

    body = _body(payload)
    event_type = body.get("type") if isinstance(body.get("type"), str) else payload.get("type")
    account_id = _deposit_account_id(payload)
    # Key names only (the payload is undocumented), filtered to plain
    # identifiers so an untrusted body cannot inject into the log line.
    keys = sorted(k for k in body if isinstance(k, str) and _PLAIN_KEY.fullmatch(k))[:20]
    log.info("anchor event: %s keys=%s", event_type, keys)
    acct = (
        db.query(AnchorAccount).filter(AnchorAccount.deposit_account_id == account_id).first()
        if account_id
        else None
    )
    if event_type == ACCOUNT_CLOSED_EVENT_TYPE:
        # We have no close API and never close accounts: always worth a look.
        ops_alert(
            "anchor_account_closed",
            acct.user_id if acct else None,
            "account.closed received from Anchor",
        )
    if acct is None:
        log.info("anchor event: %s for an unknown account", event_type)
        return
    from app.workers.tasks.anchor_freeze_tasks import check_anchor_freeze  # noqa: PLC0415

    check_anchor_freeze.delay(str(acct.user_id))


def _card_handlers() -> dict:
    from app.services.card_events import CARD_EVENT_HANDLERS  # noqa: PLC0415

    return CARD_EVENT_HANDLERS


EVENT_HANDLERS = {
    **dict.fromkeys(KYC_EVENT_TYPES, route_identification_event),
    **dict.fromkeys(DOCUMENT_EVENT_TYPES, route_document_event),
    ACCOUNT_NUMBER_EVENT_TYPE: handle_account_number_created,
    ACCOUNT_FROZEN_EVENT_TYPE: handle_account_freeze_event,
    ACCOUNT_UNFROZEN_EVENT_TYPE: handle_account_freeze_event,
    ACCOUNT_CLOSED_EVENT_TYPE: handle_account_freeze_event,
    INBOUND_COMPLETED_EVENT_TYPE: handle_inbound_completed,
    TRANSACTION_CREATED_EVENT_TYPE: handle_transaction_created,
    BOOK_TRANSFER_SUCCESSFUL_EVENT_TYPE: handle_book_transfer,
    BOOK_TRANSFER_FAILED_EVENT_TYPE: handle_book_transfer,
    NIP_TRANSFER_SUCCESSFUL_EVENT_TYPE: handle_nip_transfer,
    NIP_TRANSFER_FAILED_EVENT_TYPE: handle_nip_transfer,
    NIP_TRANSFER_REVERSED_EVENT_TYPE: handle_nip_transfer,
    **_card_handlers(),
}

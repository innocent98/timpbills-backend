"""Manual refund: the guards and the execution, shared by the admin endpoint and
the approval executor (a refund above the threshold is approved by a second person
and then runs exactly this code, guards included, at approval time).

Moved out of ``app/api/v1/endpoints/admin.py`` unchanged apart from the
parameters; the HTTP errors, codes and messages are the same.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.admin_user import AdminUser
from app.db.models.transaction import Transaction
from app.db.models.transaction_event import TransactionEvent
from app.services.admin_audit_service import AdminAuditService
from app.services.app_setting_service import AppSettingService
from app.services.gift_card_service import SOGO_TX_TYPES
from app.services.refund_router import credit_refund_ex
from app.services.setting_bounds import read_bounded_decimal

# Statuses where a manual refund needs the explicit override. Statuses that
# already belong to a refund (refund_pending, refunded, refund_failed) and
# `failed` pass through; a repeat trigger stays an idempotent no-op.
_REFUND_NEEDS_OVERRIDE = (
    TransactionStatus.success,
    TransactionStatus.pending,
    TransactionStatus.processing,
)
_NON_FAILED_REASON_MIN = 20

REFUND_THRESHOLD_KEY = "refund_approval_threshold"
REFUND_THRESHOLD_DEFAULT = Decimal("50000.00")


def refund_threshold(db: Session) -> Decimal:
    """Refunds above this amount need a second person's approval (N8). Read from
    ``app_settings`` (cached 60 s); the default is the plan's NGN 50,000."""
    return read_bounded_decimal(
        AppSettingService(db=db, ttl_seconds=60), REFUND_THRESHOLD_KEY,
        default=REFUND_THRESHOLD_DEFAULT, lo=Decimal("1000"), hi=Decimal("10000000"),
    )


def check_refundable(
    db: Session, *, reference: str, reason: str, allow_non_failed: bool
) -> Transaction:
    """Look the transaction up and refuse everything that must not be refunded by
    hand. Returns the transaction. Raises ``HTTPException`` with the endpoint's
    codes."""
    tx = (
        db.query(Transaction)
        .filter(Transaction.reference == reference)
        .first()
    )
    if tx is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "TRANSACTION_NOT_FOUND", "message": "Transaction not found"},
        )

    # Refunds and wallet-funding don't flow through BillService refund
    # path. Be explicit; "trying to refund a refund" is operator error
    # and silent success would obscure it.
    if tx.type in (TransactionType.refund, TransactionType.wallet_funding):
        raise HTTPException(
            status_code=400,
            detail={
                "code": "UNREFUNDABLE_TX_TYPE",
                "message": f"Cannot manually refund tx of type {tx.type.value}",
            },
        )

    # Card money is settled only by the card services: the fee is refunded once
    # by the create flow, funding and unfunding by Anchor's card transfer
    # outcome. A manual refund would pay the user twice.
    if tx.type in (
        TransactionType.card_fee,
        TransactionType.card_fee_refund,
        TransactionType.card_funding,
        TransactionType.card_unfunding,
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "SETTLED_BY_CARD_SERVICE",
                "message": (
                    "Card fees and money moved to or from a card are settled only by "
                    "the card service. Check the card instead."
                ),
            },
        )

    # Bank transfers settle only through Anchor (settle_nip, the NIP sweep and
    # the orphan-fee sweep own every refund of the amount, the fee and the
    # stamp duty). A manual refund would stack on Anchor's own outcome: a
    # payout plus a refund, or a second refund of a failed transfer.
    if tx.type in (
        TransactionType.bank_transfer,
        TransactionType.transfer_fee,
        TransactionType.levy,
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "SETTLED_BY_ANCHOR",
                "message": (
                    "Bank transfers, their fees and stamp duty are refunded only from "
                    "Anchor's outcome. Check the NIP transfer list instead."
                ),
            },
        )

    # P2P moves money between two wallets; a manual refund would credit the
    # sender while the receiver keeps the money. The recall workflow (AML plan
    # Task 11) is the only path that can reverse one.
    if tx.type in (TransactionType.p2p_sent, TransactionType.p2p_received):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "USE_RECALL_FLOW",
                "message": (
                    "Wallet-to-wallet transfers cannot be refunded here. "
                    "Use the transfer recall process instead."
                ),
            },
        )

    # A gift card that Sogo may still deliver must not be refunded by hand:
    # the refund would stack on a later `completed` (card AND money).
    if tx.type in SOGO_TX_TYPES and tx.status in (
        TransactionStatus.pending,
        TransactionStatus.processing,
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "GIFT_CARD_IN_FLIGHT",
                "message": (
                    "This Sogo order is still in flight. Requery it first; "
                    "refund only after Sogo reports it failed."
                ),
            },
        )

    # Only a failed transaction is refunded by default. Anything else (a
    # success, or still in flight) needs the explicit override plus a real
    # reason, so a mis-click cannot pay out an order that was delivered.
    if tx.status in _REFUND_NEEDS_OVERRIDE:
        if not allow_non_failed:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "TRANSACTION_NOT_FAILED",
                    "message": (
                        f"This transaction is {tx.status.value}, not failed. Refund it "
                        "only if you have confirmed it was not delivered, and send "
                        "allow_non_failed with a reason of at least "
                        f"{_NON_FAILED_REASON_MIN} characters."
                    ),
                },
            )
        if len(reason.strip()) < _NON_FAILED_REASON_MIN:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "REASON_TOO_SHORT",
                    "message": (
                        f"Refunding a non-failed transaction needs a reason of at least "
                        f"{_NON_FAILED_REASON_MIN} characters."
                    ),
                },
            )
    return tx


def execute_manual_refund(
    db: Session,
    *,
    admin: AdminUser,
    tx: Transaction,
    reason: str,
    request: Any,
    bill_svc: Any,
    approval_id: Any = None,
) -> dict:
    """Credit the refund and walk the original. Commits (refund, outbox row, audit
    and event land together). ``approval_id`` links the audit row to the approval
    when a second person authorised it."""
    # Use TransactionService.create_refund directly so we can read
    # back `was_created` — the BillService wrapper drops it. Same
    # idempotency-by-original_reference semantics as the live failure
    # path; a second admin trigger after a webhook refund is a no-op.
    # An Anchor wallet gets a ``processing`` refund + a staged Master -> user
    # book transfer here (``refund_router``); the money, the refund's success and
    # the original's walk to ``refunded`` all happen when Anchor confirms.
    status_before = tx.status.value
    credit = credit_refund_ex(
        db,
        original_tx=tx,
        amount=tx.amount,
        reason=f"admin_manual_refund: {reason}",
        tx_svc=bill_svc._tx,  # noqa: SLF001
        wallet_svc=bill_svc._wallet,  # noqa: SLF001
        commit=False,  # one commit below carries refund, outbox row, audit and walk
    )
    refund, was_created = credit.refund, credit.was_created

    # Audit row on the original tx — every admin action gets one, even
    # the no-op idempotent path. context records the admin actor + the
    # refund row's reference so the audit trail is self-contained.
    audit_event = TransactionEvent(
        transaction_id=tx.id,
        from_status=tx.status,
        to_status=tx.status,  # placeholder; the real transition (if any)
                              # writes its own event below via TransactionService.transition
        reason=f"admin_manual_refund_attempt: {reason}",
        context={
            "actor_admin_user_id": str(admin.id),
            "actor_admin_email":   admin.email,
            "refund_reference":    refund.reference,
            "refund_was_created":  was_created,
        },
    )
    db.add(audit_event)
    if (
        credit.deferred
        and was_created
        and tx.status in (TransactionStatus.success, TransactionStatus.failed)
    ):
        # Anchor wallet: the original must be ``refund_pending`` in the SAME
        # commit that stages the transfer. Otherwise a fast worker could settle
        # (and find nothing to walk) before this endpoint's transition lands.
        bill_svc._tx.transition(  # noqa: SLF001
            tx, to_status=TransactionStatus.refund_pending,
            reason=f"admin_manual_refund: {reason}",
            context={"actor_admin_user_id": str(admin.id)},
            commit=False,
        )
    # Audit row in the SAME commit as the refund, outbox row and event: if the
    # audit insert fails nothing above is kept.
    try:
        AdminAuditService.record(
            db,
            actor=admin,
            action="refund.trigger",
            target_type="transaction",
            target_id=tx.reference,
            before={"status": status_before},
            after={
                "refund_reference": refund.reference,
                "refund_was_created": was_created,
                "amount": tx.amount,
            },
            reason=reason,
            approval_id=approval_id,
            request=request,
        )
        db.commit()
    except Exception:
        db.rollback()
        raise

    # If we just created the refund row AND the original tx isn't yet
    # in a refund-related state, walk it through success/failed →
    # refund_pending → refunded so the user-facing history reads right.
    # The state machine in TransactionService rejects illegal transitions,
    # so we gate the call site rather than try/excepting after the fact.
    if was_created and tx.status in (TransactionStatus.success, TransactionStatus.failed):
        bill_svc._tx.transition(  # noqa: SLF001
            tx, to_status=TransactionStatus.refund_pending,
            reason=f"admin_manual_refund: {reason}",
            context={"actor_admin_user_id": str(admin.id)},
        )
        # Anchor wallet: the money has not landed yet, so the original stays
        # ``refund_pending`` and settle walks it to ``refunded`` on COMPLETED.
        if not credit.deferred:
            bill_svc._tx.transition(  # noqa: SLF001
                tx, to_status=TransactionStatus.refunded,
                reason=f"admin_manual_refund: {reason}",
                context={"actor_admin_user_id": str(admin.id)},
            )
    return {
        "transaction_reference": tx.reference,
        "transaction_status": tx.status.value,
        "refund_reference": refund.reference,
        "refund_amount": str(refund.amount),
        "was_created": was_created,
    }

"""Paystack webhook receiver.

1. Verify HMAC-SHA512 signature using raw request body.
2. Dedupe on provider_event_id in webhook_events table.
3. For charge.success: mark Payment.success, credit wallet,
   transition Transaction to success.
4. For charge.failed: mark Payment.failed, transition Transaction to failed.
   For OUTBOUND tx types (airtime/data/etc.) a refund is also issued;
   for wallet_funding we must NOT refund — the user was never debited.
"""
import inspect
import ipaddress
import json
from collections.abc import Awaitable, Callable
from decimal import Decimal

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import (
    get_bill_service,
    get_db,
    get_paystack_provider,
    get_wallet_service,
)
from app.core.config import settings
from app.core.limiter import limiter
from app.core.logger import log
from app.db.models._enums import (
    TransactionStatus,
    TransactionType,
    VirtualAccountStatus,
    WalletProvider,
)
from app.db.models.payment import Payment, PaymentStatus
from app.db.models.transaction import Transaction
from app.db.models.virtual_account import VirtualAccount
from app.db.models.wallet import Wallet
from app.db.models.webhook_event import WebhookEvent
from app.integrations.anchor.signature import verify_anchor_signature
from app.integrations.paystack.base import PaymentProvider
from app.integrations.sogo.signature import verify_sogo_signature
from app.integrations.termii.signature import verify_termii_signature
from app.integrations.vtpass.client import translate_response as vtpass_translate
from app.integrations.vtpass.schemas import BillDeliveryStatus
from app.integrations.vtpass.signature import (
    WebhookSecretNotConfigured,
    verify_vtpass_secret,
)
from app.services.anchor_events import EVENT_HANDLERS as ANCHOR_KYC_HANDLERS
from app.services.anchor_inbound_service import (
    IGNORED_OUTCOMES,
    InboundNotReady,
    InboundOutcome,
    InboundResult,
    dispatch_money_received,
)
from app.services.anchor_money_service import AnchorMoneyService
from app.services.bill_service import REFUNDABLE_ON_FAILURE, BillService
from app.services.card_funding_guard import (
    flag_card_funding_on_anchor,
    is_card_funding_on_anchor,
)
from app.services.delivered_items import DELIVERABLE_SERVICES, extract_delivered_items
from app.services.gift_card_service import (
    SOGO_TX_TYPES,
    GiftCardFinaliser,
    find_sogo_tx,
)
from app.services.notification_service import (
    NotificationEvent,
    build_dva_context,
    build_wallet_funded_context,
)
from app.services.ops_alerts import OpsAlertKind, flag_tx_for_ops
from app.services.refund_router import credit_refund_ex
from app.services.sogo_bill_finaliser import SogoBillFinaliser
from app.services.transaction_service import InvalidStateTransition, TransactionService
from app.services.wallet_service import (
    KycCapExceeded,
    OverCapPolicy,
    WalletProviderChanged,
    WalletService,
)
from app.utils.masking import scrub_anchor_payload, scrub_sogo_payload, scrub_vtpass_payload
from app.utils.responses import success
from app.workers.tasks.notification_tasks import dispatch_delay

# Lifted to app.services.bill_service (S3C-M10) — imported above.
# Local alias to keep the existing call sites tidy without a big rename.
_REFUNDABLE_ON_FAILURE = REFUNDABLE_ON_FAILURE

# Paystack DVA identity/assign lifecycle events carry NO top-level ``data.id``
# — they are keyed only by ``customer`` / ``dedicated_account``. The generic
# ``data.id``-mandatory guard was written for charge events; without special
# handling it rejects these with 400, so the assigned account number never
# lands and the VA hangs in ``pending_assign`` forever. See the id synthesis
# in ``paystack_webhook`` below.
_DVA_LIFECYCLE_EVENTS = {
    "customeridentification.success",
    "customeridentification.failed",
    "dedicatedaccount.assign.success",
    "dedicatedaccount.assign.failed",
}


router = APIRouter(prefix="/webhooks", tags=["webhooks"])


def _claim_payment(db: Session, payment_id, target_status: PaymentStatus) -> bool:
    """Atomically flip Payment.status pending → target; no-op if already moved."""
    locked = (
        db.query(Payment)
        .filter(Payment.id == payment_id)
        .with_for_update()
        .one()
    )
    if locked.status != PaymentStatus.pending:
        return False
    locked.status = target_status
    return True


@router.post("/paystack", response_model=None)
@limiter.limit("60/minute")
async def paystack_webhook(
    request: Request,
    x_paystack_signature: str | None = Header(default=None, alias="x-paystack-signature"),
    db: Session = Depends(get_db),
    paystack: PaymentProvider = Depends(get_paystack_provider),
    wallet_svc: WalletService = Depends(get_wallet_service),
):
    raw_body = await request.body()
    if not paystack.verify_signature(raw_body=raw_body, signature=x_paystack_signature or ""):
        raise HTTPException(status_code=401, detail={
            "code": "INVALID_SIGNATURE", "message": "Bad signature"
        })

    payload = json.loads(raw_body or b"{}")
    event_type = payload.get("event", "")
    data = payload.get("data", {}) or {}
    event_id = str(data.get("id", "")).strip()
    reference = data.get("reference")

    # DVA lifecycle events have no ``data.id`` (see _DVA_LIFECYCLE_EVENTS).
    # Synthesize a stable dedupe key from the natural identifiers so a Paystack
    # retry still collides at the WebhookEvent unique constraint, and — crucially
    # — so the event is NOT rejected by the id-mandatory guard below.
    if not event_id and event_type in _DVA_LIFECYCLE_EVENTS:
        cc = (
            data.get("customer_code")
            or (data.get("customer") or {}).get("customer_code")
            or ""
        )
        da_id = str((data.get("dedicated_account") or {}).get("id") or "")
        event_id = f"{event_type}:{cc}:{da_id}"

    if not event_id:
        raise HTTPException(status_code=400, detail={
            "code": "MALFORMED_WEBHOOK", "message": "Missing data.id"
        })

    # Dedupe atomically — attempt the insert and let the unique constraint on
    # provider_event_id be the arbiter. Two concurrent retries of the same
    # event both reach here; the DB serialises them and the loser rolls back
    # and returns deduped. This replaces an earlier query-then-insert pattern
    # that had a race window where both requests could pass the existence
    # check before either committed.
    we = WebhookEvent(
        provider="paystack",
        provider_event_id=event_id,
        event_type=event_type,
        raw=payload,
        processed=False,
    )
    db.add(we)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        return success({"ok": True, "deduped": True})

    # ── DVA identity + assign lifecycle (resolved by customer_code) ──────
    # These events carry no reference we minted, so they are handled BEFORE
    # the reference-mandatory MALFORMED check below.
    if event_type in _DVA_LIFECYCLE_EVENTS:
        customer_code = (
            data.get("customer_code")
            or (data.get("customer") or {}).get("customer_code")
        )
        va = (
            db.query(VirtualAccount)
            .filter(VirtualAccount.paystack_customer_code == customer_code)
            .first()
        )
        if va is None:
            log.warning(
                "paystack webhook: DVA event for unknown customer_code=%s event=%s",
                customer_code, event_id,
            )
            we.processed = True
            db.commit()
            return success({"ok": True, "note": "unknown_customer"})

        notify_event: NotificationEvent | None = None
        notify_ctx: dict | None = None

        if event_type == "customeridentification.success":
            va.status = VirtualAccountStatus.pending_assign
        elif event_type == "customeridentification.failed":
            va.status = VirtualAccountStatus.failed
            va.failure_reason = data.get("reason") or "Identity verification failed"
            notify_event = NotificationEvent.dva_failed
            notify_ctx = build_dva_context(status="failed", reason=va.failure_reason)
        elif event_type == "dedicatedaccount.assign.success":
            acct = data.get("dedicated_account") or {}
            bank = acct.get("bank") or {}
            va.account_number = acct.get("account_number")
            va.account_name = acct.get("account_name")
            va.bank_name = bank.get("name")
            va.bank_slug = bank.get("slug")
            va.dedicated_account_id = str(acct.get("id") or "") or None
            va.status = VirtualAccountStatus.active
            va.failure_reason = None
            # A DVA activating for a wallet already held at Anchor will feed
            # the mirror with money Anchor lacks. Landed money is still
            # credited (never dropped); alarm so ops can deactivate it at
            # Paystack (no deactivate client method exists yet).
            anchor_wallet = (
                db.query(Wallet.id)
                .filter(
                    Wallet.user_id == va.user_id,
                    Wallet.provider == WalletProvider.anchor,
                )
                .first()
            )
            if anchor_wallet is not None:
                log.error(
                    "dva_on_anchor_wallet event=%s user_id=%s dedicated_account_id=%s",
                    event_id, va.user_id, va.dedicated_account_id,
                )
            notify_event = NotificationEvent.dva_ready
            notify_ctx = build_dva_context(
                status="active",
                account_number=va.account_number,
                bank_name=va.bank_name,
            )
        else:  # dedicatedaccount.assign.failed
            va.status = VirtualAccountStatus.failed
            va.failure_reason = data.get("reason") or "Account assignment failed"
            notify_event = NotificationEvent.dva_failed
            notify_ctx = build_dva_context(status="failed", reason=va.failure_reason)

        we.processed = True
        db.commit()

        if notify_event is not None:
            from app.db.models.user import User  # local import, mirrors existing style
            user = db.query(User).filter(User.id == va.user_id).first()
            if user is not None:
                dispatch_delay(
                    user_id=str(va.user_id),
                    user_email=user.email,
                    event=notify_event,
                    context=notify_ctx,
                )
        return success({"ok": True})

    # ── DVA inbound transfer funding (resolved by receiver account) ──────
    # A dedicated_nuban charge.success carries Paystack's own reference, not
    # one we minted, so it is handled BEFORE the reference-mandatory check.
    # There is no pre-existing Payment row for a DVA inflow; the WebhookEvent
    # unique insert (flushed above) is the sole idempotency guard — a replayed
    # data.id short-circuits at the dedupe block and never re-credits.
    authorization = data.get("authorization") or {}
    if event_type == "charge.success" and (
        data.get("channel") == "dedicated_nuban"
        or authorization.get("channel") == "dedicated_nuban"
    ):
        acct = authorization.get("receiver_bank_account_number")
        va = (
            db.query(VirtualAccount)
            .filter(VirtualAccount.account_number == acct)
            .first()
        )
        if va is None:
            log.warning(
                "paystack webhook: dedicated_nuban transfer to unknown account=%s event=%s",
                acct, event_id,
            )
            we.processed = True
            db.commit()
            return success({"status": "unknown_account"})

        # kobo -> naira, GROSS (Timpbills absorbs the DVA fee).
        amount = Decimal(data.get("amount", 0)) / Decimal(100)

        tx_svc = TransactionService(db=db)
        tx = tx_svc.create(
            user_id=va.user_id,
            type=TransactionType.wallet_funding,
            amount=amount,
            meta={
                "funding_channel": "dedicated_nuban",
                "paystack_event_id": event_id,
                "sender_name": authorization.get("sender_name"),
                "sender_bank": authorization.get("sender_bank"),
                "sender_account_masked": authorization.get("sender_bank_account_number"),
                "paystack_fee": data.get("fees"),
            },
        )
        # Phase 7 L11: a wallet already on Anchor gets the money by a Master to
        # user book transfer; the mirror is credited only when Anchor confirms.
        # The provider is read under the wallet row lock, which stays held (no
        # commit in between) for the Paystack credit below.
        if AnchorMoneyService(db, None, None).forward_dva_credit(tx):
            we.processed = True
            db.commit()
            return success({"ok": True})

        # LOCK policy: landed money is never rejected. Over-cap credits in full
        # and locks outbound spend until the next KYC upgrade covers it.
        # idempotency_key=tx.reference records a uniquely-constrained marker in
        # the same commit as the balance change, so the reconciliation sweep
        # (reconcile_dva_funding) can safely re-drive a tx left pending by a
        # crash without ever double-crediting. See must-fix #2.
        new_balance = wallet_svc.credit(
            user_id=va.user_id, amount=amount, over_cap=OverCapPolicy.LOCK,
            idempotency_key=tx.reference,
        )
        tx_svc.transition(
            tx,
            to_status=TransactionStatus.success,
            reason="paystack.webhook.dedicated_nuban",
            context={"paystack_event_id": event_id},
        )

        we.processed = True
        db.commit()

        from app.db.models.user import User
        user = db.query(User).filter(User.id == va.user_id).first()
        if user is not None:
            dispatch_delay(
                user_id=str(va.user_id),
                user_email=user.email,
                event=NotificationEvent.wallet_funded,
                context=build_wallet_funded_context(
                    amount=amount,
                    balance=new_balance,
                    reference=tx.reference,
                    channel="transfer",
                ),
            )
        return success({"ok": True})

    if not reference:
        raise HTTPException(status_code=400, detail={
            "code": "MALFORMED_WEBHOOK", "message": "Missing data.reference"
        })

    # Lookup payment → transaction
    payment = (
        db.query(Payment).filter(Payment.provider_reference == reference).first()
    )
    if payment is None:
        # Unknown reference — still record the event for audit but
        # log.warning so incident triage has a concrete signal beyond
        # the webhook_events table (which nobody tails). Common
        # causes: misrouted webhooks (wrong env pointing at prod),
        # secret leaked and replayed. S3C-M3.
        log.warning(
            "paystack webhook: unknown reference %s event=%s",
            reference, event_id,
        )
        db.commit()
        return success({"ok": True, "note": "unknown_reference"})

    tx = (
        db.query(Transaction).filter(Transaction.id == payment.transaction_id).first()
    )
    tx_svc = TransactionService(db=db)

    if event_type == "charge.success":
        # Guard: verify with Paystack to confirm (defensive against fake signatures)
        v = await paystack.verify(reference=reference)
        if v.status != "success":
            raise HTTPException(status_code=400, detail={
                "code": "PAYSTACK_VERIFY_MISMATCH",
                "message": f"Webhook says success but verify says {v.status}",
            })
        # Populate Payment with authorization details (method, last4, bank).
        if v.authorization is not None:
            payment.method    = v.authorization.channel
            payment.last4     = v.authorization.last4
            payment.bank_name = v.authorization.bank
        # Race guard: reconcile worker may have claimed this payment already.
        if is_card_funding_on_anchor(db, tx):
            # L2: card top up is off for Anchor wallets. Never credit the
            # mirror; ops refund the card at Paystack.
            if _claim_payment(db, payment.id, PaymentStatus.success):
                flag_card_funding_on_anchor(db, tx, tx_svc, source="webhook")
        elif _claim_payment(db, payment.id, PaymentStatus.success):
            try:
                wallet_svc.credit(
                    user_id=tx.user_id,
                    amount=tx.amount,
                    expected_provider=WalletProvider.paystack,
                )
            except WalletProviderChanged:
                # The wallet moved to Anchor between the check above and the
                # row lock: same L2 path, never credit the mirror.
                flag_card_funding_on_anchor(db, tx, tx_svc, source="webhook")
            except KycCapExceeded as exc:
                # Don't leak partial state: roll back the claim and the
                # WebhookEvent insert so Paystack can retry (or so an
                # operator can raise the user's tier and try again).
                db.rollback()
                log.warning(
                    "webhook: credit would exceed KYC cap — user=%s ref=%s event=%s err=%s",
                    tx.user_id, reference, event_id, exc,
                )
                raise HTTPException(status_code=422, detail={
                    "code": "KYC_LIMIT_EXCEEDED",
                    "message": "Credit would exceed the user's KYC balance cap",
                })
            else:
                # Record Paystack's real fee for this funding (kobo) so finance
                # can report Timpbills' absorbed card cost. The user is not
                # charged this fee (card-fee absorption 2026-09-15); we credit
                # tx.amount in full. Mirrors the DVA path's context.
                tx_svc.transition(
                    tx,
                    to_status=TransactionStatus.success,
                    reason="paystack.webhook.charge.success",
                    context={"paystack_event_id": event_id, "paystack_fee": data.get("fees")},
                )
                # Notify: only wallet-funding lands a balance change the
                # user cares about here. Outbound-tx charges don't come
                # through this endpoint with a success status.
                if tx.type == TransactionType.wallet_funding:
                    # Re-fetch wallet balance so the email shows the right
                    # number; commit above made the credit visible.
                    from app.db.models.user import User
                    wallet = db.query(Wallet).filter(Wallet.user_id == tx.user_id).first()
                    user = db.query(User).filter(User.id == tx.user_id).first()
                    if user is not None:
                        dispatch_delay(
                            user_id=str(tx.user_id),
                            user_email=user.email,
                            event=NotificationEvent.wallet_funded,
                            context=build_wallet_funded_context(
                                amount=tx.amount,
                                balance=wallet.balance if wallet else tx.amount,
                                reference=tx.reference,
                                channel=(v.authorization.channel if v.authorization else None),
                            ),
                        )
    elif event_type in ("charge.failed", "transfer.failed"):
        if _claim_payment(db, payment.id, PaymentStatus.failed):
            tx_svc.transition(
                tx,
                to_status=TransactionStatus.failed,
                reason=f"paystack.webhook.{event_type}",
                context={"paystack_event_id": event_id},
            )
            # Only issue a refund when the original tx actually debited the
            # user (outbound services). A declined wallet-funding charge
            # never collected money, so there is nothing to refund.
            if tx.type in _REFUNDABLE_ON_FAILURE:
                # Routed by wallet provider (refund_router): an Anchor wallet
                # gets a processing refund + staged book transfer, never a bare
                # mirror credit. Idempotency guard — if reconcile already
                # refunded this tx the refund row exists and nothing is
                # credited again. See S3C-P1.
                try:
                    credit_refund_ex(
                        db,
                        original_tx=tx,
                        amount=tx.amount,
                        reason=f"paystack.webhook.{event_type}",
                        tx_svc=tx_svc,
                        wallet_svc=wallet_svc,
                    )
                except KycCapExceeded as exc:
                    # The user's tier may have been lowered between
                    # the original debit and this refund attempt. If
                    # we let the exception bubble as 500, Paystack
                    # retries, the WebhookEvent dedupe swallows the
                    # retry, and the refund row stays orphaned
                    # (rolled back together with the credit) — user
                    # silently left without their money.
                    # Instead: roll back, return 422 so Paystack
                    # keeps retrying on its cadence until ops
                    # raises the user's cap. See S3C-P4a.
                    db.rollback()
                    log.warning(
                        "paystack webhook: refund credit would exceed "
                        "KYC cap — user=%s ref=%s event=%s err=%s",
                        tx.user_id, reference, event_id, exc,
                    )
                    raise HTTPException(status_code=422, detail={
                        "code": "KYC_LIMIT_EXCEEDED",
                        "message": (
                            "Refund would exceed the user's KYC balance "
                            "cap. Ops must raise the tier before the "
                            "refund can land; Paystack will retry."
                        ),
                    })

    we.processed = True
    db.commit()
    return success({"ok": True})


# ─── VTPass webhook ──────────────────────────────────────────────────────

# Tx states that are already final — a late webhook here is a no-op
# (typically the synchronous purchase path already handled this tx, or
# the reconcile worker got there first). We still record the event so
# ops can see it arrived.
_TX_FINAL_STATES = {
    TransactionStatus.success,
    TransactionStatus.failed,
    TransactionStatus.refund_pending,
    TransactionStatus.refunded,
    TransactionStatus.refund_failed,
}


@router.post("/vtpass", response_model=None)
@limiter.limit("60/minute")
async def vtpass_webhook(
    request: Request,
    x_vtpass_secret: str | None = Header(default=None, alias="X-VTPass-Secret"),
    db: Session = Depends(get_db),
    bill_svc: BillService = Depends(get_bill_service),
):
    # 1. Shared-secret auth. VTPass doesn't HMAC-sign bodies like Paystack;
    #    a configured secret header is our only auth surface. The helper
    #    raises WebhookSecretNotConfigured if VTPASS_WEBHOOK_SECRET is
    #    unset — we translate that to 500 rather than silently accept
    #    every forged request.
    try:
        if not verify_vtpass_secret(header_value=x_vtpass_secret):
            raise HTTPException(status_code=401, detail={
                "code": "INVALID_SECRET", "message": "Bad or missing X-VTPass-Secret header",
            })
    except WebhookSecretNotConfigured as exc:
        log.error("vtpass webhook: server misconfigured: %s", exc)
        raise HTTPException(status_code=500, detail={
            "code": "WEBHOOK_NOT_CONFIGURED",
            "message": "Server-side VTPass webhook secret is not set",
        })

    raw_body = await request.body()
    try:
        payload = json.loads(raw_body or b"{}")
    except ValueError:
        raise HTTPException(status_code=400, detail={
            "code": "MALFORMED_WEBHOOK", "message": "Body is not valid JSON",
        })

    # 2. Identifiers. VTPass echoes our `request_id` back as `requestId`
    #    (camelCase) at the top level. Their own transaction id lives in
    #    `content.transactions.transactionId`. We use the latter for
    #    dedupe when available, falling back to request_id + code so
    #    events that arrive before VTPass assigns a transaction id still
    #    have a stable natural key.
    reference = payload.get("requestId") or payload.get("request_id")
    content = payload.get("content") or {}
    tx_block = (content.get("transactions") or {}) if isinstance(content, dict) else {}
    vtpass_event_id = (
        tx_block.get("transactionId")
        or tx_block.get("transaction_id")
        or f"{reference}:{payload.get('code', '')}"
    )
    event_type = payload.get("type") or "transaction-update"

    if not reference:
        raise HTTPException(status_code=400, detail={
            "code": "MALFORMED_WEBHOOK", "message": "Missing requestId",
        })

    # 3. Atomic dedupe — identical to Paystack's S2C-4 pattern. Two
    #    concurrent retries of the same event race at the unique
    #    constraint; the loser rolls back and returns deduped.
    we = WebhookEvent(
        provider="vtpass",
        provider_event_id=str(vtpass_event_id),
        event_type=str(event_type),
        raw=scrub_vtpass_payload(payload),
        processed=False,
    )
    db.add(we)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        return success({"ok": True, "deduped": True})

    # 4. Route webhook → Transaction via the Payment row BillService
    #    wrote on wallet-debit (provider="wallet", provider_reference=tx.reference).
    payment = (
        db.query(Payment)
        .filter(Payment.provider == "wallet")
        .filter(Payment.provider_reference == reference)
        .first()
    )
    if payment is None:
        # Unknown reference — still record the event so ops can audit
        # stray posts (wrong env, secret leaked, etc.), but don't error.
        # log.warning so incident triage has a concrete signal beyond
        # the webhook_events table. S3C-M3.
        log.warning(
            "vtpass webhook: unknown reference %s event=%s",
            reference, vtpass_event_id,
        )
        db.commit()
        return success({"ok": True, "note": "unknown_reference"})

    gift_probe = db.get(Transaction, payment.transaction_id)
    if gift_probe is not None and gift_probe.type in SOGO_TX_TYPES:
        # Sogo txs (gift card, betting, ePIN) share the wallet Payment row but belong to Sogo.
        log.warning(
            "vtpass webhook: ignoring sogo reference %s event=%s",
            reference, vtpass_event_id,
        )
        we.processed = True
        db.commit()
        return success({"ok": True, "note": "unknown_reference"})

    # 5. Lock the tx row. This is the race guard — both the reconcile
    #    worker and the webhook can arrive concurrently; the second
    #    caller waits here, sees a terminal status, and skips.
    tx = (
        db.query(Transaction)
        .filter(Transaction.id == payment.transaction_id)
        .with_for_update()
        # The gift-card probe above loaded this row unlocked: re-read it under
        # the lock so a finalizer that committed while we waited is seen.
        .execution_options(populate_existing=True)
        .one()
    )
    if tx.status in _TX_FINAL_STATES:
        if (
            tx.status != TransactionStatus.success
            and vtpass_translate(
                payload, request_id=reference, requested=tx.amount
            ).status == BillDeliveryStatus.delivered
        ):
            # The refund (or ops escalation) got ahead of a late delivery. No
            # automatic path can take the money back, so ops must see this.
            log.error(
                "vtpass webhook: delivered after tx finalized status=%s ref=%s event=%s",
                tx.status.value, reference, vtpass_event_id,
            )
            flag_tx_for_ops(
                db, tx, OpsAlertKind.delivered_after_finalized,
                f"vtpass delivered while tx was {tx.status.value}",
            )
        we.processed = True
        db.commit()
        return success({"ok": True, "already_processed": True})

    # 6. Translate VTPass envelope → normalized BillPurchaseResponse.
    #    Same shape as purchase + requery responses, so we reuse the
    #    client's parser.
    result = vtpass_translate(
        payload, request_id=reference, requested=tx.amount - tx.fee,
    )

    # 6b. A PIN / token / voucher product reported delivered with nothing we
    #     can extract: finalising now would strand the buyer with a paid tx and
    #     no code. Record the event and leave the tx processing; the reconcile
    #     worker finalises on the next requery that reports delivered, as
    #     items_missing if that response still has no items, and that is terminal.
    meta_service_id = str((tx.meta or {}).get("service_id", ""))
    if (
        result.status == BillDeliveryStatus.delivered
        and meta_service_id in DELIVERABLE_SERVICES
        and not extract_delivered_items(meta_service_id, payload)
    ):
        log.warning(
            "vtpass webhook: delivered without items tx=%s event=%s; "
            "leaving processing for reconcile",
            reference, vtpass_event_id,
        )
        we.processed = True
        db.commit()
        return success({"ok": True, "note": "awaiting_items"})

    # 7. Apply state changes. For delivered → success (refunds the
    #    shortfall on partial); for failed → failed + refund (gated by
    #    _REFUNDABLE_ON_FAILURE — bills are all IN the set); for pending
    #    → no-op, reconcile worker will finish.
    #
    #    Two defensive catches (S3C-H1):
    #    • InvalidStateTransition — the row-lock above makes this
    #      practically unreachable, but TransactionService commits
    #      mid-apply, temporarily releasing the lock. A sufficiently
    #      unlucky reconcile tick could still finalize the tx between
    #      transitions. 500 would make VTPass retry uselessly; return
    #      200 with already_processed=True so they stop.
    #    • KycCapExceeded on the refund credit — mirror of S3C-P4a:
    #      user's tier was lowered between the debit and the refund
    #      attempt. 422 + rollback so VTPass retries on their cadence.
    try:
        bill_svc.apply_provider_result(tx=tx, amount=tx.amount, result=result)
    except InvalidStateTransition as exc:
        log.info(
            "vtpass webhook: race lost to concurrent finalizer tx=%s event=%s: %s",
            reference, vtpass_event_id, exc,
        )
        we.processed = True
        db.commit()
        return success({"ok": True, "already_processed": True})
    except KycCapExceeded as exc:
        db.rollback()
        log.warning(
            "vtpass webhook: refund credit would exceed KYC cap — "
            "user=%s ref=%s event=%s err=%s",
            tx.user_id, reference, vtpass_event_id, exc,
        )
        raise HTTPException(status_code=422, detail={
            "code": "KYC_LIMIT_EXCEEDED",
            "message": (
                "Refund would exceed the user's KYC balance cap. "
                "Ops must raise the tier before the refund can land; "
                "VTPass will retry."
            ),
        })

    we.processed = True
    db.commit()
    return success({"ok": True})


# ─── Sogo webhook ────────────────────────────────────────────────────────

@router.post("/termii", response_model=None)
@limiter.limit("120/minute")
async def termii_delivery_report(
    request: Request,
    x_termii_signature: str | None = Header(default=None, alias="X-Termii-Signature"),
    db: Session = Depends(get_db),
):
    """Termii SMS delivery report: marks the matching notification_logs row.

    Always 200 for an authentic report, matched or not (an unknown message id
    is another product's traffic or a purged row; retries would not help).
    """
    secret = settings.TERMII_WEBHOOK_SECRET
    if not secret:
        log.error("termii webhook: server misconfigured: secret not set")
        return JSONResponse(status_code=500, content={"error": "not_configured"})
    raw_body = await request.body()
    if not verify_termii_signature(raw_body, x_termii_signature, secret):
        raise HTTPException(status_code=401, detail={
            "code": "INVALID_SIGNATURE", "message": "Bad or missing X-Termii-Signature header",
        })
    try:
        payload = json.loads(raw_body or b"{}")
    except ValueError:
        payload = None
    message_id = payload.get("message_id") if isinstance(payload, dict) else None
    status = payload.get("status") if isinstance(payload, dict) else None
    if not message_id or not isinstance(status, str) or not status.strip():
        return success({"ok": True, "matched": False})
    from app.services.notification_log_service import NotificationLogService

    matched = NotificationLogService(db=db).record_delivery_report(
        message_id=str(message_id), raw_status=status,
    )
    return success({"ok": True, "matched": matched})


_SOGO_EVENT_STATUS = {
    "transaction.completed": "completed",
    "transaction.failed": "failed",
    "transaction.refunded": "refunded",
    "transaction.cancelled": "cancelled",
}


@router.post("/sogo", response_model=None)
@limiter.limit("60/minute")
async def sogo_webhook(
    request: Request,
    x_sogo_signature_256: str | None = Header(default=None, alias="X-Sogo-Signature-256"),
    db: Session = Depends(get_db),
    bill_svc: BillService = Depends(get_bill_service),
):
    secret = settings.SOGO_WEBHOOK_SECRET
    if not secret:
        log.error("sogo webhook: server misconfigured: secret not set")
        return JSONResponse(status_code=500, content={"error": "not_configured"})

    # Signature is over the RAW bytes, before any JSON parsing.
    raw_body = await request.body()
    if not verify_sogo_signature(raw_body, x_sogo_signature_256, secret):
        raise HTTPException(status_code=401, detail={
            "code": "INVALID_SIGNATURE", "message": "Bad or missing X-Sogo-Signature-256 header",
        })
    try:
        payload = json.loads(raw_body or b"{}")
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail={
            "code": "MALFORMED_WEBHOOK", "message": "Body is not valid JSON",
        })

    event_type = str(payload.get("event") or "")
    if event_type == "ping":
        return success({"ok": True, "ping": True})
    event_id = payload.get("id")
    if not event_id:
        raise HTTPException(status_code=400, detail={
            "code": "MALFORMED_WEBHOOK", "message": "Missing event id",
        })
    data = payload.get("data")
    data = data if isinstance(data, dict) else {}
    # Bills events may nest the transaction one level down (OpenAPI shows both).
    if isinstance(data.get("transaction"), dict) and not data.get("reference"):
        data = data["transaction"]

    # Namespaced: provider_event_id is globally unique across providers.
    dedupe_id = f"sogo:{event_id}"
    we = WebhookEvent(
        provider="sogo",
        provider_event_id=dedupe_id,
        event_type=event_type,
        raw=scrub_sogo_payload(payload),
        processed=False,
    )
    db.add(we)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        existing = db.execute(
            select(WebhookEvent).where(
                WebhookEvent.provider == "sogo",
                WebhookEvent.provider_event_id == dedupe_id,
            )
        ).scalar_one_or_none()
        if existing is None or existing.processed:
            return success({"ok": True, "deduped": True})
        # An earlier delivery committed the event (a transition commits) but
        # never finished, e.g. a 422 on the refund credit. Reprocess it.
        we = existing

    found = find_sogo_tx(
        db,
        idempotency_key=data.get("idempotency_key"),
        sogo_reference=data.get("reference"),
    )
    status = _SOGO_EVENT_STATUS.get(event_type)
    if found is None or status is None:
        note = "unknown_reference" if found is None else "ignored_event"
        log.warning("sogo webhook: %s event=%s", note, event_id)
        we.processed = True
        db.commit()
        return success({"ok": True, "note": note})

    tx = db.execute(
        select(Transaction)
        .where(Transaction.id == found.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()
    finaliser_cls = GiftCardFinaliser if tx.type is TransactionType.gift_card else SogoBillFinaliser
    finaliser = finaliser_cls(
        db=db, tx_service=bill_svc._tx, wallet=bill_svc._wallet, bill_service=bill_svc
    )
    try:
        outcome = finaliser.apply_sogo_status(
            tx, status, sogo_reference=data.get("reference"), source="webhook"
        )
    except InvalidStateTransition as exc:
        # Drop anything staged (a refund + credit without its transition must
        # never be committed alongside `processed`), then re-load the event.
        db.rollback()
        log.info("sogo webhook: race lost to concurrent finalizer event=%s: %s", event_id, exc)
        outcome = "already_processed"
        we = db.execute(
            select(WebhookEvent).where(
                WebhookEvent.provider == "sogo",
                WebhookEvent.provider_event_id == dedupe_id,
            )
        ).scalar_one_or_none() or WebhookEvent(
            provider="sogo",
            provider_event_id=dedupe_id,
            event_type=event_type,
            raw=scrub_sogo_payload(payload),
            processed=False,
        )
        db.add(we)
    except KycCapExceeded as exc:
        db.rollback()
        log.warning(
            "sogo webhook: refund credit would exceed KYC cap user=%s event=%s err=%s",
            tx.user_id, event_id, exc,
        )
        raise HTTPException(status_code=422, detail={
            "code": "KYC_LIMIT_EXCEEDED",
            "message": (
                "Refund would exceed the user's KYC balance cap. "
                "Ops must raise the tier before the refund can land; Sogo will retry."
            ),
        })

    we.processed = True
    db.commit()
    return success({"ok": True, "outcome": outcome})


def _reject_json_constant(name: str):
    raise ValueError(f"non-finite JSON constant {name}")


def _malformed(message: str) -> HTTPException:
    return HTTPException(status_code=400, detail={
        "code": "MALFORMED_WEBHOOK", "message": message,
    })


def _safe_log_value(value: str) -> str:
    """Attacker-influenced strings (event type) are logged escaped and bounded."""
    return repr(value[:64])[:70]


# Handlers keyed by Anchor event type. Each takes (db, payload) and may be sync
# or async. A money handler stages its rows without committing and returns an
# InboundResult; the dispatcher commits once (staged rows + ``processed``).
AnchorHandler = Callable[[Session, dict], None | Awaitable[InboundResult | None]]
ANCHOR_EVENT_HANDLERS: dict[str, AnchorHandler] = dict(ANCHOR_KYC_HANDLERS)

# The attempt that reaches this count logs the exhausted ERROR; the replay
# sweep stops selecting the row (attempts < this).
ANCHOR_MAX_ATTEMPTS = 10


def _record_anchor_failure(db: Session, event_row_id, event_type: str, reason: str) -> None:
    """Bookkeeping after a failed attempt, on a clean session. Never raises."""
    try:
        db.rollback()
        # Atomic increment in SQL with RETURNING: concurrent failures cannot
        # lose an update, and each run sees its own post-increment value, so
        # exactly the run that reaches the cap logs the ERROR.
        new_attempts = db.execute(
            update(WebhookEvent)
            .where(WebhookEvent.id == event_row_id)
            .values(attempts=WebhookEvent.attempts + 1, last_error=reason[:120])
            .returning(WebhookEvent.attempts)
        ).scalar_one_or_none()
        db.commit()
        if new_attempts == ANCHOR_MAX_ATTEMPTS:
            log.error(
                "anchor_event_replay_exhausted event_id=%s type=%s",
                event_row_id, _safe_log_value(event_type),
            )
    except Exception:
        db.rollback()
        log.exception("anchor webhook: failure bookkeeping failed type=%s", _safe_log_value(event_type))


async def _anchor_dispatch(db: Session, we: WebhookEvent, event_type: str, payload: dict) -> None:
    """Run the registered handler (if any) after the event row is committed.

    ``processed`` becomes True only when a handler ran successfully, in the
    same commit as the rows the handler staged. Types with no handler stay
    ``processed=False``. On failure: rollback, ``attempts += 1``, ``last_error``
    set to the outcome or exception class name (never a body), still 200.

    A failed or not-ready money event stays ``processed=False`` so that a
    redelivery is reprocessed (never answered "deduped") and the replay sweep
    (``replay_anchor_events``) retries it. The business layer is idempotent on
    its own (Payment.provider_reference and the wallet credit key), never
    relying on webhook dedupe alone.
    """
    handler = ANCHOR_EVENT_HANDLERS.get(event_type)
    if handler is None:
        return
    event_row_id = we.id
    try:
        result = handler(db, payload)
        if inspect.isawaitable(result):
            result = await result
        we.processed = True
        if isinstance(result, InboundResult) and result.outcome in IGNORED_OUTCOMES:
            we.last_error = f"ignored:{result.outcome.value}"
        db.commit()
    except Exception as exc:
        # Never turn a handler failure into a non-200 once the row is
        # committed. Log the type only, never the body.
        log.warning(
            "anchor webhook: handler failed type=%s err=%s",
            _safe_log_value(event_type), type(exc).__name__,
        )
        reason = exc.outcome.value if isinstance(exc, InboundNotReady) else type(exc).__name__
        _record_anchor_failure(db, event_row_id, event_type, reason)
        return
    if isinstance(result, InboundResult) and result.outcome is InboundOutcome.credited:
        dispatch_money_received(result)


def _client_ip(request: Request) -> str | None:
    host = request.client.host if request.client else None
    if not host:
        return None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    # ::ffff:18.133.55.102 is the same peer as 18.133.55.102.
    if isinstance(ip, ipaddress.IPv6Address):
        ip = ip.ipv4_mapped or ip
    return str(ip)


@router.post("/anchor", response_model=None)
# 600/minute, not 60: the source is already IP-allow-listed and signed, and a
# throttled money webhook just delays credits until the replay sweep.
@limiter.limit("600/minute")
async def anchor_webhook(
    request: Request,
    x_anchor_signature: str | None = Header(default=None, alias="x-anchor-signature"),
    db: Session = Depends(get_db),
):
    # Source allow-list first: before the body is read or anything is written.
    # request.client.host is gunicorn/uvicorn's trusted-proxy resolution
    # (app/core/gunicorn_worker.py), so a forged X-Forwarded-For does not count.
    client_ip = _client_ip(request)
    if client_ip is None or client_ip not in settings.anchor_webhook_allowed_ips():
        log.warning("anchor webhook: source not allowed ip=%s", client_ip)
        raise HTTPException(status_code=403, detail={
            "code": "FORBIDDEN_SOURCE", "message": "Source address not allowed",
        })

    secret = settings.ANCHOR_WEBHOOK_SECRET
    if not secret:
        log.error("anchor webhook: server misconfigured: secret not set")
        return JSONResponse(status_code=500, content={"error": "not_configured"})

    # Signature is over the RAW bytes, before any JSON parsing or DB access.
    raw_body = await request.body()
    form = verify_anchor_signature(raw_body, x_anchor_signature, secret)
    if form is None:
        raise HTTPException(status_code=401, detail={
            "code": "INVALID_SIGNATURE", "message": "Bad or missing x-anchor-signature header",
        })
    try:
        payload = json.loads(raw_body, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        payload = None
    if not isinstance(payload, dict):
        raise _malformed("Body is not a JSON object")

    # Anchor sends both bare ({"id","type",...}) and wrapped ({"data":{...}}).
    data = payload.get("data")
    data = data if isinstance(data, dict) else {}
    event_id = payload.get("id") or data.get("id")
    raw_type = payload.get("type") or data.get("type")
    event_type = raw_type if isinstance(raw_type, str) else ""
    valid_id = isinstance(event_id, int) and not isinstance(event_id, bool) or (
        isinstance(event_id, str) and event_id.strip() != ""
    )
    if not valid_id:
        raise _malformed("Missing or invalid event id")

    try:
        scrubbed = scrub_anchor_payload(payload)
    except RecursionError:
        raise _malformed("Body is too deeply nested") from None

    log.info(
        "anchor webhook: signature form=%s type=%s", form, _safe_log_value(event_type)
    )

    we = WebhookEvent(
        provider="anchor",
        provider_event_id=f"anchor:{event_id}",
        event_type=event_type,
        raw=scrubbed,
        processed=False,
    )
    db.add(we)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.execute(
            select(WebhookEvent).where(
                WebhookEvent.provider == "anchor",
                WebhookEvent.provider_event_id == f"anchor:{event_id}",
            )
        ).scalar_one_or_none()
        if existing is None:
            # Insert collided but no row is visible: never answer "deduped"
            # without a row. 500 makes Anchor retry the delivery.
            log.error("anchor webhook: duplicate event without a stored row id=%s", event_id)
            return JSONResponse(status_code=500, content={"error": "event_not_stored"})
        if existing.processed:
            return success({"ok": True, "deduped": True})
        # Stored but never processed (handler failed or Anchor was behind):
        # reprocess, as the Sogo route does. "deduped" only once it succeeded.
        await _anchor_dispatch(db, existing, event_type, payload)
        return success({"ok": True})

    await _anchor_dispatch(db, we, event_type, payload)
    return success({"ok": True})

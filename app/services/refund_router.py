# mypy: disable-error-code="arg-type,assignment"
# (legacy untyped Column models: every attribute reads as Column[...] without a plugin)
"""One place that decides how a refund reaches the wallet.

Every refund credit site (bill failure, gift card failure, admin manual
refund, Paystack ``charge.failed`` and reconcile branches) calls
``credit_refund``. The routing follows the wallet's current
provider (plan L1):

* ``paystack`` wallet: today's code, unchanged. A ``success`` refund row and a
  direct ``WalletService.credit`` in the caller's transaction.
* ``anchor`` wallet: the refund row is created ``processing`` and an outbox
  row is staged in the SAME transaction (Master -> user book transfer). The
  mirror is credited only when Anchor confirms (``AnchorMoneyService.settle``),
  which also marks the refund ``success`` and sends the "back in your wallet"
  push. So an ``anchor`` mirror never gets a credit Anchor did not make.

Callers must not push "your money is back" at failure time for a deferred
(Anchor) refund: ``RefundCredit.deferred`` says so.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy.orm import Session

from app.db.models._enums import BookPurpose, TransactionStatus, WalletProvider
from app.db.models.transaction import Transaction
from app.services.anchor_money_service import AnchorMoneyService
from app.services.transaction_service import TransactionService
from app.services.wallet_service import OverCapPolicy, WalletService


@dataclass(frozen=True)
class RefundCredit:
    refund: Transaction
    was_created: bool
    # True for an Anchor wallet: the credit lands later (settle), so the
    # refund push is sent by settle and the caller must not send one now.
    deferred: bool


def credit_refund_ex(
    db: Session,
    *,
    original_tx: Transaction,
    amount: Decimal,
    reason: str,
    tx_svc: TransactionService | None = None,
    wallet_svc: WalletService | None = None,
    commit: bool = True,
) -> RefundCredit:
    """Create the refund row (idempotent per original tx) and move the money.

    ``commit=True`` keeps today's behaviour (the credit commits). With
    ``commit=False`` nothing is committed: the caller commits once, and a staged
    Anchor transfer is enqueued after that commit.
    """
    tx_svc = tx_svc or TransactionService(db=db)
    anchor = AnchorMoneyService(db, None, None)  # routing + staging only, no Anchor call
    # Decide the rail UNDER the wallet row lock: a balance migration flips the
    # provider under the same lock, so the decision cannot go stale before the
    # credit (the lock is held until the caller's commit).
    wallet_svc = wallet_svc or WalletService(db=db)
    wallet_svc.lock_wallets([original_tx.user_id])
    if anchor.uses_anchor(original_tx.user_id):
        refund, created = tx_svc.create_refund(
            original_tx=original_tx,
            amount=amount,
            reason=reason,
            status=TransactionStatus.processing,
        )
        if created:
            _remove_cashback(db, original_tx)
            anchor.stage_credit(
                user_id=original_tx.user_id,
                tx=refund,
                purpose=BookPurpose.refund,
                amount=refund.amount,
            )
            if commit:
                db.commit()
        return RefundCredit(refund, created, deferred=True)

    refund, created = tx_svc.create_refund(original_tx=original_tx, amount=amount, reason=reason)
    if created:
        _remove_cashback(db, original_tx)
        wallet_svc.credit(
            user_id=original_tx.user_id,
            amount=refund.amount,
            commit=commit,
            expected_provider=WalletProvider.paystack,
            # A refund is the user's own money coming back: never refuse it
            # for the KYC cap (funded meanwhile, or tier lowered). Credit in
            # full and lock outbound spend until a KYC upgrade covers it, as
            # the transfer and Anchor paths already do. Raising here left the
            # tx processing and the webhook 422-ing until ops raised the tier.
            over_cap=OverCapPolicy.LOCK,
        )
    return RefundCredit(refund, created, deferred=False)


def _remove_cashback(db: Session, original_tx: Transaction) -> None:
    """Earn (C3): a refunded bill keeps no cashback. Runs in the refund's own
    transaction under its wallet lock, so the refund and the removal commit
    together. Lazy import: the Earn module imports this router's neighbours."""
    from app.services.earn_service import on_bill_refunded  # noqa: PLC0415

    on_bill_refunded(db, original_tx)


def credit_refund(
    db: Session,
    *,
    original_tx: Transaction,
    amount: Decimal,
    reason: str,
    tx_svc: TransactionService | None = None,
    wallet_svc: WalletService | None = None,
    commit: bool = True,
) -> Transaction:
    """``credit_refund_ex`` returning only the refund row."""
    return credit_refund_ex(
        db,
        original_tx=original_tx,
        amount=amount,
        reason=reason,
        tx_svc=tx_svc,
        wallet_svc=wallet_svc,
        commit=commit,
    ).refund

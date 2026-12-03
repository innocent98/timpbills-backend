"""Card top up is off for Anchor wallets (plan L2).

A Paystack card charge that lands for a wallet held at Anchor must never be
credited to the mirror: Anchor holds no matching money, so the mirror would
sit above the real balance. The charge is flagged for ops, who refund the
card in the Paystack dashboard.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models._enums import TransactionStatus, TransactionType, WalletProvider
from app.db.models.transaction import Transaction
from app.db.models.wallet import Wallet
from app.services.transaction_service import TransactionService

REASON = "card_funding_on_anchor_wallet"


def is_card_funding_on_anchor(db: Session, tx: Transaction) -> bool:
    """True for a ``wallet_funding`` tx whose owner's wallet is an Anchor one."""
    if tx.type != TransactionType.wallet_funding:
        return False
    row = db.query(Wallet.provider).filter(Wallet.user_id == tx.user_id).first()
    return row is not None and row[0] == WalletProvider.anchor


def flag_card_funding_on_anchor(
    db: Session, tx: Transaction, tx_svc: TransactionService, *, source: str
) -> None:
    """Flag the tx for ops instead of crediting. The caller has already won
    the Payment claim, so the card charge is recorded as collected. The tx
    is closed ``failed`` (the user's wallet was not credited) and marked
    ``needs_ops_review``. Logs ids and kobo only."""
    tx.meta = {**(tx.meta or {}), "needs_ops_review": True}
    log.error(
        "card_funding_on_anchor_wallet source=%s tx_id=%s user_id=%s amount_kobo=%s",
        source,
        tx.id,
        tx.user_id,
        int(tx.amount * 100),
    )
    if tx.status not in (TransactionStatus.success, TransactionStatus.failed):
        tx_svc.transition(tx, to_status=TransactionStatus.failed, reason=REASON)
    else:
        db.flush()

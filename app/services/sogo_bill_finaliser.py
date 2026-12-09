"""Applies Sogo outcomes to bills transactions (betting funding, later ePIN).

Same rules as gift cards (webhook is the source of truth, a refund is a
separate ``type=refund`` row, a 404 alone never refunds): the shared logic lives
in ``GiftCardFinaliser``; this subclass only changes what happens around the
success transition.
"""

from app.core.logger import log
from app.db.models._enums import TransactionType
from app.db.models.transaction import Transaction
from app.services.gift_card_service import (  # noqa: F401  (re-exported)
    SOGO_TX_TYPES,
    GiftCardFinaliser,
    find_sogo_tx,
)


class SogoBillFinaliser(GiftCardFinaliser):
    def _completed_update(self, tx: Transaction) -> dict:
        # Nothing to fetch after a betting funding: Sogo credited the account.
        return {}

    def _after_completed(self, tx: Transaction) -> None:
        if tx.type is TransactionType.betting_funding:
            self._notify_funded(tx)

    @staticmethod
    def _notify_funded(tx: Transaction) -> None:
        """Push only. A dispatch fault must never undo the success commit."""
        try:
            from app.services.notification_service import NotificationEvent
            from app.workers.tasks.notification_tasks import dispatch_delay

            meta = tx.meta or {}
            dispatch_delay(
                user_id=str(tx.user_id),
                user_email="",
                event=NotificationEvent.betting_funded,
                context={
                    "provider_label": str(meta.get("bet_provider_label") or ""),
                    "reference": tx.reference,
                },
            )
        except Exception as exc:  # noqa: BLE001
            log.error(
                "notify: betting funded dispatch failed tx=%s err=%s",
                tx.reference,
                type(exc).__name__,
            )

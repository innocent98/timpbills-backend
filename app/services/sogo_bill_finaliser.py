"""Applies Sogo outcomes to bills transactions (betting funding, later ePIN).

Same rules as gift cards (webhook is the source of truth, a refund is a
separate ``type=refund`` row, a 404 alone never refunds): the shared logic lives
in ``GiftCardFinaliser``; this subclass only changes what happens around the
success transition.
"""

from app.core.logger import log
from app.db.models._enums import TransactionType
from app.db.models.transaction import Transaction
from app.services.epin_service import EpinPackStore
from app.services.gift_card_service import (  # noqa: F401  (re-exported)
    SOGO_TX_TYPES,
    GiftCardFinaliser,
    find_sogo_tx,
)


def notify_epin_ready(tx: Transaction) -> None:
    """Push only, never any card data. A fault is logged and swallowed."""
    try:
        from app.services.notification_service import NotificationEvent
        from app.workers.tasks.notification_tasks import dispatch_delay

        meta = tx.meta or {}
        dispatch_delay(
            user_id=str(tx.user_id),
            user_email="",
            event=NotificationEvent.epin_ready,
            context={
                "network_name": str(meta.get("network_name") or ""),
                "reference": tx.reference,
            },
        )
    except Exception as exc:  # noqa: BLE001
        log.error(
            "notify: epin ready dispatch failed tx=%s err=%s", tx.reference, type(exc).__name__
        )


class SogoBillFinaliser(GiftCardFinaliser):
    def _completed_update(self, tx: Transaction) -> dict:
        if tx.type is TransactionType.epin:
            # The webhook carries no cards. If they were sealed when the order
            # was placed, the order is delivered; otherwise the pack task
            # fetches them (``GET /transactions/{ref}``).
            have = EpinPackStore(self._db).count(tx)
            want = int((tx.meta or {}).get("quantity") or 1)
            if have >= want:
                return {"packs_status": "delivered", "pack_count": have}
            return {"packs_status": "pending"}
        # Nothing to fetch after a betting funding: Sogo credited the account.
        return {}

    def _after_completed(self, tx: Transaction) -> None:
        if tx.type is TransactionType.betting_funding:
            self._notify_funded(tx)
        elif tx.type is TransactionType.epin:
            if (tx.meta or {}).get("packs_status") == "delivered":
                notify_epin_ready(tx)
            else:
                self._enqueue_pack_fetch(tx.reference)

    @staticmethod
    def _enqueue_pack_fetch(reference: str) -> None:
        """A broker fault must never undo the success: the sweep retries."""
        try:
            from app.workers.tasks.sogo_bill_tasks import fetch_epin_packs

            fetch_epin_packs.delay(reference)
        except Exception as exc:  # noqa: BLE001
            log.error("epin: pack fetch enqueue failed tx=%s err=%s", reference, type(exc).__name__)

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

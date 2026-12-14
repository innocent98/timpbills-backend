"""The caller's recent Timpbills recipients (Send to Timpbills screen).

Derived from the caller's own sender-side ``p2p_sent`` rows through their Anchor
book transfer (``counterparty_user_id``); nothing is stored twice. One row per
person, newest first. A person who can no longer receive (deleted, inactive,
anonymised, off Anchor, outside the rollout) is left out, so every returned
``recipient_ref`` is one the send will accept. Phone numbers are masked, ids
never leave the server (the ref hides the id inside a signed token).
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.db.models._enums import BookDirection, BookPurpose, TransactionStatus, TransactionType
from app.db.models.anchor_account import AnchorAccount
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.services.anchor_rollout import anchor_enabled_for
from app.services.p2p_recipient_service import P2PRecipientService, display_name
from app.services.recall_reference import not_return
from app.utils.masking import mask_phone

# Sends that count as "I sent money to this person": not failed, not refunded.
_COUNTED = (
    TransactionStatus.pending,
    TransactionStatus.processing,
    TransactionStatus.success,
)
# Candidate people scanned before the unreachable ones are dropped.
_SCAN = 100


class RecentRecipientsService:
    def __init__(self, db: Session, recipients: P2PRecipientService) -> None:
        self._db = db
        self._recipients = recipients

    def recent(self, caller: User, limit: int) -> list[dict]:
        last = func.max(Transaction.created_at)
        ranked: list[tuple[UUID, datetime]] = (
            self._db.query(AnchorBookTransfer.counterparty_user_id, last)
            .join(Transaction, Transaction.id == AnchorBookTransfer.transaction_id)
            .filter(
                AnchorBookTransfer.user_id == caller.id,
                AnchorBookTransfer.direction == BookDirection.transfer,
                AnchorBookTransfer.purpose == BookPurpose.p2p,
                AnchorBookTransfer.counterparty_user_id.isnot(None),
                AnchorBookTransfer.counterparty_user_id != caller.id,
                Transaction.type == TransactionType.p2p_sent,
                Transaction.status.in_(_COUNTED),
                not_return(Transaction.reference),
            )
            .group_by(AnchorBookTransfer.counterparty_user_id)
            .order_by(last.desc())
            .limit(_SCAN)
            .all()
        )
        if not ranked:
            return []
        ids = [uid for uid, _ in ranked]
        reachable = {
            u.id: u for u in self._recipients.reachable_users(caller.id).filter(User.id.in_(ids)).all()
        }
        account_numbers = dict(
            self._db.query(AnchorAccount.user_id, AnchorAccount.account_number)
            .filter(AnchorAccount.user_id.in_(list(reachable)))
            .all()
        )
        out: list[dict] = []
        for uid, sent_at in ranked:
            user = reachable.get(uid)
            if user is None or not anchor_enabled_for(self._db, user):
                continue
            out.append(
                {
                    "recipient_ref": self._recipients.issue_ref(caller.id, user.id),
                    "name": display_name(user),
                    "phone_masked": mask_phone(user.phone),
                    "account_number": account_numbers.get(user.id),
                    "last_sent_at": sent_at,
                }
            )
            if len(out) >= limit:
                break
        return out

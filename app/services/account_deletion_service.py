"""Account deletion: shared entry point for the public web flow and the
authenticated DELETE /users/me. Starts a reversible soft-delete (the
existing deleted_at tombstone) and schedules PII anonymization for 30 days
later. The ledger is retained; see the anonymization sweep."""

from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from app.core.security import verify_password_async
from app.db.models._enums import UserAccessState
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.services.biometric_revocation import delete_biometric_key
from app.services.card_terminate_service import check_card_for_deletion, close_for_deletion
from app.services.card_terminate_service import enqueue_step as enqueue_card_close
from app.services.notification_service import NotificationEvent
from app.services.pocket_service import (
    close_empty_pockets,
    locked_pocket_deletion_message,
    locked_pockets_with_money,
)
from app.services.token_store import TokenStore
from app.services.user_access_errors import ensure_can_sign_in
from app.utils.email import normalize_email
from app.utils.phone import InvalidPhoneFormat, normalize_to_e164
from app.workers.tasks.notification_tasks import dispatch_delay

GRACE_DAYS = 30
# Virtual cards (plan 4.5): the answers for a card that blocks the deletion.
CARD_DELETION_ERRORS = {
    "CARD_NOT_EMPTY": (
        "Move the money on your virtual card to your balance before deleting your account."
    ),
    "CARD_BUSY": "Your virtual card is busy. Please try again in a few minutes.",
}


POCKET_LOCKED_NOT_EMPTY = "POCKET_LOCKED_NOT_EMPTY"


class PocketLockedNotEmpty(ValueError):
    """The balance is not empty and part of it sits in a locked pocket. Carries
    its own customer message (it names the pocket); ``str()`` is the code, like
    the other deletion refusals, so callers that only know ``ValueError`` still
    work. HTTP status 409."""

    def __init__(self, message: str) -> None:
        super().__init__(POCKET_LOCKED_NOT_EMPTY)
        self.message = message


def _ensure_aware_utc(dt: datetime) -> datetime:
    """Normalize a datetime to timezone-aware UTC.

    SQLite (used in tests) strips tzinfo on round-trip even with
    DateTime(timezone=True); Postgres preserves it. Same helper as
    ``auth_service._ensure_aware_utc`` -- this lets the idempotent-path
    return value stay comparable to the freshly-computed one regardless
    of backend.
    """
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


class AccountDeletionService:
    def __init__(self, *, db: Session, token_store: TokenStore) -> None:
        self._db = db
        self._token_store = token_store

    async def resolve_and_verify(self, *, identifier: str, password: str) -> User:
        # Emails are stored lowercased; canonicalise the email arm so a
        # deletion request with "Example@X.com" matches "example@x.com".
        email = normalize_email(identifier) if "@" in identifier else identifier
        try:
            phone = normalize_to_e164(identifier)
        except InvalidPhoneFormat:
            phone = identifier
        user = self._db.query(User).filter((User.email == email) | (User.phone == phone)).first()
        # One generic error for both "no such user" and "bad password" so the
        # public endpoint cannot be used to enumerate accounts. Note: we
        # resolve even when is_active is False, so a pending-deletion account
        # can still cancel.
        if not user or not await verify_password_async(password, user.password_hash):
            raise ValueError("INVALID_CREDENTIALS")
        return user

    async def request_deletion(self, *, user: User) -> datetime:
        # An already-anonymized user has no PII left to re-tombstone or
        # re-notify -- and the identity is already detached from the
        # ledger. Must be checked before the idempotent early-return below,
        # since that check alone can't distinguish "still in grace" from
        # "already scrubbed" once both timestamps are set.
        if user.anonymized_at is not None:
            raise ValueError("ALREADY_ANONYMIZED")

        # Idempotent: an account already inside the grace window returns its
        # existing schedule without re-stamping or re-notifying.
        if user.deleted_at is not None:
            return _ensure_aware_utc(user.deleted_at) + timedelta(days=GRACE_DAYS)

        # AML Task 5a: a user an admin has limited cannot delete the account
        # (and its records) while that stands. Suspended or closed: the same 403
        # as sign-in; restricted: the same 423 as a payment.
        ensure_can_sign_in(user)
        if user.access_state != UserAccessState.active:
            raise ValueError("ACCOUNT_RESTRICTED")

        # Read the card at Anchor before taking any lock (an HTTP call). It
        # commits, so everything above is re-checked under the user row lock.
        await check_card_for_deletion(self._db, user.id)
        user = (
            self._db.query(User)
            .filter(User.id == user.id)
            .with_for_update()
            .populate_existing()
            .one()
        )
        if user.anonymized_at is not None:
            raise ValueError("ALREADY_ANONYMIZED")
        if user.deleted_at is not None:
            self._db.rollback()
            return _ensure_aware_utc(user.deleted_at) + timedelta(days=GRACE_DAYS)
        ensure_can_sign_in(user)
        if user.access_state != UserAccessState.active:
            raise ValueError("ACCOUNT_RESTRICTED")

        wallet = self._db.query(Wallet).filter(Wallet.user_id == user.id).with_for_update().first()
        if wallet is not None and wallet.balance > 0:
            # Money in a locked pocket needs more than "withdraw your balance":
            # name the pocket and say how to free it (pocket gaps, 2026-12-15).
            seen = datetime.now(UTC)
            locked = locked_pockets_with_money(self._db, user.id, now=seen)
            if locked:
                raise PocketLockedNotEmpty(locked_pocket_deletion_message(locked, seen))
            raise ValueError("WALLET_NOT_EMPTY")

        now = datetime.now(UTC)
        # Virtual cards plan 4.5: a card holding money refuses the deletion
        # (CARD_NOT_EMPTY, or CARD_BUSY while it is being made or closed); an
        # empty card starts closing at Anchor in the same commit.
        closing_card = close_for_deletion(self._db, user.id, now)
        # Savings pockets live inside the balance, so an empty balance means
        # empty pockets: close them in this transaction (pockets plan 4.3,
        # path 6). A cancelled deletion does not reopen them; they were empty.
        close_empty_pockets(self._db, user.id, now=now)
        user.is_active = False
        user.deleted_at = now
        user.tokens_revoked_at = now
        self._db.add(user)
        delete_biometric_key(self._db, user.id)
        self._db.commit()

        if closing_card is not None:
            enqueue_card_close(closing_card)
        await self._token_store.revoke_all(user_id=str(user.id))

        scheduled = now + timedelta(days=GRACE_DAYS)
        dispatch_delay(
            user_id=str(user.id),
            user_email=user.email,
            event=NotificationEvent.account_deletion_requested,
            context={
                "scheduled_date": scheduled.strftime("%d %B %Y"),
                "cancel_url": "https://timpbills.com/delete-account",
            },
        )
        return scheduled

    def cancel_deletion(self, *, user: User) -> None:
        if user.anonymized_at is not None:
            raise ValueError("ALREADY_ANONYMIZED")
        # Only a genuine pending-deletion account may be reactivated here.
        # Without this guard, the public, unauthenticated cancel endpoint
        # could flip is_active back to True on an account disabled for an
        # unrelated reason (e.g. a future admin ban: is_active=False with
        # deleted_at IS NULL) -- resolve_and_verify deliberately resolves
        # inactive users too, so that path alone doesn't protect us.
        if user.deleted_at is None:
            raise ValueError("NOT_PENDING_DELETION")
        user.is_active = True
        user.deleted_at = None
        self._db.add(user)
        self._db.commit()

"""Anonymize accounts soft-deleted at least GRACE_DAYS ago. Scrubs PII from
the users row and deletes PII child rows, but KEEPS the financial ledger
(wallet, transactions, virtual_accounts, wallet_credit_keys) with identity
detached, per AML retention. Idempotent via the anonymized_at marker."""
import asyncio
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.db.models._enums import UserAccessState
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.favourite import Favourite
from app.db.models.inbox_notification import InboxNotification
from app.db.models.kyc_record import KycRecord
from app.db.models.otp import OtpCode
from app.db.models.push_token import PushToken
from app.db.models.user import User
from app.db.models.virtual_account import VirtualAccount
from app.db.models.wallet import Wallet
from app.db.session import SessionLocal
from app.services.account_deletion_service import GRACE_DAYS
from app.services.biometric_revocation import delete_biometric_key
from app.services.own_bank import own_bank_code
from app.workers.celery_app import celery_app

_DELETED_PASSWORD = "!ACCOUNT_DELETED!"  # not a valid hash; never verifies

# CBN AML: keep the encrypted BVN/NIN (and blind indexes) 5 years after closure.
PII_RETENTION_DAYS = 5 * 365 + 1

# Anchor-row columns scrubbed at anonymisation. Kept: customer_id,
# deposit_account_id, account_number, bank_*, status and bvn_phone_ciphertext
# (the last is purged with BVN/NIN by purge_expired_pii).
_ANCHOR_PII_COLUMNS = (
    "address_line1", "city", "state", "postal_code", "kyc_phone",
    "bvn_phone_masked", "account_name", "first_name", "last_name",
    "middle_name", "gender",
)


def _scrub_anchor_row(db: Session, user_id) -> None:
    acct = db.query(AnchorAccount).filter(AnchorAccount.user_id == user_id).first()
    if acct is not None:
        for col in _ANCHOR_PII_COLUMNS:
            setattr(acct, col, None)
        acct.rejection_reason = None
        if acct.deposit_account_id is None and acct.customer_id is None:
            # Nothing exists at Anchor: close the row so opening never resumes
            # (advance and the sweep both ignore frozen). A row with a customer
            # but no stored account id may still own an account at Anchor (a
            # create that timed out), so the freeze step looks it up instead.
            acct.status = AnchorAccountStatus.frozen
            acct.last_error = "account_closed"


async def _freeze_then_close(
    client, deposit_account_id: str | None, customer_id: str | None
) -> str | None:
    """Freeze the stored account, or every account Anchor lists for the
    customer when none is stored. Returns the account id to store (or None)."""
    from app.integrations.anchor.client import shutdown_http

    try:
        if deposit_account_id:
            await client.freeze_account(deposit_account_id, "account_closed")
            return deposit_account_id
        found = await client.list_customer_deposit_accounts(customer_id)
        for account in found:
            await client.freeze_account(account.id, "account_closed")
        return found[0].id if found else None
    finally:
        await shutdown_http()


def _freeze_anchor_accounts(db: Session) -> int:
    """Freeze the Anchor deposit account of every anonymised user not yet
    frozen. Best effort: a failure is logged and the row left unchanged, so the
    next run retries. Never raises."""
    if not settings.ANCHOR_ENABLED:
        return 0
    from app.integrations.anchor.factory import select_anchor_client

    frozen = 0
    try:
        rows = (
            db.query(
                AnchorAccount.user_id,
                AnchorAccount.deposit_account_id,
                AnchorAccount.customer_id,
            )
            .join(User, User.id == AnchorAccount.user_id)
            .filter(User.anonymized_at.isnot(None))
            .filter(
                or_(
                    AnchorAccount.deposit_account_id.isnot(None),
                    AnchorAccount.customer_id.isnot(None),
                )
            )
            .filter(AnchorAccount.status != AnchorAccountStatus.frozen)
            .limit(200)
            .all()
        )
        client = select_anchor_client()
    except Exception:
        db.rollback()
        log.exception("anchor_freeze_failed (lookup)")
        return 0
    for user_id, deposit_id, customer_id in rows:
        try:
            # Hold the row while freezing, so the compliance freeze (Task 5b),
            # which locks the same row, cannot unfreeze between our call and
            # our status update.
            db.query(AnchorAccount).filter(AnchorAccount.user_id == user_id).with_for_update().first()
            stored_id = asyncio.run(_freeze_then_close(client, deposit_id, customer_id))
            # Deletion's freeze replaces ours: drop the compliance claim.
            values: dict = {"status": AnchorAccountStatus.frozen, "compliance_frozen_at": None}
            if deposit_id is None and stored_id is not None:
                values["deposit_account_id"] = stored_id
            db.query(AnchorAccount).filter(AnchorAccount.user_id == user_id).update(values)
            db.commit()
            frozen += 1
        except Exception as exc:
            db.rollback()
            # Type and status only: an Anchor response body could carry PII.
            log.warning(
                "anchor_freeze_failed user_id=%s err=%s status=%s",
                user_id,
                type(exc).__name__,
                getattr(exc, "status", None),
            )
    return frozen


@celery_app.task(name="app.workers.tasks.account_tasks.anonymize_deleted_accounts")
def anonymize_deleted_accounts() -> dict:
    db = SessionLocal()
    try:
        cutoff = datetime.now(UTC) - timedelta(days=GRACE_DAYS)
        users = (
            db.query(User)
            .filter(User.deleted_at <= cutoff)
            .filter(User.anonymized_at.is_(None))
            .limit(200)
            .all()
        )
        count = 0
        for u in users:
            locked = (
                db.query(User).filter(User.id == u.id).with_for_update().one()
            )
            if locked.anonymized_at is not None:
                continue
            # Re-check the deletion state under the lock. The batch snapshot
            # above can go stale if cancel_deletion() committed in between
            # (deleted_at -> None) -- trust the freshly locked row, not the
            # pre-lock query result.
            deleted_at = locked.deleted_at
            if deleted_at is not None and deleted_at.tzinfo is None:
                deleted_at = deleted_at.replace(tzinfo=UTC)
            if deleted_at is None or deleted_at > cutoff:
                continue
            # A held account keeps its records: a restriction or suspension
            # placed during the grace window may be backing an open AML
            # alert, and anonymising would destroy the evidence (Task 5a).
            if locked.access_state != UserAccessState.active:
                log.warning(
                    "anonymize: skipped user=%s held state=%s",
                    locked.id, locked.access_state.value,
                )
                continue
            try:
                # Money can still land via the still-live DVA during the
                # grace window -- the funding webhook's wallet_service.credit
                # does not check account state -- so the request-time
                # zero-balance guard in request_deletion isn't sufficient
                # here. Re-check under lock and skip rather than orphan
                # funds under a scrubbed, unrecoverable identity.
                wallet = (
                    db.query(Wallet)
                    .filter(Wallet.user_id == locked.id)
                    .with_for_update()
                    .first()
                )
                if wallet is not None and wallet.balance > 0:
                    log.warning(
                        "anonymize: skipped user=%s with non-zero balance=%s",
                        locked.id, wallet.balance,
                    )
                    continue
                # Delete PII child rows.
                db.query(PushToken).filter(PushToken.user_id == locked.id).delete()
                # Saved send targets: theirs, and other people's pointing at them.
                db.query(Favourite).filter(
                    (Favourite.user_id == locked.id)
                    | (Favourite.counterparty_user_id == locked.id)
                ).delete(synchronize_session=False)
                # A third party may have saved this user's Timpbills number as a
                # plain bank favourite (name from the NIP name enquiry). The
                # account's bank is the row's stored code, or the configured own
                # bank when none is stored (same rule as app/services/own_bank.py),
                # so the same digits at another bank (someone else) are kept.
                own = (
                    db.query(AnchorAccount.account_number, AnchorAccount.bank_code)
                    .filter(AnchorAccount.user_id == locked.id)
                    .first()
                )
                if own is not None and own.account_number:
                    db.query(Favourite).filter(
                        Favourite.kind == "bank",
                        Favourite.bank_code == (own.bank_code or own_bank_code()),
                        Favourite.account_number == own.account_number,
                    ).delete(synchronize_session=False)
                # In-app inbox: bodies carry names, numbers and amounts.
                db.query(InboxNotification).filter(
                    InboxNotification.user_id == locked.id
                ).delete(synchronize_session=False)
                delete_biometric_key(db, locked.id)
                db.query(OtpCode).filter(OtpCode.user_id == locked.id).delete()
                db.query(KycRecord).filter(KycRecord.user_id == locked.id).delete()
                # Detach the DVA from Paystack identity but keep the row. The
                # column is NOT NULL (see VirtualAccount.paystack_customer_code),
                # so we set a non-functional placeholder rather than nulling it.
                for va in db.query(VirtualAccount).filter(
                    VirtualAccount.user_id == locked.id
                ):
                    va.paystack_customer_code = f"deleted-{locked.id}"
                # Scrub the user row (keep id + retained-ledger FKs).
                locked.email = f"deleted-{locked.id}@deleted.invalid"
                locked.phone = f"deleted:{locked.id}"
                locked.full_name = "Deleted User"
                locked.password_hash = _DELETED_PASSWORD
                locked.pin_hash = None
                locked.date_of_birth = None
                locked.gender = None
                locked.address = None
                locked.avatar_url = None
                # referral_code is NOT NULL + unique (VARCHAR(8)) and is exposed
                # via the public referral share URL / queryable by exact match,
                # so leaving the real value is a residual identity linkage.
                # Derived from locked.id (not the random generate_referral_code
                # path, which could collide with a live user's code) so the
                # placeholder is deterministic and fits the column's uniqueness
                # guarantee without touching the DB to check for collisions.
                locked.referral_code = f"d{locked.id.hex[:7]}"
                now = datetime.now(UTC)
                locked.anonymized_at = now
                # BVN/NIN ciphertext + blind indexes stay for AML until this date.
                locked.pii_purge_after = now + timedelta(days=PII_RETENTION_DAYS)
                _scrub_anchor_row(db, locked.id)
                db.commit()
                count += 1
            except Exception as exc:
                # Never let one bad row (e.g. a rare referral_code placeholder
                # unique-collision) abort the whole batch. Discard partial
                # state; the next tick retries this user.
                db.rollback()
                log.warning(
                    "anonymize: skipped user=%s due to error: %s", locked.id, exc,
                )
                continue
        # After the scrub commits, so a slow or failing Anchor never blocks
        # anonymisation; also retries freezes that failed on an earlier run.
        _freeze_anchor_accounts(db)
        return {"anonymized": count}
    finally:
        db.close()


@celery_app.task(name="app.workers.tasks.account_tasks.purge_expired_pii")
def purge_expired_pii() -> dict:
    """Null the retained BVN/NIN (ciphertext + blind index) and the Anchor
    BVN-phone ciphertext once the 5-year AML retention has lapsed."""
    db = SessionLocal()
    try:
        now = datetime.now(UTC)
        users = (
            db.query(User)
            .filter(User.pii_purge_after.isnot(None))
            .filter(User.pii_purge_after < now)
            .limit(500)
            .all()
        )
        for u in users:
            u.bvn_ciphertext = None
            u.bvn_bidx = None
            u.nin_ciphertext = None
            u.nin_bidx = None
            u.pii_purge_after = None
            acct = db.query(AnchorAccount).filter(AnchorAccount.user_id == u.id).first()
            if acct is not None:
                acct.bvn_phone_ciphertext = None
        db.commit()
        return {"purged": len(users)}
    finally:
        db.close()

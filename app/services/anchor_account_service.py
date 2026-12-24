"""Anchor account-opening state machine.

Takes a user with an encrypted BVN to an active Anchor SAVINGS account with a
Providus NUBAN. `advance` runs steps until the account must wait (Anchor still
deciding, number not ready, backoff pending, or a state that needs the user).

Locking follows KycService.confirm_verification: the row is locked to read and
decide, the lock is released (commit) before every Anchor HTTP call, and the
row is locked again afterwards and re-checked so a concurrent advance that
already moved it wins and our stale result is discarded.

In-flight claim: before any Anchor call `advance` takes `lease_until` (now + 90 s)
under the row lock; a concurrent advance that sees a live lease returns the row
unchanged. The lease is refreshed per step and always cleared on exit.

Phone hand-off contract (Task 6 confirm): after the user re-verifies the BVN
phone, the endpoint calls update_customer_phone and verify_customer_tier2
itself, sets `kyc_phone` to the BVN phone and sets status `kyc_pending`
directly. If the tier-2 resubmit fails transiently after the phone update, it
sets `customer_pending` instead and the state machine retries the verify (the
precheck then passes because `kyc_phone` is the BVN phone). The precheck compares the BVN phone with
`kyc_phone` when set, else with the login phone.

Never log or store a BVN here. Anchor echoes the full BVN on customer reads, so
no Anchor response body is ever logged or persisted; only status and detail.
"""

import hmac
import re
import secrets
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.core.pii_access import PiiMissing, read_bvn
from app.core.pii_crypto import blind_index, decrypt_pii, encrypt_pii
from app.core.security import hash_pin_async, verify_pin_async
from app.db.models.anchor_account import AnchorAccount
from app.db.models.anchor_account import AnchorAccountStatus as S
from app.db.models.kyc_record import KycRecord
from app.db.models.otp import OtpCode, OtpPurpose
from app.db.models.user import KycLevel, User
from app.integrations.anchor.errors import (
    AnchorBvnInUse,
    AnchorEmailInUse,
    AnchorError,
    AnchorKycAlreadySubmitted,
    AnchorKycRequired,
    AnchorMasterUnfunded,
    AnchorUnavailable,
)
from app.integrations.anchor.schemas import Customer, CustomerInput, redact_digits
from app.schemas.anchor_account import AddressIn
from app.services.auth_service import _check_otp_cooldown, _is_expired
from app.utils.phone import InvalidPhoneFormat, normalize_to_e164

# Minutes to wait after the 1st..4th consecutive kyc_error. A further failure
# leaves the row in kyc_error with no next attempt (needs ops) and logs
# anchor_account_stuck at ERROR.
_EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
BACKOFF_MINUTES = (2, 5, 15, 60)
_MAX_STEPS = 8
LEASE_SECONDS = 90
# A verify Anchor accepted but left `unverified` this long is resubmitted.
VERIFY_START_TIMEOUT = timedelta(hours=24)
_NO_ACTION = {S.active, S.frozen, S.kyc_rejected}
_REVERIFY_STATUSES = {"rejected"}
_REJECT_STATUSES = {"rejected", "manualReview", "reenter_information"}


_OTP_MAX_ATTEMPTS = 3

# L5: how many times a row may release its retyped BVN after an Anchor rejection.
MAX_L5_REENTRIES = 2
# Words in Anchor's rejection detail that mean "the identity we sent does not
# match the BVN record": the only rejections a retyped BVN can fix.
_IDENTITY_MISMATCH_HINTS = (
    "bvn",
    "date of birth",
    "dob",
    "identity",
    "mismatch",
    "does not match",
    "not match",
)


class AnchorAccountNotFound(LookupError):
    pass


class NotInPhoneReverify(Exception):
    """The row is missing or not in `phone_reverify`."""


class PhoneRequired(Exception):
    """No BVN phone is known and the caller supplied none."""


class InvalidPhone(Exception):
    """The phone is not a valid Nigerian number."""


class OtpSendFailed(Exception):
    """The SMS provider rejected the send; the code was discarded."""


class OtpInvalid(Exception):
    """No active code for this purpose, or the code is wrong."""


class OtpExpired(Exception):
    pass


class OtpAttemptsExceeded(Exception):
    pass


class AccountBusy(Exception):
    """Another worker holds the row's lease."""


class AnchorPhoneUpdateUnavailable(Exception):
    """Anchor could not be reached to update the phone; nothing was consumed."""


class ActivationTierTooLow(Exception):
    """Tier 0/1 users verify their BVN through the normal KYC step instead."""


class ActivationAlreadyDone(Exception):
    """The user already has a stored BVN: the account is, or is being, opened."""


def _is_fixable_reason(reason: str | None) -> bool:
    """An Anchor rejection the user can fix by retyping the BVN."""
    text = (reason or "").lower()
    return text == "bvn_in_use" or any(hint in text for hint in _IDENTITY_MISMATCH_HINTS)


def l5_needs_support(row: "AnchorAccount | None") -> bool:
    """An L5 row that is terminal: re-entries spent, or rejected for a reason
    retyping cannot fix (support must look at it)."""
    if row is None or row.bvn_source != "l5":
        return False
    if (row.l5_reentries or 0) > MAX_L5_REENTRIES:
        return True
    return row.status == S.kyc_rejected and not _is_fixable_reason(row.rejection_reason)


class ActivationNeedsSupport(Exception):
    """This row used up its L5 re-entries: ops must look before another try."""


class ActivationBvnMismatch(Exception):
    """The typed BVN does not match the BVN the user verified with (or none passed)."""


class ActivationBvnInUse(Exception):
    """Another user already holds this BVN (blind index)."""


class ActivationProfileIncomplete(Exception):
    """Details the Anchor account needs are still missing; nothing was stored."""

    def __init__(self, fields: list[str]) -> None:
        super().__init__("PROFILE_INCOMPLETE")
        self.fields = fields


class ActivationAttemptsExceeded(Exception):
    """Five wrong BVNs today."""


ACTIVATION_WRONG_LIMIT = 5
_LAGOS = ZoneInfo("Africa/Lagos")


def _activation_key(user_id: UUID) -> str:
    return f"anchor:activate:wrong:{user_id}:{datetime.now(_LAGOS).date().isoformat()}"


async def activation_reserve_attempt(redis: Any, user_id: UUID) -> None:
    """Take one of today's (Lagos day) five activation slots, atomically.

    INCR returns this attempt's ordinal, so two concurrent requests can never
    both read "4" and both pass. A sixth ordinal is refused and handed back.
    Redis trouble fails closed: the same 429 as an exhausted cap.
    """
    key = _activation_key(user_id)
    try:
        async with redis.pipeline(transaction=True) as pipe:
            pipe.incr(key)
            pipe.expire(key, 2 * 86400, nx=True)
            used = int((await pipe.execute())[0])
    except Exception as exc:  # noqa: BLE001
        log.warning("anchor activate: throttle unavailable err=%s", type(exc).__name__)
        raise ActivationAttemptsExceeded() from None
    if used > ACTIVATION_WRONG_LIMIT:
        await activation_release_attempt(redis, user_id)
        raise ActivationAttemptsExceeded()


async def activation_release_attempt(redis: Any, user_id: UUID) -> None:
    """Hand a slot back (success, idempotent retry, or an error that is not a
    wrong-BVN guess). Best effort: a Redis error only costs the user one slot."""
    try:
        await redis.decr(_activation_key(user_id))
    except Exception as exc:  # noqa: BLE001
        log.warning("anchor activate: could not release attempt err=%s", type(exc).__name__)


def passed_bvn_tail(db: Session, user_id: UUID) -> str | None:
    """Last 2 digits of the latest passed BVN record's masked id, or None when
    there is no such record or it does not yield exactly 2 trailing digits."""
    masked = db.execute(
        select(KycRecord.masked_id)
        .where(
            KycRecord.user_id == user_id,
            KycRecord.verification_type == "bvn",
            KycRecord.status == "success",
        )
        .order_by(KycRecord.created_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    tail = "".join(ch for ch in (masked or "") if ch.isdigit())[-2:]
    return tail if len(tail) == 2 else None


def normalize_phone(raw: str) -> str:
    """Local 0XXXXXXXXXX from +234..., 234..., +2340... or 0... forms."""
    d = re.sub(r"\D", "", raw or "")
    if d.startswith("234") and len(d) >= 13:
        return "0" + d[3:].lstrip("0")
    if len(d) == 10:
        return "0" + d
    return d


def map_gender(raw: str | None) -> str | None:
    g = (raw or "").strip().lower()
    if g in ("male", "m"):
        return "Male"
    if g in ("female", "f"):
        return "Female"
    return None


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _now() -> datetime:
    return datetime.now(UTC)


def _split_name(full_name: str) -> tuple[str, str, str | None]:
    parts = (full_name or "").split()
    if not parts:
        return "Customer", "Customer", None
    if len(parts) == 1:
        return parts[0], parts[0], None
    middle = " ".join(parts[1:-1]) or None
    return parts[0], parts[-1], middle


class AnchorAccountService:
    def __init__(self, db: Session, client: Any) -> None:
        self._db = db
        self._client = client

    # ── public ───────────────────────────────────────────────────────────
    def ensure_row(
        self, user: User, *, address: AddressIn | None, gender: str | None
    ) -> AnchorAccount:
        """Create or update the user's row (committed). Does not touch state
        beyond what the new inputs are; `advance` moves it on."""
        row = self._db.execute(
            select(AnchorAccount).where(AnchorAccount.user_id == user.id)
        ).scalar_one_or_none()
        if row is None:
            row = AnchorAccount(user_id=user.id, status=S.awaiting_bvn, attempts=0)
            self._db.add(row)
        if address is not None:
            row.address_line1 = address.line1
            row.city = address.city
            row.state = address.state
            row.postal_code = address.postal_code
        mapped = map_gender(gender)
        if mapped is not None:
            row.gender = mapped
        self._db.commit()
        self._db.refresh(row)
        return row

    def activate_existing(
        self, user: User, bvn: str, gender: str | None, address: AddressIn | None
    ) -> AnchorAccount:
        """L5: a tier 2/3 user with no stored BVN opens an Anchor account by
        retyping the BVN, no new selfie. The caller enqueues `open_anchor_account`.

        The typed BVN is checked against the last 2 digits of the latest passed
        BVN record and the DOB already held; Anchor's own TIER_2 check follows.
        Nothing is stored until every check passes. Never logs the BVN."""
        # Serialise against a second activation or a KYC confirm racing on the user.
        self._db.execute(
            select(User.id)
            .where(User.id == user.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one()
        if user.kyc_level not in (KycLevel.tier_2, KycLevel.tier_3):
            raise ActivationTierTooLow()
        if l5_needs_support(
            self._db.execute(
                select(AnchorAccount).where(AnchorAccount.user_id == user.id)
            ).scalar_one_or_none()
        ):
            raise ActivationNeedsSupport()
        if user.bvn_bidx:
            if hmac.compare_digest(user.bvn_bidx.encode(), blind_index(bvn).encode()):
                # Retry of an activation whose response was lost.
                return self.ensure_row(user, address=None, gender=None)
            raise ActivationAlreadyDone()
        tail = passed_bvn_tail(self._db, user.id)
        if tail is None or not hmac.compare_digest(bvn[-2:].encode(), tail.encode()):
            raise ActivationBvnMismatch()
        row = self._db.execute(
            select(AnchorAccount).where(AnchorAccount.user_id == user.id)
        ).scalar_one_or_none()
        missing: list[str] = []
        if user.date_of_birth is None:
            missing.append("date_of_birth")
        if not (map_gender(user.gender) or (row and row.gender) or map_gender(gender)):
            missing.append("gender")
        if not (row and row.address_line1 and row.city and row.state) and address is None:
            missing.append("address")
        bidx = blind_index(bvn)
        taken = self._db.execute(
            select(User.id).where(User.bvn_bidx == bidx, User.id != user.id)
        ).first()
        if taken is not None:
            raise ActivationBvnInUse()
        if missing:
            raise ActivationProfileIncomplete(missing)
        user.bvn_ciphertext = encrypt_pii(bvn)
        user.bvn_bidx = bidx
        if gender and not user.gender:
            user.gender = gender.lower()
        try:
            row = self.ensure_row(user, address=address, gender=gender)
            row.bvn_source = "l5"
            if row.status == S.kyc_rejected:
                # Retry after an Anchor rejection released the old BVN: reuse the
                # row (and its Anchor customer) and run the verification again.
                row.status = S.awaiting_bvn
                row.rejection_reason = None
                row.kyc_submitted_at = None
                # attempts is NOT reset: re-entry must not buy fresh paid retries.
                self._clear_error(row, reset_attempts=False)
            self._db.commit()
            self._db.refresh(row)
            return row
        except IntegrityError:  # lost a race on the unique blind index
            self._db.rollback()
            raise ActivationBvnInUse() from None

    async def advance(self, user_id: UUID) -> AnchorAccount:
        acct = self._lock(user_id)
        user = self._db.get(User, user_id)
        if user is not None and (user.deleted_at is not None or user.anonymized_at is not None):
            # Defence in depth: a closed or closing account never opens at Anchor.
            self._db.commit()
            self._db.refresh(acct)
            return acct
        if acct.lease_until is not None and _aware(acct.lease_until) > _now():
            self._db.commit()  # another worker owns the row
            self._db.refresh(acct)
            return acct
        if self._handler(acct) is None:
            self._db.commit()
            self._db.refresh(acct)
            return acct
        acct.lease_until = _now() + timedelta(seconds=LEASE_SECONDS)
        self._db.commit()
        try:
            for _ in range(_MAX_STEPS):
                acct = self._lock(user_id)
                handler = self._handler(acct)
                if handler is None:
                    break
                acct.lease_until = _now() + timedelta(seconds=LEASE_SECONDS)
                self._db.commit()
                try:
                    if not await handler(acct):
                        break
                except AnchorAccountNotFound:
                    raise
                except Exception as exc:  # noqa: BLE001
                    # Anything that is not an AnchorError (those are handled in
                    # the steps): back off like any other failure. Only the
                    # type is kept; str(exc) and tracebacks can carry PII.
                    self._db.rollback()
                    name = type(exc).__name__
                    log.error("anchor_account_step_failed user_id=%s err=%s", user_id, name)
                    self._enter_error(self._lock(user_id), name)
                    break
        finally:
            self._db.rollback()
            acct = self._lock(user_id)
            acct.lease_until = None
            self._db.commit()
        self._db.refresh(acct)
        return acct

    def _user_gone(self, user_id: UUID) -> bool:
        """True when the user was deleted or anonymised while an Anchor call
        was in flight. Read as columns so a stale ORM object cannot hide it."""
        row = self._db.execute(
            select(User.deleted_at, User.anonymized_at).where(User.id == user_id)
        ).one_or_none()
        return row is None or row[0] is not None or row[1] is not None

    def _stop_if_gone(
        self,
        acct: AnchorAccount,
        user_id: UUID,
        *,
        customer_id: str | None = None,
        deposit_id: str | None = None,
    ) -> bool:
        """Re-check after an Anchor call. When the user is gone, write nothing
        about identity (the row was scrubbed). Opaque Anchor ids that this call
        just created are recorded so the freeze job can find and close them."""
        if not self._user_gone(user_id):
            return False
        adopted = False
        if customer_id and acct.customer_id is None:
            acct.customer_id, adopted = customer_id, True
        if deposit_id and acct.deposit_account_id is None:
            acct.deposit_account_id, adopted = deposit_id, True
        if adopted and acct.status == S.frozen:
            # Re-open the closed row so the freeze job (which skips frozen)
            # sweeps the account that appeared after the scrub.
            acct.status = S.account_pending
        self._db.commit()
        return True

    def _user(self, user_id: UUID) -> User:
        user = self._db.get(User, user_id)
        if user is None:
            raise AnchorAccountNotFound(str(user_id))
        return user

    # ── plumbing ─────────────────────────────────────────────────────────
    def _lock(self, user_id: UUID) -> AnchorAccount:
        acct = (
            self._db.execute(
                select(AnchorAccount)
                .where(AnchorAccount.user_id == user_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            .scalars()
            .one_or_none()
        )
        if acct is None:
            raise AnchorAccountNotFound(str(user_id))
        return acct

    def _handler(self, acct: AnchorAccount) -> Callable[[AnchorAccount], Awaitable[bool]] | None:
        st = acct.status
        if st == S.phone_reverify:
            # Parked by our own precheck (no Anchor reason, BVN phone known):
            # nothing for the user to do, the phone is sent to Anchor for them.
            if acct.rejection_reason is None and acct.bvn_phone_ciphertext:
                return self._resume_after_phone_precheck
            return None
        if st in _NO_ACTION:
            return None
        if st == S.kyc_error:
            if acct.attempts > len(BACKOFF_MINUTES):
                return None  # stuck, needs ops
            if acct.next_attempt_at is not None and _aware(acct.next_attempt_at) > _now():
                return None
            return self._customer_pending if acct.customer_id is None else self._kyc_pending
        handlers: dict[S, Callable[[AnchorAccount], Awaitable[bool]]] = {
            S.awaiting_bvn: self._awaiting_bvn,
            S.customer_pending: self._customer_pending,
            S.kyc_pending: self._kyc_pending,
            S.account_pending: self._account_pending,
            S.number_pending: self._number_pending,
        }
        return handlers.get(st)

    def _enter_error(self, acct: AnchorAccount, reason: str) -> None:
        acct.status = S.kyc_error
        acct.attempts = (acct.attempts or 0) + 1
        acct.last_error = redact_digits(reason)
        if acct.attempts <= len(BACKOFF_MINUTES):
            acct.next_attempt_at = _now() + timedelta(minutes=BACKOFF_MINUTES[acct.attempts - 1])
        else:
            acct.next_attempt_at = None
            self._log_stuck(acct, reason)
        self._db.commit()

    @staticmethod
    def _refused(step: str, exc: AnchorError, seen: str | None) -> str:
        """``last_error`` for a refusal, with Anchor's own reason: without it a
        412 cannot be told from any other. Only for steps whose request holds no
        personal data (ids and a product name); long digit runs and email
        addresses are masked anyway. Logged only when it changes, because the
        sweep retries every two minutes."""
        reason = _EMAIL.sub("[redacted]", redact_digits(exc.detail or ""))[:200]
        text = f"{step}_failed status={exc.status} {reason}".strip()
        if text != seen:
            log.error("anchor_account_refused %s", text)
        return text

    @staticmethod
    def _log_stuck(acct: AnchorAccount, reason: str) -> None:
        log.error(
            "anchor_account_stuck user_id=%s status=%s attempts=%s reason=%s",
            acct.user_id,
            acct.status.value,
            acct.attempts,
            reason,
        )

    def _clear_error(self, acct: AnchorAccount, *, reset_attempts: bool) -> None:
        acct.last_error = None
        acct.next_attempt_at = None
        if reset_attempts:
            acct.attempts = 0

    # ── steps (each returns True when state advanced and the loop goes on) ─
    async def _awaiting_bvn(self, acct: AnchorAccount) -> bool:
        user = self._user(acct.user_id)
        gender = acct.gender or map_gender(user.gender)
        if not (
            user.bvn_ciphertext
            and acct.address_line1
            and acct.city
            and acct.state
            and gender
            and user.date_of_birth
        ):
            return False
        acct.status = S.customer_pending
        self._db.commit()
        return True

    async def _resume_after_phone_precheck(self, acct: AnchorAccount) -> bool:
        acct.status = S.customer_pending if acct.customer_id else S.awaiting_bvn
        self._clear_error(acct, reset_attempts=False)
        self._db.commit()
        return True

    async def _customer_pending(self, acct: AnchorAccount) -> bool:
        user = self._user(acct.user_id)
        expected = acct.status
        if acct.customer_id is None:
            return await self._create_customer(acct, user, expected)
        return await self._verify(acct, user, expected)

    async def _create_customer(self, acct: AnchorAccount, user: User, expected: S) -> bool:
        first, last, middle = _split_name(user.full_name)
        phone = normalize_phone(acct.kyc_phone or self._bvn_phone(acct) or user.phone)
        inp = CustomerInput(
            first_name=acct.first_name or first,
            last_name=acct.last_name or last,
            middle_name=acct.middle_name if acct.first_name else middle,
            email=user.email,
            phone_local=phone,
            address_line1=acct.address_line1,
            city=acct.city,
            state=acct.state,
            postal_code=acct.postal_code,
            user_ref=str(user.id),
        )
        email, user_id = user.email, user.id
        self._db.commit()  # release the lock before HTTP

        customer: Customer | None = None
        error: str | None = None
        try:
            customer = await self._client.create_customer(inp)
        except AnchorEmailInUse:
            try:
                customer = await self._client.find_customer(email=email, user_ref=str(user_id))
            except AnchorError as exc:
                error = f"find_customer_failed status={exc.status}"
            else:
                if customer is None:
                    error = "customer_exists_unlinked"
        except AnchorError as exc:
            error = f"create_customer_failed status={exc.status}"

        acct = self._lock(user_id)
        if self._stop_if_gone(acct, user_id, customer_id=customer.id if customer else None):
            return False
        if acct.status != expected or acct.customer_id is not None:
            return False
        if error is not None or customer is None:
            self._enter_error(acct, error or "create_customer_failed")
            if error == "customer_exists_unlinked":
                self._log_stuck(acct, error)
            return False
        acct.customer_id = customer.id
        acct.kyc_phone = phone
        acct.status = S.customer_pending
        self._clear_error(acct, reset_attempts=False)
        self._db.commit()  # persist the customer id immediately
        return True

    @staticmethod
    def _bvn_phone(acct: AnchorAccount) -> str | None:
        """The phone on the user's BVN record, in local form, or None when the
        record has none."""
        if not acct.bvn_phone_ciphertext:
            return None
        return normalize_phone(decrypt_pii(acct.bvn_phone_ciphertext))

    async def _verify(self, acct: AnchorAccount, user: User, expected: S) -> bool:
        # L3(a): Anchor wants the phone given at customer creation to match the
        # phone on the BVN record, or it may reject the verification and burn a
        # paid KYC check. When they differ we send Anchor the BVN's own phone (it
        # is on the record we already hold, so it matches by construction). The
        # user never needs to reach that phone and the login phone stays as is.
        bvn_phone = self._bvn_phone(acct)
        if bvn_phone is not None and bvn_phone != normalize_phone(acct.kyc_phone or user.phone):
            customer_id, user_id = acct.customer_id, user.id
            self._db.commit()  # release the lock before HTTP
            update_error: str | None = None
            try:
                await self._client.update_customer_phone(customer_id, bvn_phone)
            except AnchorKycAlreadySubmitted:
                pass  # too late to change the phone: go on to the verify below
            except AnchorError as exc:
                update_error = f"update_phone_failed status={exc.status}"
            acct = self._lock(user_id)
            if self._stop_if_gone(acct, user_id):
                return False
            if acct.status != expected or acct.customer_id != customer_id:
                return False
            if update_error is not None:
                self._enter_error(acct, update_error)
                return False
            acct.kyc_phone = bvn_phone
            self._db.commit()
        gender = acct.gender or map_gender(user.gender)
        dob: date = user.date_of_birth
        bvn = read_bvn(user, purpose="anchor_kyc_verify")
        customer_id, user_id = acct.customer_id, user.id
        self._db.commit()  # release the lock before HTTP

        outcome: str | None = None  # None = submitted
        try:
            await self._client.verify_customer_tier2(
                customer_id, bvn=bvn, date_of_birth=dob, gender=gender
            )
        except AnchorKycAlreadySubmitted:
            pass
        except AnchorBvnInUse:
            outcome = "bvn_in_use"
        except AnchorMasterUnfunded:
            outcome = "master_unfunded"
        except AnchorUnavailable as exc:
            outcome = f"verify_unavailable status={exc.status}"
        except AnchorError as exc:
            # Status only: this request carries the BVN, date of birth and
            # gender, so Anchor's reply may repeat them.
            outcome = f"verify_failed status={exc.status}"
        finally:
            del bvn

        acct = self._lock(user_id)
        if self._stop_if_gone(acct, user_id):
            return False
        if acct.status != expected or acct.customer_id != customer_id:
            return False
        if outcome == "bvn_in_use":
            acct.status = S.kyc_rejected
            acct.rejection_reason = "bvn_in_use"
            self._release_l5_bvn(acct, reason="bvn_in_use")
            self._clear_error(acct, reset_attempts=acct.bvn_source != "l5")
            self._db.commit()
            return False
        if outcome is not None:
            self._enter_error(acct, outcome)
            return False
        acct.status = S.kyc_pending
        acct.kyc_submitted_at = _now()
        self._clear_error(acct, reset_attempts=False)
        self._db.commit()
        return True

    def _release_l5_bvn(self, acct: AnchorAccount, *, reason: str) -> bool:
        """An Anchor rejection of a BVN the user retyped (L5).

        ``bvn_in_use`` or a BVN / DOB / identity mismatch means that BVN is not
        proven theirs: it is ALWAYS released (and counted in ``l5_reentries``),
        also past the cap. Once the count exceeds ``MAX_L5_REENTRIES`` the row
        is terminal: ERROR ``anchor_l5_rejected_needs_ops`` and
        ``activate_existing`` refuses further attempts. Any other rejection is
        terminal at once (same alert, ``activate_existing`` refuses) and ALSO
        releases the BVN, without counting. Same commit as the
        status change (caller commits). Never for phase 2 rows. True when released."""
        if acct.bvn_source != "l5":
            return False
        if not _is_fixable_reason(reason):
            # Terminal for a reason the user cannot fix by retyping. The BVN is
            # released in this same commit so a missed keyword match never
            # leaves it squatting on someone's identity.
            log.error(
                "anchor_l5_rejected_needs_ops user_id=%s reentries=%s fixable=False",
                acct.user_id,
                acct.l5_reentries or 0,
            )
            user = self._user(acct.user_id)
            user.bvn_ciphertext = None
            user.bvn_bidx = None
            return True
        acct.l5_reentries = (acct.l5_reentries or 0) + 1
        user = self._user(acct.user_id)
        user.bvn_ciphertext = None
        user.bvn_bidx = None
        if acct.l5_reentries > MAX_L5_REENTRIES:
            log.error(
                "anchor_l5_rejected_needs_ops user_id=%s reentries=%s fixable=True",
                acct.user_id,
                acct.l5_reentries,
            )
        return True

    async def _kyc_pending(self, acct: AnchorAccount) -> bool:
        expected, customer_id, user_id = acct.status, acct.customer_id, acct.user_id
        self._db.commit()
        customer: Customer | None = None
        error: str | None = None
        try:
            customer = await self._client.get_customer(customer_id)
        except AnchorError as exc:
            error = f"get_customer_failed status={exc.status}"

        acct = self._lock(user_id)
        if self._stop_if_gone(acct, user_id):
            return False
        if acct.status != expected or acct.customer_id != customer_id:
            return False
        if error is not None or customer is None:
            self._enter_error(acct, error or "get_customer_failed")
            return False
        status = customer.verification_status
        detail = redact_digits(customer.detail or "")[:500]
        if status == "approved":  # level is ignored: approved customers report TIER_1
            acct.status = S.account_pending
            self._clear_error(acct, reset_attempts=True)
        elif status in _REVERIFY_STATUSES and "phone" in detail.lower():
            acct.status = S.phone_reverify
            acct.rejection_reason = detail
            self._clear_error(acct, reset_attempts=True)
        elif status in _REJECT_STATUSES:
            acct.status = S.kyc_rejected
            acct.rejection_reason = detail or status
            self._release_l5_bvn(acct, reason=detail)
            self._clear_error(acct, reset_attempts=acct.bvn_source != "l5")
        elif status == "error":
            self._enter_error(acct, "kyc_status_error")
            return False
        elif status == "unverified" and expected == S.kyc_error:
            # Verify never landed (timeout or master unfunded): submit again.
            acct.status = S.customer_pending
            self._db.commit()
            return True
        elif (
            status == "unverified"
            and expected == S.kyc_pending
            and acct.kyc_submitted_at is not None
            and _now() - _aware(acct.kyc_submitted_at) > VERIFY_START_TIMEOUT
        ):
            # Anchor accepted the verify but never started it: send it back
            # through the backoff path, which resubmits the verification.
            self._enter_error(acct, "verify_not_started")
            return False
        else:  # pending / unverified / anything newer: keep waiting
            if expected == S.kyc_error:
                acct.status = S.kyc_pending
                self._clear_error(acct, reset_attempts=False)
            self._db.commit()
            return False
        self._db.commit()
        return acct.status == S.account_pending

    async def _account_pending(self, acct: AnchorAccount) -> bool:
        customer_id, user_id, seen = acct.customer_id, acct.user_id, acct.last_error
        if acct.deposit_account_id:
            acct.status = S.number_pending
            self._db.commit()
            return True
        self._db.commit()
        deposit = None
        error: str | None = None
        kyc_required = False
        try:
            # A create that timed out may still have landed: reuse any existing
            # account for this customer before creating another.
            existing = await self._client.list_customer_deposit_accounts(customer_id)
            deposit = existing[0] if existing else None
            if deposit is None:
                deposit = await self._client.create_deposit_account(customer_id)
        except AnchorKycRequired:
            kyc_required = True
        except AnchorError as exc:
            error = self._refused("create_deposit_account", exc, seen)

        acct = self._lock(user_id)
        if self._stop_if_gone(acct, user_id, deposit_id=deposit.id if deposit else None):
            return False
        if acct.status != S.account_pending or acct.customer_id != customer_id:
            return False
        if kyc_required:
            acct.status = S.kyc_pending
            self._db.commit()
            return False
        if deposit is None:
            acct.last_error = error
            self._db.commit()
            return False
        acct.deposit_account_id = deposit.id
        acct.status = S.number_pending
        self._clear_error(acct, reset_attempts=True)
        self._db.commit()
        return True

    async def _number_pending(self, acct: AnchorAccount) -> bool:
        deposit_id, user_id, seen = acct.deposit_account_id, acct.user_id, acct.last_error
        self._db.commit()
        numbers = None
        error: str | None = None
        try:
            numbers = await self._client.get_account_numbers(deposit_id)
        except AnchorError as exc:
            error = self._refused("get_account_numbers", exc, seen)

        acct = self._lock(user_id)
        if self._stop_if_gone(acct, user_id):
            return False
        if acct.status != S.number_pending or acct.deposit_account_id != deposit_id:
            return False
        active = next((n for n in numbers or [] if n.status.upper() == "ACTIVE"), None)
        if active is None:
            acct.last_error = error
            self._db.commit()
            return False
        acct.account_number = active.account_number
        acct.account_name = active.account_name
        acct.bank_name = active.bank_name
        acct.bank_code = active.bank_code
        acct.status = S.active
        self._clear_error(acct, reset_attempts=True)
        self._db.commit()
        self._enqueue_migration(user_id)
        self._notify_opened(acct)
        return False

    def _enqueue_migration(self, user_id: UUID) -> None:
        """L10: moving the wallet (and any balance) to Anchor is its own task,
        queued after the status commit. A lost enqueue is safe: the wallet just
        stays on Paystack until ``scripts/migrate_wallets_to_anchor.py`` picks
        the account up (it covers every active account)."""
        try:
            from app.workers.tasks.anchor_tasks import migrate_wallet_to_anchor  # noqa: PLC0415

            migrate_wallet_to_anchor.delay(str(user_id))
        except Exception as exc:  # noqa: BLE001 - the batch script is the backstop
            log.warning(
                "anchor_migration: enqueue failed user=%s err=%s", user_id, type(exc).__name__
            )

    def _notify_opened(self, acct: AnchorAccount) -> None:
        from app.services.notification_service import NotificationEvent  # noqa: PLC0415
        from app.workers.tasks.notification_tasks import dispatch_delay  # noqa: PLC0415

        try:
            user = self._user(acct.user_id)
            dispatch_delay(
                user_id=str(user.id),
                user_email=user.email,
                event=NotificationEvent.anchor_account_opened,
                context={
                    "account_number": acct.account_number,
                    "bank_name": (acct.bank_name or "Providus Bank").title(),
                },
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("anchor notify: dispatch failed user=%s err=%s", acct.user_id, exc)

    # ── BVN phone re-verify (app endpoints) ──────────────────────────────
    async def start_phone_reverify(
        self,
        user_id: UUID,
        *,
        phone: str | None,
        send_sms: Callable[..., Awaitable[None]],
    ) -> None:
        """Send a `bvn_phone` OTP to the phone on the user's BVN record, or to
        `phone` when the BVN phone is unknown. A known BVN phone always wins:
        the body is ignored so the user cannot redirect the code."""
        try:
            acct = self._lock(user_id)
        except AnchorAccountNotFound:
            raise NotInPhoneReverify() from None
        status, bvn_phone_ct = acct.status, acct.bvn_phone_ciphertext
        self._db.commit()
        if status != S.phone_reverify:
            raise NotInPhoneReverify()
        if bvn_phone_ct:
            raw = decrypt_pii(bvn_phone_ct)
        elif phone:
            raw = phone
        else:
            raise PhoneRequired()
        try:
            e164 = normalize_to_e164(normalize_phone(raw) if bvn_phone_ct else raw)
        except InvalidPhoneFormat:
            raise InvalidPhone() from None

        _check_otp_cooldown(self._db, user_id=user_id, purpose=OtpPurpose.bvn_phone)
        code = f"{secrets.randbelow(1_000_000):06d}"
        otp = OtpCode(
            user_id=user_id,
            phone=e164,
            code_hash=await hash_pin_async(code),
            purpose=OtpPurpose.bvn_phone,
            expires_at=_now() + timedelta(minutes=settings.OTP_EXPIRE_MINUTES),
        )
        self._db.add(otp)
        self._db.commit()
        try:
            await send_sms(phone=e164, code=code, user_id=user_id)
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "anchor phone reverify: sms failed user=%s err=%s", user_id, type(exc).__name__
            )
            self._db.delete(otp)  # a failed send must not start the cooldown
            self._db.commit()
            raise OtpSendFailed() from None
        finally:
            del code

    async def confirm_phone_reverify(self, user_id: UUID, code: str) -> AnchorAccount:
        """Check the OTP, then push the phone to Anchor and resubmit tier 2.

        The OTP is consumed only once Anchor has answered (accepted or refused),
        so an Anchor outage does not burn the user's code. The row lease is held
        across the Anchor calls so a concurrent advance leaves the row alone."""
        try:
            acct = self._lock(user_id)
        except AnchorAccountNotFound:
            raise NotInPhoneReverify() from None
        if acct.status != S.phone_reverify:
            self._db.commit()
            raise NotInPhoneReverify()
        if acct.lease_until is not None and _aware(acct.lease_until) > _now():
            self._db.commit()
            raise AccountBusy()

        otp = (
            self._db.query(OtpCode)
            .filter(
                OtpCode.user_id == user_id,
                OtpCode.purpose == OtpPurpose.bvn_phone,
                OtpCode.used_at.is_(None),
            )
            .order_by(OtpCode.created_at.desc())
            .with_for_update()
            .first()
        )
        if otp is None:
            self._db.commit()
            raise OtpInvalid()
        if _is_expired(otp.expires_at):
            self._db.commit()
            raise OtpExpired()
        if otp.attempts >= _OTP_MAX_ATTEMPTS:
            self._db.commit()
            raise OtpAttemptsExceeded()
        if not await verify_pin_async(code, otp.code_hash):
            otp.attempts += 1
            self._db.commit()
            raise OtpInvalid()

        # The code proves control of the phone it was sent to: use that phone,
        # and require it to still be the BVN phone when one is known.
        if not otp.phone or (
            acct.bvn_phone_ciphertext
            and normalize_phone(otp.phone)
            != normalize_phone(decrypt_pii(acct.bvn_phone_ciphertext))
        ):
            self._db.commit()
            raise OtpInvalid()
        phone = normalize_phone(otp.phone)
        otp_id, customer_id = otp.id, acct.customer_id

        if customer_id is None:
            # No Anchor customer yet: the state machine creates it with this phone.
            acct.kyc_phone = phone
            acct.status = S.customer_pending
            self._clear_error(acct, reset_attempts=False)
            otp.used_at = _now()
            self._db.commit()
            self._db.refresh(acct)
            return acct

        acct.lease_until = _now() + timedelta(seconds=LEASE_SECONDS)
        self._db.commit()  # release the lock before HTTP; the lease guards the row
        refused = False
        try:
            await self._client.update_customer_phone(customer_id, phone)
        except AnchorKycAlreadySubmitted:
            refused = True
        except AnchorError as exc:
            log.warning(
                "anchor phone reverify: update failed user=%s status=%s", user_id, exc.status
            )
            self._release_lease(user_id)
            raise AnchorPhoneUpdateUnavailable() from None

        outcome = "refused"
        if not refused:
            outcome = await self._resubmit_tier2(user_id, customer_id)

        acct = self._lock(user_id)
        acct.lease_until = None
        used = self._db.get(OtpCode, otp_id)
        if used is not None:
            used.used_at = _now()
        if acct.status == S.phone_reverify and acct.customer_id == customer_id:
            if outcome == "refused":
                acct.status = S.kyc_rejected
                acct.rejection_reason = "phone_update_refused"
                self._release_l5_bvn(acct, reason="phone_update_refused")
            else:
                acct.kyc_phone = phone
                if outcome == "submitted":
                    acct.kyc_submitted_at = _now()
                acct.status = {
                    "submitted": S.kyc_pending,
                    "bvn_in_use": S.kyc_rejected,
                    "retry": S.customer_pending,
                }[outcome]
                if outcome == "bvn_in_use":
                    acct.rejection_reason = "bvn_in_use"
                    self._release_l5_bvn(acct, reason="bvn_in_use")
            self._clear_error(acct, reset_attempts=acct.bvn_source != "l5")
        self._db.commit()
        self._db.refresh(acct)
        return acct

    async def _resubmit_tier2(self, user_id: UUID, customer_id: str) -> str:
        """Resubmit tier 2 after the phone update. Returns `submitted`,
        `bvn_in_use`, or `retry` (the state machine redoes the verify, with its
        own backoff, because the phone on file is now the BVN phone)."""
        user = self._user(user_id)
        gender = self._lock(user_id).gender or map_gender(user.gender)
        self._db.commit()
        try:
            bvn = read_bvn(user, purpose="anchor_phone_reverify")
        except PiiMissing:
            return "retry"
        try:
            await self._client.verify_customer_tier2(
                customer_id, bvn=bvn, date_of_birth=user.date_of_birth, gender=gender
            )
        except AnchorKycAlreadySubmitted:
            return "submitted"
        except AnchorBvnInUse:
            return "bvn_in_use"
        except AnchorError as exc:
            log.warning(
                "anchor phone reverify: verify failed user=%s status=%s", user_id, exc.status
            )
            return "retry"
        finally:
            del bvn
        return "submitted"

    def _release_lease(self, user_id: UUID) -> None:
        acct = self._lock(user_id)
        acct.lease_until = None
        self._db.commit()

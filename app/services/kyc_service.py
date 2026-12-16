# app/services/kyc_service.py
"""KycService — core KYC orchestration (spec §3.2).

`start_verification` mints a pending KycRecord + backend-owned reference;
`confirm_verification` fetches Dojah's authoritative result for that
reference, validates it, and upgrades the user's tier on pass. Both the
`/kyc/verify/confirm` endpoint and the `/kyc/webhook` handler (A7) call
`confirm_verification` — the row lock below is what makes that safe to
race.

Never persist raw PII: only `masked_id` (last 2 digits, from the provider
result) lands on the record.
"""
import hmac
import secrets
from datetime import date
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.core.pii_crypto import blind_index, decrypt_pii, encrypt_pii
from app.db.models.anchor_account import AnchorAccount
from app.db.models.anchor_account import AnchorAccountStatus as AnchorStatus
from app.db.models.kyc_record import KycRecord
from app.db.models.user import KycLevel, User
from app.integrations.dojah.factory import _is_fake_env, get_kyc_provider
from app.integrations.dojah.fake import remember_id
from app.integrations.dojah.schemas import KycVerificationResult
from app.schemas.anchor_account import AddressIn
from app.services.anchor_account_service import AnchorAccountService, map_gender, normalize_phone
from app.services.anchor_rollout import anchor_enabled_for
from app.services.identity_lock import legal_name_from_parts


def _using_fake_provider() -> bool:
    try:
        return _is_fake_env()
    except Exception:  # noqa: BLE001 - misconfig surfaces at confirm, not here
        return False


class KycTierPrecondition(Exception):
    """User's current kyc_level doesn't match what this verification_type
    requires (e.g. NIN attempted before BVN has been passed)."""


class DobRequired(Exception):
    """Neither the user record nor the request carries a date_of_birth."""


class ProfileIncomplete(Exception):
    """Anchor is enabled and the user still owes details (in order:
    id_number, date_of_birth, gender, address) before BVN verification."""

    def __init__(self, fields: list[str]) -> None:
        super().__init__("PROFILE_INCOMPLETE")
        self.fields = fields


class UnknownReference(Exception):
    """No KycRecord exists for the given provider_reference."""


class KycProviderError(Exception):
    """The KYC provider call failed (network/5xx). The record is left
    `pending` — safe to retry via /kyc/status or the webhook backstop."""


# verification_type -> the KycLevel required to START that step.
_TIER_REQUIRED_FOR_START: dict[str, KycLevel] = {
    "bvn": KycLevel.tier_1,
    "nin": KycLevel.tier_2,
}

# verification_type -> the KycLevel a PASS upgrades the user to. Keyed by
# verification_type (not "current tier + 1") so a stray re-application (a
# bug in the idempotency guard, say) can never double-bump past the
# type's own ceiling.
_TIER_AFTER_PASS: dict[str, KycLevel] = {
    "bvn": KycLevel.tier_2,
    "nin": KycLevel.tier_3,
}


def _notify_kyc_verification_result(*, user: User, record: KycRecord) -> None:
    """Fire-and-forget email + push for a KYC verification that just
    resolved out of pending. Callers MUST gate this on `was_pending`
    (only call when the record was pending before this confirm applied
    a result) so a verification is notified exactly once no matter how
    many callers — /verify/confirm, /status polling, the webhook — race
    to resolve the same reference.

    Unlike BillService's notify helpers (called from a context where the
    tx is already committed and the caller has no further work to do),
    a KYC confirm's return value IS the API response body — so on top of
    NotificationService's own per-channel try/except, we wrap the whole
    dispatch here too. A notification hiccup must never turn a
    successful KYC confirm into a 5xx.
    """
    from app.services.notification_service import (  # noqa: PLC0415
        NotificationEvent,
        build_kyc_context,
    )
    from app.services.wallet_service import _resolve_cap  # noqa: PLC0415
    from app.workers.tasks.notification_tasks import dispatch_delay  # noqa: PLC0415

    try:
        if record.status == "success":
            # Report the user's ACTUAL live tier/cap, not record.tier_after —
            # a stale/duplicate pending record confirmed late (see
            # test_confirm_pass_never_downgrades_user_already_at_higher_tier)
            # can carry a lower tier_after than the user has already reached;
            # notifying with that stale tier would be flat wrong.
            cap = _resolve_cap(user.kyc_level)
            wallet_cap_label = "Unlimited" if cap is None else f"₦{cap:,.0f}"
            ctx = build_kyc_context(
                verification_type=record.verification_type,
                status="success",
                tier=user.kyc_level.numeric,
                wallet_cap_label=wallet_cap_label,
            )
            dispatch_delay(
                user_id=str(user.id), user_email=user.email,
                event=NotificationEvent.kyc_verification_success, context=ctx,
            )
        elif record.status == "failed":
            ctx = build_kyc_context(
                verification_type=record.verification_type, status="failed",
            )
            dispatch_delay(
                user_id=str(user.id), user_email=user.email,
                event=NotificationEvent.kyc_verification_failed, context=ctx,
            )
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "kyc notify: dispatch failed ref=%s status=%s err=%s",
            record.provider_reference, record.status, exc,
        )


class KycService:
    def __init__(self, *, db: Session) -> None:
        self._db = db

    def start_verification(
        self,
        *,
        user: User,
        verification_type: str,
        date_of_birth: date | None = None,
        id_number: str | None = None,
        gender: str | None = None,
        address: AddressIn | None = None,
    ) -> str:
        """Tier-gate, resolve DOB, mint a reference, insert a pending
        KycRecord. Returns the minted reference_id.

        With ANCHOR_ENABLED the app-sent BVN/NIN is kept encrypted on the
        record (for the post-verification cross-check) and the profile the
        Anchor account needs (DOB, gender, address) is collected here. With
        the flag off those inputs are ignored entirely."""
        if verification_type not in _TIER_REQUIRED_FOR_START:
            raise ValueError(
                f"unsupported verification_type: {verification_type!r}"
            )

        required_tier = _TIER_REQUIRED_FOR_START[verification_type]
        if user.kyc_level != required_tier:
            raise KycTierPrecondition(
                f"{verification_type} requires kyc_level={required_tier.value}, "
                f"user is {user.kyc_level.value}"
            )

        anchor = anchor_enabled_for(self._db, user)
        if anchor:
            self._require_profile(
                user=user, verification_type=verification_type,
                date_of_birth=date_of_birth, id_number=id_number,
                gender=gender, address=address,
            )
            if gender and not user.gender:
                user.gender = gender.lower()

        if user.date_of_birth is None:
            if date_of_birth is None:
                raise DobRequired()
            user.date_of_birth = date_of_birth
            self._db.flush()

        reference_id = f"KYC-{verification_type.upper()}-{secrets.token_hex(8)}"

        record = KycRecord(
            user_id=user.id,
            verification_type=verification_type,
            provider="dojah",
            provider_reference=reference_id,
            status="pending",
            tier_before=user.kyc_level.numeric,
            masked_id=None,
            id_ciphertext=encrypt_pii(id_number) if anchor and id_number else None,
        )
        self._db.add(record)
        if anchor and id_number and _using_fake_provider():
            remember_id(reference_id, id_number)
        if anchor and verification_type == "bvn":
            # Commits the user/record writes above together with the row.
            AnchorAccountService(self._db, None).ensure_row(
                user, address=address, gender=gender
            )
        else:
            self._db.commit()
        return reference_id

    def _require_profile(
        self, *, user: User, verification_type: str, date_of_birth: date | None,
        id_number: str | None, gender: str | None, address: AddressIn | None,
    ) -> None:
        if verification_type != "bvn":
            return
        row = self._db.execute(
            select(AnchorAccount).where(AnchorAccount.user_id == user.id)
        ).scalar_one_or_none()
        missing: list[str] = []
        if not id_number:
            missing.append("id_number")
        if user.date_of_birth is None and date_of_birth is None:
            missing.append("date_of_birth")
        if not (
            map_gender(user.gender) or (row is not None and row.gender) or map_gender(gender)
        ):
            missing.append("gender")
        has_address = row is not None and row.address_line1 and row.city and row.state
        if not has_address and address is None:
            missing.append("address")
        if missing:
            raise ProfileIncomplete(missing)

    async def confirm_verification(
        self, *, reference_id: str, source: str = "api",
        expected_user_id: UUID | None = None,
    ) -> KycRecord:
        """Fetch the provider's authoritative result and apply it.

        Idempotent: a record already `success` is returned unchanged (no
        re-fetch, no re-upgrade) — this is what lets the api-confirm and
        the webhook race safely on the same reference.

        The row lock is deliberately NOT held across the Dojah HTTP call:
        we look the record up unlocked, do the (potentially slow) network
        round-trip, and only THEN take `.with_for_update()` to persist the
        result — holding a Postgres row lock for the duration of an
        external HTTP call would serialize every other reader of that row
        (e.g. `/kyc/status` polling) behind Dojah's latency. Because the
        lock is acquired after the fetch, a concurrent caller (the other
        of api-confirm/webhook) may have already applied success while we
        were awaiting the provider — we re-check `status == "success"`
        immediately after re-acquiring the lock and discard our own
        (now-stale) fetch result in that case, so only one caller's result
        ever gets applied.

        ``expected_user_id`` lets the authenticated `/kyc/verify/confirm`
        endpoint (A7) enforce ownership: a reference that exists but
        belongs to a different user is treated identically to an unknown
        reference, so the API never confirms — or leaks the existence of
        — another user's verification. The webhook has no authenticated
        user to compare against and passes ``None``.
        """
        record = self._db.execute(
            select(KycRecord).where(KycRecord.provider_reference == reference_id)
        ).scalar_one_or_none()
        if record is None:
            raise UnknownReference(reference_id)
        if expected_user_id is not None and record.user_id != expected_user_id:
            raise UnknownReference(reference_id)

        was_pending = record.status == "pending"

        if record.status == "success":
            return record

        try:
            result = await get_kyc_provider().fetch_verification(
                reference_id=reference_id,
            )
        except Exception as exc:
            log.error(
                "confirm_verification: provider error ref=%s source=%s: %s",
                reference_id, source, exc,
            )
            raise KycProviderError(str(exc)) from exc

        # Only now take the row lock — the network call above ran with no
        # lock held. Re-check under the lock: a concurrent caller may have
        # already applied success while we were awaiting the provider.
        record = self._db.execute(
            select(KycRecord)
            .where(KycRecord.provider_reference == reference_id)
            .with_for_update()
        ).scalar_one_or_none()
        if record is None:
            raise UnknownReference(reference_id)
        if record.status == "success":
            return record

        # Persist the component fields regardless of outcome — pending
        # results still carry (empty) liveness/face/masked_id state, and
        # a later poll/webhook needs the freshest values on the record.
        record.liveness_passed = result.liveness_passed
        record.face_match = result.face_match
        record.face_match_confidence = result.face_match_confidence
        record.masked_id = result.masked_id

        if result.status == "pending":
            self._db.commit()
            return record

        user = self._db.query(User).filter(User.id == record.user_id).first()

        failure_reason = self._first_failure_reason(
            result=result, record=record, user=user,
        )
        app_id = self._app_id(record)
        id_bidx: str | None = None
        verified_id: str | None = None
        if failure_reason is None and user is not None:
            failure_reason = self._id_cross_check(
                result=result, record=record, user=user, app_id=app_id,
            )
            if failure_reason is None and app_id is not None:
                verified_id = self._verified_id(result=result, app_id=app_id)
                id_bidx = blind_index(verified_id)

        if failure_reason is not None:
            self._fail(record, failure_reason)
            if was_pending and user is not None:
                _notify_kyc_verification_result(user=user, record=record)
            return record

        next_tier = _TIER_AFTER_PASS[record.verification_type]
        record.status = "success"
        record.tier_after = next_tier.numeric
        record.failure_reason = None
        # Only ever upgrade — never apply a lower/equal tier over a user
        # who has already progressed past it (e.g. a stale/duplicate
        # PENDING record confirmed late, after a webhook or a fresh
        # verification already advanced the user further). The audit row
        # above still records the pass regardless.
        upgraded = user is not None and next_tier.numeric > user.kyc_level.numeric
        if upgraded:
            user.kyc_level = next_tier
        open_account = False
        if user is not None and id_bidx is not None and verified_id is not None:
            open_account = self._store_verified_id(
                result=result, record=record, user=user, id_bidx=id_bidx,
                verified_id=verified_id,
            )
        try:
            self._db.commit()
        except IntegrityError:
            # Lost a race on the unique bvn_bidx/nin_bidx: someone else stored
            # the same ID between our check and our commit.
            self._db.rollback()
            record = self._db.execute(
                select(KycRecord)
                .where(KycRecord.provider_reference == reference_id)
                .with_for_update()
            ).scalar_one()
            # The rollback discarded the component fields applied earlier in
            # this call; re-apply them so admin review still sees them.
            record.liveness_passed = result.liveness_passed
            record.face_match = result.face_match
            record.face_match_confidence = result.face_match_confidence
            record.masked_id = result.masked_id
            self._fail(record, f"{record.verification_type}_in_use")
            user = self._db.get(User, record.user_id)
            if was_pending and user is not None:
                _notify_kyc_verification_result(user=user, record=record)
            return record
        # Queue the account opening first: nothing after the commit may raise
        # before it, or a verified user would be left without an account job.
        if open_account and user is not None:
            self._enqueue_open_account(user.id)
        # Over-cap spend-lock unlock (DVA): a tier upgrade may now cover a
        # balance that landed over the old cap. Clear the lock iff the new
        # cap covers the balance; leave it locked otherwise. Never mutate the
        # wallet outside WalletService.
        if upgraded and user is not None:
            from app.services.wallet_service import WalletService  # noqa: PLC0415
            WalletService(db=self._db).clear_spend_lock_if_within_cap(user_id=user.id)
        # AML screening (plan 4.7, Task 10): after a BVN pass, behind the
        # ``aml_screening_enabled`` setting (default off). It commits its own
        # row and swallows its own errors: screening never changes the KYC
        # outcome, and the customer is never told about it (tipping off).
        if record.verification_type == "bvn" and user is not None:
            from app.services.aml.screening import ScreeningService  # noqa: PLC0415
            ScreeningService.screen_after_bvn(self._db, user)
        if was_pending and user is not None:
            _notify_kyc_verification_result(user=user, record=record)
        return record

    def _fail(self, record: KycRecord, reason: str) -> None:
        record.status = "failed"
        record.failure_reason = reason
        record.id_ciphertext = None  # a failed attempt keeps no PII
        self._db.commit()

    @staticmethod
    def _app_id(record: KycRecord) -> str | None:
        """The BVN/NIN the app sent at start, decrypted for this check only."""
        if not record.id_ciphertext:
            return None
        return decrypt_pii(record.id_ciphertext)

    def _id_cross_check(
        self, *, result: KycVerificationResult, record: KycRecord, user: User,
        app_id: str | None,
    ) -> str | None:
        """L1: the app-sent ID must match Dojah's (full ID when present, else
        the last two digits of the masked ID). L4: no other user may already
        hold the ID (checked on both the app value and Dojah's own). An ID the
        user already has stored may only be re-verified, never replaced.

        With Anchor on, a BVN record with no app ID fails closed.
        """
        vt = record.verification_type
        if app_id is None:
            # The rollout gate is decided once, at start, and the record carries
            # it: a BVN start inside the gate always keeps the typed BVN
            # (_require_profile), so a BVN record with no app ID started outside
            # it and takes today's path even if the gate changed since. A failed
            # record also has no app ID (_fail clears it), so a re-confirm of a
            # failed BVN record stays failed rather than passing here. The
            # one-ID-per-user check still runs on Dojah's own ID either way.
            if vt == "bvn" and record.status == "failed":
                return record.failure_reason or "id_missing"
            return self._in_use(result, vt, user, None)
        dojah_id = result.id_number.get_secret_value() if result.id_number else None
        if dojah_id is not None:
            matches = hmac.compare_digest(app_id.encode(), dojah_id.encode())
            if not matches and vt == "bvn":
                # Staging only: Dojah's sandbox returns a fixed identity with a
                # different BVN for its test BVN. Empty in production.
                alias = settings.dojah_sandbox_bvn_aliases().get(app_id)
                matches = alias is not None and hmac.compare_digest(
                    alias.encode(), dojah_id.encode()
                )
        else:
            tail = "".join(ch for ch in result.masked_id if ch.isdigit())[-2:]
            matches = len(tail) == 2 and hmac.compare_digest(
                app_id[-2:].encode(), tail.encode()
            )
        if not matches:
            return "id_mismatch"
        stored = user.bvn_bidx if vt == "bvn" else user.nin_bidx
        verified = self._verified_id(result=result, app_id=app_id)
        if stored and not hmac.compare_digest(stored, blind_index(verified)):
            return "id_mismatch"
        return self._in_use(result, vt, user, app_id)

    @staticmethod
    def _verified_id(*, result: KycVerificationResult, app_id: str) -> str:
        """The ID to store once L1 passed: Dojah's full ID when it returned one
        (it owns the BVN-record identity Anchor checks), else the app's. Outside
        the staging sandbox alias L1 only passes when the two are equal, so in
        production this is always the ID the user typed."""
        return result.id_number.get_secret_value() if result.id_number else app_id

    def _in_use(
        self, result: KycVerificationResult, vt: str, user: User, app_id: str | None,
    ) -> str | None:
        column = User.bvn_bidx if vt == "bvn" else User.nin_bidx
        ids = {app_id} if app_id else set()
        if result.id_number is not None:
            ids.add(result.id_number.get_secret_value())
        for value in ids:
            taken = self._db.execute(
                select(User.id).where(column == blind_index(value), User.id != user.id)
            ).first()
            if taken is not None:
                return f"{vt}_in_use"
        return None

    def _store_verified_id(
        self, *, result: KycVerificationResult, record: KycRecord, user: User,
        id_bidx: str, verified_id: str,
    ) -> bool:
        """Move the verified ID from the record onto the user, encrypted, in the
        caller's transaction. Returns True when an Anchor account should open."""
        token = encrypt_pii(verified_id)
        record.id_ciphertext = None
        stored = user.bvn_bidx if record.verification_type == "bvn" else user.nin_bidx
        if stored:
            # Same ID re-verified (the cross-check rejected any other): keep
            # what is stored, including the Anchor row identity.
            return False
        if record.verification_type == "nin":
            user.nin_ciphertext = token
            user.nin_bidx = id_bidx
            return False
        user.bvn_ciphertext = token
        user.bvn_bidx = id_bidx
        # Only a start inside the rollout gate keeps an app ID, so reaching here
        # means the user was in the gate at start: that decision stands (the
        # AnchorAccount row was created then), even if the gate changed since.
        row = self._db.execute(
            select(AnchorAccount).where(AnchorAccount.user_id == user.id)
        ).scalar_one_or_none()
        if row is None:
            row = AnchorAccount(user_id=user.id, status=AnchorStatus.awaiting_bvn, attempts=0)
            self._db.add(row)
        # BVN-record identity: Anchor's tier 2 check compares against it.
        row.first_name = result.identity_first_name or row.first_name
        row.last_name = result.identity_last_name or row.last_name
        row.middle_name = result.identity_middle_name or row.middle_name
        row.gender = map_gender(result.identity_gender) or row.gender
        # Gap 19 (Adebayo, "Lock it (A)"): the profile name and gender become
        # the BVN's; PATCH /auth/me then refuses changes (identity_lock).
        name = legal_name_from_parts(row.first_name, row.middle_name, row.last_name)
        if name:
            user.full_name = name
        if row.gender:
            user.gender = row.gender.lower()
        if result.identity_phone:
            phone = normalize_phone(result.identity_phone)
            row.bvn_phone_ciphertext = encrypt_pii(phone)
            row.bvn_phone_masked = f"{'•' * 7}{phone[-4:]}"
        return True

    @staticmethod
    def _enqueue_open_account(user_id: UUID) -> None:
        """Best effort: a broker hiccup must not fail a verification that has
        already committed. The task carries the user id only, never the BVN."""
        from app.workers.tasks.anchor_tasks import open_anchor_account  # noqa: PLC0415

        try:
            open_anchor_account.delay(str(user_id))
        except Exception as exc:  # noqa: BLE001
            log.error(
                "kyc: could not enqueue open_anchor_account user_id=%s err=%s",
                user_id, type(exc).__name__,
            )

    @staticmethod
    def _first_failure_reason(
        *, result: KycVerificationResult, record: KycRecord, user: User | None,
    ) -> str | None:
        """First failing check, in spec priority order: id -> liveness ->
        face -> identity_dob. `result.status == "pending"` is handled by
        the caller before this is reached.

        `result.status != "success"` or a verification_type mismatch with
        every boolean field true is not exercised by any real provider
        path (the fake always keeps status consistent with the booleans,
        and verification_type is derived from the same reference_id the
        record was minted with) — defensively bucketed under
        "id_not_verified" so a record is never left without a reason.
        """
        if not result.id_verified:
            return "id_not_verified"
        if not result.liveness_passed:
            return "liveness_failed"
        if not result.face_match:
            return "face_mismatch"
        if (
            result.identity_dob is not None
            and user is not None
            and user.date_of_birth is not None
            and result.identity_dob != user.date_of_birth
        ):
            return "identity_mismatch"
        if result.status != "success" or result.verification_type != record.verification_type:
            return "id_not_verified"
        return None

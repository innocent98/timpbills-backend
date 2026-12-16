"""Business onboarding: profile, officers, documents, submit (business plan 4.3, 4.4; Task B3).

Rules this service enforces (decisions in brackets):

* only with ``business_enabled`` on (403 ``FEATURE_DISABLED``);
* only for a user at tier 2 or above, in normal standing, on an Anchor wallet,
  with a verified BVN (B1);
* one open profile per person, and a 30 day wait after a rejection (B3);
* the owner must be an officer, and that officer's BVN must be the owner's own
  verified BVN (blind index compare); their names and date of birth are copied
  from the verified record and cannot be edited (B4, Review Focus 2);
* everyone holding the owner threshold (5%) or more must be listed (B5);
* documents are typed, size and content checked, sealed at rest (B16);
* edits only in ``draft`` or ``changes_requested``; after verification an edit
  sends the business back to review and it keeps receiving (B18), and an
  officer change there must still meet the officer and ownership rules;
* every write locks the business row first, so a concurrent admin move or a
  second submit cannot be overwritten.

Customer facing text is neutral: no screening, AML, alert, case or
investigation words, and no dashes (plan constraints).
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.pii_crypto import blind_index, decrypt_pii, encrypt_pii
from app.core.sealed_bytes import seal_bytes
from app.db.models._enums import (
    BusinessActorType,
    BusinessDocumentStatus,
    BusinessRegistrationType,
    BusinessStatus,
    OfficerIdentityCheck,
    OfficerScreening,
    UserAccessState,
    WalletProvider,
)
from app.db.models.anchor_account import AnchorAccount
from app.db.models.business import FINISHED_STATUSES, Business
from app.db.models.business_document import (
    MAX_DOCUMENT_BYTES,
    BusinessDocument,
    document_seal_owner,
)
from app.db.models.business_officer import BusinessOfficer, mask_last4
from app.db.models.business_verification_event import BusinessVerificationEvent
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.anchor.business_schemas import INDUSTRIES
from app.schemas.business import (
    OFFICER_TITLES,
    BusinessCreate,
    BusinessUpdate,
    OfficerCreate,
    OfficerUpdate,
)
from app.services import business_risk_service as risk
from app.services import business_screening as screening
from app.services import business_settings
from app.services.business_kyb import AWAITED_UPLOAD_REASON, awaited_document_types
from app.services.business_review_reasons import customer_reasons
from app.services.business_state import (
    EDITABLE,
    EDITABLE_AFTER_VERIFICATION,
    record_creation,
    transition,
)
from app.services.officer_identity import OfficerIdentityChecker, select_identity_checker

REJECTION_COOLDOWN = timedelta(days=30)
MIN_TIER = 2
TEXT_DOCUMENTS = frozenset({"RC_NUMBER", "BN_NUMBER", "TIN"})
# Content sniffing, not the client's Content-Type (B16: PDF, PNG or JPG).
_MAGIC = (
    (b"%PDF-", "application/pdf"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
)
_OPEN_SCREENING = frozenset(
    {OfficerScreening.possible_match.value, OfficerScreening.confirmed_match.value}
)
_FAILED_IDENTITY = frozenset(
    {OfficerIdentityCheck.mismatch.value, OfficerIdentityCheck.failed.value}
)


@dataclass
class BusinessError(Exception):
    code: str
    status: int
    message: str
    details: dict[str, Any] | None = field(default=None)

    def __post_init__(self) -> None:
        super().__init__(self.code)


def _err(code: str, status: int, message: str, **details: Any) -> BusinessError:
    return BusinessError(code, status, message, details or None)


DISABLED = ("FEATURE_DISABLED", 403, "This feature is not available yet.")
NOT_FOUND = ("BUSINESS_NOT_FOUND", 404, "We could not find that business.")
NOT_EDITABLE = (
    "BUSINESS_NOT_EDITABLE",
    409,
    "This business cannot be changed right now.",
)

# Plain words for each missing item; the app shows ``message``.
_MISSING_TEXT = {
    "DIRECTOR_REQUIRED": "Add at least one director.",
    "PROPRIETOR_REQUIRED": "Add the owner of the business name.",
    "OWNER_NOT_LISTED": "Add yourself as a director or an owner.",
    "OWNERSHIP_INCOMPLETE": "List everyone who owns {threshold}% or more of the business.",
    "OWNERSHIP_OVER_100": "Ownership shares add up to more than 100%.",
    "DOCUMENT_MISSING": "Upload this document.",
    "OFFICER_DETAILS_INCOMPLETE": "Add the missing details for this person.",
    "OFFICER_DETAILS_MISMATCH": "Some details for this person do not match our records.",
    "OFFICER_DETAILS_PENDING": "We are still checking some details. Please try again later.",
    "BUSINESS_DETAILS_PENDING": "We are still checking some details. Please try again later.",
}


def _missing(code: str, **extra: Any) -> dict[str, Any]:
    text = _MISSING_TEXT[code]
    if "threshold" in extra:
        text = text.format(threshold=extra["threshold"])
    return {"code": code, "message": text, **extra}


def sniff_mime(data: bytes) -> str | None:
    for magic, mime in _MAGIC:
        if data.startswith(magic):
            return mime
    return None


class BusinessService:
    def __init__(self, db: Session, *, checker: OfficerIdentityChecker | None = None) -> None:
        self._db = db
        self._checker = checker or select_identity_checker(db)

    # ── gates ─────────────────────────────────────────────────────────────

    def ensure_enabled(self) -> None:
        if not business_settings.business_enabled(self._db):
            raise _err(*DISABLED)

    def ensure_eligible(self, user: User) -> None:
        """B1: tier 2+, normal standing, an Anchor wallet, a verified BVN."""
        reason = None
        if user.kyc_level is None or user.kyc_level.numeric < MIN_TIER or not user.bvn_bidx:
            reason = "verification"
        elif user.access_state is not None and user.access_state != UserAccessState.active:
            reason = "account"
        else:
            wallet = self._db.execute(
                select(Wallet).where(Wallet.user_id == user.id)
            ).scalar_one_or_none()
            if wallet is None or wallet.provider != WalletProvider.anchor:
                reason = "account"
        if reason == "verification":
            raise _err(
                "BUSINESS_NOT_ELIGIBLE",
                403,
                "Complete your identity verification to open a business profile.",
                reason=reason,
            )
        if reason == "account":
            raise _err(
                "BUSINESS_NOT_ELIGIBLE",
                403,
                "Your account cannot open a business profile right now.",
                reason=reason,
            )

    def gate(self, user: User) -> None:
        self.ensure_enabled()
        self.ensure_eligible(user)

    # ── reads ─────────────────────────────────────────────────────────────

    def current(self, user: User) -> Business | None:
        """The open profile, else the most recent finished one."""
        rows = (
            self._db.execute(
                select(Business)
                .where(Business.owner_user_id == user.id)
                .order_by(Business.created_at.desc())
            )
            .scalars()
            .all()
        )
        open_rows = [b for b in rows if b.status not in FINISHED_STATUSES]
        if open_rows:
            return open_rows[0]
        return rows[0] if rows else None

    def owned(self, user: User, business_id: uuid.UUID, *, for_update: bool = False) -> Business:
        """Someone else's id answers exactly like a missing one.

        ``for_update`` takes the row lock (every write path does), and reloads
        the row so the status checked after it is the committed one."""
        stmt = select(Business).where(Business.id == business_id)
        if for_update:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        b = self._db.execute(stmt).scalar_one_or_none()
        if b is None or b.owner_user_id != user.id:
            raise _err(*NOT_FOUND)
        return b

    def officers(self, business: Business) -> list[BusinessOfficer]:
        return list(
            self._db.execute(
                select(BusinessOfficer)
                .where(BusinessOfficer.business_id == business.id)
                .where(BusinessOfficer.removed_at.is_(None))
                .order_by(BusinessOfficer.created_at)
            )
            .scalars()
            .all()
        )

    def documents(self, business: Business) -> list[BusinessDocument]:
        return list(
            self._db.execute(
                select(BusinessDocument)
                .where(BusinessDocument.business_id == business.id)
                .where(BusinessDocument.superseded_at.is_(None))
                .order_by(BusinessDocument.created_at)
            )
            .scalars()
            .all()
        )

    # ── profile ───────────────────────────────────────────────────────────

    def _check_registration_type(self, value: str) -> str:
        if value not in business_settings.allowed_registration_types(self._db):
            raise _err(
                "REGISTRATION_TYPE_NOT_ALLOWED",
                422,
                "We cannot open a profile for this kind of business yet.",
                allowed=list(business_settings.allowed_registration_types(self._db)),
            )
        return value

    @staticmethod
    def _check_industry(value: str) -> str:
        if value not in INDUSTRIES:
            raise _err("INDUSTRY_UNKNOWN", 422, "Choose an industry from the list.")
        return value

    def create(self, user: User, data: BusinessCreate) -> Business:
        existing = self.current(user)
        if existing is not None and existing.status not in FINISHED_STATUSES:
            raise _err("BUSINESS_EXISTS", 409, "You already have a business profile.")
        last_rejection = self._db.execute(
            select(BusinessVerificationEvent.created_at)
            .join(Business, Business.id == BusinessVerificationEvent.business_id)
            .where(Business.owner_user_id == user.id)
            .where(BusinessVerificationEvent.to_status == BusinessStatus.rejected.value)
            .order_by(BusinessVerificationEvent.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        if last_rejection is not None:
            rejected_at = (
                last_rejection if last_rejection.tzinfo else last_rejection.replace(tzinfo=UTC)
            )
            if datetime.now(UTC) - rejected_at < REJECTION_COOLDOWN:
                retry = (rejected_at + REJECTION_COOLDOWN).date().isoformat()
                raise _err(
                    "BUSINESS_COOLDOWN",
                    409,
                    "You can start a new business profile later.",
                    retry_after=retry,
                )
        fields = data.model_dump()
        self._check_registration_type(fields["registration_type"])
        self._check_industry(fields["industry"])
        fields["expected_monthly_volume"] = data.expected_monthly_volume.value
        b = Business(owner_user_id=user.id, **fields)
        self._db.add(b)
        try:
            self._db.flush()
        except IntegrityError:
            # Two creates at once: the one open profile index stops the second.
            self._db.rollback()
            if self.current(user) is not None:
                raise _err("BUSINESS_EXISTS", 409, "You already have a business profile.") from None
            raise
        record_creation(self._db, b, user_id=user.id)
        self._db.commit()
        self._db.refresh(b)
        return b

    def _begin_edit(self, business: Business) -> None:
        status = BusinessStatus(business.status)
        if status not in EDITABLE and status not in EDITABLE_AFTER_VERIFICATION:
            raise _err(*NOT_EDITABLE, current_status=business.status)

    def _finish_edit(self, business: Business, user: User, reason: str) -> None:
        """B18: a change after verification sends the business back to review.
        It keeps receiving money while there (``under_review`` is receiving)."""
        if business.status == BusinessStatus.active.value:
            transition(
                self._db,
                business,
                BusinessStatus.under_review,
                actor_type=BusinessActorType.user,
                actor_user_id=user.id,
                reason_code=reason,
            )

    def update(self, user: User, business_id: uuid.UUID, data: BusinessUpdate) -> Business:
        b = self.owned(user, business_id, for_update=True)
        self._begin_edit(b)
        changes = data.model_dump(exclude_unset=True)
        if not changes:
            return b
        if "registration_type" in changes:
            if b.status not in (s.value for s in EDITABLE):
                raise _err(*NOT_EDITABLE, current_status=b.status)
            self._check_registration_type(changes["registration_type"])
        if "industry" in changes:
            self._check_industry(changes["industry"])
        if changes.get("expected_monthly_volume") is not None:
            changes["expected_monthly_volume"] = changes["expected_monthly_volume"].value
        old_name = b.legal_name
        for key, value in changes.items():
            if value is None and key not in ("trading_name", "website"):
                continue
            setattr(b, key, value)
        self._db.flush()
        if b.legal_name != old_name:
            screening.screen_business_name(self._db, b)
        risk.apply_rules(self._db, b)
        self._finish_edit(b, user, "profile_changed")
        self._db.commit()
        self._db.refresh(b)
        return b

    # ── officers ──────────────────────────────────────────────────────────

    def _owner_identity(self, user: User) -> tuple[str, str | None, str, Any]:
        """First, middle and last name and date of birth from the verified record."""
        row = self._db.execute(
            select(AnchorAccount).where(AnchorAccount.user_id == user.id)
        ).scalar_one_or_none()
        first = row.first_name if row is not None else None
        middle = row.middle_name if row is not None else None
        last = row.last_name if row is not None else None
        if not first or not last:
            parts = (user.full_name or "").split()
            first = first or (parts[0] if parts else "")
            last = last or (parts[-1] if len(parts) > 1 else "")
        return first, middle, last, user.date_of_birth

    def _check_self_nin(self, user: User, nin: str | None) -> None:
        if nin and user.nin_bidx is not None and blind_index(nin) != user.nin_bidx:
            raise _err(
                "OWNER_DETAILS_MISMATCH",
                422,
                "The NIN does not match the one on your Timpbills account.",
            )

    def _run_identity_check(self, officer: BusinessOfficer, *, bvn: str, nin: str | None) -> None:
        officer.identity_check = self._checker.check(officer, bvn=bvn, nin=nin).status.value

    def _check_structure(self, b: Business) -> None:
        """After verification an officer change keeps the business inside the
        officer and ownership rules: it is still receiving while in review."""
        if BusinessStatus(b.status) not in EDITABLE_AFTER_VERIFICATION:
            return
        self._db.flush()
        # Over 100% cannot hide an owner, and allowing it in between is the
        # only way to move a share (raise one, then remove the other). Submit
        # still refuses it; compliance sees the total while in review.
        missing = [
            m
            for m in self._officer_missing(b, self.officers(b))
            if m["code"] != "OWNERSHIP_OVER_100"
        ]
        if missing:
            self._db.rollback()
            raise _err(
                "CHANGE_INCOMPLETE",
                422,
                "This change would leave your business details incomplete.",
                missing=missing,
            )

    def _check_roles(self, is_director: bool, is_owner: bool, share: Decimal | None) -> None:
        if not (is_director or is_owner):
            raise _err("OFFICER_ROLE_REQUIRED", 422, "Choose director, owner or both.")
        if is_owner and share is None:
            raise _err(
                "OWNERSHIP_SHARE_REQUIRED", 422, "Enter how much of the business this owner holds."
            )
        if not is_owner and share is not None:
            raise _err("OWNERSHIP_SHARE_NOT_ALLOWED", 422, "Only owners have an ownership share.")

    def add_officer(
        self, user: User, business_id: uuid.UUID, data: OfficerCreate
    ) -> BusinessOfficer:
        b = self.owned(user, business_id, for_update=True)
        self._begin_edit(b)
        self._check_roles(data.is_director, data.is_owner, data.percentage_owned)
        bvn_bidx = blind_index(data.bvn)
        is_self = data.is_self or (user.bvn_bidx is not None and bvn_bidx == user.bvn_bidx)
        if is_self and bvn_bidx != user.bvn_bidx:
            # Review Focus 2: the owner's officer BVN must be their own.
            raise _err(
                "OWNER_DETAILS_MISMATCH",
                422,
                "The BVN does not match the one on your Timpbills account.",
            )
        current = self.officers(b)
        if any(o.bvn_bidx == bvn_bidx for o in current):
            raise _err("OFFICER_DUPLICATE", 409, "This person is already listed.")
        officer = BusinessOfficer(
            id=uuid.uuid4(),
            business_id=b.id,
            is_director=data.is_director,
            is_owner=data.is_owner,
            nationality=data.nationality,
            title=data.title,
            email=str(data.email) if data.email else None,
            phone=data.phone,
            address=data.address.model_dump() if data.address else None,
            percentage_owned=data.percentage_owned,
        )
        if is_self:
            first, middle, last, dob = self._owner_identity(user)
            if dob is None or not first or not last:
                # Never taken from the request: the owner officer is the
                # verified person, nothing they type in.
                raise _err(
                    "OWNER_DETAILS_UNAVAILABLE",
                    422,
                    "We could not load your verified details. Please contact support.",
                )
            self._check_self_nin(user, data.nin)
            officer.user_id = user.id
            officer.first_name, officer.middle_name, officer.last_name = first, middle, last
            officer.date_of_birth = dob
        else:
            if not data.first_name or not data.last_name or data.date_of_birth is None:
                raise _err(
                    "OFFICER_DETAILS_REQUIRED",
                    422,
                    "Enter this person's first name, last name and date of birth.",
                )
            officer.first_name, officer.last_name = data.first_name, data.last_name
            officer.middle_name, officer.maiden_name = data.middle_name, data.maiden_name
            officer.date_of_birth = data.date_of_birth
            # A director who is also a Timpbills user is linked (for monitoring);
            # nothing about that user is revealed to the owner.
            other = self._db.execute(
                select(User.id).where(User.bvn_bidx == bvn_bidx).limit(1)
            ).scalar_one_or_none()
            officer.user_id = other
        officer.set_bvn(data.bvn)
        officer.set_id_number(data.id_type, data.id_number)
        officer.set_nin(data.nin)
        self._run_identity_check(officer, bvn=data.bvn, nin=data.nin)
        # Removing and adding a person again must not clear an open check.
        earlier = self._db.execute(
            select(BusinessOfficer.screening)
            .where(BusinessOfficer.business_id == b.id)
            .where(BusinessOfficer.bvn_bidx == bvn_bidx)
            .where(BusinessOfficer.screening != OfficerScreening.not_run.value)
            .order_by(BusinessOfficer.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        if earlier is not None:
            officer.screening = earlier
        # Nor drop an accepted PEP, which needs the higher approval.
        officer.is_pep = (
            self._db.execute(
                select(BusinessOfficer.id)
                .where(BusinessOfficer.business_id == b.id)
                .where(BusinessOfficer.bvn_bidx == bvn_bidx)
                .where(BusinessOfficer.is_pep.is_(True))
                .limit(1)
            ).scalar_one_or_none()
            is not None
        )
        self._db.add(officer)
        self._check_structure(b)
        self._db.flush()
        screening.screen_officer(self._db, b, officer)
        risk.apply_rules(self._db, b)
        self._finish_edit(b, user, "officers_changed")
        self._db.commit()
        self._db.refresh(officer)
        return officer

    def _owned_officer(self, b: Business, officer_id: uuid.UUID) -> BusinessOfficer:
        o = self._db.get(BusinessOfficer, officer_id)
        if o is None or o.business_id != b.id or o.removed_at is not None:
            raise _err("OFFICER_NOT_FOUND", 404, "We could not find that person.")
        return o

    def update_officer(
        self, user: User, business_id: uuid.UUID, officer_id: uuid.UUID, data: OfficerUpdate
    ) -> BusinessOfficer:
        b = self.owned(user, business_id, for_update=True)
        self._begin_edit(b)
        o = self._owned_officer(b, officer_id)
        changes = data.model_dump(exclude_unset=True)
        is_director = changes.get("is_director", o.is_director)
        is_owner = changes.get("is_owner", o.is_owner)
        share = changes["percentage_owned"] if "percentage_owned" in changes else o.percentage_owned
        if not is_owner:
            share = None
        self._check_roles(is_director, is_owner, share)
        o.is_director, o.is_owner, o.percentage_owned = is_director, is_owner, share
        for key in ("title", "phone", "nationality"):
            if key in changes:
                setattr(o, key, changes[key])
        if "email" in changes:
            o.email = str(changes["email"]) if changes["email"] else None
        if "address" in changes:
            o.address = data.address.model_dump() if data.address else None
        identity_changed = False
        if data.id_number is not None:
            o.set_id_number(data.id_type or o.id_type, data.id_number)
            identity_changed = True
        elif data.id_type is not None:
            raise _err("ID_NUMBER_REQUIRED", 422, "Enter the number on the new ID document.")
        if "nin" in changes:
            if o.user_id == user.id:
                self._check_self_nin(user, data.nin)
            o.set_nin(data.nin)
            identity_changed = True
        if identity_changed:
            # A new NIN or ID number must not keep the old result.
            nin = data.nin if "nin" in changes else None
            if nin is None and o.nin_ciphertext:
                nin = decrypt_pii(o.nin_ciphertext)
            self._run_identity_check(o, bvn=decrypt_pii(o.bvn_ciphertext), nin=nin)
        self._check_structure(b)
        self._db.flush()
        screening.screen_officer(self._db, b, o)
        risk.apply_rules(self._db, b)
        self._finish_edit(b, user, "officers_changed")
        self._db.commit()
        self._db.refresh(o)
        return o

    def remove_officer(self, user: User, business_id: uuid.UUID, officer_id: uuid.UUID) -> None:
        b = self.owned(user, business_id, for_update=True)
        self._begin_edit(b)
        o = self._owned_officer(b, officer_id)
        if o.screening in _OPEN_SCREENING:
            # Removing them would take the match away from compliance. The
            # words stay neutral (tipping off).
            raise _err("OFFICER_DETAILS_PENDING", 409, _MISSING_TEXT["OFFICER_DETAILS_PENDING"])
        if o.user_id == user.id:
            raise _err(
                "OWNER_OFFICER_REQUIRED",
                409,
                "You must stay listed as a director or an owner.",
            )
        o.removed_at = datetime.now(UTC)
        self._check_structure(b)
        risk.apply_rules(self._db, b)
        self._finish_edit(b, user, "officers_changed")
        self._db.commit()

    # ── documents ─────────────────────────────────────────────────────────

    def upload_document(
        self,
        user: User,
        business_id: uuid.UUID,
        *,
        doc_type: str,
        required_types: list[str],
        file: bytes | None,
        text: str | None,
    ) -> BusinessDocument:
        b = self.owned(user, business_id, for_update=True)
        # B4: while our partner waits for documents, only those may be sent.
        awaiting = b.status == BusinessStatus.awaiting_documents.value
        allowed = awaited_document_types(self._db, b) if awaiting else required_types
        if not awaiting:
            self._begin_edit(b)
        if doc_type not in allowed:
            raise _err(
                "DOCUMENT_TYPE_NOT_ALLOWED",
                422,
                "This document is not needed for your business.",
                allowed=allowed,
            )
        text_value: str | None = None
        sealed: bytes | None = None
        mime: str | None = None
        size: int | None = None
        digest: str | None = None
        doc_id = uuid.uuid4()
        if doc_type in TEXT_DOCUMENTS:
            if file is not None or not text:
                raise _err(
                    "DOCUMENT_TEXT_REQUIRED", 422, "Type the number instead of uploading a file."
                )
            value = text.strip().upper()
            if not value.isalnum() or not 2 <= len(value) <= 20:
                raise _err("DOCUMENT_TEXT_INVALID", 422, "Check the number and try again.")
            if doc_type == "TIN":
                # The TIN is kept encrypted on the business; the row shows a mask.
                b.tin_ciphertext = encrypt_pii(value)
                text_value = mask_last4(value[-4:])
            else:
                text_value = value
        else:
            if text is not None or not file:
                raise _err("DOCUMENT_FILE_REQUIRED", 422, "Upload a PDF, PNG or JPG file.")
            if len(file) > MAX_DOCUMENT_BYTES:
                raise _err("DOCUMENT_TOO_LARGE", 413, "The file is larger than 10 MB.")
            mime = sniff_mime(file)
            if mime is None:
                raise _err("DOCUMENT_WRONG_TYPE", 415, "Upload a PDF, PNG or JPG file.")
            size = len(file)
            digest = hashlib.sha256(file).hexdigest()
            sealed = seal_bytes(file, owner=document_seal_owner(doc_id))
        existing = self._db.execute(
            select(BusinessDocument)
            .where(BusinessDocument.business_id == b.id)
            .where(BusinessDocument.doc_type == doc_type)
            .where(BusinessDocument.officer_id.is_(None))
            .where(BusinessDocument.superseded_at.is_(None))
        ).scalar_one_or_none()
        if existing is not None:
            if b.status == BusinessStatus.draft.value:
                self._db.delete(existing)
            else:
                # It may have been reviewed or sent to Anchor: keep it.
                existing.superseded_at = datetime.now(UTC)
            self._db.flush()
        doc = BusinessDocument(
            id=doc_id,
            business_id=b.id,
            doc_type=doc_type,
            file_ciphertext=sealed,
            text_value=text_value,
            mime=mime,
            size_bytes=size,
            sha256=digest,
            status=BusinessDocumentStatus.uploaded.value,
            uploaded_by_user_id=user.id,
        )
        self._db.add(doc)
        if not awaiting:
            self._finish_edit(b, user, "documents_changed")
        else:
            # Goes to Anchor without compliance seeing it first: record it, so
            # the verified move is flagged for compliance (business_kyb).
            self._db.add(
                BusinessVerificationEvent(
                    business_id=b.id,
                    from_status=b.status,
                    to_status=b.status,
                    actor_type=BusinessActorType.user.value,
                    actor_user_id=user.id,
                    reason_code=AWAITED_UPLOAD_REASON,
                    note=f"uploaded: {doc_type}",
                )
            )
        self._db.commit()
        self._db.refresh(doc)
        return doc

    # ── submit ────────────────────────────────────────────────────────────

    def missing_items(self, b: Business, required_types: list[str] | None) -> list[dict[str, Any]]:
        """Everything still needed. ``required_types`` is None when Anchor's
        list could not be loaded: documents are then left out, and the view
        says it cannot submit."""
        officers = self.officers(b)
        missing = self._officer_missing(b, officers)
        # A submit rule only: after verification an officer change must not be
        # blocked by details an older officer never had (``_check_structure``).
        for o in officers:
            # Anchor refuses an officer without these (staging B10). A draft
            # may lack them; a submit may not.
            fields = [
                name
                for name, ok in (
                    ("address", bool(o.address)),
                    ("phone", bool(o.phone)),
                    ("email", bool(o.email)),
                    ("title", o.title in OFFICER_TITLES),
                )
                if not ok
            ]
            if fields:
                missing.append(
                    _missing("OFFICER_DETAILS_INCOMPLETE", officer_id=str(o.id), fields=fields)
                )
        uploaded = {
            d.doc_type
            for d in self.documents(b)
            if d.officer_id is None and d.status != BusinessDocumentStatus.missing.value
        }
        for doc_type in required_types or []:
            if doc_type not in uploaded:
                missing.append(_missing("DOCUMENT_MISSING", doc_type=doc_type))
        for o in officers:
            if o.identity_check in _FAILED_IDENTITY:
                missing.append(_missing("OFFICER_DETAILS_MISMATCH", officer_id=str(o.id)))
            elif o.screening in _OPEN_SCREENING:
                # Tipping off: the customer is told only that a check is pending.
                missing.append(_missing("OFFICER_DETAILS_PENDING", officer_id=str(o.id)))
        if screening.business_name_status(self._db, b.id) in _OPEN_SCREENING:
            missing.append(_missing("BUSINESS_DETAILS_PENDING"))
        return missing

    def _officer_missing(
        self, b: Business, officers: list[BusinessOfficer]
    ) -> list[dict[str, Any]]:
        missing: list[dict[str, Any]] = []
        if b.registration_type == BusinessRegistrationType.Business_Name.value:
            if not any(o.is_owner for o in officers):
                missing.append(_missing("PROPRIETOR_REQUIRED"))
        elif not any(o.is_director for o in officers):
            missing.append(_missing("DIRECTOR_REQUIRED"))
        if not any(o.user_id == b.owner_user_id for o in officers):
            missing.append(_missing("OWNER_NOT_LISTED"))
        threshold = business_settings.owner_threshold_percent(self._db)
        listed = sum((o.percentage_owned or Decimal(0)) for o in officers if o.is_owner)
        if listed > 100:
            missing.append(_missing("OWNERSHIP_OVER_100"))
        elif Decimal(100) - listed >= threshold:
            # B5: whatever is not listed could hide someone above the threshold.
            missing.append(
                _missing(
                    "OWNERSHIP_INCOMPLETE",
                    threshold=threshold,
                    unlisted_percent=str((Decimal(100) - listed).quantize(Decimal("0.01"))),
                )
            )
        return missing

    def submit(self, user: User, business_id: uuid.UUID, required_types: list[str]) -> Business:
        b = self.owned(user, business_id, for_update=True)
        if BusinessStatus(b.status) not in EDITABLE:
            raise _err(*NOT_EDITABLE, current_status=b.status)
        # Screen everyone first and keep the result even when the submit is
        # refused: a match must reach compliance.
        screening.screen_all(self._db, b)
        risk.apply_rules(self._db, b)
        self._db.commit()
        b = self.owned(user, business_id, for_update=True)
        if BusinessStatus(b.status) not in EDITABLE:
            raise _err(*NOT_EDITABLE, current_status=b.status)
        missing = self.missing_items(b, required_types)
        if missing:
            raise _err(
                "SUBMIT_INCOMPLETE",
                422,
                "Some details are still needed before you can submit.",
                missing=missing,
            )
        reason = (
            "resubmitted" if b.status == BusinessStatus.changes_requested.value else "submitted"
        )
        transition(
            self._db,
            b,
            BusinessStatus.submitted,
            actor_type=BusinessActorType.user,
            actor_user_id=user.id,
            reason_code=reason,
        )
        b.review_reason_codes = []  # the customer answered them
        self._db.commit()
        self._db.refresh(b)
        return b

    # ── views ─────────────────────────────────────────────────────────────

    @staticmethod
    def officer_view(o: BusinessOfficer, owner_user_id: uuid.UUID) -> dict[str, Any]:
        """What the owner sees: masks only, never a screening result."""
        if o.identity_check in _FAILED_IDENTITY:
            details_status = "needs_attention"
        elif o.screening in _OPEN_SCREENING:
            details_status = "pending"
        else:
            details_status = "ok"
        return {
            "id": str(o.id),
            "is_self": o.user_id == owner_user_id,
            "is_director": o.is_director,
            "is_owner": o.is_owner,
            "first_name": o.first_name,
            "middle_name": o.middle_name,
            "last_name": o.last_name,
            "date_of_birth": o.date_of_birth.isoformat() if o.date_of_birth else None,
            "nationality": o.nationality,
            "title": o.title,
            "email": o.email,
            "phone": o.phone,
            "address": o.address,
            "percentage_owned": str(o.percentage_owned) if o.percentage_owned is not None else None,
            "bvn": mask_last4(o.bvn_last4),
            "id_type": o.id_type,
            "id_number": mask_last4(o.id_number_last4),
            "nin": mask_last4(o.nin_last4),
            "details_status": details_status,
        }

    @staticmethod
    def document_view(d: BusinessDocument) -> dict[str, Any]:
        return {
            "id": str(d.id),
            "doc_type": d.doc_type,
            "status": d.status,
            "text_value": d.text_value,
            "mime": d.mime,
            "size_bytes": d.size_bytes,
            "uploaded_at": d.updated_at.isoformat() if d.updated_at else None,
        }

    def view(self, b: Business, required_types: list[str] | None) -> dict[str, Any]:
        status = BusinessStatus(b.status)
        if status in EDITABLE:
            missing = self.missing_items(b, required_types)
        elif status == BusinessStatus.awaiting_documents:
            # B4: what our partner asked for; the app shows these uploads.
            missing = [
                _missing("DOCUMENT_MISSING", doc_type=t)
                for t in awaited_document_types(self._db, b)
            ]
        else:
            missing = []
        return {
            "id": str(b.id),
            "status": b.status,
            "legal_name": b.legal_name,
            "trading_name": b.trading_name,
            "registration_type": b.registration_type,
            "registration_number": b.registration_number,
            "date_of_registration": b.date_of_registration.isoformat(),
            "industry": b.industry,
            "description": b.description,
            "website": b.website,
            "email_general": b.email_general,
            "email_support": b.email_support,
            "email_dispute": b.email_dispute,
            "phone": b.phone,
            "registered_address": b.registered_address,
            "operating_address": b.operating_address,
            "expected_monthly_volume": b.expected_monthly_volume,
            "officers": [self.officer_view(o, b.owner_user_id) for o in self.officers(b)],
            "documents": [self.document_view(d) for d in self.documents(b)],
            "required_documents": required_types,
            "officer_titles": list(OFFICER_TITLES),
            "missing": missing,
            # Task B5: why compliance asked for changes (or refused), in
            # neutral words only.
            "review_reasons": customer_reasons(b.status, b.review_reason_codes),
            "can_edit": status in EDITABLE or status in EDITABLE_AFTER_VERIFICATION,
            "can_submit": status in EDITABLE and required_types is not None and not missing,
            "created_at": b.created_at.isoformat() if b.created_at else None,
            "updated_at": b.updated_at.isoformat() if b.updated_at else None,
        }

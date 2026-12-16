"""KYB with Anchor for a business (business plan 4.1 and 4.5, Task B4).

Two entry points:

* ``send_to_anchor``: after compliance approves (Task B5 calls it), create the
  business customer, its officers and documents at Anchor, start KYB and move
  ``in_review`` to ``kyb_submitted``. A committed claim
  (``kyb_send_started_at``) stops a second send while one runs; no row lock is
  held across a call to Anchor. Each step commits as it goes, so a failure
  part way is resumed by calling it again (nothing is sent twice).
* ``apply_kyb_status``: read the status **from Anchor** (``GET``) and move the
  business. Webhooks and the sweeper both call it; a webhook's own type is
  never trusted (an event only says "look now"). A read that started before
  the last applied one is dropped, so answers never apply out of order.

Anchor's answers map to our states:

    awaiting_documents   -> awaiting_documents (the documents asked for are recorded)
    manual_review        -> kyb_manual_review
    approved             -> verified (Task B7 opens the account, then active)
    rejected             -> kyb_rejected, then in_review: compliance decides
    reenter_information  -> changes_requested (the customer fixes and resubmits)
    error                -> no move, one ops alert when it first appears
    pending, unverified, unknown -> no move

Identity numbers are decrypted only to build the request for Anchor and
never logged. Anchor's free text (``detail``) goes only into the internal
event note, with digit runs redacted, never to the customer.
"""

from __future__ import annotations

import re
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.logger import log
from app.core.pii_crypto import decrypt_pii
from app.core.sealed_bytes import open_bytes
from app.db.models._enums import BusinessActorType, BusinessDocumentStatus
from app.db.models._enums import BusinessStatus as S
from app.db.models.business import Business
from app.db.models.business_document import BusinessDocument, document_seal_owner
from app.db.models.business_officer import BusinessOfficer
from app.db.models.business_verification_event import BusinessVerificationEvent
from app.integrations.anchor.business import AnchorBusinessApi
from app.integrations.anchor.business_schemas import (
    Address,
    AnchorOfficer,
    BusinessCustomer,
    BusinessInput,
    CustomerDocument,
    OfficerInput,
)
from app.integrations.anchor.errors import AnchorError, AnchorUnavailable
from app.services import business_freeze_service, business_risk_service, business_screening
from app.services.business_review_reasons import PARTNER_CHANGE_REASON
from app.services.business_state import KYB_IN_FLIGHT, can_move, transition

_ANCHOR = BusinessActorType.anchor
_TEXT_DOCUMENTS = frozenset({"RC_NUMBER", "BN_NUMBER", "TIN"})
_EXTENSIONS = {"application/pdf": "pdf", "image/png": "png", "image/jpeg": "jpg"}
_DIGITS = re.compile(r"\d{6,}")
# A claim older than this is a send that died (worker killed): it may be taken.
SEND_CLAIM_TTL = timedelta(minutes=15)
# Reason code of the event written for each upload Anchor asked for.
AWAITED_UPLOAD_REASON = "kyb_document_uploaded"
# Compliance's approval (Task B5): an event from = to = ``in_review``.
APPROVED_REASON = "compliance_approved"
_OPEN_SCREENING = ("possible_match", "confirmed_match")
_FAILED_IDENTITY = ("mismatch", "failed")

KYB_TO_STATUS: dict[str, S] = {
    "awaiting_documents": S.awaiting_documents,
    "manual_review": S.kyb_manual_review,
    "approved": S.verified,
    "rejected": S.kyb_rejected,
    "reenter_information": S.changes_requested,
}


class KybNotReady(Exception):
    """The business cannot be sent to Anchor now (wrong state, or a send is
    already running)."""

    def __init__(self, status: str, reason: str = "state") -> None:
        super().__init__(f"cannot send a business in {status} to Anchor ({reason})")
        self.status, self.reason = status, reason


class KybCreateUnknown(Exception):
    """A create was tried before and never answered: Anchor may already hold
    the customer. Someone must check before anything is created again."""


@dataclass(frozen=True)
class _Entry:
    """One Anchor officer entry of one of our officers (one per role)."""

    role: str  # DIRECTOR | OWNER
    attr: str  # the column holding Anchor's id for this role


_DIRECTOR = _Entry("DIRECTOR", "anchor_officer_id")
_OWNER = _Entry("OWNER", "anchor_owner_officer_id")
_ROLES = (_DIRECTOR, _OWNER)


def _entries(o: BusinessOfficer) -> list[_Entry]:
    return [e for e, on in ((_DIRECTOR, o.is_director), (_OWNER, o.is_owner)) if on]


def _redact(text: str | None) -> str | None:
    """Anchor's free text may echo an identity number."""
    return _DIGITS.sub("[redacted]", text)[:500] if text else None


def _aware(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


def _address(value: dict[str, Any] | None) -> Address | None:
    return Address(**value) if value else None


def _not_found(exc: AnchorError) -> bool:
    return exc.status == 404


class BusinessKybService:
    def __init__(self, db: Session, client: AnchorBusinessApi) -> None:
        self._db = db
        self._client = client

    # ── rows ──────────────────────────────────────────────────────────────

    def _lock(self, business_id: uuid.UUID) -> Business:
        """Row lock for a short, local decision. Never held across an await."""
        return self._db.execute(
            select(Business)
            .where(Business.id == business_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one()

    def _officers(self, b: Business, *, removed: bool = False) -> list[BusinessOfficer]:
        stmt = select(BusinessOfficer).where(BusinessOfficer.business_id == b.id)
        stmt = stmt.where(
            BusinessOfficer.removed_at.is_not(None)
            if removed
            else BusinessOfficer.removed_at.is_(None)
        )
        return list(self._db.execute(stmt.order_by(BusinessOfficer.created_at)).scalars())

    def _current_documents(self, b: Business) -> list[BusinessDocument]:
        return list(
            self._db.execute(
                select(BusinessDocument)
                .where(BusinessDocument.business_id == b.id)
                .where(BusinessDocument.officer_id.is_(None))
                .where(BusinessDocument.superseded_at.is_(None))
                .order_by(BusinessDocument.created_at)
            ).scalars()
        )

    # ── what Anchor is sent ───────────────────────────────────────────────

    @staticmethod
    def _officer_input(o: BusinessOfficer, role: str) -> OfficerInput:
        return OfficerInput(
            ref=f"{o.id}:{role}",
            role=role,  # type: ignore[arg-type]
            first_name=o.first_name,
            last_name=o.last_name,
            middle_name=o.middle_name,
            maiden_name=o.maiden_name,
            nationality=o.nationality,
            date_of_birth=o.date_of_birth,
            email=o.email,
            phone=o.phone,
            title=o.title,
            address=_address(o.address),
            bvn=decrypt_pii(o.bvn_ciphertext),
            id_type=o.id_type,
            id_number=decrypt_pii(o.id_number_ciphertext),
            percentage_owned=o.percentage_owned if role == "OWNER" else None,
        )

    @staticmethod
    def _business_bvn(b: Business, officers: list[BusinessOfficer]) -> str | None:
        """Anchor's sandbox refuses a Business_Name customer without
        ``businessBvn`` (answer 400 "businessBvn must not be blank", staging
        B10). A business name has no BVN of its own: it is the proprietor's,
        so send the owner officer's, the account holder's first. Other
        registration types: not sent (not yet required by any Anchor answer)."""
        if b.registration_type != "Business_Name":
            return None
        owners = [o for o in officers if o.is_owner and o.bvn_ciphertext]
        owners.sort(key=lambda o: o.user_id != b.owner_user_id)
        return decrypt_pii(owners[0].bvn_ciphertext) if owners else None

    def _business_input(self, b: Business, officers: list[BusinessOfficer]) -> BusinessInput:
        return BusinessInput(
            ref=str(b.id),
            business_name=b.legal_name,
            registration_type=b.registration_type,
            date_of_registration=b.date_of_registration,
            industry=b.industry,
            description=b.description,
            website=b.website,
            email_general=b.email_general,
            email_support=b.email_support,
            email_dispute=b.email_dispute,
            phone=b.phone,
            main_address=Address(**b.operating_address),
            registered_address=Address(**b.registered_address),
            officers=[self._officer_input(o, e.role) for o in officers for e in _entries(o)],
            business_bvn=self._business_bvn(b, officers),
        )

    @staticmethod
    def _match(officers: list[BusinessOfficer], answered: list[AnchorOfficer]) -> None:
        """Give each of our entries Anchor's id: by role and name first, then
        by position within the same role. Never across roles; anything still
        unmatched stays empty (and is logged) rather than guessed."""
        left: dict[str, list[AnchorOfficer]] = defaultdict(list)
        for a in answered:
            left[(a.role or "").upper()].append(a)
        unmatched: list[tuple[BusinessOfficer, _Entry]] = []
        for o in officers:
            for e in _entries(o):
                pool = left[e.role]
                hit = next(
                    (
                        a
                        for a in pool
                        if (a.first_name or "").lower() == (o.first_name or "").lower()
                        and (a.last_name or "").lower() == (o.last_name or "").lower()
                    ),
                    None,
                )
                if hit is None:
                    unmatched.append((o, e))
                    continue
                pool.remove(hit)
                setattr(o, e.attr, hit.id)
        for o, e in unmatched:
            pool = left[e.role]
            if pool:
                setattr(o, e.attr, pool.pop(0).id)
            else:
                log.warning("business kyb: no Anchor id for officer=%s role=%s", o.id, e.role)

    # ── send ──────────────────────────────────────────────────────────────

    def approved_this_round(self, b: Business) -> bool:
        """Compliance approved since the business last moved into ``in_review``
        (a claim, or the return after Anchor refused). An approval from an
        earlier round does not count: the customer may have changed things."""
        round_start = current_review_round(self._db, b.id)
        if round_start is None:
            return False
        approved = self._db.execute(
            select(BusinessVerificationEvent.created_at)
            .where(BusinessVerificationEvent.business_id == b.id)
            .where(BusinessVerificationEvent.reason_code == APPROVED_REASON)
            .order_by(BusinessVerificationEvent.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        return approved is not None and approved >= round_start.created_at

    def _checks_open(self, b: Business) -> bool:
        if business_screening.business_name_status(self._db, b.id) in _OPEN_SCREENING:
            return True
        return any(
            o.screening in _OPEN_SCREENING or o.identity_check in _FAILED_IDENTITY
            for o in self._officers(b)
        )

    def _claim(self, business_id: uuid.UUID, *, require_approval: bool = False) -> Business:
        """Take the send for this business, in one short committed step.

        ``require_approval`` (the Celery send, Task B5): refuse unless
        compliance approved this review round and no screening match or failed
        identity check is open now, all decided under the row lock, so a
        retry that outlives a request for changes and a new claim sends
        nothing nobody approved."""
        b = self._lock(business_id)
        if b.status != S.in_review.value or not can_move(b.status, S.kyb_submitted):
            self._db.rollback()
            raise KybNotReady(b.status)
        if require_approval and not self.approved_this_round(b):
            self._db.rollback()
            raise KybNotReady(b.status, "not_approved")
        if require_approval and self._checks_open(b):
            self._db.rollback()
            raise KybNotReady(b.status, "checks_open")
        started = _aware(b.kyb_send_started_at)
        if started is not None and datetime.now(UTC) - started < SEND_CLAIM_TTL:
            self._db.rollback()
            raise KybNotReady(b.status, "send_in_progress")
        b.kyb_send_started_at = datetime.now(UTC)
        self._db.commit()
        return b

    def _release(self, business_id: uuid.UUID) -> None:
        self._db.rollback()
        self._db.execute(
            update(Business).where(Business.id == business_id).values(kyb_send_started_at=None)
        )
        self._db.commit()

    async def send_to_anchor(
        self,
        business_id: uuid.UUID,
        *,
        admin_id: uuid.UUID | None = None,
        require_approval: bool = False,
    ) -> Business:
        """Compliance approved: hand the business to Anchor for KYB.

        Raises ``KybNotReady`` unless the business is ``in_review`` and no
        other send runs, ``KybCreateUnknown`` when an earlier create was never
        answered, and lets an ``AnchorError`` through with the business still
        ``in_review`` (the steps done so far are kept; calling again resumes)."""
        b = self._claim(business_id, require_approval=require_approval)
        try:
            await self._send(b)
        except BaseException:
            self._release(business_id)
            raise
        b = self._lock(business_id)
        if b.status != S.in_review.value:
            # Only after a send outlived its claim (TTL) can someone have
            # moved it meanwhile: leave the state, free the claim.
            b.kyb_send_started_at = None
            self._db.commit()
            raise KybNotReady(b.status, "moved")
        transition(
            self._db,
            b,
            S.kyb_submitted,
            actor_type=BusinessActorType.admin if admin_id else BusinessActorType.system,
            actor_admin_id=admin_id,
            reason_code="kyb_started",
        )
        b.kyb_send_started_at = None
        self._db.commit()
        # Anchor (and the fake) may answer at once; the sweeper covers the rest.
        return await self.apply_kyb_status(business_id)

    async def _send(self, b: Business) -> None:
        officers = self._officers(b)
        if b.anchor_customer_id is None:
            if b.anchor_create_attempted_at is not None:
                from app.services.anchor_freeze_service import ops_alert  # noqa: PLC0415

                ops_alert(
                    "business_kyb_create_unknown",
                    b.owner_user_id,
                    f"business_id={b.id}: an earlier Anchor create was never answered",
                )
                raise KybCreateUnknown(str(b.id))
            # Build the request first: a failure here (a decrypt error) must not
            # leave a marker for a create that never went out.
            payload = self._business_input(b, officers)
            b.anchor_create_attempted_at = datetime.now(UTC)
            self._db.commit()
            try:
                customer = await self._client.create_business_customer(payload)
            except AnchorUnavailable:
                raise  # the outcome is unknown: the marker stays
            except AnchorError as exc:
                # Only a plain validation refusal (400 or 422) proves nothing was
                # created. "Already exists" answers (a subclass: email or BVN in
                # use, duplicate) may be our own earlier lost create, and 408,
                # 409, 429 are ambiguous: those keep the marker.
                if type(exc) is AnchorError and exc.status in (400, 422):
                    self._db.rollback()
                    self._db.execute(
                        update(Business)
                        .where(Business.id == b.id)
                        .values(anchor_create_attempted_at=None)
                    )
                    self._db.commit()
                raise
            b.anchor_customer_id = customer.id
            self._match(officers, customer.officers)
            self._db.commit()  # the customer exists at Anchor: never create it twice
        else:
            await self._sync_officers(b, officers)
        await self._send_documents(b)
        assert b.anchor_customer_id is not None
        await self._client.start_kyb(b.anchor_customer_id)

    async def _remove_at_anchor(self, cid: str, anchor_id: str) -> None:
        try:
            await self._client.remove_officer(cid, anchor_id)
        except AnchorError as exc:
            if not _not_found(exc):  # already gone counts as done
                raise

    async def _sync_officers(self, b: Business, officers: list[BusinessOfficer]) -> None:
        """A resubmitted business: bring Anchor's officers in line with ours.
        One id column per role, so a role change is a remove plus an add."""
        cid = b.anchor_customer_id
        assert cid is not None
        for o in self._officers(b, removed=True):
            for e in _ROLES:
                anchor_id = getattr(o, e.attr)
                if anchor_id:
                    await self._remove_at_anchor(cid, anchor_id)
                    setattr(o, e.attr, None)
                    self._db.commit()
        for o in officers:
            wanted = {e.attr for e in _entries(o)}
            for e in _ROLES:
                anchor_id = getattr(o, e.attr)
                if anchor_id and e.attr not in wanted:
                    await self._remove_at_anchor(cid, anchor_id)
                    setattr(o, e.attr, None)
                elif anchor_id:
                    try:
                        await self._client.update_officer(
                            cid, anchor_id, self._officer_input(o, e.role)
                        )
                    except AnchorError as exc:
                        if not _not_found(exc):
                            raise
                        anchor_id = None  # gone at Anchor: add it again below
                        setattr(o, e.attr, None)
                if not anchor_id and e.attr in wanted:
                    added = await self._client.add_officer(cid, self._officer_input(o, e.role))
                    setattr(o, e.attr, added.id)
                self._db.commit()

    def _payload(
        self, b: Business, doc: BusinessDocument
    ) -> tuple[bytes | None, str | None, str | None]:
        """(file, file name, text) for one of our documents."""
        if doc.doc_type in _TEXT_DOCUMENTS:
            if doc.doc_type == "TIN":
                return None, None, decrypt_pii(b.tin_ciphertext) if b.tin_ciphertext else None
            return None, None, doc.text_value
        if doc.file_ciphertext is None:
            return None, None, None
        data = open_bytes(doc.file_ciphertext, owner=document_seal_owner(doc.id))
        name = f"{doc.doc_type.lower()}.{_EXTENSIONS.get(doc.mime or '', 'pdf')}"
        return data, name, None

    async def _send_documents(self, b: Business) -> None:
        """Upload every current document Anchor has a slot for and that the
        customer uploaded since the last send. One commit per document."""
        cid = b.anchor_customer_id
        assert cid is not None
        slots = {d.document_type: d for d in await self._client.list_customer_documents(cid)}
        for doc in self._current_documents(b):
            # A document Anchor asked for again (``rejected``) waits for a new
            # upload: sending the same file back would clear the request.
            if doc.status != BusinessDocumentStatus.uploaded.value:
                continue
            slot = slots.get(doc.doc_type)
            if slot is None:
                log.info("business kyb: no Anchor slot for type=%s", doc.doc_type)
                continue
            file, name, text = self._payload(b, doc)
            if file is None and text is None:
                continue
            await self._client.upload_document(
                cid, slot.id, file=file, file_name=name, mime=doc.mime, text=text
            )
            doc.status = BusinessDocumentStatus.sent.value
            doc.anchor_document_id = slot.id
            self._db.commit()

    # ── apply ─────────────────────────────────────────────────────────────

    async def apply_kyb_status(self, business_id: uuid.UUID) -> Business:
        """Read the business's KYB status from Anchor and move to match it.

        While Anchor waits for documents (or has just been started and had no
        document slots yet), anything not yet sent is sent first; a failed send is logged and the status is still read
        (the sweeper retries the send)."""
        b = self._db.get(Business, business_id)
        if b is None or b.anchor_customer_id is None or S(b.status) not in KYB_IN_FLIGHT:
            return b  # type: ignore[return-value]
        cid = b.anchor_customer_id
        # Anchor makes its document slots a moment after the customer, so a
        # send right after the create can find none (staging B10): documents
        # still ``uploaded`` go out on a later read, while Anchor waits for
        # them or has not asked yet.
        if b.status in (S.awaiting_documents.value, S.kyb_submitted.value):
            try:
                await self._send_documents(b)
            except AnchorError as exc:
                self._db.rollback()
                log.warning("business kyb: document send failed status=%s", exc.status)
        started = datetime.now(UTC)
        customer = await self._client.get_business_customer(cid)
        slots: list[CustomerDocument] = []
        if customer.kyb_status == "awaiting_documents":
            slots = await self._client.list_customer_documents(cid)
        b = self._lock(business_id)  # read again after the network calls
        checked = _aware(b.kyb_checked_at)
        if checked is not None and checked > started:
            self._db.rollback()  # a newer read was applied meanwhile
            return b
        b.kyb_checked_at = started
        previous = b.kyb_last_status
        b.kyb_last_status = customer.kyb_status
        if S(b.status) in KYB_IN_FLIGHT:
            self._apply(b, customer, slots, previous)
        self._db.commit()
        if b.status == S.verified.value:
            try:
                await self._refresh_documents(b)
            except AnchorError as exc:
                self._db.rollback()
                log.warning("business kyb: document refresh failed status=%s", exc.status)
        return b

    def _apply(
        self,
        b: Business,
        customer: BusinessCustomer,
        slots: list[CustomerDocument],
        previous: str | None,
    ) -> None:
        status = customer.kyb_status
        if status == "error":
            if previous != "error":  # once when it appears, not every sweep
                from app.services.anchor_freeze_service import ops_alert  # noqa: PLC0415

                ops_alert("business_kyb_error", b.owner_user_id, f"business_id={b.id}")
            return
        target = KYB_TO_STATUS.get(status)
        if target is None:
            return
        if target == S.awaiting_documents:
            self._record_awaited(b, customer, slots)
        if b.status == target.value:
            return
        if not can_move(b.status, target):
            log.warning("business kyb: %s to %s not allowed id=%s", b.status, target.value, b.id)
            return
        note = _redact(customer.detail)
        if target == S.awaiting_documents:
            note = "awaiting: " + ", ".join(d.type for d in customer.required_documents)
        elif target == S.verified and self._uploaded_while_awaiting(b):
            # Documents compliance has not seen went to Anchor: due for review.
            b.next_review_at = datetime.now(UTC)
            note = "documents uploaded while awaiting: compliance to review"
        transition(
            self._db,
            b,
            target,
            actor_type=_ANCHOR,
            reason_code=f"kyb_{status}",
            note=note,
        )
        if target == S.verified:
            b.verified_at = datetime.now(UTC)
            business_risk_service.apply_rules(self._db, b)
            business_risk_service.schedule_first_review(b)
            # Suspended while Anchor was checking: it never becomes payable.
            business_freeze_service.apply_state(self._db, b)
        elif target == S.changes_requested:
            # Anchor's own text stays in the internal note (Task B5).
            b.review_reason_codes = [PARTNER_CHANGE_REASON]
        elif target == S.kyb_rejected:
            # Compliance decides what happens next: fix it or reject it.
            transition(
                self._db,
                b,
                S.in_review,
                actor_type=BusinessActorType.system,
                reason_code="kyb_rejected_back_to_compliance",
            )

    def _uploaded_while_awaiting(self, b: Business) -> bool:
        """Any upload Anchor asked for since the last send to Anchor."""
        latest = self._db.execute(
            select(BusinessVerificationEvent.reason_code)
            .where(BusinessVerificationEvent.business_id == b.id)
            .where(
                BusinessVerificationEvent.reason_code.in_(("kyb_started", AWAITED_UPLOAD_REASON))
            )
            .order_by(BusinessVerificationEvent.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        return latest == AWAITED_UPLOAD_REASON

    def _record_awaited(
        self, b: Business, customer: BusinessCustomer, slots: list[CustomerDocument]
    ) -> None:
        """Anchor wants these documents (again). A document is asked for again
        only when Anchor's own slot says it holds nothing; a fresh upload that
        Anchor has not reviewed yet is left alone."""
        current: dict[str, BusinessDocument] = {
            str(d.doc_type): d for d in self._current_documents(b)
        }
        submitted = {s.document_type for s in slots if s.submitted}
        for wanted in customer.required_documents:
            doc = current.get(wanted.type)
            if doc is None:
                self._db.add(
                    BusinessDocument(
                        business_id=b.id,
                        doc_type=wanted.type,
                        status=BusinessDocumentStatus.missing.value,
                    )
                )
            elif (
                doc.status
                in (BusinessDocumentStatus.sent.value, BusinessDocumentStatus.approved.value)
                and wanted.type not in submitted
            ):
                doc.status = BusinessDocumentStatus.rejected.value

    async def _refresh_documents(self, b: Business) -> None:
        """Mark what Anchor verified as approved (after approval)."""
        cid = b.anchor_customer_id
        assert cid is not None
        verified = {d.id for d in await self._client.list_customer_documents(cid) if d.verified}
        for doc in self._current_documents(b):
            if doc.anchor_document_id in verified:
                doc.status = BusinessDocumentStatus.approved.value
        self._db.commit()


def current_review_round(db: Session, business_id: uuid.UUID) -> BusinessVerificationEvent | None:
    """The last real move into ``in_review`` (a claim, or back from Anchor's
    refusal): the start of the current review round."""
    return db.execute(
        select(BusinessVerificationEvent)
        .where(BusinessVerificationEvent.business_id == business_id)
        .where(BusinessVerificationEvent.to_status == S.in_review.value)
        .where(BusinessVerificationEvent.from_status != S.in_review.value)
        .order_by(BusinessVerificationEvent.created_at.desc())
        .limit(1)
    ).scalar_one_or_none()


def awaited_document_types(db: Session, b: Business) -> list[str]:
    """Documents the customer must (re)upload while Anchor waits for them."""
    if b.status != S.awaiting_documents.value:
        return []
    rows = db.execute(
        select(BusinessDocument.doc_type)
        .where(BusinessDocument.business_id == b.id)
        .where(BusinessDocument.officer_id.is_(None))
        .where(BusinessDocument.superseded_at.is_(None))
        .where(
            BusinessDocument.status.in_(
                (BusinessDocumentStatus.missing.value, BusinessDocumentStatus.rejected.value)
            )
        )
        .order_by(BusinessDocument.created_at)
    ).scalars()
    return list(rows)

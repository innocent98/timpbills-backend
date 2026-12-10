"""KYB with Anchor for a business (business plan 4.1 and 4.5, Task B4).

Two entry points:

* ``send_to_anchor``: after compliance approves (Task B5 calls it), create the
  business customer, its officers and documents at Anchor, start KYB and move
  ``in_review`` to ``kyb_submitted``. Each step commits as it goes, so a
  failure part way is resumed by calling it again (no second customer, no
  document sent twice).
* ``apply_kyb_status``: read the status **from Anchor** (``GET``) and move the
  business. Webhooks and the sweeper both call it; a webhook's own type is
  never trusted (an event only says "look now").

Anchor's answers map to our states:

    awaiting_documents   -> awaiting_documents (the documents asked for are recorded)
    manual_review        -> kyb_manual_review
    approved             -> verified (Task B7 opens the account, then active)
    rejected             -> kyb_rejected, then in_review: compliance decides
    reenter_information  -> changes_requested (the customer fixes and resubmits)
    error                -> no move, ops alert
    pending, unverified, unknown -> no move

Identity numbers are decrypted only to build the request for Anchor and
never logged. Anchor's free text (``detail``) goes only into the internal
event note, with digit runs redacted, never to the customer.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.logger import log
from app.core.pii_crypto import decrypt_pii
from app.core.sealed_bytes import open_bytes
from app.db.models._enums import BusinessActorType, BusinessDocumentStatus
from app.db.models._enums import BusinessStatus as S
from app.db.models.business import Business
from app.db.models.business_document import BusinessDocument, document_seal_owner
from app.db.models.business_officer import BusinessOfficer
from app.integrations.anchor.business import AnchorBusinessApi
from app.integrations.anchor.business_schemas import (
    Address,
    AnchorOfficer,
    BusinessCustomer,
    BusinessInput,
    OfficerInput,
)
from app.services.business_state import KYB_IN_FLIGHT, can_move, transition

_ANCHOR = BusinessActorType.anchor
_TEXT_DOCUMENTS = frozenset({"RC_NUMBER", "BN_NUMBER", "TIN"})
_EXTENSIONS = {"application/pdf": "pdf", "image/png": "png", "image/jpeg": "jpg"}
_DIGITS = re.compile(r"\d{6,}")

KYB_TO_STATUS: dict[str, S] = {
    "awaiting_documents": S.awaiting_documents,
    "manual_review": S.kyb_manual_review,
    "approved": S.verified,
    "rejected": S.kyb_rejected,
    "reenter_information": S.changes_requested,
}


class KybNotReady(Exception):
    """The business is not in a state that can be sent to Anchor."""

    def __init__(self, status: str) -> None:
        super().__init__(f"cannot send a business in {status} to Anchor")
        self.status = status


@dataclass(frozen=True)
class _Entry:
    """One Anchor officer entry of one of our officers."""

    role: str  # DIRECTOR | OWNER
    attr: str  # the column holding Anchor's id for this entry


def _entries(o: BusinessOfficer) -> list[_Entry]:
    if o.is_director and o.is_owner:
        return [_Entry("DIRECTOR", "anchor_officer_id"), _Entry("OWNER", "anchor_owner_officer_id")]
    if o.is_director:
        return [_Entry("DIRECTOR", "anchor_officer_id")]
    return [_Entry("OWNER", "anchor_officer_id")]


def _redact(text: str | None) -> str | None:
    """Anchor's free text may echo an identity number."""
    return _DIGITS.sub("[redacted]", text)[:500] if text else None


def _address(value: dict[str, Any] | None) -> Address | None:
    return Address(**value) if value else None


class BusinessKybService:
    def __init__(self, db: Session, client: AnchorBusinessApi) -> None:
        self._db = db
        self._client = client

    # ── rows ──────────────────────────────────────────────────────────────

    def _lock(self, business_id: uuid.UUID, *, nowait: bool = False) -> Business:
        b = self._db.execute(
            select(Business)
            .where(Business.id == business_id)
            .with_for_update(nowait=nowait)
            .execution_options(populate_existing=True)
        ).scalar_one()
        return b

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
        )

    @staticmethod
    def _match(officers: list[BusinessOfficer], answered: list[AnchorOfficer]) -> None:
        """Give each of our entries Anchor's id: by role and name, then by
        position (the order they were sent in) for anything left."""
        sent = [(o, e) for o in officers for e in _entries(o)]
        left = list(answered)
        unmatched: list[tuple[BusinessOfficer, _Entry]] = []
        for o, e in sent:
            hit = next(
                (
                    a
                    for a in left
                    if (a.role or "").upper() == e.role
                    and (a.first_name or "").lower() == (o.first_name or "").lower()
                    and (a.last_name or "").lower() == (o.last_name or "").lower()
                ),
                None,
            )
            if hit is None:
                unmatched.append((o, e))
                continue
            left.remove(hit)
            setattr(o, e.attr, hit.id)
        for (o, e), a in zip(unmatched, left, strict=False):
            setattr(o, e.attr, a.id)

    # ── send ──────────────────────────────────────────────────────────────

    async def send_to_anchor(
        self, business_id: uuid.UUID, *, admin_id: uuid.UUID | None = None
    ) -> Business:
        """Compliance approved: hand the business to Anchor for KYB.

        Raises ``KybNotReady`` unless the business is ``in_review``, and lets
        an ``AnchorError`` through with the business still ``in_review`` (the
        steps done so far are kept; calling again resumes)."""
        b = self._lock(business_id, nowait=True)
        if b.status != S.in_review.value:
            raise KybNotReady(b.status)
        if not can_move(b.status, S.kyb_submitted):
            raise KybNotReady(b.status)
        officers = self._officers(b)
        if b.anchor_customer_id is None:
            customer = await self._client.create_business_customer(
                self._business_input(b, officers)
            )
            b.anchor_customer_id = customer.id
            self._match(officers, customer.officers)
            self._db.commit()  # the customer exists at Anchor: never create it twice
        else:
            await self._sync_officers(b, officers)
        await self._send_documents(b)
        await self._client.start_kyb(b.anchor_customer_id)
        b = self._lock(business_id)
        transition(
            self._db,
            b,
            S.kyb_submitted,
            actor_type=BusinessActorType.admin if admin_id else BusinessActorType.system,
            actor_admin_id=admin_id,
            reason_code="kyb_started",
        )
        self._db.commit()
        # Anchor (and the fake) may answer at once; the sweeper covers the rest.
        return await self.apply_kyb_status(business_id)

    async def _sync_officers(self, b: Business, officers: list[BusinessOfficer]) -> None:
        """A resubmitted business: bring Anchor's officers in line with ours."""
        cid = b.anchor_customer_id
        assert cid is not None
        for o in self._officers(b, removed=True):
            for attr in ("anchor_officer_id", "anchor_owner_officer_id"):
                anchor_id = getattr(o, attr)
                if anchor_id:
                    await self._client.remove_officer(cid, anchor_id)
                    setattr(o, attr, None)
                    self._db.commit()
        for o in officers:
            wanted = {e.attr: e for e in _entries(o)}
            for attr in ("anchor_officer_id", "anchor_owner_officer_id"):
                anchor_id = getattr(o, attr)
                entry = wanted.get(attr)
                if anchor_id and entry is None:
                    await self._client.remove_officer(cid, anchor_id)
                    setattr(o, attr, None)
                elif anchor_id and entry is not None:
                    await self._client.update_officer(
                        cid, anchor_id, self._officer_input(o, entry.role)
                    )
                elif entry is not None:
                    added = await self._client.add_officer(cid, self._officer_input(o, entry.role))
                    setattr(o, attr, added.id)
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
        """Upload every current document Anchor has a slot for and has not
        been sent yet. One commit per document, so a retry skips the sent."""
        cid = b.anchor_customer_id
        assert cid is not None
        slots = {d.document_type: d for d in await self._client.list_customer_documents(cid)}
        for doc in self._current_documents(b):
            # Only what the customer uploaded since the last send. A document
            # Anchor asked for again (``rejected``) waits for a new upload:
            # sending the same file back would clear the request unanswered.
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

        While Anchor waits for documents, anything the customer uploaded since
        is sent first (so the sweeper also retries a send that failed)."""
        b = self._db.get(Business, business_id)
        if b is None or b.anchor_customer_id is None or S(b.status) not in KYB_IN_FLIGHT:
            return b  # type: ignore[return-value]
        if b.status == S.awaiting_documents.value:
            await self._send_documents(b)
        customer = await self._client.get_business_customer(b.anchor_customer_id)
        b = self._lock(business_id)  # read again after the network call
        b.kyb_checked_at = datetime.now(UTC)
        if S(b.status) in KYB_IN_FLIGHT:
            self._apply(b, customer)
        self._db.commit()
        if b.status == S.verified.value:
            await self._refresh_documents(b)
        return b

    def _apply(self, b: Business, customer: BusinessCustomer) -> None:
        status = customer.kyb_status
        if status == "error":
            from app.services.anchor_freeze_service import ops_alert  # noqa: PLC0415

            ops_alert("business_kyb_error", b.owner_user_id, f"business_id={b.id}")
            return
        target = KYB_TO_STATUS.get(status)
        if target is None:
            return
        if target == S.awaiting_documents:
            self._record_awaited(b, customer)
        if b.status == target.value:
            return
        if not can_move(b.status, target):
            log.warning("business kyb: %s to %s not allowed id=%s", b.status, target.value, b.id)
            return
        note = _redact(customer.detail)
        if target == S.awaiting_documents:
            note = "awaiting: " + ", ".join(d.type for d in customer.required_documents)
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
        elif target == S.kyb_rejected:
            # Compliance decides what happens next: fix it or reject it.
            transition(
                self._db,
                b,
                S.in_review,
                actor_type=BusinessActorType.system,
                reason_code="kyb_rejected_back_to_compliance",
            )

    def _record_awaited(self, b: Business, customer: BusinessCustomer) -> None:
        """Anchor wants these documents (again): the customer is asked for them
        (``missing`` placeholder, or the sent one marked ``rejected``)."""
        current = {d.doc_type: d for d in self._current_documents(b)}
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
            elif doc.status in (
                BusinessDocumentStatus.sent.value,
                BusinessDocumentStatus.approved.value,
                BusinessDocumentStatus.uploaded.value,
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

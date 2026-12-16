"""Task B4: KYB with Anchor, webhook routing and the KYB sweeper.

Review Focus 1: a business KYB event never marks a person verified, and the
reverse. The fake Anchor business client scripts each outcome by a marker in
the business description. Placeholder identity numbers only.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.deps import get_db
from app.core.config import settings
from app.core.limiter import limiter
from app.core.pii_crypto import encrypt_pii
from app.core.sealed_bytes import seal_bytes
from app.db.models.app_setting import AppSetting
from app.db.models.business import Business
from app.db.models.business_document import BusinessDocument, document_seal_owner
from app.db.models.business_officer import BusinessOfficer
from app.db.models.business_verification_event import BusinessVerificationEvent
from app.db.models.webhook_event import WebhookEvent
from app.integrations.anchor.errors import AnchorEmailInUse, AnchorError, AnchorUnavailable
from app.integrations.anchor.fake_business import reset_fake_business_anchor
from app.main import app
from app.services import anchor_events
from app.services import business_events as be
from app.services.business_kyb import (
    AWAITED_UPLOAD_REASON,
    SEND_CLAIM_TTL,
    BusinessKybService,
    KybCreateUnknown,
    KybNotReady,
)
from app.services.business_service import BusinessService
from app.services.business_state import IllegalBusinessTransition, transition
from app.db.models._enums import BusinessActorType, BusinessStatus
from app.workers.tasks import business_tasks
from tests.business._factories import (
    DIRECTOR_BVN,
    OWNER2_BVN,
    OWNER_BVN,
    business_fields,
    make_eligible_owner,
    make_officer,
)

PDF = b"%PDF-1.4\n% placeholder document\n"
FILE_DOCS = (
    "CERTIFICATE_OF_INCORPORATION",
    "FORM_CAC_2",
    "FORM_CAC_3",
    "FORM_CAC_7",
    "MEMORANDUM_OF_ASSOCIATION",
    "PROOF_OF_ADDRESS",
)
ADDRESS = {
    "address_line1": "1 Placeholder Road",
    "city": "Ikeja",
    "state": "Lagos",
    "country": "NG",
}


def _on(db, key="business_enabled", value="true"):
    db.merge(AppSetting(key=key, value=value))
    db.commit()


@pytest.fixture
def fake():
    return reset_fake_business_anchor()


def _ready(
    db, *, outcome: str | None = None, status: str = "in_review", owner_bvn: str = OWNER_BVN
) -> Business:
    """A business compliance is about to approve: two officers (the owner is
    both director and owner) and every document for an RC company."""
    owner = make_eligible_owner(db, bvn=owner_bvn)
    marker = f" [kyb:{outcome}]" if outcome else ""
    b = Business(
        **business_fields(
            owner,
            industry="commerce_physical_goods",
            description="Sells household goods" + marker,
            registered_address=ADDRESS,
            operating_address=ADDRESS,
            status=status,
        )
    )
    b.tin_ciphertext = encrypt_pii("12345678")
    db.add(b)
    db.commit()
    make_officer(
        db,
        b,
        bvn=owner_bvn,
        user_id=owner.id,
        is_owner=True,
        percentage_owned=Decimal("60.00"),
        first_name="Adaeze",
        last_name="Verified",
    )
    make_officer(
        db,
        b,
        bvn=OWNER2_BVN,
        is_director=False,
        is_owner=True,
        percentage_owned=Decimal("40.00"),
        first_name="Chidi",
    )
    for doc_type in FILE_DOCS:
        d = BusinessDocument(
            id=uuid.uuid4(), business_id=b.id, doc_type=doc_type, status="uploaded"
        )
        d.file_ciphertext = seal_bytes(PDF, owner=document_seal_owner(d.id))
        d.mime, d.size_bytes, d.sha256 = "application/pdf", len(PDF), "0" * 64
        db.add(d)
    db.add(
        BusinessDocument(
            business_id=b.id, doc_type="RC_NUMBER", text_value="RC0000001", status="uploaded"
        )
    )
    db.add(
        BusinessDocument(business_id=b.id, doc_type="TIN", text_value="****5678", status="uploaded")
    )
    db.commit()
    db.refresh(b)
    return b


def _events(db, b) -> list[BusinessVerificationEvent]:
    return (
        db.query(BusinessVerificationEvent)
        .filter_by(business_id=b.id)
        .order_by(BusinessVerificationEvent.created_at, BusinessVerificationEvent.id)
        .all()
    )


def _kyb(db, fake) -> BusinessKybService:
    return BusinessKybService(db, fake)


def _identification(customer_id: str, customer_type: str, kind: str = "approved") -> dict:
    return {
        "id": f"{uuid.uuid4().hex}-anc_et",
        "type": f"customer.identification.{kind}",
        "attributes": {"createdAt": "2026-12-10T10:00:00"},
        "relationships": {"customer": {"data": {"id": customer_id, "type": customer_type}}},
    }


# ── send to Anchor ───────────────────────────────────────────────────────


async def test_send_creates_customer_officers_documents_and_starts_kyb(db_session, fake):
    b = _ready(db_session)
    b = await _kyb(db_session, fake).send_to_anchor(b.id)
    assert b.status == "verified" and b.verified_at is not None and b.anchor_customer_id
    calls = [c[0] for c in fake.calls]
    assert calls.count("create_business_customer") == 1
    assert calls.count("upload_document") == len(FILE_DOCS) + 2
    assert calls.count("start_kyb") == 1
    # The owner is a director and an owner: two Anchor entries (K2 open).
    owner, second = db_session.query(BusinessOfficer).order_by(BusinessOfficer.created_at).all()
    assert owner.anchor_officer_id and owner.anchor_owner_officer_id
    # One column per role: an owner only entry lives in the owner column.
    assert second.anchor_officer_id is None and second.anchor_owner_officer_id
    roles = sorted(o["role"] for o in fake._customer(b.anchor_customer_id)["officers"].values())
    assert roles == ["DIRECTOR", "OWNER", "OWNER"]
    docs = db_session.query(BusinessDocument).filter_by(business_id=b.id).all()
    assert {d.status for d in docs} == {"sent"} and all(d.anchor_document_id for d in docs)
    moves = [(e.from_status, e.to_status, e.actor_type) for e in _events(db_session, b)]
    assert moves == [
        ("in_review", "kyb_submitted", "system"),
        ("kyb_submitted", "verified", "anchor"),
    ]


async def test_send_resumes_after_a_failure_without_repeating_steps(db_session, fake, monkeypatch):
    b = _ready(db_session)
    real = fake.upload_document
    seen = {"n": 0}

    async def flaky(*args, **kw):
        seen["n"] += 1
        if seen["n"] == 3:
            raise AnchorUnavailable(503, "unavailable")
        return await real(*args, **kw)

    monkeypatch.setattr(fake, "upload_document", flaky)
    with pytest.raises(AnchorUnavailable):
        await _kyb(db_session, fake).send_to_anchor(b.id)
    db_session.expire_all()
    b = db_session.get(Business, b.id)
    assert b.status == "in_review" and b.anchor_customer_id
    assert db_session.query(BusinessDocument).filter_by(status="sent").count() == 2

    b = await _kyb(db_session, fake).send_to_anchor(b.id)
    assert b.status == "verified"
    calls = [c[0] for c in fake.calls]
    assert calls.count("create_business_customer") == 1
    assert calls.count("upload_document") == len(FILE_DOCS) + 2  # none sent twice


async def test_send_refused_unless_in_review(db_session, fake):
    b = _ready(db_session, status="submitted")
    with pytest.raises(KybNotReady):
        await _kyb(db_session, fake).send_to_anchor(b.id)
    assert fake.calls == []


async def test_second_send_refused_while_one_runs(db_session, fake):
    b = _ready(db_session)
    b.kyb_send_started_at = datetime.now(UTC)
    db_session.commit()
    with pytest.raises(KybNotReady) as exc:
        await _kyb(db_session, fake).send_to_anchor(b.id)
    assert exc.value.reason == "send_in_progress" and fake.calls == []
    # A claim left by a send that died is taken over after the TTL.
    b.kyb_send_started_at = datetime.now(UTC) - SEND_CLAIM_TTL - timedelta(minutes=1)
    db_session.commit()
    b = await _kyb(db_session, fake).send_to_anchor(b.id)
    assert b.status == "verified" and b.kyb_send_started_at is None


async def test_failed_send_releases_the_claim(db_session, fake, monkeypatch):
    b = _ready(db_session)

    async def down(*args, **kw):
        raise AnchorUnavailable(503, "unavailable")

    monkeypatch.setattr(fake, "start_kyb", down)
    with pytest.raises(AnchorUnavailable):
        await _kyb(db_session, fake).send_to_anchor(b.id)
    db_session.expire_all()
    b = db_session.get(Business, b.id)
    assert b.status == "in_review" and b.kyb_send_started_at is None


async def test_unanswered_create_is_never_repeated(db_session, fake, monkeypatch):
    """A create whose answer was lost may have made a customer at Anchor:
    no second create until someone checks."""
    alerts = []
    monkeypatch.setattr(
        "app.services.anchor_freeze_service.ops_alert",
        lambda kind, user_id, detail="": alerts.append(kind),
    )
    b = _ready(db_session)
    b.anchor_create_attempted_at = datetime.now(UTC) - timedelta(minutes=5)
    db_session.commit()
    with pytest.raises(KybCreateUnknown):
        await _kyb(db_session, fake).send_to_anchor(b.id)
    assert fake.calls == [] and alerts == ["business_kyb_create_unknown"]
    db_session.expire_all()
    assert db_session.get(Business, b.id).kyb_send_started_at is None


async def _capture_create(fake, monkeypatch, error: Exception | None = None):
    seen: list = []
    real = fake.create_business_customer

    async def spy(business):
        seen.append(business)
        if error is not None:
            raise error
        return await real(business)

    monkeypatch.setattr(fake, "create_business_customer", spy)
    return seen


async def test_business_name_sends_the_proprietors_bvn(db_session, fake, monkeypatch):
    """Anchor's sandbox answered 400 "businessBvn must not be blank" for a
    Business_Name customer (staging B10): send the account holder's BVN."""
    seen = await _capture_create(fake, monkeypatch)
    b = _ready(db_session)
    b.registration_type = "Business_Name"
    holder = (
        db_session.query(BusinessOfficer).filter_by(business_id=b.id, user_id=b.owner_user_id).one()
    )
    holder.created_at = datetime.now(UTC) + timedelta(minutes=1)  # created after the other owner
    db_session.commit()
    await _kyb(db_session, fake).send_to_anchor(b.id)
    assert seen[0].business_bvn == OWNER_BVN != OWNER2_BVN


async def test_other_registration_types_send_no_business_bvn(db_session, fake, monkeypatch):
    seen = await _capture_create(fake, monkeypatch)
    b = _ready(db_session)
    await _kyb(db_session, fake).send_to_anchor(b.id)
    assert b.registration_type == "Private_Incorporated" and seen[0].business_bvn is None


@pytest.mark.parametrize("status", [400, 422])
async def test_refused_create_may_be_tried_again(db_session, fake, monkeypatch, status):
    """Anchor answered 400 or 422: nothing was created, so no "unknown" marker
    stays and the next send goes through."""
    await _capture_create(fake, monkeypatch, AnchorError(status, "businessBvn must not be blank"))
    b = _ready(db_session)
    with pytest.raises(AnchorError):
        await _kyb(db_session, fake).send_to_anchor(b.id)
    db_session.expire_all()
    b = db_session.get(Business, b.id)
    assert b.anchor_create_attempted_at is None and b.kyb_send_started_at is None
    monkeypatch.setattr(
        fake, "create_business_customer", type(fake).create_business_customer.__get__(fake)
    )
    b = await _kyb(db_session, fake).send_to_anchor(b.id)
    assert b.anchor_customer_id is not None and b.status != "in_review"


@pytest.mark.parametrize(
    "error",
    [
        AnchorUnavailable(0, "ReadTimeout"),
        AnchorError(409, "conflict"),
        AnchorError(500, "server error"),
        AnchorError(429, "slow"),
        AnchorEmailInUse(400, "customer with this email exists"),
    ],
)
async def test_ambiguous_create_answers_keep_the_unknown_marker(
    db_session, fake, monkeypatch, error
):
    """A timeout, 409, 429, or an "already exists" answer may be our own earlier
    create: the marker stays."""
    await _capture_create(fake, monkeypatch, error)
    b = _ready(db_session)
    with pytest.raises(AnchorError):
        await _kyb(db_session, fake).send_to_anchor(b.id)
    db_session.expire_all()
    assert db_session.get(Business, b.id).anchor_create_attempted_at is not None


# ── Anchor's answers ────────────────────────────────────────────────────


async def test_stale_read_is_not_applied(db_session, fake):
    b = await _kyb(db_session, fake).send_to_anchor(_ready(db_session, outcome="manual_review").id)
    b.kyb_checked_at = datetime.now(UTC) + timedelta(minutes=1)  # a newer read landed
    db_session.commit()
    fake.set_kyb_status(b.anchor_customer_id, "approved")
    b = await _kyb(db_session, fake).apply_kyb_status(b.id)
    assert b.status == "kyb_manual_review"


async def test_documents_go_out_later_when_anchor_had_no_slots_at_the_send(
    db_session, fake, monkeypatch
):
    """Staging B10: Anchor made its document slots after the create, so the
    send found none and started KYB with nothing uploaded. The next read sends
    them."""
    real = fake.list_customer_documents

    async def no_slots_yet(customer_id):
        return []

    monkeypatch.setattr(fake, "list_customer_documents", no_slots_yet)
    b = await _kyb(db_session, fake).send_to_anchor(_ready(db_session, outcome="manual_review").id)
    assert (
        db_session.query(BusinessDocument).filter_by(business_id=b.id, status="sent").count() == 0
    )
    b.status = "kyb_submitted"
    db_session.commit()
    monkeypatch.setattr(fake, "list_customer_documents", real)  # the slots exist now
    b = await _kyb(db_session, fake).apply_kyb_status(b.id)
    docs = db_session.query(BusinessDocument).filter_by(business_id=b.id).all()
    assert {d.status for d in docs} == {"sent"} and all(d.anchor_document_id for d in docs)


async def test_fresh_upload_anchor_holds_is_not_asked_for_again(db_session, fake):
    """Anchor still lists a type it has not reviewed yet: the document it
    already holds stays sent, it is not marked rejected."""
    b = await _kyb(db_session, fake).send_to_anchor(
        _ready(db_session, outcome="awaiting_documents").id
    )
    proof = (
        db_session.query(BusinessDocument)
        .filter_by(business_id=b.id, doc_type="PROOF_OF_ADDRESS", superseded_at=None)
        .one()
    )
    proof.status = "sent"
    db_session.commit()
    row = fake._customer(b.anchor_customer_id)
    for d in row["documents"].values():
        if d["type"] == "PROOF_OF_ADDRESS":
            d["submitted"] = True
    fake._save(b.anchor_customer_id, row)
    b = await _kyb(db_session, fake).apply_kyb_status(b.id)
    db_session.refresh(proof)
    assert b.status == "awaiting_documents" and proof.status == "sent"


async def test_awaiting_documents_records_required_list(db_session, fake):
    b = await _kyb(db_session, fake).send_to_anchor(
        _ready(db_session, outcome="awaiting_documents").id
    )
    assert b.status == "awaiting_documents"
    proof = (
        db_session.query(BusinessDocument)
        .filter_by(business_id=b.id, doc_type="PROOF_OF_ADDRESS", superseded_at=None)
        .one()
    )
    assert proof.status == "rejected"
    assert _events(db_session, b)[-1].note == "awaiting: PROOF_OF_ADDRESS"
    view = BusinessService(db_session).view(b, None)
    assert view["missing"] == [
        {
            "code": "DOCUMENT_MISSING",
            "message": "Upload this document.",
            "doc_type": "PROOF_OF_ADDRESS",
        }
    ]


async def test_reenter_information_back_to_changes_requested(db_session, fake):
    b = await _kyb(db_session, fake).send_to_anchor(
        _ready(db_session, outcome="reenter_information").id
    )
    assert b.status == "changes_requested"
    last = _events(db_session, b)[-1]
    assert (last.actor_type, last.reason_code) == ("anchor", "kyb_reenter_information")


async def test_rejected_by_anchor_back_to_compliance(db_session, fake):
    b = await _kyb(db_session, fake).send_to_anchor(_ready(db_session, outcome="rejected").id)
    assert b.status == "in_review"
    moves = [(e.from_status, e.to_status, e.actor_type) for e in _events(db_session, b)][-2:]
    assert moves == [
        ("kyb_submitted", "kyb_rejected", "anchor"),
        ("kyb_rejected", "in_review", "system"),
    ]


async def test_manual_review_and_error(db_session, fake, monkeypatch):
    b = await _kyb(db_session, fake).send_to_anchor(_ready(db_session, outcome="manual_review").id)
    assert b.status == "kyb_manual_review"

    alerts = []
    monkeypatch.setattr(
        "app.services.anchor_freeze_service.ops_alert",
        lambda kind, user_id, detail="": alerts.append(kind),
    )
    fake.set_kyb_status(b.anchor_customer_id, "error", "fake error 22200000011")
    b = await _kyb(db_session, fake).apply_kyb_status(b.id)
    assert b.status == "kyb_manual_review" and alerts == ["business_kyb_error"]
    # Once when it appears, not on every sweep.
    await _kyb(db_session, fake).apply_kyb_status(b.id)
    assert alerts == ["business_kyb_error"]


async def test_anchor_detail_is_redacted_in_the_event_note(db_session, fake):
    b = await _kyb(db_session, fake).send_to_anchor(_ready(db_session, outcome="manual_review").id)
    fake.set_kyb_status(b.anchor_customer_id, "reenter_information", "BVN 22200000011 mismatch")
    b = await _kyb(db_session, fake).apply_kyb_status(b.id)
    note = _events(db_session, b)[-1].note
    assert "22200000011" not in note and "[redacted]" in note


async def test_awaited_upload_through_the_api_completes_kyb(db_session, fake):
    """The customer re-uploads what Anchor asked for; it goes straight on and
    (with the fake) KYB completes. Any other type is refused."""
    from app.api.deps import require_full_auth_gates

    b = await _kyb(db_session, fake).send_to_anchor(
        _ready(db_session, outcome="awaiting_documents").id
    )
    from app.db.models.user import User

    owner = db_session.get(User, b.owner_user_id)
    _on(db_session)

    def _db():
        yield db_session

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[require_full_auth_gates] = lambda: owner
    limiter.enabled = False
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            url = f"/api/v1/businesses/{b.id}/documents"
            r = await c.post(
                url,
                data={"doc_type": "FORM_CAC_2"},
                files={"file": ("a.pdf", PDF, "application/pdf")},
            )
            assert r.status_code == 422 and r.json()["error"]["details"]["allowed"] == [
                "PROOF_OF_ADDRESS"
            ]
            r = await c.post(
                url,
                data={"doc_type": "PROOF_OF_ADDRESS"},
                files={"file": ("p.pdf", PDF, "application/pdf")},
            )
            assert r.status_code == 201, r.text
            assert r.json()["data"]["document"]["status"] == "sent"
    finally:
        limiter.enabled = True
        app.dependency_overrides.clear()
    db_session.expire_all()
    b = db_session.get(Business, b.id)
    assert b.status == "verified"
    # Compliance never saw that upload: recorded, and the business is due a review.
    reasons = [e.reason_code for e in _events(db_session, b)]
    assert AWAITED_UPLOAD_REASON in reasons and b.next_review_at is not None
    assert _events(db_session, b)[-1].note == (
        "documents uploaded while awaiting: compliance to review"
    )


async def test_resend_after_changes_updates_anchor_without_a_new_customer(db_session, fake):
    b = await _kyb(db_session, fake).send_to_anchor(
        _ready(db_session, outcome="reenter_information").id
    )
    assert b.status == "changes_requested"
    make_officer(db_session, b, bvn=DIRECTOR_BVN, first_name="Bola")
    b.status = "in_review"  # resubmitted and claimed (Task B5)
    db_session.commit()
    await _kyb(db_session, fake).send_to_anchor(b.id)
    calls = [c[0] for c in fake.calls]
    assert calls.count("create_business_customer") == 1
    assert calls.count("add_officer") == 1 and calls.count("update_officer") == 3
    assert calls.count("start_kyb") == 2


# ── the state machine ───────────────────────────────────────────────────


async def test_every_transition_writes_event(db_session, fake):
    b = _ready(db_session, outcome="awaiting_documents")
    b = await _kyb(db_session, fake).send_to_anchor(b.id)
    fake.set_kyb_status(b.anchor_customer_id, "manual_review")
    await _kyb(db_session, fake).apply_kyb_status(b.id)
    fake.set_kyb_status(b.anchor_customer_id, "approved")
    b = await _kyb(db_session, fake).apply_kyb_status(b.id)
    events = _events(db_session, b)
    chain = ["in_review"] + [e.to_status for e in events]
    assert chain == [
        "in_review",
        "kyb_submitted",
        "awaiting_documents",
        "kyb_manual_review",
        "verified",
    ]
    for before, e in zip(chain, events, strict=False):
        assert e.from_status == before
    assert events[-1].to_status == b.status


async def test_illegal_transition_refused(db_session, fake):
    b = _ready(db_session, status="draft")
    with pytest.raises(IllegalBusinessTransition):
        transition(db_session, b, BusinessStatus.verified, actor_type=BusinessActorType.anchor)
    db_session.rollback()
    assert _events(db_session, b) == [] and db_session.get(Business, b.id).status == "draft"

    # Anchor's answer for a business not waiting on KYB moves nothing.
    b.status, b.anchor_customer_id = "active", "anc_bus_cst_placeholder"
    db_session.commit()
    await _kyb(db_session, fake).apply_kyb_status(b.id)
    assert db_session.get(Business, b.id).status == "active" and fake.calls == []


# ── webhook routing (Review Focus 1) ─────────────────────────────────────


async def test_business_event_never_touches_user_kyc(db_session, fake, monkeypatch):
    _on(db_session)
    b = await _kyb(db_session, fake).send_to_anchor(_ready(db_session, outcome="manual_review").id)
    individual = []
    monkeypatch.setattr(anchor_events, "handle_kyc_event", lambda db, p: individual.append(p))
    fake.set_kyb_status(b.anchor_customer_id, "approved")

    await anchor_events.EVENT_HANDLERS["customer.identification.approved"](
        db_session, _identification(b.anchor_customer_id, "BusinessCustomer")
    )
    # Anchor calls it a business, but we do not know it: still not a person's.
    await anchor_events.EVENT_HANDLERS["customer.identification.approved"](
        db_session, _identification("anc_bus_cst_unknown", "BusinessCustomer")
    )
    # Our map knows the id even when Anchor leaves the type out.
    await anchor_events.EVENT_HANDLERS["customer.identification.approved"](
        db_session,
        {
            "type": "customer.identification.approved",
            "relationships": {"customer": {"data": {"id": b.anchor_customer_id}}},
        },
    )
    assert individual == []
    # Verified by Anchor, then Task B7 opened its account on the same event.
    assert db_session.get(Business, b.id).status == "active"


async def test_individual_event_never_touches_business(db_session, fake, monkeypatch):
    _on(db_session)
    b = await _kyb(db_session, fake).send_to_anchor(_ready(db_session, outcome="manual_review").id)
    individual, business = [], []
    monkeypatch.setattr(anchor_events, "handle_kyc_event", lambda db, p: individual.append(p))

    async def record(db, biz, *, event_type):
        business.append(event_type)

    monkeypatch.setattr(be, "handle_business_event", record)
    await anchor_events.EVENT_HANDLERS["customer.identification.approved"](
        db_session, _identification("anc_ind_cst_placeholder", "IndividualCustomer")
    )
    assert len(individual) == 1 and business == []
    # Anchor says person, our map says business: neither path acts.
    await anchor_events.EVENT_HANDLERS["customer.identification.approved"](
        db_session, _identification(b.anchor_customer_id, "IndividualCustomer")
    )
    assert len(individual) == 1 and business == []
    assert db_session.get(Business, b.id).status == "kyb_manual_review"


async def test_event_confirmed_by_get(db_session, fake):
    """The event says approved; Anchor's GET says manual review: GET wins."""
    _on(db_session)
    b = await _kyb(db_session, fake).send_to_anchor(_ready(db_session, outcome="manual_review").id)
    await anchor_events.EVENT_HANDLERS["customer.identification.approved"](
        db_session, _identification(b.anchor_customer_id, "BusinessCustomer")
    )
    assert db_session.get(Business, b.id).status == "kyb_manual_review"
    assert ("get_business_customer", b.anchor_customer_id) in fake.calls

    fake.set_kyb_status(b.anchor_customer_id, "approved")
    await anchor_events.EVENT_HANDLERS["document.approved"](
        db_session, _identification(b.anchor_customer_id, "BusinessCustomer")
    )
    # Approved per GET, then Task B7 opened the account on the same event.
    assert db_session.get(Business, b.id).status == "active"


_SECRET = "test-anchor-webhook-secret"


async def test_flag_off_webhook_stored_not_acted_on(db_session, fake, monkeypatch):
    b = await _kyb(db_session, fake).send_to_anchor(_ready(db_session, outcome="manual_review").id)
    fake.set_kyb_status(b.anchor_customer_id, "approved")
    _on(db_session, value="false")
    before = len(fake.calls)

    def _db():
        yield db_session

    app.dependency_overrides[get_db] = _db
    monkeypatch.setattr(settings, "ANCHOR_WEBHOOK_SECRET", _SECRET)
    monkeypatch.setattr(settings, "ANCHOR_WEBHOOK_ALLOWED_IPS", "127.0.0.1")
    limiter.enabled = False
    body = json.dumps(_identification(b.anchor_customer_id, "BusinessCustomer")).encode()
    sig = base64.b64encode(hmac.new(_SECRET.encode(), body, hashlib.sha1).hexdigest().encode())
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            r = await c.post(
                "/api/v1/webhooks/anchor",
                content=body,
                headers={"x-anchor-signature": sig.decode()},
            )
    finally:
        limiter.enabled = True
        app.dependency_overrides.clear()
    assert r.status_code == 200
    row = db_session.query(WebhookEvent).filter_by(provider="anchor").one()
    assert row.event_type == "customer.identification.approved"
    assert db_session.get(Business, b.id).status == "kyb_manual_review"
    assert len(fake.calls) == before  # nothing asked of Anchor


# ── the sweeper ─────────────────────────────────────────────────────────


async def test_sweeper_reads_due_businesses_and_isolates_failures(db_session, fake, monkeypatch):
    _on(db_session)
    kyb = _kyb(db_session, fake)
    first = await kyb.send_to_anchor(_ready(db_session, outcome="manual_review").id)
    second = await kyb.send_to_anchor(
        _ready(db_session, outcome="manual_review", owner_bvn="22200000044").id
    )
    for b in (first, second):
        b.kyb_checked_at = datetime.now(UTC) - timedelta(hours=1)
        fake.set_kyb_status(b.anchor_customer_id, "approved")
    db_session.commit()
    assert set(business_tasks.due_for_kyb_check(db_session)) == {first.id, second.id}

    real = fake.get_business_customer

    async def flaky(customer_id):
        if customer_id == first.anchor_customer_id:
            raise AnchorUnavailable(503, "unavailable")
        return await real(customer_id)

    monkeypatch.setattr(fake, "get_business_customer", flaky)
    assert await business_tasks.sweep(db_session) == 1
    db_session.expire_all()
    assert db_session.get(Business, first.id).status == "kyb_manual_review"
    # Verified, then the same sweep opened its account (Task B7).
    assert db_session.get(Business, second.id).status == "active"
    # Both checked just now, the failing one too: it goes to the back of the
    # queue instead of holding the head of every batch.
    assert business_tasks.due_for_kyb_check(db_session) == []


async def test_sweeper_does_nothing_while_switched_off(db_session, fake):
    b = await _kyb(db_session, fake).send_to_anchor(_ready(db_session, outcome="manual_review").id)
    fake.set_kyb_status(b.anchor_customer_id, "approved")
    _on(db_session, value="false")
    assert await business_tasks.sweep(db_session) == 0
    assert db_session.get(Business, b.id).status == "kyb_manual_review"

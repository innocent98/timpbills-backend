"""Task B3: the business onboarding API (plan 4.4), end to end over HTTP.

Review Focus 2: the owner must be an officer whose BVN is their own verified
BVN. Placeholder identity numbers only.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.api.deps import get_db, require_full_auth_gates
from app.core.limiter import limiter
from app.db.models._enums import UserAccessState, WalletProvider
from app.db.models.app_setting import AppSetting
from typing import get_args

from app.schemas.business import OFFICER_TITLES, OfficerTitle
from app.db.models.business import Business
from app.db.models.business_document import BusinessDocument
from app.db.models.business_officer import BusinessOfficer
from app.db.models.business_verification_event import BusinessVerificationEvent
from app.db.models.user import KycLevel
from app.db.models.wallet import Wallet
from app.integrations.anchor.fake_business import reset_fake_business_anchor
from app.main import app
from tests.business._factories import (
    DIRECTOR_BVN,
    OWNER2_BVN,
    OWNER_BVN,
    business_payload,
    make_eligible_owner,
    officer_payload,
)

PDF = b"%PDF-1.4\n% placeholder document\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
RC_DOCS = (
    "CERTIFICATE_OF_INCORPORATION",
    "FORM_CAC_2",
    "FORM_CAC_3",
    "FORM_CAC_7",
    "MEMORANDUM_OF_ASSOCIATION",
    "PROOF_OF_ADDRESS",
)


def _on(db, key="business_enabled", value="true"):
    db.merge(AppSetting(key=key, value=value))
    db.commit()


@pytest_asyncio.fixture
async def api(db_session):
    reset_fake_business_anchor()
    state = {"user": make_eligible_owner(db_session)}

    def _db():
        yield db_session

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[require_full_auth_gates] = lambda: state["user"]
    limiter.enabled = False
    _on(db_session)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            c.db = db_session  # type: ignore[attr-defined]
            c.state = state  # type: ignore[attr-defined]
            yield c
    finally:
        limiter.enabled = True
        app.dependency_overrides.clear()


async def _create(api, **kw):
    r = await api.post("/api/v1/businesses", json=business_payload(**kw))
    assert r.status_code == 201, r.text
    return r.json()["data"]["business"]


async def _add_self(api, bid, **kw):
    fields = {"is_self": True, "is_owner": True, "percentage_owned": "100", **kw}
    body = officer_payload(bvn=OWNER_BVN, **fields)
    return await api.post(f"/api/v1/businesses/{bid}/officers", json=body)


async def _complete(api, bid):
    assert (await _add_self(api, bid)).status_code == 201
    for doc_type in RC_DOCS:
        r = await api.post(
            f"/api/v1/businesses/{bid}/documents",
            data={"doc_type": doc_type},
            files={"file": ("doc.pdf", PDF, "application/pdf")},
        )
        assert r.status_code == 201, r.text
    for doc_type, value in (("RC_NUMBER", "RC1234567"), ("TIN", "12345678")):
        r = await api.post(
            f"/api/v1/businesses/{bid}/documents", data={"doc_type": doc_type, "text_value": value}
        )
        assert r.status_code == 201, r.text


# ── gates ────────────────────────────────────────────────────────────────


async def test_flag_off_403(api):
    _on(api.db, value="false")
    for method, path in (
        ("POST", "/api/v1/businesses"),
        ("GET", "/api/v1/businesses/me"),
        ("POST", "/api/v1/businesses/00000000-0000-0000-0000-000000000000/submit"),
    ):
        r = await api.request(method, path, json=business_payload() if method == "POST" else None)
        assert r.status_code == 403, path
        assert r.json()["error"]["code"] == "FEATURE_DISABLED"


@pytest.mark.parametrize("problem", ["tier", "no_bvn", "restricted", "suspended", "legacy_wallet"])
async def test_tier_and_state_gate_b1(api, problem):
    user = api.state["user"]
    if problem == "tier":
        user.kyc_level = KycLevel.tier_1
    elif problem == "no_bvn":
        user.bvn_bidx = None
    elif problem in ("restricted", "suspended"):
        user.access_state = UserAccessState(problem)
    else:
        wallet = api.db.query(Wallet).filter_by(user_id=user.id).one()
        wallet.provider = WalletProvider.paystack
    api.db.commit()
    r = await api.post("/api/v1/businesses", json=business_payload())
    assert r.status_code == 403
    body = r.json()["error"]
    assert body["code"] == "BUSINESS_NOT_ELIGIBLE"
    assert body["details"]["reason"] in ("verification", "account")


async def test_registration_type_not_allowed(api):
    r = await api.post("/api/v1/businesses", json=business_payload(registration_type="Gov"))
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "REGISTRATION_TYPE_NOT_ALLOWED"
    r = await api.post("/api/v1/businesses", json=business_payload(industry="Retail"))
    assert r.json()["error"]["code"] == "INDUSTRY_UNKNOWN"


async def test_one_profile_per_person_and_rejection_wait(api):
    biz = await _create(api)
    r = await api.post("/api/v1/businesses", json=business_payload())
    assert r.status_code == 409 and r.json()["error"]["code"] == "BUSINESS_EXISTS"
    row = api.db.get(Business, __import__("uuid").UUID(biz["id"]))
    row.status = "rejected"
    api.db.add(
        BusinessVerificationEvent(
            business_id=row.id, from_status="in_review", to_status="rejected", actor_type="admin"
        )
    )
    api.db.commit()
    r = await api.post("/api/v1/businesses", json=business_payload())
    assert r.status_code == 409 and r.json()["error"]["code"] == "BUSINESS_COOLDOWN"
    ev = api.db.query(BusinessVerificationEvent).filter_by(to_status="rejected").one()
    api.db.execute(
        BusinessVerificationEvent.__table__.update()
        .where(BusinessVerificationEvent.id == ev.id)
        .values(created_at=datetime.now(UTC) - timedelta(days=31))
    )
    api.db.commit()
    assert (await api.post("/api/v1/businesses", json=business_payload())).status_code == 201


# ── owner match (Review Focus 2) ─────────────────────────────────────────


async def test_owner_must_be_officer_with_matching_bvn(api):
    biz = await _create(api)
    bid = biz["id"]
    # is_self with someone else's BVN is refused.
    r = await api.post(
        f"/api/v1/businesses/{bid}/officers",
        json=officer_payload(bvn=DIRECTOR_BVN, is_self=True, is_owner=True, percentage_owned="100"),
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "OWNER_DETAILS_MISMATCH"
    # Without the owner among the officers, submit lists OWNER_NOT_LISTED.
    await api.post(f"/api/v1/businesses/{bid}/officers", json=officer_payload(bvn=DIRECTOR_BVN))
    r = await api.post(f"/api/v1/businesses/{bid}/submit")
    codes = {m["code"] for m in r.json()["error"]["details"]["missing"]}
    assert "OWNER_NOT_LISTED" in codes
    # The owner's own BVN, even without is_self, links to the owner.
    r = await api.post(
        f"/api/v1/businesses/{bid}/officers",
        json=officer_payload(bvn=OWNER_BVN, is_owner=True, percentage_owned="100"),
    )
    assert r.status_code == 201 and r.json()["data"]["officer"]["is_self"] is True
    row = api.db.query(BusinessOfficer).filter_by(bvn_last4=OWNER_BVN[-4:]).one()
    assert row.user_id == api.state["user"].id


async def test_owner_details_read_only(api):
    biz = await _create(api)
    r = await _add_self(
        api, biz["id"], first_name="Someone", last_name="Else", date_of_birth="2001-01-01"
    )
    officer = r.json()["data"]["officer"]
    # Names and date of birth come from the verified record, not the request.
    assert (officer["first_name"], officer["last_name"]) == ("Adaeze", "Verified")
    assert officer["date_of_birth"] == "1988-03-04"
    # They cannot be changed afterwards either: the update schema has no such fields.
    r = await api.patch(
        f"/api/v1/businesses/{biz['id']}/officers/{officer['id']}", json={"first_name": "Other"}
    )
    assert r.status_code == 422
    # And the owner cannot remove themself.
    r = await api.delete(f"/api/v1/businesses/{biz['id']}/officers/{officer['id']}")
    assert r.status_code == 409 and r.json()["error"]["code"] == "OWNER_OFFICER_REQUIRED"


async def test_every_5_percent_owner_required(api):
    biz = await _create(api)
    bid = biz["id"]
    await api.post(
        f"/api/v1/businesses/{bid}/officers",
        json=officer_payload(bvn=OWNER_BVN, is_self=True, is_owner=True, percentage_owned="60"),
    )
    r = await api.post(f"/api/v1/businesses/{bid}/submit")
    missing = {m["code"]: m for m in r.json()["error"]["details"]["missing"]}
    assert missing["OWNERSHIP_INCOMPLETE"]["unlisted_percent"] == "40.00"
    assert "5%" in missing["OWNERSHIP_INCOMPLETE"]["message"]
    await api.post(
        f"/api/v1/businesses/{bid}/officers",
        json=officer_payload(
            bvn=OWNER2_BVN, is_director=False, is_owner=True, percentage_owned="36"
        ),
    )
    r = await api.post(f"/api/v1/businesses/{bid}/submit")
    codes = {m["code"] for m in r.json()["error"]["details"]["missing"]}
    # 4% unlisted is below the 5% threshold: nothing hidden above it.
    assert "OWNERSHIP_INCOMPLETE" not in codes
    # An owner needs a share, a non owner may not have one.
    r = await api.post(
        f"/api/v1/businesses/{bid}/officers", json=officer_payload(bvn="22200000044", is_owner=True)
    )
    assert r.json()["error"]["code"] == "OWNERSHIP_SHARE_REQUIRED"


async def test_officer_bvn_write_only_never_returned(api):
    biz = await _create(api)
    r = await _add_self(api, biz["id"], nin="70000000099")
    raw = r.text + (await api.get("/api/v1/businesses/me")).text
    for secret in (OWNER_BVN, "70000000099", "A00000077"):
        assert secret not in raw
    officer = r.json()["data"]["officer"]
    assert officer["bvn"] == "****" + OWNER_BVN[-4:]
    assert officer["nin"] == "****0099"
    assert "screening" not in officer and "is_pep" not in officer
    # A malformed BVN does not come back in the 422 either.
    r = await api.post(
        f"/api/v1/businesses/{biz['id']}/officers", json=officer_payload(bvn="2220000001X")
    )
    assert r.status_code == 422 and "2220000001X" not in r.text


# ── documents ────────────────────────────────────────────────────────────


async def test_document_type_size_mime_checked_and_encrypted(api, monkeypatch):
    biz = await _create(api)
    url = f"/api/v1/businesses/{biz['id']}/documents"
    r = await api.post(url, data={"doc_type": "BANK_STATEMENT"}, files={"file": ("a.pdf", PDF)})
    assert r.json()["error"]["code"] == "DOCUMENT_TYPE_NOT_ALLOWED"
    # Content decides, not the declared type.
    r = await api.post(
        url,
        data={"doc_type": "FORM_CAC_2"},
        files={"file": ("a.pdf", b"MZ\x90\x00", "application/pdf")},
    )
    assert r.status_code == 415 and r.json()["error"]["code"] == "DOCUMENT_WRONG_TYPE"
    with monkeypatch.context() as m:
        m.setattr("app.services.business_service.MAX_DOCUMENT_BYTES", 64)
        m.setattr("app.api.v1.endpoints.businesses.MAX_DOCUMENT_BYTES", 64)
        r = await api.post(
            url, data={"doc_type": "FORM_CAC_2"}, files={"file": ("a.pdf", PDF + b"x" * 64)}
        )
        assert r.status_code == 413 and r.json()["error"]["code"] == "DOCUMENT_TOO_LARGE"
    r = await api.post(url, data={"doc_type": "RC_NUMBER"}, files={"file": ("a.pdf", PDF)})
    assert r.json()["error"]["code"] == "DOCUMENT_TEXT_REQUIRED"
    r = await api.post(url, data={"doc_type": "FORM_CAC_2", "text_value": "x"})
    assert r.json()["error"]["code"] == "DOCUMENT_FILE_REQUIRED"

    r = await api.post(url, data={"doc_type": "FORM_CAC_7"}, files={"file": ("p.png", PNG)})
    assert r.status_code == 201
    doc = r.json()["data"]["document"]
    assert doc["mime"] == "image/png" and doc["status"] == "uploaded"
    row = api.db.get(BusinessDocument, __import__("uuid").UUID(doc["id"]))
    assert PNG not in bytes(row.file_ciphertext)  # sealed, not stored as sent
    from app.core.sealed_bytes import open_bytes
    from app.db.models.business_document import document_seal_owner

    assert open_bytes(row.file_ciphertext, owner=document_seal_owner(row.id)) == PNG
    # A second upload of the same type replaces the first.
    await api.post(url, data={"doc_type": "FORM_CAC_7"}, files={"file": ("a.pdf", PDF)})
    assert api.db.query(BusinessDocument).filter_by(doc_type="FORM_CAC_7").count() == 1
    # The TIN is encrypted on the business and masked on the document.
    r = await api.post(url, data={"doc_type": "TIN", "text_value": "12345678"})
    assert r.json()["data"]["document"]["text_value"] == "****5678"
    assert "12345678" not in (await api.get("/api/v1/businesses/me")).text


async def test_required_documents_list(api):
    biz = await _create(api)
    r = await api.get(f"/api/v1/businesses/{biz['id']}/required-documents")
    items = {i["doc_type"]: i for i in r.json()["data"]["required_documents"]}
    assert items["RC_NUMBER"]["input"] == "text" and items["FORM_CAC_2"]["input"] == "file"
    assert not any(i["uploaded"] for i in items.values())


# ── submit and edits ─────────────────────────────────────────────────────


async def test_submit_lists_missing_items(api):
    biz = await _create(api)
    r = await api.post(f"/api/v1/businesses/{biz['id']}/submit")
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "SUBMIT_INCOMPLETE"
    missing = err["details"]["missing"]
    codes = [m["code"] for m in missing]
    assert "DIRECTOR_REQUIRED" in codes and "OWNER_NOT_LISTED" in codes
    assert {m["doc_type"] for m in missing if m["code"] == "DOCUMENT_MISSING"} >= set(RC_DOCS)
    for m in missing:
        assert m["message"] and not any(ch in m["message"] for ch in "-–—")
    me = (await api.get("/api/v1/businesses/me")).json()["data"]["business"]
    assert me["can_submit"] is False and me["missing"]


async def test_draft_may_lack_officer_details_but_submit_lists_them(api):
    """Anchor refuses an officer without address, phone, email or a listed
    title (B10): a draft saves anyway, a submit names what is missing."""
    biz = await _create(api)
    r = await _add_self(api, biz["id"], title=None, email=None, phone=None, address=None)
    assert r.status_code == 201, r.text
    officer = r.json()["data"]["officer"]
    r = await api.post(f"/api/v1/businesses/{biz['id']}/submit")
    assert r.status_code == 422 and r.json()["error"]["code"] == "SUBMIT_INCOMPLETE"
    item = next(
        m
        for m in r.json()["error"]["details"]["missing"]
        if m["code"] == "OFFICER_DETAILS_INCOMPLETE"
    )
    assert item["officer_id"] == officer["id"]
    assert item["fields"] == ["address", "phone", "email", "title"]
    assert item["message"] == "Add the missing details for this person."


async def test_filling_the_officer_details_clears_the_item(api):
    biz = await _create(api)
    r = await _add_self(api, biz["id"], title=None, email=None, phone=None, address=None)
    oid = r.json()["data"]["officer"]["id"]
    r = await api.patch(
        f"/api/v1/businesses/{biz['id']}/officers/{oid}",
        json={
            "title": "Partner",
            "email": "owner@placeholder.example",
            "phone": "+2348012345678",
            "address": {"address_line1": "1 Placeholder Road", "city": "Ikeja", "state": "Lagos"},
        },
    )
    assert r.status_code == 200, r.text
    me = (await api.get("/api/v1/businesses/me")).json()["data"]["business"]
    assert "OFFICER_DETAILS_INCOMPLETE" not in [m["code"] for m in me["missing"]]


async def test_officer_phone_is_stored_in_anchors_local_form(api):
    biz = await _create(api)
    r = await _add_self(api, biz["id"], phone="+2348012345678")
    assert r.status_code == 201, r.text
    assert r.json()["data"]["officer"]["phone"] == "08012345678"


async def test_officer_phone_that_is_not_11_digits_is_refused(api):
    biz = await _create(api)
    r = await _add_self(api, biz["id"], phone="0801234567")
    assert r.status_code == 422


async def test_officer_title_must_be_on_anchors_list_and_the_list_is_in_the_view(api):
    biz = await _create(api)
    r = await _add_self(api, biz["id"], title="Managing Director")
    assert r.status_code == 422
    assert (await _add_self(api, biz["id"], title="VP")).status_code == 201
    me = (await api.get("/api/v1/businesses/me")).json()["data"]["business"]
    assert me["officer_titles"] == list(OFFICER_TITLES)
    assert list(get_args(OfficerTitle)) == list(OFFICER_TITLES)


async def test_submit_moves_to_submitted_and_records_event(api):
    biz = await _create(api)
    await _complete(api, biz["id"])
    r = await api.post(f"/api/v1/businesses/{biz['id']}/submit")
    assert r.status_code == 200, r.text
    assert r.json()["data"]["business"]["status"] == "submitted"
    events = (
        api.db.query(BusinessVerificationEvent).order_by(BusinessVerificationEvent.created_at).all()
    )
    assert [(e.from_status, e.to_status, e.actor_type) for e in events] == [
        (None, "draft", "user"),
        ("draft", "submitted", "user"),
    ]


async def test_submit_blocked_by_open_screening_match(api):
    biz = await _create(api)
    await _complete(api, biz["id"])
    officer = api.db.query(BusinessOfficer).one()
    officer.screening = "possible_match"
    api.db.commit()
    r = await api.post(f"/api/v1/businesses/{biz['id']}/submit")
    assert r.status_code == 422
    missing = r.json()["error"]["details"]["missing"]
    assert [m["code"] for m in missing] == ["OFFICER_DETAILS_PENDING"]
    text = json.dumps(r.json()).lower()
    for word in ("screen", "aml", "alert", "case", "investigat", "sanction", "pep"):
        assert word not in text
    me = (await api.get("/api/v1/businesses/me")).json()["data"]["business"]
    assert me["officers"][0]["details_status"] == "pending"


async def test_identity_mismatch_blocks_submit(api):
    _on(api.db, key="business_identity_checker", value="fake")
    biz = await _create(api)
    await _complete(api, biz["id"])
    # The fake checker: a BVN ending in 0 does not match.
    r = await api.post(
        f"/api/v1/businesses/{biz['id']}/officers", json=officer_payload(bvn="22200000050")
    )
    assert r.json()["data"]["officer"]["details_status"] == "needs_attention"
    r = await api.post(f"/api/v1/businesses/{biz['id']}/submit")
    assert [m["code"] for m in r.json()["error"]["details"]["missing"]] == [
        "OFFICER_DETAILS_MISMATCH"
    ]


async def test_edit_only_in_draft_or_changes_requested(api):
    biz = await _create(api)
    bid = biz["id"]
    await _complete(api, bid)
    await api.post(f"/api/v1/businesses/{bid}/submit")
    r = await api.patch(f"/api/v1/businesses/{bid}", json={"description": "A new description here"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "BUSINESS_NOT_EDITABLE"
    r = await api.post(f"/api/v1/businesses/{bid}/officers", json=officer_payload(bvn=DIRECTOR_BVN))
    assert r.status_code == 409
    row = api.db.get(Business, __import__("uuid").UUID(bid))
    row.status = "changes_requested"
    api.db.commit()
    r = await api.patch(f"/api/v1/businesses/{bid}", json={"description": "A new description here"})
    assert r.status_code == 200
    assert (await api.post(f"/api/v1/businesses/{bid}/submit")).json()["data"]["business"][
        "status"
    ] == "submitted"
    last = (
        api.db.query(BusinessVerificationEvent)
        .order_by(BusinessVerificationEvent.created_at.desc())
        .first()
    )
    assert last.reason_code == "resubmitted"


async def test_change_after_verification_goes_back_to_review(api):
    """B18: allowed, and the business keeps receiving (under_review)."""
    biz = await _create(api)
    row = api.db.get(Business, __import__("uuid").UUID(biz["id"]))
    row.status = "active"
    api.db.commit()
    r = await api.patch(
        f"/api/v1/businesses/{biz['id']}", json={"website": "https://placeholder.example"}
    )
    assert r.status_code == 200 and r.json()["data"]["business"]["status"] == "under_review"
    # Registration type cannot change once verified.
    r = await api.patch(
        f"/api/v1/businesses/{biz['id']}", json={"registration_type": "Business_Name"}
    )
    assert r.status_code == 409


async def test_someone_elses_business_is_not_found(api):
    biz = await _create(api)
    api.state["user"] = make_eligible_owner(api.db, bvn="22200000066")
    for method, path in (
        ("PATCH", f"/api/v1/businesses/{biz['id']}"),
        ("POST", f"/api/v1/businesses/{biz['id']}/submit"),
        ("GET", f"/api/v1/businesses/{biz['id']}/required-documents"),
    ):
        r = await api.request(method, path, json={} if method == "PATCH" else None)
        assert r.status_code == 404 and r.json()["error"]["code"] == "BUSINESS_NOT_FOUND"


# ── B3 Opus review fixes ─────────────────────────────────────────────────


def _row(api, biz) -> Business:
    return api.db.get(Business, __import__("uuid").UUID(biz["id"]))


async def test_create_race_answers_409_not_500(api, monkeypatch):
    """Review 2: a second create that slips past the check hits the one open
    profile index and is answered as BUSINESS_EXISTS."""
    from app.services.business_service import BusinessService

    await _create(api)
    real = BusinessService.current
    calls = {"n": 0}

    def first_call_misses(self, user):
        calls["n"] += 1
        return None if calls["n"] == 1 else real(self, user)

    monkeypatch.setattr(BusinessService, "current", first_call_misses)
    r = await api.post("/api/v1/businesses", json=business_payload())
    assert r.status_code == 409 and r.json()["error"]["code"] == "BUSINESS_EXISTS"
    assert api.db.query(Business).count() == 1


async def test_nin_or_id_change_runs_the_identity_check_again(api):
    """Review 3: a new NIN or ID number never keeps the old result."""
    _on(api.db, key="business_identity_checker", value="fake")
    biz = await _create(api)
    r = await api.post(
        f"/api/v1/businesses/{biz['id']}/officers", json=officer_payload(bvn=DIRECTOR_BVN)
    )
    oid = r.json()["data"]["officer"]["id"]
    officer = api.db.get(BusinessOfficer, __import__("uuid").UUID(oid))
    officer.identity_check = "mismatch"  # a stale result from before
    api.db.commit()
    r = await api.patch(
        f"/api/v1/businesses/{biz['id']}/officers/{oid}", json={"nin": "70000000044"}
    )
    assert r.status_code == 200 and r.json()["data"]["officer"]["details_status"] == "ok"
    officer.identity_check = "mismatch"
    api.db.commit()
    r = await api.patch(
        f"/api/v1/businesses/{biz['id']}/officers/{oid}",
        json={"id_type": "PASSPORT", "id_number": "A00000088"},
    )
    assert r.json()["data"]["officer"]["details_status"] == "ok"


async def test_owner_nin_must_be_their_own(api):
    """Review 3: the owner's NIN is checked against their account's NIN."""
    from app.core.pii_crypto import blind_index

    api.state["user"].nin_bidx = blind_index("70000000011")
    api.db.commit()
    biz = await _create(api)
    r = await _add_self(api, biz["id"], nin="70000000022")
    assert r.status_code == 422 and r.json()["error"]["code"] == "OWNER_DETAILS_MISMATCH"
    r = await _add_self(api, biz["id"], nin="70000000011")
    assert r.status_code == 201


async def test_owner_details_only_from_the_verified_record(api):
    """Review 4: no date of birth on record is refused, never taken from the
    request; the verified middle name is kept."""
    from app.db.models.anchor_account import AnchorAccount

    user = api.state["user"]
    biz = await _create(api)
    user.date_of_birth = None
    api.db.commit()
    r = await _add_self(api, biz["id"], date_of_birth="1990-01-01")
    assert r.status_code == 422 and r.json()["error"]["code"] == "OWNER_DETAILS_UNAVAILABLE"

    user.date_of_birth = __import__("datetime").date(1988, 3, 4)
    api.db.query(AnchorAccount).filter_by(user_id=user.id).update({"middle_name": "Ngozi"})
    api.db.commit()
    officer = await _add_self(api, biz["id"], middle_name="Typed")
    assert officer.status_code == 201
    body = officer.json()["data"]["officer"]
    assert body["middle_name"] == "Ngozi" and body["date_of_birth"] == "1988-03-04"


async def test_officer_rules_still_hold_after_verification(api):
    """Review 5: an active business cannot drop below the officer and
    ownership rules; it keeps receiving in review, so the rules stay on."""
    biz = await _create(api)
    await _add_self(api, biz["id"], percentage_owned="60")
    r = await api.post(
        f"/api/v1/businesses/{biz['id']}/officers",
        json=officer_payload(
            bvn=OWNER2_BVN, is_director=False, is_owner=True, percentage_owned="40"
        ),
    )
    second = r.json()["data"]["officer"]["id"]
    _row(api, biz).status = "active"
    api.db.commit()

    r = await api.delete(f"/api/v1/businesses/{biz['id']}/officers/{second}")
    assert r.status_code == 422 and r.json()["error"]["code"] == "CHANGE_INCOMPLETE"
    codes = [m["code"] for m in r.json()["error"]["details"]["missing"]]
    assert codes == ["OWNERSHIP_INCOMPLETE"]
    api.db.expire_all()
    assert _row(api, biz).status == "active"
    assert api.db.get(BusinessOfficer, __import__("uuid").UUID(second)).removed_at is None

    # Moving the share first keeps it whole: then the removal is allowed.
    me = next(o for o in api.db.query(BusinessOfficer).all() if o.user_id is not None)
    r = await api.patch(
        f"/api/v1/businesses/{biz['id']}/officers/{me.id}", json={"percentage_owned": "100"}
    )
    assert r.status_code == 200
    r = await api.delete(f"/api/v1/businesses/{biz['id']}/officers/{second}")
    assert r.status_code == 200


async def test_replaced_document_kept_once_past_draft(api):
    """Review 6: draft replaces in place; later a replaced file is kept."""
    biz = await _create(api)
    url = f"/api/v1/businesses/{biz['id']}/documents"
    upload = {
        "data": {"doc_type": "FORM_CAC_2"},
        "files": {"file": ("a.pdf", PDF, "application/pdf")},
    }
    for _ in range(2):
        assert (await api.post(url, **upload)).status_code == 201
    assert api.db.query(BusinessDocument).count() == 1

    _row(api, biz).status = "changes_requested"
    api.db.commit()
    assert (await api.post(url, **upload)).status_code == 201
    rows = api.db.query(BusinessDocument).all()
    assert len(rows) == 2
    assert sum(1 for d in rows if d.superseded_at is not None) == 1
    r = await api.get("/api/v1/businesses/me")
    docs = [d for d in r.json()["data"]["business"]["documents"] if d["doc_type"] == "FORM_CAC_2"]
    assert len(docs) == 1


async def test_screening_carries_over_when_a_person_is_added_again(api):
    """Review 8: removing and adding someone does not clear an open check.
    Since Task B6 the owner cannot remove them at all."""
    biz = await _create(api)
    r = await api.post(
        f"/api/v1/businesses/{biz['id']}/officers", json=officer_payload(bvn=DIRECTOR_BVN)
    )
    oid = r.json()["data"]["officer"]["id"]
    officer = api.db.get(BusinessOfficer, __import__("uuid").UUID(oid))
    officer.screening = "possible_match"
    api.db.commit()
    r = await api.delete(f"/api/v1/businesses/{biz['id']}/officers/{oid}")
    assert r.status_code == 409 and "OFFICER_DETAILS_PENDING" in r.text
    # Removed some other way, they still come back with the check open.
    officer.removed_at = datetime.now(UTC)
    api.db.commit()
    r = await api.post(
        f"/api/v1/businesses/{biz['id']}/officers", json=officer_payload(bvn=DIRECTOR_BVN)
    )
    assert r.status_code == 201
    assert r.json()["data"]["officer"]["details_status"] == "pending"


async def test_anchor_outage_after_a_write_keeps_the_write(api, monkeypatch):
    """Nit: a committed create answers 201 with no document list, not 503."""
    from fastapi import HTTPException

    from app.api.v1.endpoints import businesses as endpoint

    async def down(db, b):
        raise HTTPException(status_code=503, detail={"code": "BUSINESS_UNAVAILABLE"})

    monkeypatch.setattr(endpoint, "_required_types", down)
    r = await api.post("/api/v1/businesses", json=business_payload())
    assert r.status_code == 201
    view = r.json()["data"]["business"]
    assert view["required_documents"] is None and view["can_submit"] is False


def test_document_descriptions_have_no_dashes():
    from app.api.v1.endpoints.businesses import _plain

    assert _plain("Form CAC 2 - share allotment") == "Form CAC 2, share allotment"
    assert _plain("Proof — utility bill") == "Proof, utility bill"
    assert _plain("e-mail address") == "e-mail address"

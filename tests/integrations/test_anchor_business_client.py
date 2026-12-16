"""Task B2: the real Anchor business client on the wire (httpx.MockTransport).

Bodies follow Anchor's business customer docs read 2026-12-10 (creation, KYB,
manage, deposit account). Every id, BVN and ID number is a placeholder.
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import httpx
import pytest

from app.core.config import settings
from app.integrations.anchor import client as anchor_client
from app.integrations.anchor.business import (
    AnchorBusinessClient,
    AnchorBusinessMisconfigured,
    business_customer_body,
    select_anchor_business_client,
)
from app.integrations.anchor.business_schemas import (
    INDUSTRIES,
    Address,
    BusinessInput,
    OfficerInput,
    normalize_kyb_status,
    our_industry_key,
)
from app.integrations.anchor.errors import AnchorError
from app.integrations.anchor.fake_business import FakeAnchorBusinessClient

KEY = "anchor-test-key-placeholder-123"
BVN = "22200000009"  # placeholder
ID_NUMBER = "A00000009"  # placeholder


def _address() -> Address:
    return Address(address_line1="1 Placeholder Road", city="Ikeja", state="Lagos")


def _officer(role="DIRECTOR", share=None) -> OfficerInput:
    return OfficerInput(
        ref="officer-ref-1",
        role=role,
        first_name="Ada",
        last_name="Placeholder",
        nationality="NG",
        date_of_birth=date(1990, 5, 1),
        bvn=BVN,
        id_type="PASSPORT",
        id_number=ID_NUMBER,
        percentage_owned=share,
    )


def _business(**kw) -> BusinessInput:
    base = {
        "ref": "biz-ref-1",
        "business_name": "Placeholder Traders Ltd",
        "registration_type": "Private_Incorporated",
        "date_of_registration": date(2020, 1, 15),
        "industry": "commerce_physical_goods",
        "description": "Sells household goods",
        "email_general": "hello@placeholder.example",
        "email_support": "help@placeholder.example",
        "email_dispute": "disputes@placeholder.example",
        "phone": "08000000000",
        "main_address": _address(),
        "registered_address": _address(),
        "officers": [_officer(), _officer("OWNER", Decimal("60"))],
    }
    base.update(kw)
    return BusinessInput(**base)


def _customer_answer(
    status="unverified", industry="Commerce-PhysicalGoods", share_key="percentOwned"
):
    return {
        "data": {
            "id": "1-anc_bus_cst",
            "type": "BusinessCustomer",
            "attributes": {
                "detail": {"industry": industry, "businessName": "Placeholder Traders Ltd"},
                "verification": {"status": status},
                "status": "ACTIVE",
                "officers": [
                    {
                        "officerId": "1-anc_bus_off",
                        "role": "DIRECTOR",
                        "fullName": {"firstName": "Ada", "lastName": "Placeholder"},
                        "bvn": BVN,
                    },
                    {
                        "officerId": "2-anc_bus_off",
                        "role": "OWNER",
                        "fullName": {"firstName": "Ada", "lastName": "Placeholder"},
                        "bvn": BVN,
                        share_key: 60.0,
                    },
                ],
            },
        }
    }


@pytest.fixture
def make_client(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_API_KEY", KEY)
    monkeypatch.setattr(settings, "ANCHOR_BASE_URL", "https://api.sandbox.getanchor.co")

    async def no_sleep(_s):
        return None

    monkeypatch.setattr(anchor_client, "_sleep", no_sleep)

    def build(handler, mode="sandbox"):
        mock = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(anchor_client, "_shared_client", mock)
        return AnchorBusinessClient(mode)

    return build


def test_create_maps_industry_spelling():
    body = business_customer_body(_business())
    basic = body["data"]["attributes"]["basicDetail"]
    assert basic["industry"] == "Commerce_PhysicalGoods"  # Anchor's enum (underscore)
    assert basic["registrationType"] == "Private_Incorporated"
    # Every one of Anchor's values round trips through our key, both spellings.
    for key, anchor_value in INDUSTRIES.items():
        assert our_industry_key(anchor_value) == key
        assert our_industry_key(anchor_value.replace("_", "-")) == key
        assert len(key) <= 64
    with pytest.raises(ValueError):
        business_customer_body(_business(industry="Commerce_PhysicalGoods"))


async def test_create_body_and_parsed_answer(make_client):
    seen = {}

    def handler(request: httpx.Request):
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=_customer_answer())

    c = make_client(handler)
    out = await c.create_business_customer(_business())
    assert seen["path"] == "/api/v1/customers"
    attrs = seen["body"]["data"]["attributes"]
    assert seen["body"]["data"]["type"] == "BusinessCustomer"
    assert attrs["address"] == {"country": "NG", "state": "LAGOS"}
    assert attrs["contact"]["email"]["dispute"] == "disputes@placeholder.example"
    assert attrs["metadata"] == {"timpbills_business_id": "biz-ref-1"}
    director, owner = attrs["officers"]
    # The sandbox refuses a director without a share (staging B10): 0.
    assert director["percentageOwned"] == 0
    assert owner["percentageOwned"] == 60.0
    assert owner["identificationType"] == "PASSPORT"
    assert out.id == "1-anc_bus_cst"
    assert out.kyb_status == "unverified"
    assert out.industry == "commerce_physical_goods"  # the hyphen spelling read back
    assert [o.id for o in out.officers] == ["1-anc_bus_off", "2-anc_bus_off"]
    # The answer carries full BVNs; nothing parsed keeps one.
    assert BVN not in out.model_dump_json()


@pytest.mark.parametrize("key", ["percentOwned", "percentageOwned"])
async def test_percent_owned_both_spellings(make_client, key):
    c = make_client(lambda r: httpx.Response(200, json=_customer_answer(share_key=key)))
    out = await c.get_business_customer("1-anc_bus_cst")
    assert out.officers[1].percent_owned == Decimal("60")


@pytest.mark.parametrize(
    ("given", "sent"),
    [
        ("+2348012345678", "08012345678"),
        ("2348012345678", "08012345678"),
        ("08012345678", "08012345678"),
        ("+14155550123", "14155550123"),
    ],
)
async def test_phones_go_in_anchors_local_format(make_client, given, sent):
    """Anchor's sandbox wants 11 digits ("phoneNumber size must be between 11
    and 11"): the country code form is turned into the local one."""
    seen = {}

    def handler(request: httpx.Request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=_customer_answer())

    officer = _officer("OWNER", Decimal("100")).model_copy(update={"phone": given})
    c = make_client(handler)
    await c.create_business_customer(_business(phone=given, officers=[officer]))
    attrs = seen["body"]["data"]["attributes"]
    assert attrs["contact"]["phoneNumber"] == sent
    assert attrs["officers"][0]["phoneNumber"] == sent


def test_officer_input_repr_hides_ids():
    text = repr(_officer()) + repr(_business())
    assert BVN not in text and ID_NUMBER not in text


async def test_add_officer_reads_data_id(make_client):
    def handler(request: httpx.Request):
        assert request.url.path == "/api/v1/businesses/1-anc_bus_cst/officers"
        assert json.loads(request.content)["data"]["type"] == "BusinessOfficer"
        return httpx.Response(
            200,
            json={
                "data": {
                    "id": "9-anc_bus_off",
                    "type": "BusinessOfficer",
                    "attributes": {
                        "role": "OWNER",
                        "percentOwned": 25.0,
                        "bvn": BVN,
                        "verification": {"status": "unverified"},
                    },
                }
            },
        )

    officer = await make_client(handler).add_officer(
        "1-anc_bus_cst", _officer("OWNER", Decimal("25"))
    )
    assert officer.id == "9-anc_bus_off"
    assert officer.percent_owned == Decimal("25")
    assert officer.verification_status == "unverified"


async def test_rc_number_sent_as_text_document(make_client):
    seen = {}

    def handler(request: httpx.Request):
        seen["path"] = request.url.path
        seen["ctype"] = request.headers["content-type"]
        seen["body"] = request.content
        return httpx.Response(200, json={"data": {"id": "5-anc_doc"}})

    await make_client(handler).upload_document("1-anc_bus_cst", "5-anc_doc", text="RC0000001")
    assert seen["path"] == "/api/v1/documents/upload-document/1-anc_bus_cst/5-anc_doc"
    assert seen["ctype"].startswith("multipart/form-data")
    assert b'name="textData"' in seen["body"] and b"RC0000001" in seen["body"]
    assert b'name="fileData"' not in seen["body"]


async def test_upload_multipart_fields(make_client):
    seen = {}

    def handler(request: httpx.Request):
        seen["body"] = request.content
        seen["key"] = request.headers["x-anchor-key"]
        return httpx.Response(200, json={})

    pdf = b"%PDF-1.4 placeholder"
    await make_client(handler).upload_document(
        "1-anc_bus_cst", "6-anc_doc", file=pdf, file_name="cac.pdf", mime="application/pdf"
    )
    assert b'name="fileData"; filename="cac.pdf"' in seen["body"]
    assert b"Content-Type: application/pdf" in seen["body"] and pdf in seen["body"]
    assert seen["key"] == KEY
    with pytest.raises(ValueError):
        await make_client(handler).upload_document("1-anc_bus_cst", "6-anc_doc")


async def test_upload_is_never_retried(make_client):
    hits = []

    def handler(request):
        hits.append(1)
        return httpx.Response(503, json={"errors": [{"detail": "busy"}]})

    with pytest.raises(AnchorError):
        await make_client(handler).upload_document("c", "d", text="x")
    assert len(hits) == 1


async def test_errors_redact_echoed_identity_numbers(make_client):
    def handler(request):
        return httpx.Response(400, json={"errors": [{"detail": f"Invalid BVN {BVN}"}]})

    with pytest.raises(AnchorError) as exc:
        await make_client(handler).create_business_customer(_business())
    assert BVN not in str(exc.value) and BVN not in exc.value.detail


async def test_required_and_customer_documents(make_client):
    def handler(request: httpx.Request):
        if request.url.path == "/api/v1/documents":
            assert request.url.params["registrationType"] == "Private_Incorporated"
            assert request.url.params["registrationDate"] == "2020-01-15"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "0",
                            "type": "DocumentType",
                            "attributes": {"type": "RC_NUMBER", "description": "RC"},
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "5-anc_doc",
                        "type": "Document",
                        "attributes": {
                            "documentType": "RC_NUMBER",
                            "format": "TEXT",
                            "submitted": True,
                            "verified": False,
                        },
                    }
                ]
            },
        )

    c = make_client(handler)
    req = await c.list_required_documents("Private_Incorporated", date(2020, 1, 15))
    assert [d.type for d in req] == ["RC_NUMBER"]
    docs = await c.list_customer_documents("1-anc_bus_cst")
    assert docs[0].id == "5-anc_doc" and docs[0].document_type == "RC_NUMBER"
    assert docs[0].submitted is True and docs[0].verified is False


async def test_start_kyb_and_current_account(make_client):
    seen = []

    def handler(request: httpx.Request):
        seen.append((request.method, request.url.path, request.content))
        if request.url.path.endswith("/verification/business"):
            return httpx.Response(
                200, json={"data": {"id": "0", "attributes": {"message": "started"}}}
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "id": "7-anc_acc",
                    "type": "DepositAccount",
                    "attributes": {
                        "accountName": "PLACEHOLDER TRADERS",
                        "accountNumber": "******7470",
                        "type": "CURRENT",
                        "status": "ACTIVE",
                    },
                }
            },
        )

    c = make_client(handler)
    assert (await c.start_kyb("1-anc_bus_cst")).message == "started"
    acct = await c.create_current_account("1-anc_bus_cst")
    assert seen[0][:2] == ("POST", "/api/v1/customers/1-anc_bus_cst/verification/business")
    body = json.loads(seen[1][2])
    assert body["data"]["attributes"] == {"productName": "CURRENT"}
    assert body["data"]["relationships"]["customer"]["data"]["type"] == "BusinessCustomer"
    assert acct.id == "7-anc_acc" and acct.account_number_masked == "******7470"


async def test_full_account_number_is_never_kept(make_client):
    def handler(request):
        return httpx.Response(
            200,
            json={
                "data": {
                    "id": "7-anc_acc",
                    "attributes": {"accountNumber": "0123457470", "status": "ACTIVE"},
                }
            },
        )

    acct = await make_client(handler).create_current_account("1-anc_bus_cst")
    assert acct.account_number_masked == "******7470"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("unverified", "unverified"),
        ("awaitingDocument", "awaiting_documents"),
        ("customer.identification.awaitingDocument", "awaiting_documents"),
        ("manualReview", "manual_review"),
        ("MANUAL_REVIEW", "manual_review"),
        ("reenter_information", "reenter_information"),
        ("approved", "approved"),
        ("REJECTED", "rejected"),
        ("error", "error"),
        ("something new", "unknown"),
        (None, "unknown"),
    ],
)
def test_kyb_status_spellings(raw, expected):
    assert normalize_kyb_status(raw) == expected


def test_mode_must_match_host(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_BASE_URL", "https://api.getanchor.co")
    with pytest.raises(AnchorBusinessMisconfigured):
        AnchorBusinessClient("sandbox")
    AnchorBusinessClient("live")
    monkeypatch.setattr(settings, "ANCHOR_BASE_URL", "https://api.sandbox.getanchor.co")
    with pytest.raises(AnchorBusinessMisconfigured):
        AnchorBusinessClient("live")
    AnchorBusinessClient("sandbox")


def test_mode_fake_by_default(db_session, monkeypatch):
    assert isinstance(select_anchor_business_client(db_session), FakeAnchorBusinessClient)
    # Even a stored "live" stays fake until the env lists it.
    from app.db.models.app_setting import AppSetting

    db_session.add(AppSetting(key="business_anchor_mode", value="live"))
    db_session.commit()
    assert isinstance(select_anchor_business_client(db_session), FakeAnchorBusinessClient)
    monkeypatch.setattr(settings, "BUSINESS_ANCHOR_MODES_ALLOWED", "fake,live")
    monkeypatch.setattr(settings, "ANCHOR_BASE_URL", "https://api.getanchor.co")
    assert isinstance(select_anchor_business_client(db_session), AnchorBusinessClient)

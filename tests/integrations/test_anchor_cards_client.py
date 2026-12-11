"""AnchorCardClient against a mock transport (plan virtual cards, Task C1).

Bodies are modelled on Anchor's card pages (create-card, manage-cards,
card-transfers, card-payments-2), re-read 2026-12-10. There is no card sandbox
capture yet (question A2); ids are placeholders and Task C11 replaces these
with captured bodies.
"""

import json
import logging

import httpx
import pytest

from app.core.config import settings
from app.integrations.anchor import client as anchor_client
from app.integrations.anchor.cards import (
    CARD_TRANSFER_AMOUNT_UNIT,
    AnchorCardClient,
    card_amount_from_wire,
    card_amount_to_wire,
)
from app.integrations.anchor.errors import AnchorError, AnchorUnavailable

KEY = "anchor-test-key-placeholder-123"
CARD_ID = "0000000000001-anc_card"
CUSTOMER_ID = "0000000000002-anc_ind_cst"
ACCOUNT_ID = "0000000000003-anc_acc"
REVEAL = "placeholder.reveal.jwt-not-a-real-token"


def card_body(status_key="status", status="PENDING", **extra):
    attrs = {
        "createdAt": "2026-12-10T09:00:00",
        "balance": {"pending": 0, "available": 0, "hold": 0, "ledger": 0},
        "description": "tb:placeholder-card-uuid",
        "currency": "NGN",
        "productName": "VIRTUAL_PREPAID_TEST",
        status_key: status,
        **extra,
    }
    return {
        "data": {
            "id": CARD_ID,
            "type": "Card",
            "attributes": attrs,
            "relationships": {
                "customer": {"data": {"id": CUSTOMER_ID, "type": "IndividualCustomer"}},
                "account": {"data": {"id": ACCOUNT_ID, "type": "DepositAccount"}},
            },
        }
    }


def transfer_body(status="Pending", amount=10000, source="DepositAccount", **extra):
    card = {"data": {"id": CARD_ID, "type": "Card"}}
    account = {"data": {"id": ACCOUNT_ID, "type": source}}
    rels = (
        {"source": account, "destination": card}
        if source == "DepositAccount"
        else {"source": {"data": {"id": CARD_ID, "type": "Card"}}, "destination": account}
    )
    return {
        "data": {
            "id": "0000000000004-anc_ctrf",
            "type": "CardTransfer",
            "attributes": {"amount": amount, "reference": "ctf-placeholder-1", "status": status}
            | extra,
            "relationships": rels,
        }
    }


@pytest.fixture
def make_client(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_API_KEY", KEY)
    monkeypatch.setattr(settings, "ANCHOR_BASE_URL", "https://anchor.test")
    monkeypatch.setattr(settings, "ANCHOR_CARDS_BASE_URL", None)

    async def fake_sleep(s):
        return None

    monkeypatch.setattr(anchor_client, "_sleep", fake_sleep)

    def build(handler):
        mock = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(anchor_client, "_shared_client", mock)
        return AnchorCardClient()

    return build


@pytest.mark.parametrize("code", [200, 201])
async def test_create_accepts_200_and_201(make_client, code):
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(code, json=card_body())

    card = await make_client(handler).create_card(
        CUSTOMER_ID, ACCOUNT_ID, "VIRTUAL_PREPAID_TEST", "tb:placeholder-card-uuid"
    )
    assert card.id == CARD_ID
    assert card.status == "PENDING"
    sent = json.loads(seen[0].content)
    assert seen[0].method == "POST" and seen[0].url.path == "/api/v1/cards"
    assert sent["data"]["type"] == "Card"
    assert sent["data"]["attributes"] == {
        "productName": "VIRTUAL_PREPAID_TEST",
        "description": "tb:placeholder-card-uuid",
    }
    assert sent["data"]["relationships"]["customer"]["data"]["id"] == CUSTOMER_ID
    assert sent["data"]["relationships"]["account"]["data"]["id"] == ACCOUNT_ID


async def test_create_is_never_retried(make_client):
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(503, json={})

    with pytest.raises(AnchorUnavailable):
        await make_client(handler).create_card(CUSTOMER_ID, ACCOUNT_ID, "P", "tb:x")
    assert len(calls) == 1


async def test_create_refused_raises_anchor_error(make_client):
    def handler(req):
        return httpx.Response(400, json={"errors": [{"detail": "Product not enabled"}]})

    with pytest.raises(AnchorError) as exc:
        await make_client(handler).create_card(CUSTOMER_ID, ACCOUNT_ID, "P", "tb:x")
    assert not isinstance(exc.value, AnchorUnavailable)
    assert exc.value.status == 400


@pytest.mark.parametrize(
    ("status_key", "status"),
    [("status", "ACTIVE"), ("cardStatus", "active"), ("cardStatus", "INACTIVE")],
)
async def test_status_and_cardStatus_both_parsed(make_client, status_key, status):
    def handler(req):
        return httpx.Response(200, json=card_body(status_key, status))

    card = await make_client(handler).get_card(CARD_ID)
    assert card is not None
    assert card.status == status.upper()


async def test_get_card_keeps_only_last4_and_masked_pan(make_client):
    def handler(req):
        return httpx.Response(
            200, json=card_body("cardStatus", "ACTIVE", maskedPan="506099******1234", last4="1234")
        )

    card = await make_client(handler).get_card(CARD_ID)
    assert card.last4 == "1234"
    assert card.masked_pan == "506099******1234"
    assert card.customer_id == CUSTOMER_ID and card.account_id == ACCOUNT_ID


async def test_full_card_number_is_dropped_never_kept(make_client):
    """A maskedPan that is really a whole number is not stored (decision C7)."""

    def handler(req):
        return httpx.Response(
            200, json=card_body("cardStatus", "ACTIVE", maskedPan="5060990000001234")
        )

    card = await make_client(handler).get_card(CARD_ID)
    assert card.masked_pan is None
    assert "5060990000001234" not in card.model_dump_json()


async def test_card_balance_read_in_minor_units(make_client):
    body = card_body("cardStatus", "ACTIVE")
    body["data"]["attributes"]["balance"] = {"available": 250000, "ledger": 260000, "pending": 0}

    def handler(req):
        return httpx.Response(200, json=body)

    card = await make_client(handler).get_card(CARD_ID)
    assert card.available_kobo == 250000 and card.ledger_kobo == 260000


async def test_get_card_missing_is_none_and_get_retries(make_client):
    calls = []

    def handler(req):
        calls.append(req)
        if len(calls) == 1:
            return httpx.Response(503, json={})
        return httpx.Response(404, json={"errors": [{"detail": "Card not found"}]})

    assert await make_client(handler).get_card(CARD_ID) is None
    assert len(calls) == 2


async def test_unreadable_card_is_unavailable(make_client):
    def handler(req):
        return httpx.Response(200, json={"data": {"id": CARD_ID, "attributes": {}}})

    with pytest.raises(AnchorUnavailable):
        await make_client(handler).get_card(CARD_ID)


async def test_freeze_and_unfreeze_read_card_status(make_client):
    seen = []

    def handler(req):
        seen.append(req)
        status = "INACTIVE" if req.url.path.endswith("/freeze") else "ACTIVE"
        return httpx.Response(
            200, json={"data": {"type": "Card", "attributes": {"cardStatus": status}}}
        )

    client = make_client(handler)
    frozen = await client.freeze_card(CARD_ID)
    unfrozen = await client.unfreeze_card(CARD_ID)
    assert (frozen.id, frozen.status) == (CARD_ID, "INACTIVE")
    assert unfrozen.status == "ACTIVE"
    assert [r.url.path for r in seen] == [
        f"/api/v1/cards/{CARD_ID}/freeze",
        f"/api/v1/cards/{CARD_ID}/unfreeze",
    ]


async def test_cancel_sends_delete(make_client):
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(204)

    await make_client(handler).cancel_card(CARD_ID)
    assert seen[0].method == "DELETE"
    assert seen[0].url.path == f"/api/v1/cards/{CARD_ID}"


async def test_cancel_already_gone_is_success(make_client):
    def handler(req):
        return httpx.Response(404, json={"errors": [{"detail": "Card not found"}]})

    await make_client(handler).cancel_card(CARD_ID)


async def test_find_card_by_description(make_client):
    other = card_body("cardStatus", "ACTIVE")["data"] | {"id": "other"}
    other = {**other, "attributes": {**other["attributes"], "description": "tb:someone-else"}}
    mine = card_body("cardStatus", "PENDING")["data"]

    def handler(req):
        assert req.url.params["customerId"] == CUSTOMER_ID
        return httpx.Response(200, json={"data": [other, mine]})

    found = await make_client(handler).find_card_by_description(
        CUSTOMER_ID, "tb:placeholder-card-uuid"
    )
    assert found is not None and found.id == CARD_ID


async def test_find_card_without_list_endpoint_is_unknown_not_none(make_client):
    """A 404 on the undocumented list path must not read as "no card": the
    caller would create a second one."""

    def handler(req):
        return httpx.Response(404, json={"errors": [{"detail": "Endpoint not found"}]})

    with pytest.raises(AnchorUnavailable):
        await make_client(handler).find_card_by_description(CUSTOMER_ID, "tb:x")


async def test_find_card_on_unread_page_is_unknown_not_none(make_client):
    """Only the first page is read: with a next page, "not here" is not "no card"."""
    other = card_body()["data"]
    other = {**other, "id": "other", "attributes": {**other["attributes"], "description": "tb:y"}}

    def handler(req):
        return httpx.Response(200, json={"data": [other], "links": {"next": "/cards?page=2"}})

    with pytest.raises(AnchorUnavailable):
        await make_client(handler).find_card_by_description(CUSTOMER_ID, "tb:x")


async def test_find_card_when_filter_ignored_is_unknown_not_none(make_client):
    """A list holding another customer's cards proves nothing about ours."""
    stranger = card_body()["data"]
    stranger = {
        **stranger,
        "id": "other",
        "attributes": {**stranger["attributes"], "description": "tb:y"},
        "relationships": {
            "customer": {"data": {"id": "someone-else", "type": "IndividualCustomer"}}
        },
    }

    def handler(req):
        return httpx.Response(200, json={"data": [stranger]})

    with pytest.raises(AnchorUnavailable):
        await make_client(handler).find_card_by_description(CUSTOMER_ID, "tb:x")


async def test_find_card_empty_single_page_is_none(make_client):
    def handler(req):
        return httpx.Response(200, json={"data": [], "links": {"next": None}})

    assert await make_client(handler).find_card_by_description(CUSTOMER_ID, "tb:x") is None


async def test_fund_transfer_body(make_client):
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(201, json=transfer_body())

    t = await make_client(handler).create_card_transfer(
        "fund", CARD_ID, ACCOUNT_ID, 10000, "ctf-placeholder-1"
    )
    sent = json.loads(seen[0].content)["data"]
    assert sent["type"] == "CardTransfer"
    assert sent["attributes"] == {
        "amount": 10000,
        "reference": "ctf-placeholder-1",
        "currency": "NGN",
    }
    assert sent["relationships"]["source"]["data"] == {"id": ACCOUNT_ID, "type": "DepositAccount"}
    assert sent["relationships"]["destination"]["data"] == {"id": CARD_ID, "type": "Card"}
    assert t.direction == "fund" and t.card_id == CARD_ID


async def test_unfund_transfer_body(make_client):
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(201, json=transfer_body(source="Card", status="COMPLETED"))

    t = await make_client(handler).create_card_transfer(
        "unfund", CARD_ID, ACCOUNT_ID, 10000, "ctf-placeholder-1"
    )
    sent = json.loads(seen[0].content)["data"]
    assert sent["attributes"]["customerReference"] == "ctf-placeholder-1"
    assert sent["relationships"]["source"]["data"] == {"id": CARD_ID, "type": "Card"}
    assert sent["relationships"]["destination"]["data"]["type"] == "DepositAccount"
    assert t.direction == "unfund" and t.status == "COMPLETED"


async def test_transfer_create_is_never_retried(make_client):
    calls = []

    def handler(req):
        calls.append(req)
        raise httpx.ReadTimeout("timeout")

    with pytest.raises(AnchorUnavailable):
        await make_client(handler).create_card_transfer("fund", CARD_ID, ACCOUNT_ID, 100, "r")
    assert len(calls) == 1


@pytest.mark.parametrize("status", ["Pending", "PENDING"])
async def test_pending_transfer_not_completed(make_client, status):
    def handler(req):
        return httpx.Response(200, json=transfer_body(status=status))

    t = await make_client(handler).get_card_transfer("0000000000004-anc_ctrf")
    assert t.status == "PENDING"
    assert t.status != "COMPLETED"


async def test_unknown_transfer_status_is_unreadable(make_client):
    def handler(req):
        return httpx.Response(200, json=transfer_body(status="PROCESSING"))

    with pytest.raises(AnchorUnavailable):
        await make_client(handler).get_card_transfer("x")


async def test_failed_transfer_reason_redacted(make_client):
    def handler(req):
        return httpx.Response(
            200, json=transfer_body(status="Failed", failureReason="Account 0123456789 frozen")
        )

    t = await make_client(handler).get_card_transfer_by_reference("ctf-placeholder-1")
    assert t.status == "FAILED"
    assert "0123456789" not in (t.failure_reason or "")


async def test_transfer_lookup_404_is_none(make_client):
    def handler(req):
        return httpx.Response(404, json={"errors": [{"detail": "Transfer not found"}]})

    assert await make_client(handler).get_card_transfer_by_reference("nope") is None


def test_amount_units_pinned():
    """Question A6: card transfer amounts go to Anchor as minor units. If
    Anchor says naira, this test and the two functions change together."""
    assert CARD_TRANSFER_AMOUNT_UNIT == "minor"
    assert card_amount_to_wire(150050) == 150050
    assert card_amount_from_wire(150050) == 150050
    assert card_amount_from_wire("1500.50") is None
    assert card_amount_from_wire(True) is None
    for bad in (0, -1, 1.5, True):
        with pytest.raises(ValueError):
            card_amount_to_wire(bad)


async def test_card_payment_parsed_in_minor_units(make_client):
    body = {
        "data": {
            "id": "0000000000005-anc_cpay",
            "type": "CardPayment",
            "attributes": {
                "status": "settled",
                "amount": 1550000,
                "settledAmount": 1550000,
                "currency": "NGN",
                "merchant": {"name": "NETFLIX.COM", "categoryCode": "4899", "country": "NL"},
                "transactionDate": "2026-12-10T10:00:00",
            },
            "relationships": {"card": {"data": {"id": CARD_ID, "type": "Card"}}},
        }
    }

    def handler(req):
        assert req.url.path == "/api/v1/card-payments/0000000000005-anc_cpay"
        return httpx.Response(200, json=body)

    p = await make_client(handler).get_card_payment("0000000000005-anc_cpay")
    assert p.status == "SETTLED"
    assert p.amount_kobo == 1550000 and p.settled_kobo == 1550000
    assert p.merchant_category_code == "4899" and p.card_id == CARD_ID


async def test_list_card_payments(make_client):
    item = {
        "id": "p1",
        "type": "CardPayment",
        "attributes": {"status": "DECLINED", "amount": 500, "declineReason": "INSUFFICIENT_FUNDS"},
    }

    def handler(req):
        assert req.url.params["cardId"] == CARD_ID
        return httpx.Response(200, json={"data": [item]})

    rows = await make_client(handler).list_card_payments(CARD_ID)
    assert [(r.id, r.status, r.decline_reason) for r in rows] == [
        ("p1", "DECLINED", "INSUFFICIENT_FUNDS")
    ]


async def test_reveal_token_never_logged(make_client, caplog):
    body = {
        "data": {
            "type": "RevealToken",
            "attributes": {
                "token": REVEAL,
                "expiresAt": "2026-12-10T10:05:00Z",
                "expiresInSeconds": 300,
            },
        }
    }

    def handler(req):
        assert req.method == "POST"
        assert req.url.path == f"/api/v1/cards/{CARD_ID}/reveal-token"
        return httpx.Response(200, json=body)

    caplog.set_level(logging.DEBUG)
    token = await make_client(handler).create_reveal_token(CARD_ID)
    assert token.token.get_secret_value() == REVEAL
    assert token.expires_in_seconds == 300
    assert REVEAL not in repr(token) and REVEAL not in str(token)
    assert REVEAL not in token.model_dump_json()
    assert REVEAL not in caplog.text


def test_details_url_from_settings(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_BASE_URL", "https://api.anchor.test")
    monkeypatch.setattr(settings, "ANCHOR_CARDS_BASE_URL", "https://apiv2.anchor.test/")
    assert AnchorCardClient().card_details_url() == "https://apiv2.anchor.test/api/v1/cards/details"
    monkeypatch.setattr(settings, "ANCHOR_CARDS_BASE_URL", None)
    assert AnchorCardClient().card_details_url() == "https://api.anchor.test/api/v1/cards/details"

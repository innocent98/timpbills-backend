"""AnchorClient transfer fetch with parties.

Bodies are structural copies of the 2026-12-04 phase 4 sandbox captures
([p4 05], [p4 08], [p4 16]); ids are placeholders.
"""

import logging

import httpx
import pytest

from app.core.config import settings
from app.integrations.anchor import client as anchor_client
from app.integrations.anchor.client import AnchorClient
from app.integrations.anchor.errors import AnchorError, AnchorUnavailable

KEY = "anchor-test-key-placeholder-123"
REASON = "secret-reason-text"

TRANSFER = {
    "data": {
        "id": "1111111111111-anc_trsf",
        "type": "BOOK_TRANSFER",
        "attributes": {
            "reference": "p4probe-ab-1",
            "createdAt": "2026-12-03T20:20:11",
            "reason": REASON,
            "amount": 100,
            "amountString": "1.00",
            "currency": "NGN",
            "status": "COMPLETED",
        },
        "relationships": {
            "program": {"data": {"id": "Default", "type": "Program"}},
            "destinationAccount": {"data": {"id": "2222-anc_acc", "type": "DepositAccount"}},
            "account": {"data": {"id": "1111-anc_acc", "type": "DepositAccount"}},
            "customer": {"data": {"id": "9999-anc_ind_cst", "type": "IndividualCustomer"}},
        },
    }
}

NOT_FOUND = {
    "errors": [{"title": "Not Found", "status": "404", "detail": "Transfer was not found."}]
}


@pytest.fixture
def make_client(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_API_KEY", KEY)
    monkeypatch.setattr(settings, "ANCHOR_BASE_URL", "https://anchor.test")

    async def fake_sleep(s):
        return None

    monkeypatch.setattr(anchor_client, "_sleep", fake_sleep)

    def build(handler):
        mock = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(anchor_client, "_shared_client", mock)
        return AnchorClient()

    return build


async def test_get_transfer_parses_parties(make_client):
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json=TRANSFER)

    t = await make_client(handler).get_transfer("1111111111111-anc_trsf")
    assert t is not None
    assert seen[0].method == "GET"
    assert seen[0].url.path == "/api/v1/transfers/1111111111111-anc_trsf"
    assert t.id == "1111111111111-anc_trsf"
    assert t.reference == "p4probe-ab-1"
    assert t.status == "COMPLETED"
    assert t.amount_kobo == 100
    assert t.kind == "BOOK"
    assert t.source_account_id == "1111-anc_acc"
    assert t.destination_account_id == "2222-anc_acc"
    assert t.created_at == "2026-12-03T20:20:11"
    assert t.attempt is None


async def test_by_reference_also_carries_parties(make_client):
    c = make_client(lambda req: httpx.Response(200, json=TRANSFER))
    t = await c.get_transfer_by_reference("p4probe-ab-1")
    assert t is not None
    assert (t.source_account_id, t.destination_account_id) == ("1111-anc_acc", "2222-anc_acc")


async def test_get_transfer_unknown_returns_none(make_client):
    c = make_client(lambda req: httpx.Response(404, json=NOT_FOUND))
    assert await c.get_transfer("1-anc_trsf") is None


async def test_get_transfer_412_not_found_returns_none(make_client):
    body = {"errors": [{"title": "Precondition Failed", "status": "412", "detail": "not found"}]}
    c = make_client(lambda req: httpx.Response(412, json=body))
    assert await c.get_transfer("1-anc_trsf") is None


async def test_get_transfer_endpoint_not_found_is_an_error(make_client):
    body = {"errors": [{"title": "Not Found", "status": "404", "detail": "Endpoint not found"}]}
    c = make_client(lambda req: httpx.Response(404, json=body))
    with pytest.raises(AnchorError):
        await c.get_transfer("1-anc_trsf")


async def test_get_transfer_failed_carries_reason(make_client):
    body = {"data": {**TRANSFER["data"]}}
    body["data"]["attributes"] = {
        **TRANSFER["data"]["attributes"],
        "status": "FAILED",
        "failureReason": "ACCOUNT_FROZEN",
    }
    t = await make_client(lambda req: httpx.Response(200, json=body)).get_transfer("x")
    assert t is not None and t.status == "FAILED" and t.failure_reason == "ACCOUNT_FROZEN"


async def test_get_transfer_5xx_is_unavailable(make_client):
    c = make_client(lambda req: httpx.Response(503, json={}))
    with pytest.raises(AnchorUnavailable):
        await c.get_transfer("x")


async def test_get_transfer_unreadable_is_unavailable(make_client):
    c = make_client(lambda req: httpx.Response(200, json={"data": {"id": "x"}}))
    with pytest.raises(AnchorUnavailable):
        await c.get_transfer("x")


async def test_transfer_body_never_logged(make_client, caplog):
    caplog.set_level(logging.DEBUG)
    c = make_client(lambda req: httpx.Response(200, json=TRANSFER))
    await c.get_transfer("1111111111111-anc_trsf")
    assert REASON not in caplog.text
    assert KEY not in caplog.text

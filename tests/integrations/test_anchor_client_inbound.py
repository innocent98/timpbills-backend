"""AnchorClient inbound-transfer calls.

Bodies are structural copies of the 2026-12-03 phase 3 sandbox captures ([p3 NN]) and
the docs InboundNIPTransfer sample (api notes section 4); ids are placeholders.
"""

import logging

import httpx
import pytest

from app.core.config import settings
from app.integrations.anchor import client as anchor_client
from app.integrations.anchor.client import AnchorClient
from app.integrations.anchor.errors import AnchorError, AnchorUnavailable

KEY = "anchor-test-key-placeholder-123"
SENDER_ACCT = "8166666666"

DOCS_SAMPLE = {
    "data": {
        "id": "17377236798920-anc_inb_trsf",
        "type": "InboundNIPTransfer",
        "attributes": {
            "reference": "17129227043986-ref",
            "createdAt": "2025-01-24T13:01:20",
            "amount": 100000,
            "description": "Transfer from James Doe Smith",
            "currency": "NGN",
            "sessionId": "100000000120000044125970509532",
            "sourceAccountNumber": SENDER_ACCT,
            "sourceAccountName": "James Doe Smith",
            "sourceBank": {"name": "Paycom(opay)"},
            "status": "COMPLETED",
            "updatedAt": "2025-01-24T13:03:20",
        },
        "relationships": {
            "account": {"data": {"id": "17129218756850-anc_acc", "type": "DepositAccount"}}
        },
    }
}

SANDBOX_ITEM = {
    "id": "17961625717640-anc_inb_trsf",
    "type": "SandboxFundingTransfer",
    "attributes": {
        "reference": "SBX-1796162569295-B45F3F101382",
        "createdAt": "2026-12-01T22:02:52",
        "amount": 100000000,
        "amountString": "1000000.00",
        "description": "Sandbox funding for Timpbills Technologies Ltd",
        "currency": "NGN",
        "status": "COMPLETED",
        "updatedAt": "2026-12-01T22:03:05",
    },
    "relationships": {
        "history": {
            "data": [{"id": "179616258489530-anc_tfhst", "type": "InboundTransferHistory"}]
        },
        "account": {"data": {"id": "17955929736520-anc_acc", "type": "DepositAccount"}},
        "transaction": {
            "data": {"id": "179616258467714-anc_txn", "type": "SandboxFundingTransaction"}
        },
    },
}


@pytest.fixture
def make_client(monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_API_KEY", KEY)
    monkeypatch.setattr(settings, "ANCHOR_BASE_URL", "https://anchor.test")
    sleeps: list[float] = []

    async def fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr(anchor_client, "_sleep", fake_sleep)

    def build(handler):
        mock = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(anchor_client, "_shared_client", mock)
        c = AnchorClient()
        c.sleeps = sleeps  # type: ignore[attr-defined]
        return c

    return build


def _json(status, body):
    return httpx.Response(status, json=body)


async def test_get_inbound_parses_docs_sample(make_client):
    seen = []

    def handler(req):
        seen.append(req)
        return _json(200, DOCS_SAMPLE)

    t = await make_client(handler).get_inbound_transfer("17377236798920-anc_inb_trsf")
    assert t is not None
    assert seen[0].method == "GET"
    assert seen[0].url.path == "/api/v1/inbound-transfers/17377236798920-anc_inb_trsf"
    assert t.id == "17377236798920-anc_inb_trsf"
    assert t.type == "InboundNIPTransfer"
    assert t.status == "COMPLETED"
    assert t.amount_kobo == 100000
    assert t.account_id == "17129218756850-anc_acc"
    assert t.reference == "17129227043986-ref"
    assert t.session_id == "100000000120000044125970509532"
    assert t.source_account_name == "James Doe Smith"
    assert t.source_account_number == SENDER_ACCT
    assert t.source_bank_name == "Paycom(opay)"
    assert t.description == "Transfer from James Doe Smith"
    assert t.created_at == "2025-01-24T13:01:20"


async def test_get_inbound_sandbox_funding_shape(make_client):
    c = make_client(lambda req: _json(200, {"data": SANDBOX_ITEM, "included": []}))
    t = await c.get_inbound_transfer("17961625717640-anc_inb_trsf")
    assert t is not None
    assert t.type == "SandboxFundingTransfer"
    assert t.amount_kobo == 100000000
    assert t.account_id == "17955929736520-anc_acc"
    assert t.session_id is None
    assert t.source_account_name is None
    assert t.source_account_number is None
    assert t.source_bank_name is None


async def test_get_inbound_412_not_found_returns_none(make_client):
    body = {
        "errors": [
            {
                "title": "Precondition Failed",
                "status": "412",
                "detail": "Inbound transfer not found",
            }
        ]
    }
    c = make_client(lambda req: _json(412, body))
    assert await c.get_inbound_transfer("1-anc_inb_trsf") is None
    assert c.sleeps == []


async def test_get_inbound_404_not_found_returns_none(make_client):
    body = {
        "errors": [{"title": "Not Found", "status": "404", "detail": "Inbound transfer not found"}]
    }
    c = make_client(lambda req: _json(404, body))
    assert await c.get_inbound_transfer("x") is None


async def test_get_inbound_other_412_still_raises(make_client):
    body = {
        "errors": [{"title": "Precondition Failed", "status": "412", "detail": "Something else"}]
    }
    c = make_client(lambda req: _json(412, body))
    with pytest.raises(AnchorError):
        await c.get_inbound_transfer("x")


async def test_get_inbound_retries_503_then_succeeds(make_client):
    calls = []

    def handler(req):
        calls.append(1)
        if len(calls) == 1:
            return _json(503, {"errors": [{"detail": "down"}]})
        return _json(200, DOCS_SAMPLE)

    c = make_client(handler)
    assert (await c.get_inbound_transfer("x")) is not None
    assert len(calls) == 2


@pytest.mark.parametrize("missing", ["amount", "status"])
async def test_get_inbound_missing_field_raises_unavailable(make_client, missing):
    body = {"data": {**DOCS_SAMPLE["data"], "attributes": dict(DOCS_SAMPLE["data"]["attributes"])}}
    del body["data"]["attributes"][missing]
    c = make_client(lambda req: _json(200, body))
    with pytest.raises(AnchorUnavailable) as ei:
        await c.get_inbound_transfer("x")
    assert ei.value.detail == "unreadable_response"


async def test_get_inbound_missing_account_raises_unavailable(make_client):
    data = {**DOCS_SAMPLE["data"], "relationships": {}}
    c = make_client(lambda req: _json(200, {"data": data}))
    with pytest.raises(AnchorUnavailable):
        await c.get_inbound_transfer("x")


async def test_get_inbound_non_int_amount_raises_unavailable(make_client):
    attrs = {**DOCS_SAMPLE["data"]["attributes"], "amount": "1000.00"}
    c = make_client(lambda req: _json(200, {"data": {**DOCS_SAMPLE["data"], "attributes": attrs}}))
    with pytest.raises(AnchorUnavailable):
        await c.get_inbound_transfer("x")


async def test_list_inbound_filters_by_account_query(make_client):
    seen = []

    def handler(req):
        seen.append(req)
        return _json(
            200,
            {
                "data": [SANDBOX_ITEM],
                "meta": {"pagination": {"total": 1, "size": 5, "number": 0, "totalPages": 1}},
            },
        )

    out = await make_client(handler).list_inbound_transfers("17955929736520-anc_acc", size=5)
    assert seen[0].url.path == "/api/v1/inbound-transfers"
    assert "accountId=17955929736520-anc_acc" in str(seen[0].url)
    assert "size=5" in str(seen[0].url)
    assert len(out) == 1
    assert out[0].id == "17961625717640-anc_inb_trsf"
    assert out[0].amount_kobo == 100000000
    assert out[0].account_id == "17955929736520-anc_acc"


async def test_list_inbound_default_size(make_client):
    seen = []

    def handler(req):
        seen.append(req)
        return _json(200, {"data": []})

    await make_client(handler).list_inbound_transfers("a")
    assert "size=20" in str(seen[0].url)


async def test_list_inbound_empty(make_client):
    body = {
        "data": [],
        "meta": {"pagination": {"total": 0, "size": 5, "number": 0, "totalPages": 0}},
    }
    c = make_client(lambda req: _json(200, body))
    assert await c.list_inbound_transfers("1-anc_acc", size=5) == []


async def test_list_inbound_data_not_list_raises(make_client):
    c = make_client(lambda req: _json(200, {"data": {}}))
    with pytest.raises(AnchorUnavailable):
        await c.list_inbound_transfers("a")


async def test_list_inbound_unreadable_item_raises(make_client):
    bad = {
        "id": "x-anc_inb_trsf",
        "type": "InboundNIPTransfer",
        "attributes": {"status": "COMPLETED"},
    }
    c = make_client(lambda req: _json(200, {"data": [bad]}))
    with pytest.raises(AnchorUnavailable):
        await c.list_inbound_transfers("a")


async def test_inbound_body_never_logged(make_client, caplog):
    caplog.set_level(logging.DEBUG)
    c = make_client(lambda req: _json(200, DOCS_SAMPLE))
    await c.get_inbound_transfer("17377236798920-anc_inb_trsf")
    c2 = make_client(lambda req: _json(200, {"data": [DOCS_SAMPLE["data"]]}))
    await c2.list_inbound_transfers("a")
    assert SENDER_ACCT not in caplog.text
    assert "James Doe Smith" not in caplog.text
    assert KEY not in caplog.text

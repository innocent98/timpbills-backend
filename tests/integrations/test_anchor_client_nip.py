"""AnchorClient NIP methods: bank list, name enquiry, counterparty, NIP transfer.

Bodies are structural copies of the 2026-12-09 phase 6 sandbox captures
(03, 10, 19, 30, 41, 44, 52); ids are placeholders, names and numbers fake.
"""

import json

import httpx
import pytest

from app.core.config import settings
from app.integrations.anchor import client as anchor_client
from app.integrations.anchor.client import AnchorClient
from app.integrations.anchor.errors import AnchorError

KEY = "anchor-test-key-placeholder-123"

NIP_PENDING = {
    "data": {
        "id": "1111111111111-anc_trsf",
        "type": "NIP_TRANSFER",
        "attributes": {
            "reference": "p6probe-1-n-a1",
            "createdAt": "2026-12-08T18:43:20.976712317",
            "reason": "Timpbills transfer",
            "amount": 100,
            "amountString": "1.00",
            "currency": "NGN",
            "status": "PENDING",
        },
        "relationships": {
            "counterParty": {"data": {"id": "3333-anc_cp", "type": "CounterParty"}},
            "program": {"data": {"id": "Default", "type": "Program"}},
            "account": {"data": {"id": "1111-anc_acc", "type": "DepositAccount"}},
            "customer": {"data": {"id": "9999-anc_ind_cst", "type": "IndividualCustomer"}},
        },
    }
}

NIP_FAILED = {
    "data": {
        "id": "2222222222222-anc_trsf",
        "type": "NIP_TRANSFER",
        "attributes": {
            "reference": "p6probe-1-n-a4",
            "createdAt": "2026-12-08T18:43:44.708667696",
            "reason": "Timpbills probe over balance",
            "amount": 476800,
            "failureReason": "INSUFFICIENT_BALANCE",
            "currency": "NGN",
            "status": "FAILED",
        },
        "relationships": {
            "counterParty": {"data": {"id": "3333-anc_cp", "type": "CounterParty"}},
            "account": {"data": {"id": "1111-anc_acc", "type": "DepositAccount"}},
        },
    }
}

NIP_COMPLETED = json.loads(json.dumps(NIP_PENDING))
NIP_COMPLETED["data"]["attributes"]["status"] = "COMPLETED"
NIP_COMPLETED["data"]["attributes"]["sessionId"] = "1232323232323232323"

BANKS = {
    "data": [
        {
            "id": "1-anc_bk",
            "type": "Bank",
            "attributes": {
                "nipCode": "090365",
                "name": "CORESTEP MICROFINANCE BANK",
                "cbnCode": "",
            },
        },
        {
            "id": "2-anc_bk",
            "type": "Bank",
            "attributes": {"nipCode": "000023", "name": "PROVIDUS BANK", "cbnCode": "101"},
        },
        {
            "id": "3-anc_bk",
            "type": "Bank",
            "attributes": {"nipCode": "000014", "name": "ACCESS BANK"},
        },
    ]
}

VERIFY = {
    "data": {
        "id": "0",
        "type": "AccountDetail",
        "attributes": {
            "bank": {"id": "000014", "name": "ACCESS BANK", "nipCode": "000014"},
            "accountName": "TEST PERSON",
            "accountNumber": "0123456789",
        },
    }
}

CP = {
    "data": {
        "id": "3333-anc_cp",
        "type": "CounterParty",
        "attributes": {
            "bank": {"id": "16565854900648-anc_bk", "name": "ACCESS BANK", "nipCode": "000014"},
            "accountName": "TEST PERSON",
            "accountNumber": "0123456789",
            "status": "ACTIVE",
        },
        "relationships": {"organization": {"data": {"id": "og", "type": "Organization"}}},
    }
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


async def test_parse_nip_transfer_pending_and_failed_from_captures(make_client):
    bodies = iter([(201, NIP_PENDING), (201, NIP_FAILED)])
    seen = []

    def handler(req):
        seen.append(req)
        status, body = next(bodies)
        return httpx.Response(status, json=body)

    c = make_client(handler)
    kw = {
        "source_account_id": "1111-anc_acc",
        "counterparty_id": "3333-anc_cp",
        "amount_kobo": 100,
        "reference": "p6probe-1-n-a1",
        "reason": "Timpbills transfer",
    }
    pending = await c.create_nip_transfer(**kw)
    assert pending.status == "PENDING" and pending.kind == "NIP"
    assert pending.amount_kobo == 100
    assert pending.counterparty_id == "3333-anc_cp"
    assert pending.source_account_id == "1111-anc_acc"
    assert pending.destination_account_id is None
    assert pending.failure_reason is None
    failed = await c.create_nip_transfer(**{**kw, "amount_kobo": 476800})
    assert failed.status == "FAILED"
    assert failed.failure_reason == "INSUFFICIENT_BALANCE"
    body = json.loads(seen[0].content)["data"]
    assert body["type"] == "NIPTransfer"
    assert body["attributes"]["amount"] == 100
    assert body["relationships"]["counterParty"]["data"] == {
        "type": "CounterParty",
        "id": "3333-anc_cp",
    }
    assert "destinationAccount" not in body["relationships"]
    assert seen[0].method == "POST" and seen[0].url.path == "/api/v1/transfers"


async def test_parse_nip_completed_has_session_id_and_verify_path(make_client):
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json=NIP_COMPLETED)

    c = make_client(handler)
    res = await c.verify_transfer("1111111111111-anc_trsf")
    assert res is not None and res.status == "COMPLETED"
    assert res.session_id == "1232323232323232323"
    assert seen[0].url.path == "/api/v1/transfers/verify/1111111111111-anc_trsf"


async def test_verify_transfer_not_found_is_none(make_client):
    nf = {"errors": [{"title": "Not Found", "status": "404", "detail": "Transfer was not found."}]}
    c = make_client(lambda req: httpx.Response(404, json=nf))
    assert await c.verify_transfer("x-anc_trsf") is None


async def test_nip_reason_over_100_chars_raises_value_error(make_client):
    called = []
    c = make_client(lambda req: called.append(req) or httpx.Response(201, json=NIP_PENDING))
    with pytest.raises(ValueError):
        await c.create_nip_transfer(
            source_account_id="a",
            counterparty_id="b",
            amount_kobo=100,
            reference="r",
            reason="x" * 101,
        )
    assert called == []


async def test_list_banks_parses_optional_cbn_code(make_client):
    c = make_client(lambda req: httpx.Response(200, json=BANKS))
    banks = await c.list_banks()
    assert [(b.code, b.name) for b in banks] == [
        ("090365", "CORESTEP MICROFINANCE BANK"),
        ("000023", "PROVIDUS BANK"),
        ("000014", "ACCESS BANK"),
    ]


async def test_verify_account_parses_name_and_bank(make_client):
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json=VERIFY)

    c = make_client(handler)
    detail = await c.verify_account("000014", "0123456789")
    assert detail is not None
    assert detail.account_name == "TEST PERSON"
    assert detail.bank_name == "ACCESS BANK"
    assert detail.bank_code == "000014"
    assert seen[0].url.path == "/api/v1/payments/verify-account/000014/0123456789"


@pytest.mark.parametrize(
    "status,detail",
    [(400, "Invalid Bank Id / Bank Code"), (404, "Account not found"), (412, "Account not found")],
)
async def test_verify_account_error_maps_not_found(make_client, status, detail):
    body = {"errors": [{"title": "x", "status": str(status), "detail": detail}]}
    c = make_client(lambda req: httpx.Response(status, json=body))
    assert await c.verify_account("000014", "0123456789") is None


async def test_verify_account_server_error_propagates(make_client):
    c = make_client(lambda req: httpx.Response(500, json={"errors": []}))
    with pytest.raises(AnchorError):
        await c.verify_account("000014", "0123456789")


async def test_counterparty_create_returns_id(make_client):
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(201, json=CP)

    c = make_client(handler)
    cp = await c.create_counterparty("000014", "0123456789", "TEST PERSON")
    assert cp.id == "3333-anc_cp"
    assert cp.account_name == "TEST PERSON"
    attrs = json.loads(seen[0].content)["data"]["attributes"]
    assert attrs["verifyName"] is False
    assert attrs["bankCode"] == "000014"
    assert seen[0].url.path == "/api/v1/counterparties"

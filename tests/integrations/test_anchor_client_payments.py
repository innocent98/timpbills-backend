"""AnchorClient transaction and payment calls.

Bodies are structural copies of the 2026-12-03 phase 3 sandbox captures
([p3 30], [p3 31], [p3 34]); ids and the counterparty are placeholders.
"""

import httpx
import pytest

from app.core.config import settings
from app.integrations.anchor import client as anchor_client
from app.integrations.anchor.client import AnchorClient
from app.integrations.anchor.errors import AnchorError, AnchorUnavailable

KEY = "anchor-test-key-placeholder-123"

TXN_SETTLEMENT = {
    "data": {
        "id": "100000000000001-anc_txn",
        "type": "NIPTransaction",
        "attributes": {
            "summary": "Settled amount for payment: 100000000000002-anc_py",
            "transactionType": "Settlement",
            "createdAt": "2026-12-03T14:40:27",
            "amount": 10000,
            "balanceBefore": 1080000,
            "balanceAfter": 1090000,
            "transactionDate": "2026-12-03T14:40:27",
            "direction": "Credit",
        },
        "relationships": {
            "payment": {"data": {"id": "100000000000002-anc_py", "type": "Payment"}},
            "account": {"data": {"id": "100000000000003-anc_acc", "type": "DepositAccount"}},
        },
    }
}

TXN_BOOK = {
    "data": {
        "id": "100000000000004-anc_txn",
        "type": "BookTransaction",
        "attributes": {
            "transactionType": "Transfer",
            "amount": 5000,
            "direction": "Debit",
            "createdAt": "2026-12-03T14:41:00",
        },
        "relationships": {
            "transfer": {"data": {"id": "100000000000005-anc_trsf", "type": "BookTransfer"}},
            "account": {"data": {"id": "100000000000003-anc_acc", "type": "DepositAccount"}},
        },
    }
}


def _payment_item(settlement_ids=("100000000000006-anc_set",)):
    return {
        "id": "100000000000002-anc_py",
        "type": "Payment",
        "attributes": {
            "createdAt": "2026-12-03T14:49:59",
            "amount": 10000,
            "paymentReference": "ref-placeholder",
            "fee": 0,
            "narration": "Test transaction",
            "paidAt": "2026-12-03T14:49:58",
            "counterParty": {
                "accountNumber": "0000000000",
                "accountName": "PLACEHOLDER SENDER",
                "bank": {"name": "STANBIC IBTC BANK"},
            },
            "currency": "NGN",
            "type": "BankTransfer",
        },
        "relationships": {
            "settlements": {
                "data": [{"id": s, "type": "PaymentSettlement"} for s in settlement_ids]
            },
            "virtualNuban": {"data": {"id": "100000000000007-anc_acc_num", "type": "VirtualNuban"}},
            "settlementAccount": {
                "data": {"id": "100000000000003-anc_acc", "type": "DepositAccount"}
            },
        },
    }


PAYMENT_SETTLED = {
    "data": _payment_item(),
    "included": [
        {
            "id": "100000000000006-anc_set",
            "type": "PaymentSettlement",
            "attributes": {"amount": 10000, "settledAmount": 9900, "status": "COMPLETED"},
        }
    ],
}

PAYMENT_UNSETTLED = {"data": _payment_item(settlement_ids=()), "included": []}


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


def _json(status, body):
    return httpx.Response(status, json=body)


async def test_get_transaction_parses_settlement_credit(make_client):
    seen = []

    def handler(req):
        seen.append(req)
        return _json(200, TXN_SETTLEMENT)

    t = await make_client(handler).get_transaction("100000000000001-anc_txn")
    assert t is not None
    assert seen[0].method == "GET"
    assert seen[0].url.path == "/api/v1/transactions/100000000000001-anc_txn"
    assert t.id == "100000000000001-anc_txn"
    assert t.type == "NIPTransaction"
    assert t.transaction_type == "Settlement"
    assert t.direction == "Credit"
    assert t.amount_kobo == 10000
    assert t.account_id == "100000000000003-anc_acc"
    assert t.payment_id == "100000000000002-anc_py"


async def test_get_transaction_book_has_no_payment(make_client):
    t = await make_client(lambda req: _json(200, TXN_BOOK)).get_transaction("x")
    assert t is not None
    assert t.type == "BookTransaction"
    assert t.direction == "Debit"
    assert t.payment_id is None


@pytest.mark.parametrize("status", [404, 412])
async def test_get_transaction_not_found_is_none(make_client, status):
    body = {"errors": [{"status": str(status), "detail": "Transaction not found"}]}
    assert await make_client(lambda req: _json(status, body)).get_transaction("x") is None


async def test_get_transaction_other_error_raises(make_client):
    body = {"errors": [{"status": "412", "detail": "Something else"}]}
    with pytest.raises(AnchorError):
        await make_client(lambda req: _json(412, body)).get_transaction("x")


async def test_get_transaction_unreadable_raises(make_client):
    with pytest.raises(AnchorUnavailable):
        await make_client(lambda req: _json(200, {"data": {"attributes": {}}})).get_transaction("x")


async def test_get_payment_parses_included_settlements(make_client):
    seen = []

    def handler(req):
        seen.append(req)
        return _json(200, PAYMENT_SETTLED)

    p = await make_client(handler).get_payment("100000000000002-anc_py")
    assert p is not None
    assert seen[0].url.path == "/api/v1/payments/100000000000002-anc_py"
    assert seen[0].url.params["include"] == "PaymentSettlement"
    assert p.id == "100000000000002-anc_py"
    assert p.amount_kobo == 10000
    assert p.fee_kobo == 0
    assert p.account_id == "100000000000003-anc_acc"
    assert p.type == "BankTransfer"
    assert p.reference == "ref-placeholder"
    assert p.narration == "Test transaction"
    assert p.paid_at == "2026-12-03T14:49:58"
    assert p.created_at == "2026-12-03T14:49:59"
    assert p.counter_party_name == "PLACEHOLDER SENDER"
    assert p.counter_party_account == "0000000000"
    assert p.counter_party_bank == "STANBIC IBTC BANK"
    assert p.settlement_ids == ["100000000000006-anc_set"]
    (s,) = p.settlements
    assert (s.id, s.amount_kobo, s.settled_amount_kobo, s.status) == (
        "100000000000006-anc_set",
        10000,
        9900,
        "COMPLETED",
    )


async def test_get_payment_unsettled_has_no_settlements(make_client):
    p = await make_client(lambda req: _json(200, PAYMENT_UNSETTLED)).get_payment("x")
    assert p is not None
    assert p.settlement_ids == []
    assert p.settlements == []


async def test_get_payment_not_found_is_none(make_client):
    body = {"errors": [{"status": "412", "detail": "Payment not found"}]}
    assert await make_client(lambda req: _json(412, body)).get_payment("x") is None


async def test_get_payment_missing_amount_is_unreadable(make_client):
    item = _payment_item()
    del item["attributes"]["amount"]
    with pytest.raises(AnchorUnavailable):
        await make_client(lambda req: _json(200, {"data": item})).get_payment("x")


async def test_list_payments_uses_account_id_and_parses(make_client):
    seen = []

    def handler(req):
        seen.append(req)
        return _json(200, {"data": [_payment_item()], "meta": {"pagination": {"total": 1}}})

    out = await make_client(handler).list_payments("100000000000003-anc_acc", size=7)
    assert seen[0].url.path == "/api/v1/payments"
    assert seen[0].url.params["accountId"] == "100000000000003-anc_acc"
    assert seen[0].url.params["size"] == "7"
    assert "settlementAccountId" not in seen[0].url.params
    (p,) = out
    assert p.id == "100000000000002-anc_py"
    assert p.settlement_ids == ["100000000000006-anc_set"]
    assert p.settlements == []  # the list carries ids only


async def test_list_payments_non_list_data_raises(make_client):
    with pytest.raises(AnchorUnavailable):
        await make_client(lambda req: _json(200, {"data": {"nope": 1}})).list_payments("x")


async def test_list_payments_skips_unreadable_item_with_id_only_warning(make_client):
    from loguru import logger

    bad = _payment_item()
    bad["id"] = "bad-anc_py"
    del bad["attributes"]["fee"]
    records = []
    sink = logger.add(lambda m: records.append((m.record["level"].name, m.record["message"])))
    try:
        out = await make_client(
            lambda req: _json(200, {"data": [bad, _payment_item()]})
        ).list_payments("x")
    finally:
        logger.remove(sink)
    assert [p.id for p in out] == ["100000000000002-anc_py"]
    warn = [
        m for lvl, m in records if lvl == "WARNING" and "anchor_payment_list_item_unreadable" in m
    ]
    assert len(warn) == 1 and "bad-anc_py" in warn[0] and "PLACEHOLDER" not in warn[0]


async def test_endpoint_404_is_not_treated_as_not_found(make_client):
    body = {"errors": [{"status": "404", "detail": "Endpoint not found"}]}
    for call in ("get_transaction", "get_payment"):
        with pytest.raises(AnchorError):
            await getattr(make_client(lambda req: _json(404, body)), call)("x")

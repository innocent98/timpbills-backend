"""POST /transfers/bank/preview: quote shape, same checks as the send, no PIN."""

# ruff: noqa: F811, F401
import json

import pytest

from app.db.models.transaction import Transaction
from tests.api.test_bank_send import (
    ACCT_NAME,
    ACCT_NO,
    PREVIEW_URL,
    _ben,
    _err,
    _prior_transfers,
    _setup,
    client,
)


@pytest.mark.asyncio
async def test_preview_shape_fee_duty_total_free_left(client, db_session):
    sender, headers, _pin = await _setup(client, db_session)
    ref = _ben(db_session, client, sender)
    r = await client.post(
        PREVIEW_URL, json={"beneficiary_ref": ref, "amount": "10000.00"}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert r.json()["data"] == {
        "amount": "10000.00",
        "fee": "0.00",
        "stamp_duty": "50.00",
        "total": "10050.00",
        "free_transfers_left_today": 3,
        "daily_remaining": "200000.00",
    }
    print("PREVIEW_JSON", json.dumps(r.json()))
    _prior_transfers(db_session, sender, 3)
    r = await client.post(
        PREVIEW_URL, json={"beneficiary_ref": ref, "amount": "1000.00"}, headers=headers
    )
    data = r.json()["data"]
    assert data["fee"] == "10.00" and data["stamp_duty"] == "0.00"
    assert data["total"] == "1010.00" and data["free_transfers_left_today"] == 0
    # Nothing moved and no PIN token was needed.
    assert db_session.query(Transaction).count() == 3
    assert ACCT_NO not in r.text and ACCT_NAME not in r.text


@pytest.mark.asyncio
async def test_preview_limit_and_balance_errors_same_codes(client, db_session):
    sender, headers, _pin = await _setup(client, db_session, balance="500.00")
    ref = _ben(db_session, client, sender)

    def body(amount):
        return {"beneficiary_ref": ref, "amount": amount}

    r = await client.post(PREVIEW_URL, json=body("40.00"), headers=headers)
    assert r.status_code == 422 and _err(r)["code"] == "AMOUNT_TOO_LOW"
    r = await client.post(PREVIEW_URL, json=body("600.00"), headers=headers)
    assert r.status_code == 402 and _err(r)["code"] == "INSUFFICIENT_BALANCE"
    r = await client.post(PREVIEW_URL, json=body("150000.00"), headers=headers)
    assert r.status_code == 422 and _err(r)["code"] == "TRANSFER_LIMIT_EXCEEDED"
    r = await client.post(
        PREVIEW_URL, json={"beneficiary_ref": "bad", "amount": "100.00"}, headers=headers
    )
    assert r.status_code == 400 and _err(r)["code"] == "BENEFICIARY_EXPIRED"


@pytest.mark.asyncio
async def test_preview_total_includes_fee_and_duty_for_balance_check(client, db_session):
    # 10,040 covers the amount but not amount + 50 duty (fee is free for now).
    sender, headers, _pin = await _setup(client, db_session, balance="10040.00")
    ref = _ben(db_session, client, sender)
    r = await client.post(
        PREVIEW_URL, json={"beneficiary_ref": ref, "amount": "9999.00"}, headers=headers
    )
    assert r.status_code == 200
    r = await client.post(
        PREVIEW_URL, json={"beneficiary_ref": ref, "amount": "10000.00"}, headers=headers
    )
    assert r.status_code == 402


@pytest.mark.asyncio
async def test_preview_gated_off_is_503(client, db_session):
    sender, headers, _pin = await _setup(client, db_session, switch=None)
    r = await client.post(
        PREVIEW_URL,
        json={"beneficiary_ref": _ben(db_session, client, sender), "amount": "100.00"},
        headers=headers,
    )
    assert r.status_code == 503 and _err(r)["code"] == "PAYMENTS_UNAVAILABLE"

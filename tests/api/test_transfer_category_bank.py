"""category on POST /transfers/bank."""

import pytest

from app.db.models._enums import TransactionType
from app.db.models.transaction import Transaction
from tests.api import test_bank_send as base
from tests.api.test_bank_send import URL, _ben, _body, _hdrs, _setup

client = base.client


@pytest.mark.asyncio
async def test_bank_send_stores_category(client, db_session):
    sender, headers, pin = await _setup(client, db_session)
    r = await client.post(
        URL,
        json=_body(_ben(db_session, client, sender), category="family"),
        headers=_hdrs(headers, pin),
    )
    assert r.status_code == 200, r.text
    tx = db_session.query(Transaction).filter_by(type=TransactionType.bank_transfer).one()
    assert tx.category == "family"
    rows = (await client.get("/api/v1/transactions", headers=headers)).json()["data"]["items"]
    assert next(x for x in rows if x["reference"] == tx.reference)["category"] == "family"


@pytest.mark.asyncio
async def test_bank_send_bad_category_422(client, db_session):
    sender, headers, pin = await _setup(client, db_session)
    r = await client.post(
        URL,
        json=_body(_ben(db_session, client, sender), category="crypto"),
        headers=_hdrs(headers, pin),
    )
    assert r.status_code == 422
    assert db_session.query(Transaction).filter_by(type=TransactionType.bank_transfer).count() == 0

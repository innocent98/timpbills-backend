"""category on POST /transfers/p2p and on /transactions rows."""

import pytest

from app.db.models.transaction import Transaction
from app.db.models._enums import TransactionType
from app.services.p2p_recipient_service import P2PRecipientService
from tests.api import test_p2p_send as base
from tests.api.test_p2p_send import _body, _hdrs, _setup

client = base.client
URL = base.URL


async def _send(client, db, **extra):
    sender, rcpt, headers, pin = await _setup(client, db)
    ref = P2PRecipientService(db, client.fake_redis).issue_ref(sender.id, rcpt.id)
    r = await client.post(URL, json=_body(ref, **extra), headers=_hdrs(headers, pin))
    return r, headers


@pytest.mark.asyncio
async def test_category_is_stored_and_listed(client, db_session):
    r, headers = await _send(client, db_session, category="food")
    assert r.status_code == 200, r.text
    assert "category" not in r.json()["data"]  # the send response shape is unchanged
    tx = db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).one()
    assert tx.category == "food"
    rows = (await client.get("/api/v1/transactions", headers=headers)).json()["data"]["items"]
    mine = next(x for x in rows if x["reference"] == tx.reference)
    assert mine["category"] == "food"
    one = await client.get(f"/api/v1/transactions/{tx.reference}", headers=headers)
    assert one.json()["data"]["category"] == "food"


@pytest.mark.asyncio
async def test_no_category_is_null(client, db_session):
    r, headers = await _send(client, db_session)
    assert r.status_code == 200
    tx = db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).one()
    assert tx.category is None
    rows = (await client.get("/api/v1/transactions", headers=headers)).json()["data"]["items"]
    assert next(x for x in rows if x["reference"] == tx.reference)["category"] is None


@pytest.mark.asyncio
async def test_unknown_category_is_422_and_nothing_moves(client, db_session):
    r, _ = await _send(client, db_session, category="gambling")
    assert r.status_code == 422
    assert db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).count() == 0


@pytest.mark.asyncio
async def test_category_does_not_change_the_idempotency_request(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    ref = P2PRecipientService(db_session, client.fake_redis).issue_ref(sender.id, rcpt.id)
    h = _hdrs(headers, pin)
    a = await client.post(URL, json=_body(ref, category="food"), headers=h)
    b = await client.post(URL, json=_body(ref, category="rent"), headers=h)
    assert a.status_code == b.status_code == 200
    assert a.json() == b.json()
    assert db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).count() == 1
    assert db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).one().category == "food"

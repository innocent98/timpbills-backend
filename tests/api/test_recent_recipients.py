"""GET /transfers/p2p/recents: the caller's own recent Timpbills recipients."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.db.models._enums import TransactionStatus, TransactionType, WalletProvider
from app.db.models.anchor_account import AnchorAccountStatus
from app.db.models.user import User
from app.db.models.wallet import Wallet
from tests.api import ui_fixtures
from tests.api.ui_fixtures import login_caller, seed_p2p, seed_tx
from tests.e2e.test_auth_full_flows import _seed_logged_in_user
from tests.services.test_p2p_recipient_service import make_user

client = ui_fixtures.client  # the shared async client fixture
URL = "/api/v1/transfers/p2p/recents"


def _rows(r) -> list[dict]:
    assert r.status_code == 200, r.text
    return r.json()["data"]["recipients"]


@pytest.mark.asyncio
async def test_empty_when_no_sends(client, db_session):
    _, headers = await login_caller(client, db_session)
    r = await client.get(URL, headers=headers)
    assert _rows(r) == []


@pytest.mark.asyncio
async def test_requires_auth(client, db_session):
    r = await client.get(URL)
    assert r.status_code in (401, 403)


@pytest.mark.asyncio
async def test_most_recent_first_one_row_per_person(client, db_session):
    me, headers = await login_caller(client, db_session)
    a = make_user(db_session, first="Ada", last="Obi")
    b = make_user(db_session, first="Bayo", last="Eze")
    now = datetime.now(UTC)
    seed_p2p(db_session, me, a, created_at=now - timedelta(days=3))
    seed_p2p(db_session, me, b, created_at=now - timedelta(days=2))
    seed_p2p(db_session, me, a, created_at=now - timedelta(days=1))  # a again, latest
    rows = _rows(await client.get(URL, headers=headers))
    assert [x["name"] for x in rows] == ["Ada Obi", "Bayo Eze"]
    assert rows[0]["account_number"] == a.anchor_account.account_number
    assert rows[0]["last_sent_at"].startswith((now - timedelta(days=1)).strftime("%Y-%m-%d"))
    assert set(rows[0]) == {
        "recipient_ref",
        "name",
        "phone_masked",
        "account_number",
        "last_sent_at",
    }


@pytest.mark.asyncio
async def test_phone_is_masked_never_full(client, db_session):
    me, headers = await login_caller(client, db_session)
    a = make_user(db_session)
    seed_p2p(db_session, me, a)
    r = await client.get(URL, headers=headers)
    row = _rows(r)[0]
    national = a.phone[4:]  # +234 then ten digits
    assert row["phone_masked"] == f"{national[:3]} *** {national[-4:]}"
    assert a.phone not in r.text
    assert national not in r.text
    assert a.email not in r.text
    assert str(a.id) not in r.text


@pytest.mark.asyncio
async def test_limit_param(client, db_session):
    me, headers = await login_caller(client, db_session)
    people = [make_user(db_session) for _ in range(4)]
    base = datetime.now(UTC)
    for i, p in enumerate(people):
        seed_p2p(db_session, me, p, created_at=base - timedelta(hours=i))
    assert len(_rows(await client.get(URL, headers=headers))) == 4
    assert len(_rows(await client.get(URL + "?limit=2", headers=headers))) == 2
    assert (await client.get(URL + "?limit=0", headers=headers)).status_code == 422
    assert (await client.get(URL + "?limit=51", headers=headers)).status_code == 422


@pytest.mark.asyncio
async def test_failed_and_other_types_and_unreachable_are_left_out(client, db_session):
    me, headers = await login_caller(client, db_session)
    ok = make_user(db_session, first="Ok", last="Person")
    failed = make_user(db_session, first="Failed", last="Send")
    deleted = make_user(db_session, first="Gone", last="User", deleted_at=datetime.now(UTC))
    inactive = make_user(db_session, first="Off", last="User", is_active=False)
    paystack = make_user(db_session, first="Old", last="Wallet", provider=WalletProvider.paystack)
    pending_acct = make_user(
        db_session, first="Pend", last="Acct", status=AnchorAccountStatus.account_pending
    )
    seed_p2p(db_session, me, ok)
    seed_p2p(db_session, me, failed, status=TransactionStatus.failed)
    for u in (deleted, inactive, paystack, pending_acct):
        seed_p2p(db_session, me, u)
    # a bank transfer is not a Timpbills recipient
    seed_tx(db_session, me, type_=TransactionType.bank_transfer)
    assert [x["name"] for x in _rows(await client.get(URL, headers=headers))] == ["Ok Person"]


@pytest.mark.asyncio
async def test_pending_send_counts(client, db_session):
    me, headers = await login_caller(client, db_session)
    a = make_user(db_session)
    seed_p2p(db_session, me, a, status=TransactionStatus.pending)
    assert len(_rows(await client.get(URL, headers=headers))) == 1


@pytest.mark.asyncio
async def test_only_my_own_sends(client, db_session):
    me, headers = await login_caller(client, db_session)
    other = make_user(db_session, first="Other", last="Sender")
    target = make_user(db_session, first="Not", last="Mine")
    seed_p2p(db_session, other, target)  # someone else's history
    assert _rows(await client.get(URL, headers=headers)) == []
    # and the person I sent TO does not get me in their recents
    seed_p2p(db_session, me, other)
    assert [x["name"] for x in _rows(await client.get(URL, headers=headers))] == ["Other Sender"]


@pytest.mark.asyncio
async def test_recipient_ref_is_bound_to_the_caller_and_usable_to_send(client, db_session):
    from app.services.p2p_recipient_service import P2PRecipientService

    me, headers = await login_caller(client, db_session)
    a = make_user(db_session)
    seed_p2p(db_session, me, a)
    row = _rows(await client.get(URL, headers=headers))[0]
    svc = P2PRecipientService(db_session, client.fake_redis)
    assert svc.read_ref(row["recipient_ref"], me.id) == a.id
    from app.services.p2p_errors import RecipientExpired

    with pytest.raises(RecipientExpired):
        svc.read_ref(row["recipient_ref"], uuid4())


@pytest.mark.asyncio
async def test_balance_state_of_recipient_does_not_hide_them(client, db_session):
    me, headers = await login_caller(client, db_session)
    a = make_user(db_session)
    w = db_session.query(Wallet).filter(Wallet.user_id == a.id).one()
    w.spend_locked = True
    db_session.commit()
    seed_p2p(db_session, me, a)
    assert len(_rows(await client.get(URL, headers=headers))) == 1


@pytest.mark.asyncio
async def test_real_send_then_recents_ref_sends_again(client, db_session):
    """End to end through the real send path: the recents row appears, and its
    ref works for a second send with no new lookup."""
    from tests.api.test_p2p_send import _body, _hdrs, _pin_token, _recipient, _sender

    _, headers = await _seed_logged_in_user(client)
    _sender(db_session)
    rcpt = _recipient(db_session)
    pin = await _pin_token(client, headers)
    from app.services.p2p_recipient_service import P2PRecipientService

    me = db_session.query(User).filter(User.email == "e@e.co").one()
    ref = P2PRecipientService(db_session, client.fake_redis).issue_ref(me.id, rcpt.id)
    first = await client.post("/api/v1/transfers/p2p", json=_body(ref), headers=_hdrs(headers, pin))
    assert first.status_code == 200, first.text

    rows = _rows(await client.get(URL, headers=headers))
    assert [x["name"] for x in rows] == ["Ada Chinwe Obi"]
    again = await client.post(
        "/api/v1/transfers/p2p",
        json=_body(rows[0]["recipient_ref"], "500.00"),
        headers=_hdrs(headers, pin),
    )
    assert again.status_code == 200, again.text
    assert len(_rows(await client.get(URL, headers=headers))) == 1

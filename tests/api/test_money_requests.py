# ruff: noqa: F811
"""POST/GET /transfers/requests and pay, decline, cancel (L17 to L19)."""

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import event

from app.api.deps import get_money_request_service
from app.db.models._enums import (
    MoneyRequestStatus,
    TransactionStatus,
    TransactionType,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.app_setting import AppSetting
from app.db.models.money_request import MoneyRequest
from app.db.models.transaction import Transaction
from app.db.models.wallet import Wallet
from app.integrations.anchor.factory import get_fake_anchor
from app.main import app
from app.services import notification_service
from app.services.anchor_money_service import AnchorMoneyService
from app.services.money_request_service import MoneyRequestService
from app.services.p2p_errors import RECIPIENT_NOT_FOUND_MESSAGE
from app.services.p2p_recipient_service import P2PRecipientService
from tests.api.test_p2p_send import (  # noqa: F401  (client is a fixture)
    RCPT_DEP,
    _err,
    _hdrs,
    _make_next_send_unknown,
    _pin_token,
    _recipient,
    _sender,
    client,
)
from tests.api.test_transfer_reports import logs  # noqa: F401
from tests.e2e.test_auth_full_flows import _seed_logged_in_user
from tests.services.test_p2p_recipient_service import make_user

BASE = "/api/v1/transfers/requests"


async def _ctx(client, db, **sender_kw):
    """me = the logged-in Anchor user (e@e.co); other = a second Anchor user."""
    _, headers = await _seed_logged_in_user(client)
    me = _sender(db, **sender_kw)
    other = _recipient(db)
    pin = await _pin_token(client, headers)
    return me, other, headers, pin


def _ref(db, client, who, target) -> str:
    return P2PRecipientService(db, client.fake_redis).issue_ref(who.id, target.id)


def _body(ref, amount="1000.00", **extra) -> dict:
    return {"recipient_ref": ref, "amount": amount, **extra}


def _idem(headers, key=None) -> dict:
    return {**headers, "Idempotency-Key": key or str(uuid4())}


def _mk(db, requester, payee, amount="1000.00", status=MoneyRequestStatus.pending, **kw):
    req = MoneyRequest(
        requester_id=requester.id,
        payee_id=payee.id,
        amount=Decimal(amount),
        narration=kw.pop("narration", None),
        status=status,
        expires_at=kw.pop("expires_at", datetime.now(UTC) + timedelta(days=7)),
        **kw,
    )
    db.add(req)
    db.commit()
    db.refresh(req)
    return req


async def _create(client, db, headers, me, other, amount="1000.00", **extra):
    return await client.post(
        BASE, json=_body(_ref(db, client, me, other), amount, **extra), headers=_idem(headers)
    )


# ── create ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_request_201_shape_and_expires_in_7_days(client, db_session):
    me, other, headers, _ = await _ctx(client, db_session)
    r = await _create(client, db_session, headers, me, other, narration="  lunch \n money ")
    assert r.status_code == 201, r.text
    data = r.json()["data"]
    assert set(data) == {
        "id",
        "status",
        "amount",
        "narration",
        "other_party_name",
        "direction",
        "expires_at",
        "created_at",
    }
    assert data["status"] == "pending" and data["direction"] == "outgoing"
    assert data["amount"] == "1000.00" and data["narration"] == "lunch money"
    assert data["other_party_name"] == "Ada Chinwe Obi"
    created = datetime.fromisoformat(data["created_at"])
    expires = datetime.fromisoformat(data["expires_at"])
    assert abs((expires - created) - timedelta(days=7)) < timedelta(seconds=30)
    row = db_session.query(MoneyRequest).one()
    assert row.requester_id == me.id and row.payee_id == other.id


@pytest.mark.asyncio
async def test_create_paystack_requester_in_public_mode_403_bvn_required(client, db_session):
    """Public switch (L12): a requester still on Paystack is told to verify the
    BVN, the same answer as lookup and send."""
    _, headers = await _seed_logged_in_user(client)
    me = _sender(db_session, anchor=False)
    other = _recipient(db_session)
    r = await _create(client, db_session, headers, me, other)
    assert r.status_code == 403 and _err(r)["code"] == "BVN_REQUIRED"
    assert db_session.query(MoneyRequest).count() == 0


@pytest.mark.asyncio
async def test_create_requires_anchor_active_requester(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    me = _sender(db_session)
    other = _recipient(db_session)
    acct = db_session.query(AnchorAccount).filter_by(user_id=me.id).one()
    acct.status = AnchorAccountStatus.frozen
    db_session.commit()
    r = await _create(client, db_session, headers, me, other)
    assert r.status_code == 409 and _err(r)["code"] == "ACCOUNT_NOT_READY"
    assert db_session.query(MoneyRequest).count() == 0


@pytest.mark.asyncio
async def test_request_from_unreachable_payee_is_neutral_404(client, db_session):
    me, other, headers, _ = await _ctx(client, db_session)
    ghost = make_user(db_session, with_account=False)
    r = await _create(client, db_session, headers, me, ghost)
    assert r.status_code == 404
    assert _err(r)["code"] == "RECIPIENT_NOT_FOUND"
    assert _err(r)["message"] == RECIPIENT_NOT_FOUND_MESSAGE
    # byte-identical to the lookup miss
    miss = await client.post(
        "/api/v1/transfers/p2p/lookup",
        json={"type": "account_number", "value": "1234567890"},
        headers=headers,
    )
    assert miss.status_code == 404
    strip = lambda t: re.sub(r'"request_id":\s*"[^"]*"', "", t)  # noqa: E731
    assert strip(r.text) == strip(miss.text)


@pytest.mark.asyncio
async def test_request_self_422(client, db_session):
    me, _, headers, _ = await _ctx(client, db_session)
    r = await client.post(
        BASE, json=_body(_ref(db_session, client, me, me)), headers=_idem(headers)
    )
    assert r.status_code == 422
    assert {k: v for k, v in _err(r).items() if k != "details"} == {
        "code": "CANNOT_REQUEST_SELF",
        "message": "You cannot request money from yourself.",
    }


@pytest.mark.asyncio
async def test_request_amount_bounds(client, db_session):
    me, other, headers, _ = await _ctx(client, db_session)
    low = await _create(client, db_session, headers, me, other, "99.99")
    assert low.status_code == 422 and _err(low)["code"] == "AMOUNT_TOO_LOW"
    high = await _create(client, db_session, headers, me, other, "5000000.01")
    assert high.status_code == 422 and _err(high)["code"] == "TRANSFER_LIMIT_EXCEEDED"
    assert (await _create(client, db_session, headers, me, other, "100.00")).status_code == 201
    assert (await _create(client, db_session, headers, me, other, "5000000.00")).status_code == 201


@pytest.mark.asyncio
async def test_max_10_open_per_requester(client, db_session):
    me, other, headers, _ = await _ctx(client, db_session)
    for _i in range(5):
        _mk(db_session, me, make_user(db_session))
        _mk(db_session, me, make_user(db_session))
    r = await _create(client, db_session, headers, me, other)
    assert r.status_code == 429
    assert {k: v for k, v in _err(r).items() if k != "details"} == {
        "code": "REQUEST_LIMIT",
        "message": "You have too many open requests. Wait for some to be paid or cancel them.",
    }


@pytest.mark.asyncio
async def test_max_3_open_per_requester_payee_pair(client, db_session):
    me, other, headers, _ = await _ctx(client, db_session)
    for _i in range(3):
        assert (await _create(client, db_session, headers, me, other)).status_code == 201
    r = await _create(client, db_session, headers, me, other)
    assert r.status_code == 429
    assert _err(r)["message"] == "You already have open requests with this person."
    third = make_user(db_session)
    assert (await _create(client, db_session, headers, me, third)).status_code == 201


@pytest.mark.asyncio
async def test_max_20_new_per_day_and_resets_at_lagos_midnight(client, db_session):
    me, other, headers, _ = await _ctx(client, db_session)
    clock = {"now": datetime(2026, 12, 8, 21, 0, tzinfo=UTC)}  # 22:00 Lagos
    app.dependency_overrides[get_money_request_service] = lambda: MoneyRequestService(
        db_session, client.fake_redis, now=lambda: clock["now"]
    )
    try:
        for _i in range(20):
            # cancel each so the open counts never trip; only the day counter can
            r = await _create(client, db_session, headers, me, other)
            assert r.status_code == 201, r.text
            c = await client.post(f"{BASE}/{r.json()['data']['id']}/cancel", headers=headers)
            assert c.status_code == 200
        r = await _create(client, db_session, headers, me, other)
        assert r.status_code == 429
        assert _err(r)["message"] == "You have reached today's request limit."
        clock["now"] = datetime(2026, 12, 8, 23, 30, tzinfo=UTC)  # 00:30 Lagos next day
        assert (await _create(client, db_session, headers, me, other)).status_code == 201
    finally:
        app.dependency_overrides.pop(get_money_request_service, None)


@pytest.mark.asyncio
async def test_expired_and_cancelled_do_not_count_as_open(client, db_session):
    me, other, headers, _ = await _ctx(client, db_session)
    past = datetime.now(UTC) - timedelta(minutes=1)
    for _i in range(2):
        _mk(db_session, me, other, expires_at=past)  # still `pending` in the DB
    _mk(db_session, me, other, status=MoneyRequestStatus.cancelled)
    _mk(db_session, me, other, status=MoneyRequestStatus.paid)
    for _i in range(3):
        assert (await _create(client, db_session, headers, me, other)).status_code == 201
    assert (await _create(client, db_session, headers, me, other)).status_code == 429


@pytest.mark.asyncio
async def test_create_replay_same_key_creates_once(client, db_session):
    me, other, headers, _ = await _ctx(client, db_session)
    h = _idem(headers)
    body = _body(_ref(db_session, client, me, other))
    r1 = await client.post(BASE, json=body, headers=h)
    r2 = await client.post(BASE, json=body, headers=h)
    assert r1.status_code == r2.status_code == 201 and r1.json() == r2.json()
    assert db_session.query(MoneyRequest).count() == 1
    r3 = await client.post(BASE, json={**body, "amount": "2000.00"}, headers=h)
    assert r3.status_code == 409 and _err(r3)["code"] == "IDEMPOTENCY_CONFLICT"


@pytest.mark.asyncio
async def test_create_needs_idempotency_key_and_no_pin(client, db_session):
    me, other, headers, _ = await _ctx(client, db_session)
    body = _body(_ref(db_session, client, me, other))
    r = await client.post(BASE, json=body, headers=headers)
    assert r.status_code == 400 and _err(r)["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    assert (await client.post(BASE, json=body, headers=_idem(headers))).status_code == 201


@pytest.mark.asyncio
async def test_request_narration_cleaning_and_never_logged(client, db_session, logs):
    me, other, headers, _ = await _ctx(client, db_session)
    r = await _create(client, db_session, headers, me, other, narration="x" * 101)
    assert r.status_code == 422 and _err(r)["code"] == "NARRATION_TOO_LONG"
    assert "xxxx" not in r.text
    ok = await _create(client, db_session, headers, me, other, narration="zebra note \t one")
    assert ok.json()["data"]["narration"] == "zebra note one"
    assert "zebra" not in logs.text


@pytest.mark.asyncio
async def test_kill_switch_stops_create_and_pay_but_not_list_decline_cancel(client, db_session):
    me, other, headers, pin = await _ctx(client, db_session)
    incoming = _mk(db_session, other, me)
    outgoing = _mk(db_session, me, other)
    declinable = _mk(db_session, other, me)
    db_session.add(AppSetting(key="anchor_p2p_enabled", value="false"))
    db_session.commit()
    r = await _create(client, db_session, headers, me, other)
    assert r.status_code == 503 and _err(r)["code"] == "PAYMENTS_UNAVAILABLE"
    r = await client.post(
        f"{BASE}/{incoming.id}/pay", headers={**_idem(headers), "X-Pin-Token": pin}
    )
    assert r.status_code == 503 and _err(r)["code"] == "PAYMENTS_UNAVAILABLE"
    assert db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).count() == 0
    assert (await client.get(BASE, headers=headers)).status_code == 200
    assert (
        await client.post(f"{BASE}/{declinable.id}/decline", headers=headers)
    ).status_code == 200
    assert (await client.post(f"{BASE}/{outgoing.id}/cancel", headers=headers)).status_code == 200


# ── list and visibility ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_incoming_and_outgoing_show_full_name_no_ids_or_phone(client, db_session):
    me, other, headers, _ = await _ctx(client, db_session)
    _mk(db_session, other, me, "500.00", narration="dinner")
    _mk(db_session, me, other, "700.00")
    _mk(db_session, other, me, "900.00", status=MoneyRequestStatus.declined)
    inc = await client.get(BASE, headers=headers)
    assert inc.status_code == 200
    rows = inc.json()["data"]
    assert [r["amount"] for r in rows] == ["500.00"]  # incoming defaults to open
    assert rows[0]["direction"] == "incoming" and rows[0]["narration"] == "dinner"
    assert rows[0]["other_party_name"] == "Ada Chinwe Obi"
    out = await client.get(f"{BASE}?direction=outgoing", headers=headers)
    assert [r["amount"] for r in out.json()["data"]] == ["700.00"]
    assert out.json()["data"][0]["direction"] == "outgoing"
    declined = await client.get(f"{BASE}?direction=incoming&status=declined", headers=headers)
    assert [r["amount"] for r in declined.json()["data"]] == ["900.00"]
    for text in (inc.text, out.text):
        assert str(other.id) not in text and str(me.id) not in text
        assert other.phone not in text and "requester_id" not in text and "payee_id" not in text


@pytest.mark.asyncio
async def test_list_flips_expired_and_hides_them_from_open(client, db_session):
    me, other, headers, _ = await _ctx(client, db_session)
    req = _mk(db_session, other, me, expires_at=datetime.now(UTC) - timedelta(minutes=1))
    inc = await client.get(BASE, headers=headers)
    assert inc.json()["data"] == []
    db_session.expire_all()
    assert db_session.get(MoneyRequest, req.id).status == MoneyRequestStatus.expired
    gone = await client.get(f"{BASE}?status=expired", headers=headers)
    assert len(gone.json()["data"]) == 1


@pytest.mark.asyncio
async def test_only_parties_see_request_else_404(client, db_session):
    me, other, headers, pin = await _ctx(client, db_session)
    third = make_user(db_session)
    theirs = _mk(db_session, other, third)
    assert (await client.get(BASE, headers=headers)).json()["data"] == []
    assert (await client.get(f"{BASE}?direction=outgoing", headers=headers)).json()["data"] == []
    for action in ("decline", "cancel"):
        r = await client.post(f"{BASE}/{theirs.id}/{action}", headers=headers)
        assert r.status_code == 404
        assert {k: v for k, v in _err(r).items() if k != "details"} == {
            "code": "REQUEST_NOT_FOUND",
            "message": "We could not find that request.",
        }
    r = await client.post(f"{BASE}/{theirs.id}/pay", headers={**_idem(headers), "X-Pin-Token": pin})
    assert r.status_code == 404 and _err(r)["code"] == "REQUEST_NOT_FOUND"
    r = await client.post(f"{BASE}/not-a-uuid/decline", headers=headers)
    assert r.status_code == 404 and _err(r)["code"] == "REQUEST_NOT_FOUND"
    db_session.expire_all()
    assert db_session.get(MoneyRequest, theirs.id).status == MoneyRequestStatus.pending


# ── pay ─────────────────────────────────────────────────────────────────────


def _pay_hdrs(headers, pin, key=None) -> dict:
    return {**headers, "X-Pin-Token": pin, "Idempotency-Key": key or str(uuid4())}


@pytest.mark.asyncio
async def test_pay_goes_through_send_p2p_and_marks_paid(client, db_session):
    me, other, headers, pin = await _ctx(client, db_session)
    req = _mk(db_session, other, me, "1234.50", narration="for the cab")
    r = await client.post(f"{BASE}/{req.id}/pay", headers=_pay_hdrs(headers, pin))
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["status"] == "success" and data["amount"] == "1234.50"
    assert data["narration"] == "for the cab" and data["recipient_name"] == "Ada Chinwe Obi"
    db_session.expire_all()
    sent = db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).one()
    got = db_session.query(Transaction).filter_by(type=TransactionType.p2p_received).one()
    for tx in (sent, got):
        assert tx.meta["request_id"] == str(req.id)
        assert tx.meta["narration"] == "for the cab"
    paid = db_session.get(MoneyRequest, req.id)
    assert paid.status == MoneyRequestStatus.paid
    assert paid.paid_transaction_id == sent.id and paid.resolved_at is not None
    assert get_fake_anchor()._balances[RCPT_DEP] == 123_450


@pytest.mark.asyncio
async def test_pay_needs_pin_token_and_idempotency_key(client, db_session):
    me, other, headers, pin = await _ctx(client, db_session)
    req = _mk(db_session, other, me)
    url = f"{BASE}/{req.id}/pay"
    r = await client.post(url, headers={**headers, "X-Pin-Token": pin})
    assert r.status_code == 400 and _err(r)["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    r = await client.post(url, headers=_idem(headers))
    assert r.status_code == 401 and _err(r)["code"] == "PIN_TOKEN_REQUIRED"
    assert db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).count() == 0


@pytest.mark.asyncio
async def test_pay_replay_same_key_pays_once(client, db_session):
    me, other, headers, pin = await _ctx(client, db_session)
    req = _mk(db_session, other, me)
    h = _pay_hdrs(headers, pin)
    r1 = await client.post(f"{BASE}/{req.id}/pay", headers=h)
    r2 = await client.post(f"{BASE}/{req.id}/pay", headers=h)
    assert r1.status_code == r2.status_code == 200 and r1.json() == r2.json()
    assert db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).count() == 1
    assert get_fake_anchor()._balances[RCPT_DEP] == 100_000


@pytest.mark.asyncio
async def test_pay_again_with_new_key_after_paid_is_409_not_open(client, db_session):
    me, other, headers, pin = await _ctx(client, db_session)
    req = _mk(db_session, other, me)
    assert (
        await client.post(f"{BASE}/{req.id}/pay", headers=_pay_hdrs(headers, pin))
    ).status_code == 200
    r = await client.post(f"{BASE}/{req.id}/pay", headers=_pay_hdrs(headers, pin))
    assert r.status_code == 409
    assert _err(r)["message"] == "This request is no longer open."
    assert db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).count() == 1


@pytest.mark.asyncio
async def test_two_simultaneous_pays_different_keys_pay_once(client, db_session):
    """Two pays with different keys: the second finds the request resolved
    (REQUEST_NOT_OPEN) or the first still unresolved (TX_IN_FLIGHT). Sequential
    here (one shared test session); the row lock plus status check is what
    makes the truly concurrent case behave the same."""
    me, other, headers, pin = await _ctx(client, db_session)
    req = _mk(db_session, other, me)
    results = []
    for _i in range(2):
        results.append(await client.post(f"{BASE}/{req.id}/pay", headers=_pay_hdrs(headers, pin)))
    codes = sorted(r.status_code for r in results)
    assert codes == [200, 409]
    loser = next(r for r in results if r.status_code == 409)
    assert _err(loser)["code"] in {"REQUEST_NOT_OPEN", "TX_IN_FLIGHT"}
    assert db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).count() == 1


@pytest.mark.asyncio
async def test_pay_pending_then_second_pay_is_tx_in_flight(client, db_session, monkeypatch):
    me, other, headers, pin = await _ctx(client, db_session)
    req = _mk(db_session, other, me)
    _make_next_send_unknown(monkeypatch)
    first = await client.post(f"{BASE}/{req.id}/pay", headers=_pay_hdrs(headers, pin))
    assert first.status_code == 200 and first.json()["data"]["status"] == "pending"
    second = await client.post(f"{BASE}/{req.id}/pay", headers=_pay_hdrs(headers, pin))
    assert second.status_code == 409 and _err(second)["code"] == "TX_IN_FLIGHT"
    db_session.expire_all()
    row = db_session.get(MoneyRequest, req.id)
    assert row.status == MoneyRequestStatus.pending and row.pay_transaction_id is not None
    # decline and cancel are refused while the payment is unresolved
    assert (await client.post(f"{BASE}/{req.id}/decline", headers=headers)).status_code == 409


@pytest.mark.asyncio
async def test_failed_payment_clears_link_and_request_payable_again(client, db_session):
    me, other, headers, pin = await _ctx(client, db_session)
    req = _mk(db_session, other, me)
    get_fake_anchor().fail_next(422)
    r = await client.post(f"{BASE}/{req.id}/pay", headers=_pay_hdrs(headers, pin))
    assert r.status_code >= 400, r.text
    db_session.expire_all()
    row = db_session.get(MoneyRequest, req.id)
    assert row.status == MoneyRequestStatus.pending and row.pay_transaction_id is None
    sent = db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).one()
    assert sent.status == TransactionStatus.failed
    ok = await client.post(f"{BASE}/{req.id}/pay", headers=_pay_hdrs(headers, pin))
    assert ok.status_code == 200 and ok.json()["data"]["status"] == "success"
    db_session.expire_all()
    assert db_session.get(MoneyRequest, req.id).status == MoneyRequestStatus.paid


@pytest.mark.asyncio
async def test_late_completion_by_sweep_marks_request_paid(client, db_session, monkeypatch):
    from app.db.models.anchor_book_transfer import AnchorBookTransfer
    from app.integrations.anchor.factory import select_anchor_client

    me, other, headers, pin = await _ctx(client, db_session)
    req = _mk(db_session, other, me)
    fake = get_fake_anchor()
    orig = fake.get_transfer_by_reference
    _make_next_send_unknown(monkeypatch)
    first = await client.post(f"{BASE}/{req.id}/pay", headers=_pay_hdrs(headers, pin))
    assert first.json()["data"]["status"] == "pending"
    monkeypatch.setattr(fake, "get_transfer_by_reference", orig)
    row = db_session.query(AnchorBookTransfer).one()
    later = datetime.now(UTC) + timedelta(minutes=3)
    svc = AnchorMoneyService(
        db_session, select_anchor_client(), client.fake_redis, now=lambda: later
    )
    await svc.settle(row.id)
    db_session.expire_all()
    paid = db_session.get(MoneyRequest, req.id)
    sent = db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).one()
    assert paid.status == MoneyRequestStatus.paid and paid.paid_transaction_id == sent.id
    assert sent.status == TransactionStatus.success


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["expired_by_time", "declined", "cancelled"])
async def test_pay_closed_request_409_not_open(client, db_session, state):
    me, other, headers, pin = await _ctx(client, db_session)
    if state == "expired_by_time":
        req = _mk(db_session, other, me, expires_at=datetime.now(UTC) - timedelta(seconds=1))
    else:
        req = _mk(db_session, other, me, status=MoneyRequestStatus(state))
    r = await client.post(f"{BASE}/{req.id}/pay", headers=_pay_hdrs(headers, pin))
    assert r.status_code == 409 and _err(r)["code"] == "REQUEST_NOT_OPEN"
    assert db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).count() == 0
    if state == "expired_by_time":
        db_session.expire_all()  # the lazy flip was committed
        assert db_session.get(MoneyRequest, req.id).status == MoneyRequestStatus.expired


@pytest.mark.asyncio
async def test_only_payee_can_pay_or_decline(client, db_session):
    me, other, headers, pin = await _ctx(client, db_session)
    mine = _mk(db_session, me, other)  # I am the requester
    for action in ("pay", "decline"):
        h = _pay_hdrs(headers, pin) if action == "pay" else headers
        r = await client.post(f"{BASE}/{mine.id}/{action}", headers=h)
        assert r.status_code == 404 and _err(r)["code"] == "REQUEST_NOT_FOUND"
    db_session.expire_all()
    assert db_session.get(MoneyRequest, mine.id).status == MoneyRequestStatus.pending
    assert db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).count() == 0


@pytest.mark.asyncio
async def test_only_requester_can_cancel(client, db_session):
    me, other, headers, _ = await _ctx(client, db_session)
    incoming = _mk(db_session, other, me)  # I am the payee
    r = await client.post(f"{BASE}/{incoming.id}/cancel", headers=headers)
    assert r.status_code == 404 and _err(r)["code"] == "REQUEST_NOT_FOUND"
    mine = _mk(db_session, me, other)
    ok = await client.post(f"{BASE}/{mine.id}/cancel", headers=headers)
    assert ok.status_code == 200 and ok.json()["data"]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_decline_and_cancel_only_from_pending(client, db_session):
    me, other, headers, _ = await _ctx(client, db_session)
    inc = _mk(db_session, other, me)
    d = await client.post(f"{BASE}/{inc.id}/decline", headers=headers)
    assert d.status_code == 200 and d.json()["data"]["status"] == "declined"
    again = await client.post(f"{BASE}/{inc.id}/decline", headers=headers)
    assert again.status_code == 409 and _err(again)["code"] == "REQUEST_NOT_OPEN"
    out = _mk(db_session, me, other, status=MoneyRequestStatus.paid)
    c = await client.post(f"{BASE}/{out.id}/cancel", headers=headers)
    assert c.status_code == 409 and _err(c)["code"] == "REQUEST_NOT_OPEN"
    old = _mk(db_session, me, other, expires_at=datetime.now(UTC) - timedelta(hours=1))
    e = await client.post(f"{BASE}/{old.id}/cancel", headers=headers)
    assert e.status_code == 409 and _err(e)["code"] == "REQUEST_NOT_OPEN"
    db_session.expire_all()
    assert db_session.get(MoneyRequest, old.id).status == MoneyRequestStatus.expired


@pytest.mark.asyncio
async def test_pay_when_requester_unreachable_is_neutral_404(client, db_session):
    me, other, headers, pin = await _ctx(client, db_session)
    req = _mk(db_session, other, me)
    other.is_active = False
    db_session.commit()
    r = await client.post(f"{BASE}/{req.id}/pay", headers=_pay_hdrs(headers, pin))
    assert r.status_code == 404
    assert _err(r)["code"] == "RECIPIENT_NOT_FOUND"
    assert _err(r)["message"] == RECIPIENT_NOT_FOUND_MESSAGE
    db_session.expire_all()
    row = db_session.get(MoneyRequest, req.id)
    assert row.status == MoneyRequestStatus.pending and row.pay_transaction_id is None


@pytest.mark.asyncio
async def test_pay_when_recipient_over_cap_lands_and_locks(client, db_session):
    me, other, headers, pin = await _ctx(client, db_session)
    wallet = db_session.query(Wallet).filter(Wallet.user_id == other.id).one()
    wallet.balance = Decimal("299999.00")
    wallet.balance_cap = Decimal("300000.00")
    db_session.commit()
    req = _mk(db_session, other, me, "5000.00")
    r = await client.post(f"{BASE}/{req.id}/pay", headers=_pay_hdrs(headers, pin))
    assert r.status_code == 200 and r.json()["data"]["status"] == "success"
    assert "lock" not in r.text.lower() and "cap" not in r.text.lower()
    db_session.expire_all()
    assert db_session.query(Wallet).filter(Wallet.user_id == other.id).one().spend_locked is True
    assert db_session.get(MoneyRequest, req.id).status == MoneyRequestStatus.paid


@pytest.mark.asyncio
async def test_notifications_sent_for_received_paid_declined_only(client, db_session, monkeypatch):
    events: list[tuple[str, str]] = []

    def spy(user_id, email, event, ctx, *a, **kw):
        events.append((event.value, str(user_id)))

    monkeypatch.setattr(notification_service, "_dispatch_safely", spy)
    me, other, headers, pin = await _ctx(client, db_session)
    # created by me for other: payee (other) gets "received"
    r = await _create(client, db_session, headers, me, other)
    assert [e for e, _u in events] == ["money_request_received"]
    assert events[0][1] == str(other.id)
    cancel = await client.post(f"{BASE}/{r.json()['data']['id']}/cancel", headers=headers)
    assert cancel.status_code == 200
    assert len(events) == 1  # no push for cancel
    # incoming: decline notifies the requester (other)
    inc = _mk(db_session, other, me)
    await client.post(f"{BASE}/{inc.id}/decline", headers=headers)
    assert events[-1] == ("money_request_declined", str(other.id))
    # paid: the money service sends money_request_paid to the requester
    inc2 = _mk(db_session, other, me)
    n = len(events)
    pay = await client.post(f"{BASE}/{inc2.id}/pay", headers=_pay_hdrs(headers, pin))
    assert pay.status_code == 200
    new = [e for e, _u in events[n:]]
    assert "money_request_paid" in new and "money_request_received" not in new
    # expiry sends nothing
    old = _mk(db_session, other, me, expires_at=datetime.now(UTC) - timedelta(hours=1))
    n = len(events)
    await client.get(BASE, headers=headers)
    assert len(events) == n and old.id is not None


class _LockWatch:
    """Tracks whether this session holds a FOR UPDATE lock (ORM level, so it
    works on SQLite): set on a locking execute, cleared on commit/rollback."""

    def __init__(self, db):
        self.locked = False
        self._db = db
        event.listen(db, "do_orm_execute", self._exec)
        event.listen(db, "after_commit", self._clear)
        event.listen(db, "after_rollback", self._clear)

    def _exec(self, state):
        if state.is_select and state.statement._for_update_arg is not None:
            self.locked = True

    def _clear(self, _session):
        self.locked = False

    def close(self):
        for name, fn in (
            ("do_orm_execute", self._exec),
            ("after_commit", self._clear),
            ("after_rollback", self._clear),
        ):
            event.remove(self._db, name, fn)


@pytest.mark.asyncio
async def test_pay_holds_no_row_lock_across_send_p2p(client, db_session, monkeypatch):
    me, other, headers, pin = await _ctx(client, db_session)
    req = _mk(db_session, other, me)
    watch = _LockWatch(db_session)
    seen = {}
    orig = AnchorMoneyService.send_p2p

    async def spy(self, **kw):
        seen["locked"] = watch.locked
        seen["in_tx"] = db_session.in_transaction()
        return await orig(self, **kw)

    monkeypatch.setattr(AnchorMoneyService, "send_p2p", spy)
    try:
        r = await client.post(f"{BASE}/{req.id}/pay", headers=_pay_hdrs(headers, pin))
    finally:
        watch.close()
    assert r.status_code == 200, r.text
    assert seen == {"locked": False, "in_tx": False}


@pytest.mark.asyncio
async def test_create_holds_no_row_lock_across_redis_await(client, db_session, monkeypatch):
    me, other, headers, _ = await _ctx(client, db_session)
    watch = _LockWatch(db_session)
    seen = {}
    orig = MoneyRequestService._bump_daily

    async def spy(self, user_id):
        seen["locked"] = watch.locked
        return await orig(self, user_id)

    monkeypatch.setattr(MoneyRequestService, "_bump_daily", spy)
    try:
        r = await _create(client, db_session, headers, me, other)
    finally:
        watch.close()
    assert r.status_code == 201, r.text
    assert seen == {"locked": False}

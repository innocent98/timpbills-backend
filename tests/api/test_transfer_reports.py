"""POST /transactions/{reference}/report and /transfers/requests/{id}/report."""

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient
from loguru import logger as log

import tests.e2e.test_auth_full_flows as _e2e_mod
from app.api.deps import get_db, get_email_provider, get_redis, get_token_store
from app.core.config import settings
from app.core.limiter import limiter
from app.db.models._enums import (
    MoneyRequestStatus,
    TransactionStatus,
    TransactionType,
    TransferReportStatus,
)
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.money_request import MoneyRequest
from app.db.models.transaction import Transaction
from app.db.models.transfer_report import TransferReport
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.email.fake import FakeEmailClient
from app.main import app
from app.services.token_store import RedisTokenStore
from tests.e2e.test_auth_full_flows import _seed_logged_in_user
from tests.services.test_p2p_recipient_service import make_user

_email_client = FakeEmailClient()
COPY_409 = "You have already reported this. We are looking into it."
COPY_422 = "Keep your note to 500 characters or fewer."


@pytest_asyncio.fixture
async def client(db_session):
    def _get_db():
        yield db_session

    fake_redis = FakeRedis(decode_responses=True)

    async def _get_redis():
        return fake_redis

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_token_store] = lambda: RedisTokenStore(redis=fake_redis)
    app.dependency_overrides[get_email_provider] = lambda: _email_client
    app.dependency_overrides[get_redis] = _get_redis
    _email_client.sent.clear()
    orig = _e2e_mod._e2e_email_client
    _e2e_mod._e2e_email_client = _email_client
    limiter.enabled = False
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    limiter.enabled = True
    _e2e_mod._e2e_email_client = orig
    await fake_redis.aclose()
    app.dependency_overrides.clear()


def _tx(db, user, type_, ref, other_ref):
    tx = Transaction(
        user_id=user.id,
        reference=ref,
        type=type_,
        status=TransactionStatus.success,
        amount=Decimal("1000.00"),
        meta={"counterparty_reference": other_ref},
    )
    db.add(tx)
    db.commit()
    return tx


async def _setup(client, db):
    _, headers = await _seed_logged_in_user(client)
    me = db.query(User).filter(User.email == "e@e.co").one()
    other = make_user(db, first="Bola", last="Eze", account_name="BOLA EZE")
    _tx(db, me, TransactionType.p2p_sent, "TX-ME", "TX-OTHER")
    _tx(db, other, TransactionType.p2p_received, "TX-OTHER", "TX-ME")
    return me, other, headers


def _url(ref="TX-ME"):
    return f"/api/v1/transactions/{ref}/report"


@pytest.fixture(autouse=True)
def _anchor_on(monkeypatch):
    # /transfers/* sits behind the Anchor rollout gate (phase 7).
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)


@pytest.fixture
def logs():
    class Cap:
        text = ""

    cap = Cap()
    hid = log.add(lambda m: setattr(cap, "text", cap.text + str(m)), level="DEBUG")
    yield cap
    log.remove(hid)


@pytest.mark.asyncio
async def test_sender_can_report_sent_transfer_201(client, db_session):
    me, _, h = await _setup(client, db_session)
    r = await client.post(_url(), json={"reason": "wrong_person"}, headers=h)
    assert r.status_code == 201, r.text
    data = r.json()["data"]
    assert set(data) == {"id", "status"} and data["status"] == "open"
    row = db_session.query(TransferReport).one()
    assert row.reporter_user_id == me.id and str(row.id) == data["id"]


@pytest.mark.asyncio
async def test_recipient_can_report_received_transfer_201(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    me = db_session.query(User).filter(User.email == "e@e.co").one()
    other = make_user(db_session)
    _tx(db_session, me, TransactionType.p2p_received, "TX-IN", "TX-OUT")
    _tx(db_session, other, TransactionType.p2p_sent, "TX-OUT", "TX-IN")
    r = await client.post(_url("TX-IN"), json={"reason": "suspicious"}, headers=headers)
    assert r.status_code == 201, r.text
    row = db_session.query(TransferReport).one()
    tx = db_session.get(Transaction, row.transaction_id)
    assert tx.reference == "TX-IN"


@pytest.mark.asyncio
async def test_other_user_report_404(client, db_session):
    _, _, h = await _setup(client, db_session)
    r = await client.post(_url("TX-NOPE"), json={"reason": "other"}, headers=h)
    assert r.status_code == 404 and r.json()["error"]["code"] == "TRANSACTION_NOT_FOUND"
    other = make_user(db_session)
    _tx(db_session, other, TransactionType.p2p_sent, "TX-THEIRS", "TX-X")
    r = await client.post(_url("TX-THEIRS"), json={"reason": "other"}, headers=h)
    assert r.status_code == 404 and r.json()["error"]["code"] == "TRANSACTION_NOT_FOUND"


@pytest.mark.asyncio
async def test_non_p2p_transaction_not_reportable_404(client, db_session):
    me, _, h = await _setup(client, db_session)
    db_session.add(
        Transaction(
            user_id=me.id,
            reference="TX-AIR",
            type=TransactionType.airtime,
            status=TransactionStatus.success,
            amount=Decimal("100.00"),
            meta={},
        )
    )
    db_session.commit()
    r = await client.post(_url("TX-AIR"), json={"reason": "other"}, headers=h)
    assert r.status_code == 404 and r.json()["error"]["code"] == "TRANSACTION_NOT_FOUND"


@pytest.mark.asyncio
async def test_bank_transfer_reportable(client, db_session):
    me, _, h = await _setup(client, db_session)
    _tx(db_session, me, TransactionType.bank_transfer, "TX-BANK", "TX-NONE")
    r = await client.post(_url("TX-BANK"), json={"reason": "wrong_person"}, headers=h)
    assert r.status_code == 201, r.text
    row = db_session.query(TransferReport).one()
    assert db_session.get(Transaction, row.transaction_id).reference == "TX-BANK"
    # Fee and stamp duty rows stay unreportable: only the transfer itself is.
    _tx(db_session, me, TransactionType.transfer_fee, "TX-FEE", "TX-BANK")
    r = await client.post(_url("TX-FEE"), json={"reason": "other"}, headers=h)
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_second_open_report_409_exact_copy(client, db_session):
    _, _, h = await _setup(client, db_session)
    assert (await client.post(_url(), json={"reason": "other"}, headers=h)).status_code == 201
    r = await client.post(_url(), json={"reason": "wrong_amount"}, headers=h)
    assert r.status_code == 409
    err = r.json()["error"]
    assert (err["code"], err["message"]) == ("REPORT_ALREADY_OPEN", COPY_409)


@pytest.mark.asyncio
async def test_new_report_allowed_after_resolve(client, db_session):
    _, _, h = await _setup(client, db_session)
    await client.post(_url(), json={"reason": "other"}, headers=h)
    row = db_session.query(TransferReport).one()
    row.status = TransferReportStatus.resolved
    db_session.commit()
    r = await client.post(_url(), json={"reason": "other"}, headers=h)
    assert r.status_code == 201
    assert db_session.query(TransferReport).count() == 2


@pytest.mark.asyncio
async def test_reasons_validated(client, db_session):
    _, _, h = await _setup(client, db_session)
    for bad in ("scam", "", None):
        r = await client.post(_url(), json={"reason": bad}, headers=h)
        assert r.status_code == 422
    r = await client.post(_url(), json={}, headers=h)
    assert r.status_code == 422
    assert db_session.query(TransferReport).count() == 0
    for good in ("wrong_person", "wrong_amount", "suspicious", "other"):
        for row in db_session.query(TransferReport).all():
            row.status = TransferReportStatus.resolved
        db_session.commit()
        r = await client.post(_url(), json={"reason": good}, headers=h)
        assert r.status_code == 201, good


@pytest.mark.asyncio
async def test_note_optional_and_max_500(client, db_session):
    _, _, h = await _setup(client, db_session)
    r = await client.post(_url(), json={"reason": "other", "note": "a" * 500}, headers=h)
    assert r.status_code == 201
    db_session.query(TransferReport).one().status = TransferReportStatus.resolved
    db_session.commit()
    r = await client.post(_url(), json={"reason": "other", "note": "a" * 501}, headers=h)
    assert r.status_code == 422
    err = r.json()["error"]
    assert (err["code"], err["message"]) == ("NOTE_TOO_LONG", COPY_422)
    assert "a" * 50 not in r.text


@pytest.mark.asyncio
async def test_note_cleaned_and_never_logged(client, db_session, logs):
    _, _, h = await _setup(client, db_session)
    r = await client.post(
        _url(), json={"reason": "other", "note": "  line one\n\tline\x00 two  "}, headers=h
    )
    assert r.status_code == 201
    assert db_session.query(TransferReport).one().note == "line one line two"
    assert "line one" not in logs.text
    assert "note" not in r.json()["data"]


@pytest.mark.asyncio
async def test_note_not_echoed_in_validation_error(client, db_session):
    _, _, h = await _setup(client, db_session)
    r = await client.post(_url(), json={"reason": "bogus", "note": "my secret note"}, headers=h)
    assert r.status_code == 422
    assert "my secret note" not in r.text


@pytest.mark.asyncio
async def test_report_rate_limited_5_per_hour(client, db_session):
    _, _, h = await _setup(client, db_session)
    limiter.enabled = True
    limiter.reset()
    try:
        codes = []
        for _ in range(6):
            r = await client.post(_url("TX-NOPE"), json={"reason": "other"}, headers=h)
            codes.append(r.status_code)
    finally:
        limiter.enabled = False
    assert codes[:5] == [404] * 5 and codes[5] == 429


@pytest.mark.asyncio
async def test_report_does_not_change_balances_or_tx_status(client, db_session):
    me, other, h = await _setup(client, db_session)
    db_session.add(Wallet(user_id=me.id, balance=Decimal("5000.00")))
    db_session.commit()

    def snap():
        db_session.expire_all()
        return (
            sorted((w.user_id, w.balance) for w in db_session.query(Wallet).all()),
            sorted((t.reference, t.status) for t in db_session.query(Transaction).all()),
            db_session.query(AnchorBookTransfer).count(),
        )

    before = snap()
    r = await client.post(_url(), json={"reason": "wrong_amount"}, headers=h)
    assert r.status_code == 201
    assert snap() == before


@pytest.mark.asyncio
async def test_report_logs_error_alert_with_ids_only(client, db_session, logs):
    me, other, h = await _setup(client, db_session)
    r = await client.post(_url(), json={"reason": "suspicious", "note": "private words"}, headers=h)
    rid = r.json()["data"]["id"]
    m = re.search(r"ERROR.*transfer_report_opened report_id=(\S+) reason=suspicious", logs.text)
    assert m and m.group(1) == rid
    assert "private words" not in logs.text
    assert "Bola" not in logs.text and "Eze" not in logs.text


@pytest.mark.asyncio
async def test_payee_can_report_money_request_requester_cannot(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    me = db_session.query(User).filter(User.email == "e@e.co").one()
    other = make_user(db_session)
    mk = lambda req, payee: MoneyRequest(  # noqa: E731
        requester_id=req.id,
        payee_id=payee.id,
        amount=Decimal("500.00"),
        status=MoneyRequestStatus.pending,
        expires_at=datetime.now(UTC) + timedelta(days=1),
    )
    asked_of_me, asked_by_me = mk(other, me), mk(me, other)
    db_session.add_all([asked_of_me, asked_by_me])
    db_session.commit()
    ok = await client.post(
        f"/api/v1/transfers/requests/{asked_of_me.id}/report",
        json={"reason": "suspicious"},
        headers=headers,
    )
    assert ok.status_code == 201, ok.text
    row = db_session.query(TransferReport).one()
    assert row.money_request_id == asked_of_me.id and row.transaction_id is None
    bad = await client.post(
        f"/api/v1/transfers/requests/{asked_by_me.id}/report",
        json={"reason": "suspicious"},
        headers=headers,
    )
    assert bad.status_code == 404
    err = bad.json()["error"]
    assert (err["code"], err["message"]) == (
        "REQUEST_NOT_FOUND",
        "We could not find that request.",
    )
    dup = await client.post(
        f"/api/v1/transfers/requests/{asked_of_me.id}/report",
        json={"reason": "other"},
        headers=headers,
    )
    assert dup.status_code == 409


def test_no_dashes_in_new_copy():
    from app.services import transfer_report_service as s

    for text in (
        s.REPORT_ALREADY_OPEN_MESSAGE,
        s.NOTE_TOO_LONG_MESSAGE,
        s.REQUEST_NOT_FOUND_MESSAGE,
    ):
        assert "—" not in text and "–" not in text and " - " not in text


@pytest.mark.asyncio
async def test_huge_note_rejected_without_echo(client, db_session):
    _, _, h = await _setup(client, db_session)
    r = await client.post(_url(), json={"reason": "other", "note": "z" * 100_000}, headers=h)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "NOTE_TOO_LONG"
    assert "zzzzzzzzzz" not in r.text

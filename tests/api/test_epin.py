"""API tests for /bills/epin: catalog, buy, sealed packs, image endpoint, webhook. Money path."""

import base64
import hashlib
import hmac
import json
import os
from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient

from app.api.deps import (
    get_db,
    get_email_provider,
    get_redis,
    get_token_store,
    reset_fake_email,
    reset_fake_paystack,
    reset_fake_push,
    reset_fake_sms,
    reset_fake_vtpass,
)
from app.core.config import settings
from app.core.limiter import limiter
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.email.fake import FakeEmailClient
from app.integrations.sogo.factory import get_fake_sogo, reset_fake_sogo
from app.main import app
from app.services.gift_card_service import sogo_idempotency_key
from app.core.item_keyring import ItemCryptoNotConfigured
from app.db.models.epin_pack import EpinPack
from app.integrations.sogo.errors import SogoPermanentError, SogoTemporaryError
from app.integrations.sogo.fake import TINY_WEBP, TINY_WEBP_DATA_URI
from app.services.token_store import RedisTokenStore

import tests.e2e.test_auth_full_flows as _e2e_mod
from tests.e2e.test_auth_full_flows import _seed_logged_in_user

_test_email_client = FakeEmailClient()
URL = "/api/v1/bills/epin"
_SECRET = "test-sogo-webhook-secret"


@pytest_asyncio.fixture
async def client(db_session):
    def _get_db():
        try:
            yield db_session
        finally:
            pass

    fake_redis = FakeRedis(decode_responses=True)

    async def _get_redis():
        return fake_redis

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_token_store] = lambda: RedisTokenStore(redis=fake_redis)
    app.dependency_overrides[get_email_provider] = lambda: _test_email_client
    app.dependency_overrides[get_redis] = _get_redis
    reset_fake_sms()
    reset_fake_email()
    reset_fake_paystack()
    reset_fake_vtpass()
    reset_fake_push()
    reset_fake_sogo()
    _test_email_client.sent.clear()
    _orig = _e2e_mod._e2e_email_client
    _e2e_mod._e2e_email_client = _test_email_client

    limiter.enabled = False
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        c.fake_redis = fake_redis
        yield c
    limiter.enabled = True
    _e2e_mod._e2e_email_client = _orig
    await fake_redis.aclose()
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _epin_on(monkeypatch):
    monkeypatch.setattr(settings, "BILL_EPIN_ENABLED", True)
    monkeypatch.setattr(settings, "BILL_WAEC_ENABLED", False)
    monkeypatch.setattr(settings, "EPIN_MIN_ACCOUNT_AGE_HOURS", 0)
    monkeypatch.setattr(settings, "SOGO_WEBHOOK_SECRET", _SECRET)
    monkeypatch.setattr("app.workers.tasks.notification_tasks.dispatch_delay", lambda **kw: None)


async def _pin_token(client, headers) -> str:
    r = await client.post("/api/v1/auth/pin/verify", json={"pin": "8527"}, headers=headers)
    return r.json()["data"]["pin_token"]


def _fund(db, *, amount=Decimal("200000.00"), email="e@e.co") -> User:
    user = db.query(User).filter(User.email == email).one()
    wallet = db.query(Wallet).filter(Wallet.user_id == user.id).first()
    if wallet is None:
        wallet = Wallet(user_id=user.id, balance=amount, balance_cap=Decimal("500000.00"))
        db.add(wallet)
    else:
        wallet.balance = amount
        wallet.balance_cap = Decimal("500000.00")
    db.commit()
    return user


def _balance(db) -> Decimal:
    db.expire_all()
    user = db.query(User).filter(User.email == "e@e.co").one()
    return db.query(Wallet).filter(Wallet.user_id == user.id).one().balance


def _body(**over) -> dict:
    return {
        "tab": "airtime",
        "network": "mtn",
        "value": 500,
        "quantity": 2,
        "expected_amount": "10000",
        **over,
    }


def _hdrs(headers, pin, key=None) -> dict:
    return {**headers, "X-Pin-Token": pin, "Idempotency-Key": key or str(uuid4())}


def _txs(db):
    db.expire_all()
    return db.query(Transaction).filter_by(type=TransactionType.epin).all()


def _packs(db):
    db.expire_all()
    return db.query(EpinPack).order_by(EpinPack.idx).all()


async def _ready(client, db, **kw):
    _, headers = await _seed_logged_in_user(client)
    _fund(db, **kw)
    return headers, await _pin_token(client, headers)


def _event(tx, event="transaction.completed", status="completed", eid=None) -> bytes:
    data = {
        "reference": tx.meta["sogo_reference"],
        "idempotency_key": tx.meta["sogo_idempotency_key"],
        "status": status,
    }
    return json.dumps({"id": eid or uuid4().hex, "event": event, "data": data}).encode()


async def _webhook(client, raw: bytes):
    mac = hmac.new(_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    return await client.post(
        "/api/v1/webhooks/sogo", content=raw, headers={"X-Sogo-Signature-256": f"sha256={mac}"}
    )


@pytest.fixture
def item_keys(monkeypatch):
    ring = f"k1:{base64.b64encode(os.urandom(32)).decode()}"
    monkeypatch.setattr(settings, "ITEM_ENCRYPTION_KEYS", ring)
    monkeypatch.setattr(settings, "ITEM_ACTIVE_KEY_ID", "k1")


@pytest.fixture
def no_fetch(monkeypatch):
    refs: list[str] = []
    monkeypatch.setattr("app.workers.tasks.sogo_bill_tasks.fetch_epin_packs.delay", refs.append)
    return refs


# ── catalogue ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_catalog_airtime_tab_from_live_stock(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    r = await client.get(f"{URL}/catalog", headers=headers)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["unavailable"] == []
    (tab,) = data["tabs"]  # waec is off, so no exam tab
    assert tab["id"] == "airtime" and tab["delivery"] == "image" and tab["unit"] == "pack"
    assert (tab["min_qty"], tab["max_qty"], tab["cards_per_pack"]) == (1, 5, 10)
    assert tab["values"] == [100, 200, 500, 1000]
    nets = {n["slug"]: n for n in tab["networks"]}
    assert list(nets) == ["mtn", "glo", "airtel", "9mobile"]
    assert nets["9mobile"]["values"] == [100, 200, 500]  # no 1000 packs in stock


@pytest.mark.asyncio
async def test_catalog_flag_off_has_no_airtime_tab(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "BILL_EPIN_ENABLED", False)
    _, headers = await _seed_logged_in_user(client)
    r = await client.get(f"{URL}/catalog", headers=headers)
    assert r.json()["data"] == {"tabs": [], "unavailable": []}


@pytest.mark.asyncio
async def test_catalog_sogo_down_names_the_tab_unavailable(client, db_session):
    class Down:
        async def epin_stock(self):
            raise SogoTemporaryError(None, 503)

    from app.api.deps import get_epin_service
    from app.services.epin_service import EpinService

    app.dependency_overrides[get_epin_service] = lambda: EpinService(
        db_session, client.fake_redis, Down()
    )
    _, headers = await _seed_logged_in_user(client)
    r = await client.get(f"{URL}/catalog", headers=headers)
    assert r.status_code == 200
    assert r.json()["data"] == {"tabs": [], "unavailable": ["airtime"]}


@pytest.mark.asyncio
async def test_catalog_exam_tab_lists_waec_only(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "BILL_WAEC_ENABLED", True)
    _, headers = await _seed_logged_in_user(client)
    r = await client.get(f"{URL}/catalog", headers=headers)
    tabs = {t["id"]: t for t in r.json()["data"]["tabs"]}
    assert set(tabs) == {"airtime", "exam"}
    exam = tabs["exam"]
    assert exam["delivery"] == "text"
    ids = {i["id"] for i in exam["items"]}
    assert "waec:waecdirect" in ids and not any(i.startswith("jamb") for i in ids)
    item = next(i for i in exam["items"] if i["id"] == "waec:waecdirect")
    assert item["price"] == "900.00" and item["max_qty"] == 5


# ── buy ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_buy_debits_face_value_and_seals_the_packs(client, db_session, item_keys):
    headers, pin = await _ready(client, db_session)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["status"] == "processing" and d["total"] == "10000.00"
    assert d["title"] == "MTN airtime PIN x2" and d["quantity"] == 2
    (tx,) = _txs(db_session)
    assert tx.amount == Decimal("10000") and tx.fee == Decimal("0")
    assert _balance(db_session) == Decimal("190000.00")
    (call,) = get_fake_sogo().epin_buy_calls
    assert call == {
        "network": "mtn",
        "denomination": 500,
        "quantity": 2,
        "idempotency_key": sogo_idempotency_key(tx.reference),
    }
    assert tx.meta["service_id"] == "epin" and tx.meta["pieces_per_pack"] == 10
    assert tx.meta["sogo_idempotency_key"] == sogo_idempotency_key(tx.reference)
    # Sogo returned the cards with the order: sealed, not in meta, not in the response.
    packs = _packs(db_session)
    assert [p.idx for p in packs] == [0, 1]
    assert all(p.ciphertext.startswith(b"v1|k1|") and TINY_WEBP not in p.ciphertext for p in packs)
    blob = json.dumps(tx.meta) + r.text
    assert "base64" not in blob and TINY_WEBP_DATA_URI not in blob and "image_url" not in blob


@pytest.mark.asyncio
async def test_buy_9mobile_maps_to_sogo_t2mobile(client, db_session):
    headers, pin = await _ready(client, db_session)
    r = await client.post(
        URL,
        json=_body(network="9mobile", value=100, quantity=1, expected_amount="1000"),
        headers=_hdrs(headers, pin),
    )
    assert r.status_code == 200, r.text
    assert get_fake_sogo().epin_buy_calls[0]["network"] == "t2mobile"
    assert r.json()["data"]["title"] == "9mobile airtime PIN x1"


@pytest.mark.asyncio
async def test_buy_without_sync_cards_leaves_no_packs(client, db_session):
    get_fake_sogo().epin_with_cards = False
    headers, pin = await _ready(client, db_session)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 200 and _packs(db_session) == []


@pytest.mark.asyncio
async def test_buy_requires_pin_token(client, db_session):
    headers, _ = await _ready(client, db_session)
    r = await client.post(URL, json=_body(), headers={**headers, "Idempotency-Key": str(uuid4())})
    assert r.status_code == 401 and r.json()["error"]["code"] == "PIN_TOKEN_REQUIRED"


@pytest.mark.asyncio
async def test_buy_flag_off_is_unavailable_and_touches_nothing(client, db_session, monkeypatch):
    headers, pin = await _ready(client, db_session)
    monkeypatch.setattr(settings, "BILL_EPIN_ENABLED", False)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 503 and r.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert _txs(db_session) == [] and get_fake_sogo().epin_buy_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "over",
    [
        {"network": "vodafone"},
        {"value": 300},
        {"quantity": 6, "expected_amount": "30000"},
        {"quantity": 0},
    ],
)
async def test_buy_invalid_request_no_tx(client, db_session, over):
    headers, pin = await _ready(client, db_session)
    r = await client.post(URL, json=_body(**over), headers=_hdrs(headers, pin))
    assert r.status_code == 422
    assert _txs(db_session) == [] and get_fake_sogo().epin_buy_calls == []
    assert _balance(db_session) == Decimal("200000.00")


@pytest.mark.asyncio
async def test_buy_invalid_request_code(client, db_session):
    headers, pin = await _ready(client, db_session)
    r = await client.post(URL, json=_body(value=300), headers=_hdrs(headers, pin))
    assert r.json()["error"]["code"] == "INVALID_EPIN_REQUEST"


@pytest.mark.asyncio
async def test_buy_total_changed_no_tx(client, db_session):
    headers, pin = await _ready(client, db_session)
    r = await client.post(URL, json=_body(expected_amount="9000"), headers=_hdrs(headers, pin))
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "PRICE_CHANGED" and err["details"]["current_amount"] == "10000.00"
    assert _txs(db_session) == []


@pytest.mark.asyncio
async def test_buy_out_of_stock_refused_before_any_debit(client, db_session):
    get_fake_sogo().epin_stock_override = {"MTN": {500: 1}}
    headers, pin = await _ready(client, db_session)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))  # wants 2 packs
    assert r.status_code == 409 and r.json()["error"]["code"] == "EPIN_OUT_OF_STOCK"
    assert _txs(db_session) == [] and get_fake_sogo().epin_buy_calls == []
    assert _balance(db_session) == Decimal("200000.00")


@pytest.mark.asyncio
async def test_buy_stock_unavailable_is_503_and_nothing_debited(client, db_session):
    get_fake_sogo().epin_stock_override = None

    async def boom():
        raise SogoTemporaryError(None, 503)

    get_fake_sogo().epin_stock = boom
    headers, pin = await _ready(client, db_session)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 503 and r.json()["error"]["code"] == "EPIN_PROVIDER_UNAVAILABLE"
    assert _txs(db_session) == [] and _balance(db_session) == Decimal("200000.00")


@pytest.mark.asyncio
async def test_buy_insufficient_balance(client, db_session):
    headers, pin = await _ready(client, db_session, amount=Decimal("500.00"))
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 402 and get_fake_sogo().epin_buy_calls == []


@pytest.mark.asyncio
async def test_per_order_limit(client, db_session):
    headers, pin = await _ready(client, db_session)
    r = await client.post(
        URL,
        json=_body(value=1000, quantity=3, expected_amount="30000"),
        headers=_hdrs(headers, pin),
    )
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "EPIN_LIMIT"
    assert err["details"] == {"reason": "per_tx", "limit": "20000"}


@pytest.mark.asyncio
async def test_daily_amount_limit(client, db_session):
    headers, pin = await _ready(client, db_session)
    big = _body(value=1000, quantity=2, expected_amount="20000")
    for _ in range(2):
        assert (await client.post(URL, json=big, headers=_hdrs(headers, pin))).status_code == 200
    r = await client.post(URL, json=big, headers=_hdrs(headers, pin))  # 60,000 > 50,000
    assert r.status_code == 422 and r.json()["error"]["details"]["reason"] == "daily_amount"
    assert len(get_fake_sogo().epin_buy_calls) == 2


@pytest.mark.asyncio
async def test_daily_count_limit(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "EPIN_DAILY_MAX_COUNT", 2)
    headers, pin = await _ready(client, db_session)
    small = _body(value=100, quantity=1, expected_amount="1000")
    for _ in range(2):
        assert (await client.post(URL, json=small, headers=_hdrs(headers, pin))).status_code == 200
    r = await client.post(URL, json=small, headers=_hdrs(headers, pin))
    assert r.status_code == 422 and r.json()["error"]["details"]["reason"] == "daily_count"


@pytest.mark.asyncio
async def test_new_account_blocked_for_24h(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "EPIN_MIN_ACCOUNT_AGE_HOURS", 24)
    headers, pin = await _ready(client, db_session)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 422 and r.json()["error"]["details"]["reason"] == "account_age"


@pytest.mark.asyncio
async def test_failed_orders_free_the_daily_headroom(client, db_session):
    headers, pin = await _ready(client, db_session)
    big = _body(value=1000, quantity=2, expected_amount="20000")
    for _ in range(2):
        await client.post(URL, json=big, headers=_hdrs(headers, pin))
    for tx in _txs(db_session):
        tx.status = TransactionStatus.failed
    db_session.commit()
    r = await client.post(URL, json=big, headers=_hdrs(headers, pin))
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_replay_returns_same_order_and_holds_no_card_data(client, db_session):
    headers, pin = await _ready(client, db_session)
    key = str(uuid4())
    r1 = await client.post(URL, json=_body(), headers=_hdrs(headers, pin, key))
    r2 = await client.post(URL, json=_body(), headers=_hdrs(headers, pin, key))
    assert r1.json()["data"]["reference"] == r2.json()["data"]["reference"]
    assert len(_txs(db_session)) == 1 and len(get_fake_sogo().epin_buy_calls) == 1
    cached = await client.fake_redis.keys("*")
    for k in cached:
        v = await client.fake_redis.get(k)
        assert "base64" not in str(v) and "image_url" not in str(v)
    conflict = await client.post(
        URL, json=_body(quantity=1, expected_amount="5000"), headers=_hdrs(headers, pin, key)
    )
    assert (
        conflict.status_code == 409 and conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    )


@pytest.mark.asyncio
async def test_concurrent_order_lock(client, db_session):
    headers, pin = await _ready(client, db_session)
    user = db_session.query(User).filter(User.email == "e@e.co").one()
    await client.fake_redis.set(f"epin:purchase_lock:{user.id}", "other", ex=60)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 409 and r.json()["error"]["code"] == "EPIN_PURCHASE_IN_PROGRESS"
    assert _txs(db_session) == []


@pytest.mark.asyncio
async def test_sogo_timeout_stays_processing_no_refund(client, db_session):
    get_fake_sogo().epin_buy_raises = SogoTemporaryError(None, 0)
    headers, pin = await _ready(client, db_session)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 200 and r.json()["data"]["status"] == "processing"
    assert _balance(db_session) == Decimal("190000.00")
    assert db_session.query(Transaction).filter_by(type=TransactionType.refund).count() == 0


@pytest.mark.asyncio
async def test_sogo_rejects_permanently_refunds(client, db_session):
    get_fake_sogo().epin_buy_raises = SogoPermanentError("out_of_stock", 422)
    headers, pin = await _ready(client, db_session)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.json()["data"]["status"] == "failed"
    assert _balance(db_session) == Decimal("200000.00")


@pytest.mark.asyncio
async def test_exam_tab_runs_the_existing_waec_purchase(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "BILL_WAEC_ENABLED", True)
    headers, pin = await _ready(client, db_session)
    r = await client.post(
        URL,
        json={
            "tab": "exam",
            "item_id": "waec:waecdirect",
            "quantity": 2,
            "expected_amount": "1800",
        },
        headers=_hdrs(headers, pin),
    )
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert set(d) == {"reference", "status", "total", "title", "quantity"}
    assert d["title"] == "WAEC PIN x2" and d["total"] == "1800.00" and d["quantity"] == 2
    tx = db_session.query(Transaction).filter_by(reference=d["reference"]).one()
    assert tx.type is TransactionType.education
    assert get_fake_sogo().epin_buy_calls == []  # never touched Sogo


@pytest.mark.asyncio
async def test_exam_tab_rejects_jamb_and_unknown_items(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "BILL_WAEC_ENABLED", True)
    headers, pin = await _ready(client, db_session)
    for item in ("jamb:utme-mock", "nope:x"):
        r = await client.post(
            URL,
            json={"tab": "exam", "item_id": item, "quantity": 1, "expected_amount": "900"},
            headers=_hdrs(headers, pin),
        )
        assert r.status_code == 400 and r.json()["error"]["code"] == "UNKNOWN_EDUCATION_PRODUCT"


@pytest.mark.asyncio
async def test_airtime_body_needs_network_and_value(client, db_session):
    headers, pin = await _ready(client, db_session)
    r = await client.post(
        URL,
        json={"tab": "airtime", "quantity": 1, "expected_amount": "1000"},
        headers=_hdrs(headers, pin),
    )
    assert r.status_code == 422


# ── webhook: completion, packs, refunds ────────────────────────────────


@pytest.mark.asyncio
async def test_completed_with_packs_already_sealed_is_delivered(
    client, db_session, no_fetch, monkeypatch
):
    sent = []
    monkeypatch.setattr(
        "app.workers.tasks.notification_tasks.dispatch_delay", lambda **kw: sent.append(kw)
    )
    headers, pin = await _ready(client, db_session)
    await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    (tx,) = _txs(db_session)
    r = await _webhook(client, _event(tx))
    assert r.status_code == 200 and r.json()["data"]["outcome"] == "completed"
    db_session.expire_all()
    tx = _txs(db_session)[0]
    assert tx.status is TransactionStatus.success
    assert tx.meta["packs_status"] == "delivered" and tx.meta["pack_count"] == 2
    assert no_fetch == []
    assert [s["event"].value for s in sent] == ["epin_ready"]
    assert "base64" not in json.dumps(sent, default=str)  # push carries no card data


@pytest.mark.asyncio
async def test_completed_without_cards_queues_the_pack_fetch(client, db_session, no_fetch):
    get_fake_sogo().epin_with_cards = False
    headers, pin = await _ready(client, db_session)
    await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    (tx,) = _txs(db_session)
    await _webhook(client, _event(tx))
    db_session.expire_all()
    tx = _txs(db_session)[0]
    assert tx.status is TransactionStatus.success and tx.meta["packs_status"] == "pending"
    assert no_fetch == [tx.reference]


@pytest.mark.asyncio
async def test_failed_webhook_refunds_once(client, db_session, no_fetch):
    get_fake_sogo().epin_with_cards = False
    headers, pin = await _ready(client, db_session)
    await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    (tx,) = _txs(db_session)
    await _webhook(client, _event(tx, "transaction.failed", "failed"))
    await _webhook(client, _event(tx, "transaction.failed", "failed"))
    db_session.expire_all()
    assert _txs(db_session)[0].status is TransactionStatus.failed
    assert db_session.query(Transaction).filter_by(type=TransactionType.refund).count() == 1
    assert _balance(db_session) == Decimal("200000.00")


@pytest.mark.asyncio
async def test_refund_after_delivery_goes_to_ops_never_reverses(client, db_session, no_fetch):
    headers, pin = await _ready(client, db_session)
    await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    (tx,) = _txs(db_session)
    await _webhook(client, _event(tx))
    await _webhook(client, _event(tx, "transaction.refunded", "refunded"))
    db_session.expire_all()
    tx = _txs(db_session)[0]
    assert tx.status is TransactionStatus.success and tx.meta.get("needs_ops_review") is True
    assert db_session.query(Transaction).filter_by(type=TransactionType.refund).count() == 0


# ── image endpoint ─────────────────────────────────────────────────────


async def _delivered(client, db_session, no_fetch):
    headers, pin = await _ready(client, db_session)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    (tx,) = _txs(db_session)
    await _webhook(client, _event(tx))
    return headers, r.json()["data"]["reference"]


@pytest.mark.asyncio
async def test_image_owner_gets_bytes_with_no_store_headers(
    client, db_session, no_fetch, item_keys
):
    headers, ref = await _delivered(client, db_session, no_fetch)
    r = await client.get(f"{URL}/{ref}/packs/0/image", headers=headers)
    assert r.status_code == 200
    assert r.content == TINY_WEBP
    assert r.headers["content-type"] == "image/webp"
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert (await client.get(f"{URL}/{ref}/packs/1/image", headers=headers)).status_code == 200


@pytest.mark.asyncio
async def test_image_needs_login_but_no_pin(client, db_session, no_fetch):
    _, ref = await _delivered(client, db_session, no_fetch)
    assert (await client.get(f"{URL}/{ref}/packs/0/image")).status_code in (401, 403)


@pytest.mark.asyncio
@pytest.mark.parametrize("index", [2, 99, -1, 99999999999999])
async def test_image_unknown_index_is_404(client, db_session, no_fetch, index):
    headers, ref = await _delivered(client, db_session, no_fetch)
    r = await client.get(f"{URL}/{ref}/packs/{index}/image", headers=headers)
    assert r.status_code == 404 and "image" not in r.headers.get("content-type", "")


@pytest.mark.asyncio
async def test_image_not_available_before_the_order_succeeds(client, db_session):
    headers, pin = await _ready(client, db_session)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    ref = r.json()["data"]["reference"]  # processing; packs already sealed
    assert (await client.get(f"{URL}/{ref}/packs/0/image", headers=headers)).status_code == 404


@pytest.mark.asyncio
async def test_image_other_user_gets_404_not_403(client, db_session, no_fetch):
    _, ref = await _delivered(client, db_session, no_fetch)
    # A second logged-in user, same helper as the first.
    _, headers2 = await _seed_logged_in_user(client, email="two@e.co", phone="+2348000000098")
    r = await client.get(f"{URL}/{ref}/packs/0/image", headers=headers2)
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_image_corrupt_ciphertext_is_404_not_500(client, db_session, no_fetch, item_keys):
    headers, ref = await _delivered(client, db_session, no_fetch)
    p = _packs(db_session)[0]
    p.ciphertext = p.ciphertext[:-3] + b"xxx"
    db_session.commit()
    assert (await client.get(f"{URL}/{ref}/packs/0/image", headers=headers)).status_code == 404


@pytest.mark.asyncio
async def test_transaction_detail_has_status_but_never_the_images(client, db_session, no_fetch):
    headers, ref = await _delivered(client, db_session, no_fetch)
    r = await client.get(f"/api/v1/transactions/{ref}", headers=headers)
    data = r.json()["data"]
    assert data["type"] == "epin" and data["meta"]["packs_status"] == "delivered"
    assert data["meta"]["pack_count"] == 2
    assert "base64" not in r.text and "ciphertext" not in r.text


@pytest.mark.asyncio
async def test_buy_refused_before_debit_when_sealing_is_impossible(client, db_session, monkeypatch):
    headers, pin = await _ready(client, db_session)

    def no_key(*a, **k):
        raise ItemCryptoNotConfigured("no key")

    monkeypatch.setattr("app.services.bill_service.seal_bytes", no_key)
    r = await client.post(URL, json=_body(), headers=_hdrs(headers, pin))
    assert r.status_code == 503 and r.json()["error"]["code"] == "EPIN_PROVIDER_UNAVAILABLE"
    assert _txs(db_session) == [] and get_fake_sogo().epin_buy_calls == []
    assert _balance(db_session) == Decimal("200000.00")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "over",
    [
        {"item_id": "waec:"},
        {"quantity": 10, "expected_amount": "9000"},
        {
            "item_id": "waec-registration:waec-registraion",
            "quantity": 2,
            "expected_amount": "28900",
        },
    ],
)
async def test_exam_tab_bad_shape_is_422_never_500(client, db_session, monkeypatch, over):
    monkeypatch.setattr(settings, "BILL_WAEC_ENABLED", True)
    headers, pin = await _ready(client, db_session)
    body = {
        "tab": "exam",
        "item_id": "waec:waecdirect",
        "quantity": 1,
        "expected_amount": "900",
        **over,
    }
    r = await client.post(URL, json=body, headers=_hdrs(headers, pin))
    assert r.status_code == 422, r.text
    assert _txs(db_session) == [] and db_session.query(Transaction).count() == 0

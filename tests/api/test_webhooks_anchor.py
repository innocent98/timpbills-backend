"""API tests for POST /webhooks/anchor (signed, deduped, scrubbed)."""

import base64
import hashlib
import hmac
import json

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.api.deps import get_db
from app.core.config import settings
from app.core.limiter import limiter
from app.db.models.webhook_event import WebhookEvent
from app.main import app

_SECRET = "test-anchor-webhook-secret"
URL = "/api/v1/webhooks/anchor"

BARE_EVENT = {
    "id": "1737723740269161-anc_et",
    "type": "nip.inbound.completed",
    "attributes": {"createdAt": "2024-10-15T13:47:08.012431205"},
    "relationships": {
        "transfer": {"data": {"id": "17289975071830-anc_inb_trsf", "type": "InboundNIPTransfer"}},
        "account": {"data": {"id": "16534929182300-anc_acc", "type": "DepositAccount"}},
    },
}


@pytest_asyncio.fixture
async def client(db_session, monkeypatch):
    def _get_db():
        try:
            yield db_session
        finally:
            pass

    app.dependency_overrides[get_db] = _get_db
    monkeypatch.setattr(settings, "ANCHOR_WEBHOOK_SECRET", _SECRET)
    # httpx's ASGITransport presents the peer as 127.0.0.1; admit it explicitly.
    monkeypatch.setattr(settings, "ANCHOR_WEBHOOK_ALLOWED_IPS", "18.133.55.102,127.0.0.1")
    limiter.enabled = False
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    limiter.enabled = True
    app.dependency_overrides.clear()


def _sig(body: bytes, secret: str = _SECRET) -> dict:
    hexd = hmac.new(secret.encode(), body, hashlib.sha1).hexdigest()
    return {"x-anchor-signature": base64.b64encode(hexd.encode()).decode()}


def _json(payload: dict) -> bytes:
    return json.dumps(payload).encode()


async def _post(client, body: bytes):
    return await client.post(URL, content=body, headers=_sig(body))


def _rows(db):
    return db.query(WebhookEvent).filter_by(provider="anchor").all()


@pytest.mark.asyncio
async def test_valid_bare_event_stored(client, db_session):
    r = await _post(client, _json(BARE_EVENT))
    assert r.status_code == 200
    assert r.json()["data"]["ok"] is True
    rows = _rows(db_session)
    assert len(rows) == 1
    assert rows[0].provider_event_id == "anchor:1737723740269161-anc_et"
    assert rows[0].event_type == "nip.inbound.completed"
    assert rows[0].raw["relationships"]["account"]["data"]["id"] == "16534929182300-anc_acc"


@pytest.mark.asyncio
async def test_duplicate_delivery_deduped(client, db_session, monkeypatch):
    from app.api.v1.endpoints import webhooks

    monkeypatch.setitem(webhooks.ANCHOR_EVENT_HANDLERS, "nip.inbound.completed", lambda db, p: None)
    body = _json(BARE_EVENT)
    assert (await _post(client, body)).status_code == 200
    r = await _post(client, body)
    assert r.status_code == 200
    assert r.json()["data"]["deduped"] is True
    assert len(_rows(db_session)) == 1


@pytest.mark.asyncio
async def test_bad_signature_401_writes_nothing(client, db_session):
    body = _json(BARE_EVENT)
    r = await client.post(URL, content=body, headers=_sig(body, "wrong-secret"))
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "INVALID_SIGNATURE"
    assert _rows(db_session) == []


@pytest.mark.asyncio
async def test_missing_header_401(client, db_session):
    r = await client.post(URL, content=_json(BARE_EVENT))
    assert r.status_code == 401
    assert _rows(db_session) == []


@pytest.mark.asyncio
async def test_unset_secret_500(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_WEBHOOK_SECRET", None)
    body = _json(BARE_EVENT)
    r = await _post(client, body)
    assert r.status_code == 500
    assert r.json() == {"error": "not_configured"}
    assert _rows(db_session) == []


@pytest.mark.asyncio
async def test_wrapped_payload_parsed(client, db_session):
    body = _json({"data": {"id": "wrapped-1", "type": "payin.received", "attributes": {}}})
    assert (await _post(client, body)).status_code == 200
    (row,) = _rows(db_session)
    assert row.provider_event_id == "anchor:wrapped-1"
    assert row.event_type == "payin.received"


@pytest.mark.asyncio
async def test_non_json_with_valid_signature_400(client, db_session):
    body = b"not json at all"
    r = await _post(client, body)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "MALFORMED_WEBHOOK"
    assert _rows(db_session) == []


@pytest.mark.asyncio
async def test_non_object_json_400(client):
    r = await _post(client, b"[1, 2]")
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "MALFORMED_WEBHOOK"


@pytest.mark.asyncio
async def test_missing_id_400_not_stored(client, db_session):
    r = await _post(client, _json({"type": "nip.inbound.completed"}))
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "MALFORMED_WEBHOOK"
    assert _rows(db_session) == []


@pytest.mark.asyncio
async def test_bvn_nin_keys_scrubbed_but_lookalikes_survive(client, db_session):
    payload = {
        "id": "scrub-1",
        "type": "customer.created",
        "attributes": {
            "bvn": "00000000000",
            "BVNNumber": "00000000000",
            "customerNin": "00000000000",
            "nin": "00000000000",
            "running": "yes",
            "terminal": "yes",
            "beginning": "yes",
            "nested": [{"bvn_number": "1", "inner": {"userBvn": "2", "running": "ok"}}],
        },
    }
    assert (await _post(client, _json(payload))).status_code == 200
    (row,) = _rows(db_session)
    attrs = row.raw["attributes"]
    assert set(attrs) == {"running", "terminal", "beginning", "nested"}
    assert attrs["nested"] == [{"inner": {"running": "ok"}}]


@pytest.mark.asyncio
async def test_signature_over_raw_bytes_with_odd_whitespace(client, db_session):
    body = b'{ "id" :  "ws-1",\n\n "type":"nip.inbound.received"  }\n'
    r = await _post(client, body)
    assert r.status_code == 200
    assert len(_rows(db_session)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key,survives",
    [
        ("ninNumber", False),
        ("ninnumber", False),
        ("nin2", False),
        ("ninNo", False),
        ("nin_id", False),
        ("NIN", False),
        ("bvnnumber", False),
        ("ninety", True),
        ("ninja", True),
        ("running", True),
        ("terminal", True),
    ],
)
async def test_identity_key_matrix(client, db_session, key, survives):
    payload = {"id": f"k-{key}", "type": "x", "attributes": {key: "v", "list": [{key: "v"}]}}
    assert (await _post(client, _json(payload))).status_code == 200
    (row,) = _rows(db_session)
    attrs = row.raw["attributes"]
    assert (key in attrs) is survives
    assert (key in attrs["list"][0]) is survives


# Nesting depth for the hostile-body tests. Python's default recursion limit is ~1000,
# so 5000 levels still takes the RecursionError path in json.loads. 100000 levels
# added nothing but a ~600 KB body, and on CI (3.11 under coverage) it killed the
# whole pytest process with no output, failing unrelated PRs.
_DEEP = 5000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        b'{"id": NaN, "type": "x"}',
        b'{"id": "a", "v": Infinity}',
        b'{"id": "a", "v": -Infinity}',
        b"[" * _DEEP + b"]" * _DEEP,
        b'{"id": true, "type": "x"}',
        b'{"id": {"a": 1}, "type": "x"}',
        b'{"id": [1], "type": "x"}',
        b'{"id": "   ", "type": "x"}',
        b'{"id": 0, "type": "x"}',
    ],
)
async def test_hostile_inputs_400(client, db_session, body):
    r = await _post(client, body)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "MALFORMED_WEBHOOK"
    assert _rows(db_session) == []


@pytest.mark.asyncio
async def test_deeply_nested_object_400(client, db_session):
    body = b'{"id": "d", "x": ' + b'{"a": ' * _DEEP + b"1" + b"}" * _DEEP + b"}"
    r = await _post(client, body)
    assert r.status_code == 400
    assert _rows(db_session) == []


@pytest.mark.asyncio
async def test_non_str_type_does_not_crash(client, db_session):
    r = await _post(client, _json({"id": "t-1", "type": {"a": 1}}))
    assert r.status_code == 200
    (row,) = _rows(db_session)
    assert row.event_type == ""


@pytest.mark.asyncio
async def test_int_id_accepted(client, db_session):
    assert (await _post(client, _json({"id": 12345, "type": "x"}))).status_code == 200
    assert _rows(db_session)[0].provider_event_id == "anchor:12345"


@pytest.mark.asyncio
async def test_unhandled_type_stays_unprocessed(client, db_session):
    assert (await _post(client, _json(BARE_EVENT))).status_code == 200
    assert _rows(db_session)[0].processed is False


@pytest.mark.asyncio
async def test_handler_success_marks_processed(client, db_session, monkeypatch):
    from app.api.v1.endpoints import webhooks

    calls = []
    monkeypatch.setitem(
        webhooks.ANCHOR_EVENT_HANDLERS, "nip.inbound.completed", lambda db, p: calls.append(p)
    )
    assert (await _post(client, _json(BARE_EVENT))).status_code == 200
    assert len(calls) == 1
    assert _rows(db_session)[0].processed is True


@pytest.mark.asyncio
async def test_handler_failure_still_200_unprocessed(client, db_session, monkeypatch):
    from app.api.v1.endpoints import webhooks

    def boom(db, p):
        raise RuntimeError("handler exploded")

    monkeypatch.setitem(webhooks.ANCHOR_EVENT_HANDLERS, "nip.inbound.completed", boom)
    r = await _post(client, _json(BARE_EVENT))
    assert r.status_code == 200
    (row,) = _rows(db_session)
    assert row.processed is False

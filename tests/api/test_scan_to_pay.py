"""Scan to pay: my code, request code, resolve, and paying the resolved ref
through the unchanged POST /transfers/p2p."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from redis.exceptions import RedisError

from app.core.config import settings
from app.db.models._enums import TransactionType, UserAccessState, WalletProvider
from app.db.models.transaction import Transaction
from app.integrations.anchor.factory import get_fake_anchor
from app.services import scan_code as sc
from app.services.p2p_recipient_service import P2PRecipientService
import tests.api.test_p2p_send as send_mod
from tests.api.test_p2p_send import RCPT_DEP, _body, _err, _hdrs, _recipient, _setup
from tests.services.test_p2p_recipient_service import make_user

MY_CODE = "/api/v1/transfers/scan/my-code"
REQUEST_CODE = "/api/v1/transfers/scan/request-code"
RESOLVE = "/api/v1/transfers/scan/resolve"
LOOKUP = "/api/v1/transfers/p2p/lookup"
SEND_URL = send_mod.URL
client = send_mod.client  # the send tests' client fixture (fake Anchor, fake Redis)


@pytest.fixture(autouse=True)
def _site(monkeypatch):
    monkeypatch.setattr(settings, "MARKETING_BASE_URL", "https://timpbills.com")


async def _misses(client, user) -> int:
    return await client.fake_redis.zcard(P2PRecipientService._key("miss", user.id))


async def _resolve(client, headers, code):
    return await client.post(RESOLVE, json={"code": code}, headers=headers)


# ── my code ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_my_code_is_static_stable_and_private(client, db_session):
    sender, _, headers, _ = await _setup(client, db_session)
    r1 = await client.get(MY_CODE, headers=headers)
    r2 = await client.get(MY_CODE, headers=headers)
    assert r1.status_code == 200, r1.text
    data = r1.json()["data"]
    assert set(data) == {"kind", "code", "qr_text", "name", "amount", "expires_at"}
    assert data["kind"] == "static"
    assert data["amount"] is None and data["expires_at"] is None
    assert data["qr_text"] == "https://timpbills.com/pay/" + data["code"]
    assert r2.json()["data"]["code"] == data["code"]
    for secret in (sender.phone, str(sender.id), sender.id.hex, sender.email):
        assert secret not in r1.text


@pytest.mark.asyncio
async def test_my_code_needs_an_account_that_can_receive(client, db_session):
    _, _, headers, _ = await _setup(client, db_session, anchor=False)
    r = await client.get(MY_CODE, headers=headers)
    # Same gate as lookup and send: a Paystack wallet after the public switch.
    assert r.status_code == 403
    assert _err(r)["code"] == "BVN_REQUIRED"


# ── request code ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_request_code_carries_amount_and_15_minute_expiry(client, db_session):
    _, _, headers, _ = await _setup(client, db_session)
    before = datetime.now(UTC)
    r = await client.post(REQUEST_CODE, json={"amount": "5000.50"}, headers=headers)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["kind"] == "request"
    assert data["amount"] == "5000.50"
    exp = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00"))
    assert timedelta(minutes=14) < exp - before <= timedelta(minutes=15, seconds=1)
    assert len(data["code"]) == 68


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("amount", "status", "code"),
    [
        ("49.99", 422, "AMOUNT_TOO_LOW"),
        ("5000000.01", 422, "AMOUNT_TOO_HIGH"),
        ("0", 422, "VALIDATION_ERROR"),
        (1000.5, 422, "VALIDATION_ERROR"),
    ],
)
async def test_request_code_amount_bounds(client, db_session, amount, status, code):
    _, _, headers, _ = await _setup(client, db_session)
    r = await client.post(REQUEST_CODE, json={"amount": amount}, headers=headers)
    assert r.status_code == status, r.text
    assert _err(r)["code"] == code


@pytest.mark.asyncio
async def test_request_code_at_the_cap_is_fine(client, db_session):
    _, _, headers, _ = await _setup(client, db_session)
    r = await client.post(REQUEST_CODE, json={"amount": "5000000"}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["amount"] == "5000000.00"


# ── resolve, then pay through the unchanged send ──────────────────────────


@pytest.mark.asyncio
async def test_resolve_static_code_then_send_pays_the_payee(client, db_session):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    r = await _resolve(client, headers, sc.qr_text(sc.seal_static(rcpt.id)))
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert set(data) == {"recipient_ref", "name", "kind", "amount", "code_expires_at", "expires_in"}
    assert data["name"] == "Ada Chinwe Obi"
    assert data["kind"] == "static"
    assert data["amount"] is None and data["code_expires_at"] is None
    assert data["expires_in"] == 600
    for secret in (
        rcpt.phone,
        rcpt.anchor_account.account_number,
        str(rcpt.id),
        rcpt.id.hex,
        rcpt.email,
    ):
        assert secret not in r.text

    s = await client.post(
        SEND_URL, json=_body(data["recipient_ref"], "1500.00"), headers=_hdrs(headers, pin)
    )
    assert s.status_code == 200, s.text
    assert s.json()["data"]["status"] == "success"
    assert s.json()["data"]["recipient_name"] == "Ada Chinwe Obi"
    assert get_fake_anchor()._balances[RCPT_DEP] == 150_000
    assert db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).count() == 1


@pytest.mark.asyncio
async def test_resolve_request_code_returns_amount_and_expiry(client, db_session):
    _, rcpt, headers, _ = await _setup(client, db_session)
    exp = datetime.now(UTC).replace(microsecond=0) + timedelta(minutes=15)
    r = await _resolve(client, headers, sc.seal_request(rcpt.id, Decimal("2500"), exp))
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["kind"] == "request"
    assert data["amount"] == "2500.00"
    assert datetime.fromisoformat(data["code_expires_at"].replace("Z", "+00:00")) == exp


@pytest.mark.asyncio
async def test_resolve_ref_is_bound_to_the_payer(client, db_session):
    sender, rcpt, headers, _ = await _setup(client, db_session)
    data = (await _resolve(client, headers, sc.seal_static(rcpt.id))).json()["data"]
    svc = P2PRecipientService(db_session, client.fake_redis)
    assert svc.read_ref(data["recipient_ref"], sender.id) == rcpt.id


@pytest.mark.asyncio
async def test_resolve_own_code_is_cannot_send_to_self(client, db_session):
    sender, _, headers, _ = await _setup(client, db_session)
    own = (await client.get(MY_CODE, headers=headers)).json()["data"]["qr_text"]
    r = await _resolve(client, headers, own)
    assert r.status_code == 422
    assert _err(r)["code"] == "CANNOT_SEND_TO_SELF"
    assert await _misses(client, sender) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["hello", "https://example.com/pay/abc", "x" * 40])
async def test_resolve_invalid_code_400_not_a_miss(client, db_session, bad):
    sender, _, headers, _ = await _setup(client, db_session)
    r = await _resolve(client, headers, bad)
    assert r.status_code == 400
    assert _err(r)["code"] == "SCAN_CODE_INVALID"
    assert _err(r)["message"] == "This is not a Timpbills pay code."
    assert await _misses(client, sender) == 0


@pytest.mark.asyncio
async def test_resolve_tampered_code_is_invalid(client, db_session):
    _, rcpt, headers, _ = await _setup(client, db_session)
    code = sc.seal_static(rcpt.id)
    swapped = code[:20] + ("A" if code[20] != "A" else "B") + code[21:]
    r = await _resolve(client, headers, swapped)
    assert r.status_code == 400
    assert _err(r)["code"] == "SCAN_CODE_INVALID"


@pytest.mark.asyncio
async def test_resolve_expired_request_code(client, db_session):
    _, rcpt, headers, _ = await _setup(client, db_session)
    past = datetime.now(UTC) - timedelta(seconds=1)
    r = await _resolve(client, headers, sc.seal_request(rcpt.id, Decimal("100"), past))
    assert r.status_code == 400
    assert _err(r)["code"] == "SCAN_CODE_EXPIRED"
    assert _err(r)["message"] == "This code has expired. Ask for a new one."


@pytest.mark.asyncio
async def test_unreachable_payees_get_the_lookup_404_but_are_not_misses(client, db_session):
    sender, _, headers, _ = await _setup(client, db_session)
    targets = [
        make_user(db_session, access_state=UserAccessState.suspended),
        make_user(db_session, access_state=UserAccessState.closed),
        make_user(db_session, deleted_at=datetime.now(UTC)),
        make_user(db_session, is_active=False),
        make_user(db_session, provider=WalletProvider.paystack),
    ]
    lookup_404 = await client.post(
        LOOKUP, json={"type": "phone", "value": "+2348099999999"}, headers=headers
    )
    assert lookup_404.status_code == 404
    for t in targets:
        r = await _resolve(client, headers, sc.seal_static(t.id))
        assert r.status_code == 404, r.text
        assert r.json()["error"] == lookup_404.json()["error"]
    # only the phone lookup above was a miss
    assert await _misses(client, sender) == 1


@pytest.mark.asyncio
async def test_restricted_payee_still_resolves(client, db_session):
    _, _, headers, _ = await _setup(client, db_session)
    payee = _recipient(db_session, dep="dep-scan-restricted")
    payee.access_state = UserAccessState.restricted
    db_session.commit()
    r = await _resolve(client, headers, sc.seal_static(payee.id))
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_resolve_shares_the_lookup_lock(client, db_session):
    sender, rcpt, headers, _ = await _setup(client, db_session)
    await client.fake_redis.set(P2PRecipientService._key("lock", sender.id), "1")
    r = await _resolve(client, headers, sc.seal_static(rcpt.id))
    assert r.status_code == 429
    assert _err(r)["code"] == "LOOKUP_LIMIT"


@pytest.mark.asyncio
async def test_resolve_fails_closed_when_redis_is_down(client, db_session, monkeypatch):
    _, rcpt, headers, _ = await _setup(client, db_session)

    async def boom(*a, **k):
        raise RedisError("down")

    monkeypatch.setattr(P2PRecipientService, "check_throttles", boom)
    r = await _resolve(client, headers, sc.seal_static(rcpt.id))
    assert r.status_code == 503
    assert _err(r)["code"] == "PAYMENTS_UNAVAILABLE"


@pytest.mark.asyncio
async def test_resolve_needs_the_payer_ready(client, db_session):
    _, _, headers, _ = await _setup(client, db_session, anchor=False)
    payee = _recipient(db_session, dep="dep-scan-other")
    r = await _resolve(client, headers, sc.seal_static(payee.id))
    # Same gate as lookup and send: a Paystack wallet after the public switch.
    assert r.status_code == 403
    assert _err(r)["code"] == "BVN_REQUIRED"

"""Timpbills QR (scan to pay): personal and business codes, reset, request QRs
(paid once, exact amount), resolve, and paying through POST /transfers/p2p."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from redis.exceptions import RedisError

import tests.api.test_p2p_send as send_mod
from app.core.config import settings
from app.db.models._enums import TransactionType, UserAccessState, WalletProvider
from app.db.models.app_setting import AppSetting
from app.db.models.qr_pay import QrBusinessNameEvent, QrPaymentRequest, QrProfile
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel, User
from app.integrations.anchor.factory import get_fake_anchor
from app.services import scan_code as sc
from app.services.p2p_recipient_service import P2PRecipientService
from app.services.anchor_money_errors import PurchaseInFlight
from app.services.qr_errors import QrRequestPaid
from app.services.scan_to_pay_service import STALE_CLAIM_SECONDS, QrRequestLedger, ScanToPayService
from tests.api.test_p2p_send import RCPT_DEP, _err, _hdrs, _recipient, _setup
from tests.services.test_p2p_recipient_service import make_user

client = send_mod.client  # the send tests' client fixture (fake Anchor, fake Redis)
SEND = send_mod.URL
BASE = "/api/v1/transfers/scan"
LOOKUP = "/api/v1/transfers/p2p/lookup"


@pytest.fixture(autouse=True)
def _site(monkeypatch):
    monkeypatch.setattr(settings, "MARKETING_BASE_URL", "https://timpbills.com")


def _svc(db, client) -> ScanToPayService:
    return ScanToPayService(db, P2PRecipientService(db, client.fake_redis))


def _business_on(db):
    db.add(AppSetting(key="qr_business_enabled", value="true"))
    db.commit()


def _row(db, req: dict) -> QrPaymentRequest:
    row = db.get(QrPaymentRequest, UUID(req["id"]))
    db.refresh(row)
    return row


def _me(db) -> User:
    return db.query(User).filter(User.email == "e@e.co").one()


async def _misses(client, user) -> int:
    return await client.fake_redis.zcard(P2PRecipientService._key("miss", user.id))


async def _resolve(client, headers, code):
    return await client.post(f"{BASE}/resolve", json={"code": code}, headers=headers)


async def _pay(client, headers, pin, ref, amount):
    return await client.post(
        SEND, json={"recipient_ref": ref, "amount": amount}, headers=_hdrs(headers, pin)
    )


def _sent(db) -> list[Transaction]:
    return db.query(Transaction).filter_by(type=TransactionType.p2p_sent).all()


# ── personal code and reset ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_my_code_is_stable_and_private(client, db_session):
    me, _, headers, _ = await _setup(client, db_session)
    r1 = await client.get(f"{BASE}/my-code", headers=headers)
    r2 = await client.get(f"{BASE}/my-code", headers=headers)
    assert r1.status_code == 200, r1.text
    data = r1.json()["data"]
    assert set(data) == {"kind", "code", "qr_text", "name", "business_name"}
    assert data["kind"] == "personal" and data["business_name"] is None
    assert len(data["code"]) == 48
    assert data["qr_text"] == "https://timpbills.com/pay/" + data["code"]
    assert r2.json()["data"]["code"] == data["code"]
    for secret in (me.phone, str(me.id), me.id.hex, me.email):
        assert secret not in r1.text


@pytest.mark.asyncio
async def test_reset_kills_the_old_code(client, db_session):
    _, payee, headers, _ = await _setup(client, db_session)
    old = (await client.get(f"{BASE}/my-code", headers=headers)).json()["data"]["code"]
    r = await client.post(f"{BASE}/my-code/reset", headers=headers)
    assert r.status_code == 200, r.text
    new = r.json()["data"]["code"]
    assert new != old
    assert (await client.get(f"{BASE}/my-code", headers=headers)).json()["data"]["code"] == new
    # the payee resets; the payer scans the payee's old code
    svc = _svc(db_session, client)
    payee_old = svc.my_code(payee)["code"]
    await svc.reset_my_code(payee)
    r = await _resolve(client, headers, payee_old)
    assert r.status_code == 400
    assert _err(r)["code"] == "QR_CODE_INACTIVE"
    assert _err(r)["message"] == "This code is no longer active."
    assert (await _resolve(client, headers, svc.my_code(payee)["code"])).status_code == 200


@pytest.mark.asyncio
async def test_reset_is_capped_at_five_a_day(client, db_session):
    _, _, headers, _ = await _setup(client, db_session)
    for _ in range(5):
        assert (await client.post(f"{BASE}/my-code/reset", headers=headers)).status_code == 200
    r = await client.post(f"{BASE}/my-code/reset", headers=headers)
    assert r.status_code == 429
    assert _err(r)["code"] == "QR_RESET_LIMIT"


@pytest.mark.asyncio
async def test_codes_need_an_account_that_can_receive(client, db_session):
    _, _, headers, _ = await _setup(client, db_session, anchor=False)
    for method, path, body in (
        ("GET", "/my-code", None),
        ("POST", "/request-code", {"amount": "500"}),
    ):
        r = await client.request(method, BASE + path, json=body, headers=headers)
        # same gate as lookup and send: a Paystack wallet after the public switch
        assert r.status_code == 403, r.text
        assert _err(r)["code"] == "BVN_REQUIRED"


@pytest.mark.asyncio
async def test_no_key_outside_dev_fails_closed(client, db_session, monkeypatch):
    _, _, headers, _ = await _setup(client, db_session)
    monkeypatch.setattr(settings, "QR_SIGNING_KEY", None)
    monkeypatch.setattr(settings, "ENVIRONMENT", "staging")
    r = await client.get(f"{BASE}/my-code", headers=headers)
    assert r.status_code == 503
    assert _err(r)["code"] == "QR_UNAVAILABLE"


# ── paying a personal code ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_resolve_personal_code_then_pay_tags_the_transfer(client, db_session):
    _, payee, headers, pin = await _setup(client, db_session)
    code = _svc(db_session, client).my_code(payee)["qr_text"]
    r = await _resolve(client, headers, code)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert set(data) == {
        "recipient_ref",
        "name",
        "business_name",
        "kind",
        "amount",
        "code_expires_at",
        "request_id",
        "expires_in",
    }
    assert data["name"] == "Ada Chinwe Obi" and data["kind"] == "personal"
    assert data["business_name"] is None and data["amount"] is None
    for secret in (payee.phone, payee.anchor_account.account_number, str(payee.id), payee.id.hex):
        assert secret not in r.text
    s = await _pay(client, headers, pin, data["recipient_ref"], "1500.00")
    assert s.status_code == 200, s.text
    assert get_fake_anchor()._balances[RCPT_DEP] == 150_000
    (tx,) = _sent(db_session)
    db_session.refresh(tx)
    assert tx.meta["source"] == "qr"
    assert "qr_request_id" not in tx.meta


@pytest.mark.asyncio
async def test_plain_lookup_send_has_no_source(client, db_session):
    _, payee, headers, pin = await _setup(client, db_session)
    ref = P2PRecipientService(db_session, client.fake_redis).issue_ref(_me(db_session).id, payee.id)
    assert (await _pay(client, headers, pin, ref, "100.00")).status_code == 200
    (tx,) = _sent(db_session)
    db_session.refresh(tx)
    assert "source" not in (tx.meta or {})


def test_issue_ref_cannot_override_core_claims(db_session):
    from app.core.security import decode_token

    svc = P2PRecipientService(db_session, None)
    a, b = make_user(db_session), make_user(db_session)
    ref = svc.issue_ref(a.id, b.id, extra={"scope": "x", "sub": "y", "src": "qr", "zzz": 1})
    claims = decode_token(ref)
    assert claims["scope"] == "p2p-recipient" and claims["sub"] == str(a.id)
    assert claims["src"] == "qr" and "zzz" not in claims
    assert svc.read_ref_claims(ref, a.id) == (b.id, {"src": "qr"})


# ── request QRs ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_get_and_cancel_a_request(client, db_session):
    _, _, headers, _ = await _setup(client, db_session)
    before = datetime.now(UTC)
    r = await client.post(f"{BASE}/request-code", json={"amount": "5000"}, headers=headers)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["kind"] == "request" and data["status"] == "pending"
    assert data["amount"] == "5000.00" and len(data["code"]) == 46
    exp = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00"))
    assert timedelta(minutes=14) < exp - before <= timedelta(minutes=15, seconds=1)
    assert data["paid_at"] is None and data["payer_name"] is None
    g = await client.get(f"{BASE}/requests/{data['id']}", headers=headers)
    assert g.json()["data"] == data
    c = await client.post(f"{BASE}/requests/{data['id']}/cancel", headers=headers)
    assert c.status_code == 200 and c.json()["data"]["status"] == "cancelled"
    again = await client.post(f"{BASE}/requests/{data['id']}/cancel", headers=headers)
    assert again.status_code == 200 and again.json()["data"]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_someone_elses_request_is_not_found(client, db_session):
    _, payee, headers, _ = await _setup(client, db_session)
    other = _svc(db_session, client).create_request(payee, Decimal("500"))
    for r in (
        await client.get(f"{BASE}/requests/{other['id']}", headers=headers),
        await client.post(f"{BASE}/requests/{other['id']}/cancel", headers=headers),
        await client.get(f"{BASE}/requests/not-a-uuid", headers=headers),
    ):
        assert r.status_code == 404
        assert _err(r)["code"] == "QR_REQUEST_NOT_FOUND"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("amount", "code"),
    [
        ("49.99", "AMOUNT_TOO_LOW"),
        ("5000000.01", "AMOUNT_TOO_HIGH"),
        ("0", "VALIDATION_ERROR"),
        (1000.5, "VALIDATION_ERROR"),
    ],
)
async def test_request_amount_bounds(client, db_session, amount, code):
    _, _, headers, _ = await _setup(client, db_session)
    r = await client.post(f"{BASE}/request-code", json={"amount": amount}, headers=headers)
    assert r.status_code == 422, r.text
    assert _err(r)["code"] == code


@pytest.mark.asyncio
async def test_open_requests_are_capped(client, db_session):
    _, _, headers, _ = await _setup(client, db_session)
    for _ in range(10):
        r = await client.post(f"{BASE}/request-code", json={"amount": "100"}, headers=headers)
        assert r.status_code == 200
    r = await client.post(f"{BASE}/request-code", json={"amount": "100"}, headers=headers)
    assert r.status_code == 429
    assert _err(r)["code"] == "QR_REQUEST_LIMIT"


@pytest.mark.asyncio
async def test_request_is_paid_once_for_its_exact_amount(client, db_session):
    _, payee, headers, pin = await _setup(client, db_session)
    svc = _svc(db_session, client)
    req = svc.create_request(payee, Decimal("2500"))
    r = await _resolve(client, headers, req["qr_text"])
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["kind"] == "request" and data["amount"] == "2500.00"
    assert data["request_id"] == req["id"]
    assert data["code_expires_at"] == req["expires_at"]

    short = await _pay(client, headers, pin, data["recipient_ref"], "2000.00")
    assert short.status_code == 422
    assert _err(short)["code"] == "QR_AMOUNT_MISMATCH"
    assert _err(short)["message"] == "Pay the exact amount on the request."
    assert _sent(db_session) == []
    assert _row(db_session, req).status == "pending"

    ok = await _pay(client, headers, pin, data["recipient_ref"], "2500.00")
    assert ok.status_code == 200, ok.text
    (tx,) = _sent(db_session)
    db_session.refresh(tx)
    assert tx.meta["source"] == "qr_request"
    assert tx.meta["qr_request_id"] == req["id"]

    after = svc.get_request(payee, req["id"])
    assert after["status"] == "paid"
    assert after["payer_name"] and after["paid_at"]
    assert _row(db_session, req).transaction_id == tx.id

    again = await _pay(client, headers, pin, data["recipient_ref"], "2500.00")
    assert again.status_code == 409
    assert _err(again)["code"] == "QR_REQUEST_PAID"
    assert _err(again)["message"] == "This request has already been paid."
    re = await _resolve(client, headers, req["code"])
    assert re.status_code == 409 and _err(re)["code"] == "QR_REQUEST_PAID"
    assert len(_sent(db_session)) == 1
    assert get_fake_anchor()._balances[RCPT_DEP] == 250_000


@pytest.mark.asyncio
async def test_a_refused_send_frees_the_request(client, db_session):
    _, payee, headers, pin = await _setup(client, db_session)
    req = _svc(db_session, client).create_request(payee, Decimal("150000"))
    ref = (await _resolve(client, headers, req["code"])).json()["data"]["recipient_ref"]
    r = await _pay(client, headers, pin, ref, "150000.00")
    assert r.status_code == 422, r.text  # tier 2: above the per transfer limit
    assert _err(r)["code"] == "TRANSFER_LIMIT_EXCEEDED"
    row = _row(db_session, req)
    assert row.status == "pending" and row.payer_id is None


@pytest.mark.asyncio
async def test_a_held_payment_frees_the_request_and_moves_nothing(client, db_session, monkeypatch):
    """AML 6b meets scan to pay: a payment the transaction gate holds (423)
    is refused before anything is written, so the request goes back to
    pending and can be paid once the hold is released."""
    from app.core.security import hash_password
    from app.db.models.admin_user import AdminRole, AdminUser
    from app.services import transaction_gate as gate_mod
    from app.services.payment_hold_service import PaymentHoldService

    monkeypatch.setattr(gate_mod, "_alert", lambda *a, **k: None)
    monkeypatch.setattr(gate_mod, "_notify_user", lambda *a, **k: None)
    me, payee, headers, pin = await _setup(client, db_session)
    comp = AdminUser(
        email="comp@example.com",
        password_hash=hash_password("pw"),
        full_name="Comp",
        role=AdminRole.compliance,
    )
    db_session.add(comp)
    db_session.commit()
    PaymentHoldService.place_review(
        db_session,
        actor=comp,
        user_id=me.id,
        min_amount=None,
        reason_code="fraud_suspected",
        note=None,
    )
    db_session.commit()
    req = _svc(db_session, client).create_request(payee, Decimal("2500"))
    ref = (await _resolve(client, headers, req["code"])).json()["data"]["recipient_ref"]
    held = await _pay(client, headers, pin, ref, "2500.00")
    assert held.status_code == 423, held.text
    assert _err(held)["code"] == "TRANSFER_UNDER_REVIEW"
    assert _sent(db_session) == []
    row = _row(db_session, req)
    assert row.status == "pending" and row.payer_id is None

    PaymentHoldService.release(
        db_session, actor=comp, ref=_err(held)["details"]["reference"], reason="customer confirmed"
    )
    db_session.commit()
    ok = await _pay(client, headers, pin, ref, "2500.00")
    assert ok.status_code == 200, ok.text
    assert _row(db_session, req).status == "paid"


@pytest.mark.asyncio
async def test_expired_and_cancelled_requests(client, db_session):
    _, payee, headers, pin = await _setup(client, db_session)
    svc = _svc(db_session, client)
    req = svc.create_request(payee, Decimal("300"))
    ref = (await _resolve(client, headers, req["code"])).json()["data"]["recipient_ref"]
    row = _row(db_session, req)
    row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    db_session.commit()
    r = await _resolve(client, headers, req["code"])
    assert r.status_code == 400 and _err(r)["code"] == "SCAN_CODE_EXPIRED"
    p = await _pay(client, headers, pin, ref, "300.00")
    assert p.status_code == 400 and _err(p)["code"] == "SCAN_CODE_EXPIRED"
    assert svc.get_request(payee, req["id"])["status"] == "expired"

    req2 = svc.create_request(payee, Decimal("300"))
    ref2 = (await _resolve(client, headers, req2["code"])).json()["data"]["recipient_ref"]
    svc.cancel_request(payee, req2["id"])
    r = await _resolve(client, headers, req2["code"])
    assert r.status_code == 409 and _err(r)["code"] == "QR_REQUEST_CANCELLED"
    p = await _pay(client, headers, pin, ref2, "300.00")
    assert p.status_code == 409 and _err(p)["code"] == "QR_REQUEST_CANCELLED"
    assert _sent(db_session) == []


@pytest.mark.asyncio
async def test_cancel_after_paid_is_refused(client, db_session):
    _, _, headers, _ = await _setup(client, db_session)
    created = await client.post(f"{BASE}/request-code", json={"amount": "100"}, headers=headers)
    req = created.json()["data"]
    row = _row(db_session, req)
    row.status = "paid"
    db_session.commit()
    r = await client.post(f"{BASE}/requests/{req['id']}/cancel", headers=headers)
    assert r.status_code == 409 and _err(r)["code"] == "QR_REQUEST_NOT_OPEN"


# ── claim ledger ───────────────────────────────────────────────────────────


def _later(seconds: int):
    return lambda: datetime.now(UTC) + timedelta(seconds=seconds)


@pytest.mark.asyncio
async def test_a_held_request_refuses_other_payers(client, db_session):
    me, payee, _, _ = await _setup(client, db_session)
    other = make_user(db_session)
    req = _svc(db_session, client).create_request(payee, Decimal("400"))
    ledger = QrRequestLedger(db_session)
    rid = UUID(req["id"])
    held = ledger.claim(rid, payer_id=me.id, recipient_id=payee.id, amount=Decimal("400"))
    assert held.status == "paying" and held.payer_id == me.id
    with pytest.raises(QrRequestPaid):
        ledger.claim(rid, payer_id=other.id, recipient_id=payee.id, amount=Decimal("400"))
    with pytest.raises(PurchaseInFlight):
        ledger.claim(rid, payer_id=me.id, recipient_id=payee.id, amount=Decimal("400"))
    ledger.release(rid, other.id)  # not the holder: no effect
    assert _row(db_session, req).payer_id == me.id
    ledger.release(rid, me.id)
    freed = ledger.claim(rid, payer_id=other.id, recipient_id=payee.id, amount=Decimal("400"))
    assert freed.payer_id == other.id


@pytest.mark.asyncio
async def test_a_stale_claim_with_no_send_is_released(client, db_session):
    me, payee, _, _ = await _setup(client, db_session)
    req = _svc(db_session, client).create_request(payee, Decimal("400"))
    rid = UUID(req["id"])
    QrRequestLedger(db_session).claim(
        rid, payer_id=me.id, recipient_id=payee.id, amount=Decimal("400")
    )
    fresh = QrRequestLedger(db_session, now=_later(STALE_CLAIM_SECONDS - 10))
    row = fresh.get(rid)
    fresh.settle(row)
    assert row.status == "paying"
    stale = QrRequestLedger(db_session, now=_later(STALE_CLAIM_SECONDS + 1))
    row = stale.get(rid)
    stale.settle(row)
    assert row.status == "pending" and row.payer_id is None and row.paying_since is None


@pytest.mark.asyncio
async def test_a_lost_link_still_marks_the_request_paid(client, db_session):
    """Money moved but ``record`` never ran: settle finds the send, so the
    stale rule cannot free the request to be paid twice."""
    _, payee, headers, pin = await _setup(client, db_session)
    req = _svc(db_session, client).create_request(payee, Decimal("700"))
    ref = (await _resolve(client, headers, req["code"])).json()["data"]["recipient_ref"]
    ok = await _pay(client, headers, pin, ref, "700.00")
    assert ok.status_code == 200, ok.text
    (tx,) = _sent(db_session)
    row = _row(db_session, req)
    paying_since = row.paying_since
    row.status, row.transaction_id, row.paid_at, row.resolved_at = "paying", None, None, None
    db_session.commit()

    stale = QrRequestLedger(db_session, now=_later(STALE_CLAIM_SECONDS * 5))
    row = stale.get(UUID(req["id"]))
    assert row.paying_since == paying_since
    stale.settle(row)
    assert row.status == "paid" and row.transaction_id == tx.id


@pytest.mark.asyncio
async def test_a_linked_send_is_not_reused_for_a_second_request(client, db_session):
    me, payee, headers, pin = await _setup(client, db_session)
    svc = _svc(db_session, client)
    first = svc.create_request(payee, Decimal("700"))
    ref = (await _resolve(client, headers, first["code"])).json()["data"]["recipient_ref"]
    assert (await _pay(client, headers, pin, ref, "700.00")).status_code == 200
    second = svc.create_request(payee, Decimal("700"))
    rid = UUID(second["id"])
    ledger = QrRequestLedger(db_session)
    ledger.claim(rid, payer_id=me.id, recipient_id=payee.id, amount=Decimal("700"))
    row = _row(db_session, second)
    row.paying_since = row.paying_since - timedelta(minutes=5)  # before the first send
    db_session.commit()
    stale = QrRequestLedger(db_session, now=_later(STALE_CLAIM_SECONDS + 1))
    row = stale.get(rid)
    stale.settle(row)
    assert row.status == "pending" and row.transaction_id is None


@pytest.mark.asyncio
async def test_release_never_reopens_a_request_whose_money_moved(client, db_session):
    me, payee, headers, pin = await _setup(client, db_session)
    req = _svc(db_session, client).create_request(payee, Decimal("700"))
    ref = (await _resolve(client, headers, req["code"])).json()["data"]["recipient_ref"]
    assert (await _pay(client, headers, pin, ref, "700.00")).status_code == 200
    (tx,) = _sent(db_session)
    row = _row(db_session, req)
    row.status, row.transaction_id, row.paid_at, row.resolved_at = "paying", None, None, None
    db_session.commit()
    QrRequestLedger(db_session).release(UUID(req["id"]), me.id)
    row = _row(db_session, req)
    assert row.status == "paid" and row.transaction_id == tx.id


@pytest.mark.asyncio
async def test_one_transfer_settles_at_most_one_request(client, db_session):
    me, payee, headers, pin = await _setup(client, db_session)
    svc = _svc(db_session, client)
    first = svc.create_request(payee, Decimal("700"))
    ref = (await _resolve(client, headers, first["code"])).json()["data"]["recipient_ref"]
    assert (await _pay(client, headers, pin, ref, "700.00")).status_code == 200
    (tx,) = _sent(db_session)
    second = svc.create_request(payee, Decimal("700"))
    rid = UUID(second["id"])
    ledger = QrRequestLedger(db_session)
    ledger.claim(rid, payer_id=me.id, recipient_id=payee.id, amount=Decimal("700"))
    ledger.record(rid, me.id, tx)
    row = _row(db_session, second)
    assert row.status == "paying" and row.transaction_id is None
    assert _row(db_session, first).transaction_id == tx.id


# ── business QR ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_business_is_off_by_default_and_needs_tier_2(client, db_session):
    me, _, headers, _ = await _setup(client, db_session)
    r = await client.put(f"{BASE}/business", json={"name": "Mama Tee Foods"}, headers=headers)
    assert r.status_code == 403 and _err(r)["code"] == "QR_BUSINESS_UNAVAILABLE"
    g = await client.get(f"{BASE}/business", headers=headers)
    assert g.json()["data"] == {"enabled": False, "eligible": True, "business_name": None}
    _business_on(db_session)
    me.kyc_level = KycLevel.tier_1
    db_session.commit()
    r = await client.put(f"{BASE}/business", json={"name": "Mama Tee Foods"}, headers=headers)
    assert r.status_code == 403 and _err(r)["code"] == "TIER_REQUIRED"


@pytest.mark.asyncio
async def test_business_name_set_code_reset_remove_and_audit(client, db_session):
    me, _, headers, _ = await _setup(client, db_session)
    _business_on(db_session)
    r = await client.put(f"{BASE}/business", json={"name": "  Mama  Tee Foods "}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["business_name"] == "Mama Tee Foods"
    code = await client.get(f"{BASE}/business-code", headers=headers)
    assert code.status_code == 200
    body = code.json()["data"]
    assert body["kind"] == "business" and body["business_name"] == "Mama Tee Foods"
    personal = (await client.get(f"{BASE}/my-code", headers=headers)).json()["data"]["code"]
    assert body["code"] != personal
    reset = await client.post(f"{BASE}/business-code/reset", headers=headers)
    assert reset.json()["data"]["code"] != body["code"]
    await client.put(f"{BASE}/business", json={"name": "Mama Tee Kitchen"}, headers=headers)
    d = await client.delete(f"{BASE}/business", headers=headers)
    assert d.json()["data"]["business_name"] is None
    r = await client.get(f"{BASE}/business-code", headers=headers)
    assert r.status_code == 404 and _err(r)["code"] == "BUSINESS_NOT_SET"
    events = (
        db_session.query(QrBusinessNameEvent)
        .filter_by(user_id=me.id)
        .order_by(QrBusinessNameEvent.created_at)
        .all()
    )
    assert [(e.old_name, e.new_name, e.actor) for e in events] == [
        (None, "Mama Tee Foods", "user"),
        ("Mama Tee Foods", "Mama Tee Kitchen", "user"),
        ("Mama Tee Kitchen", None, "user"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    [
        "Timpbills Support",
        "TIMP BILLS",
        "G.T. Bank Stores",
        "gtbank",
        "Access Bank Plc",
        "MTN Data",
        "Glo Recharge",
        "Opay Agent",
        "Anchor Payments",
        "CBN Office",
        "Moniepoint POS",
        "Zenith",
        "Airtel Shop",
    ],
)
async def test_blocked_business_names(client, db_session, name):
    _, _, headers, _ = await _setup(client, db_session)
    _business_on(db_session)
    r = await client.put(f"{BASE}/business", json={"name": name}, headers=headers)
    assert r.status_code == 422, name
    assert _err(r)["code"] == "BUSINESS_NAME_BLOCKED"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    ["Gloria Foods", "Cuba Ventures", "Bankole Stores", "Mama Tee's Kitchen", "Palate & Co"],
)
async def test_ordinary_names_pass(client, db_session, name):
    _, _, headers, _ = await _setup(client, db_session)
    _business_on(db_session)
    r = await client.put(f"{BASE}/business", json={"name": name}, headers=headers)
    assert r.status_code == 200, (name, r.text)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["ab", "x" * 41, "12345", "Shop <b>", "Ade’s"])
async def test_invalid_business_names(client, db_session, name):
    _, _, headers, _ = await _setup(client, db_session)
    _business_on(db_session)
    r = await client.put(f"{BASE}/business", json={"name": name}, headers=headers)
    assert r.status_code == 422
    assert _err(r)["code"] == "BUSINESS_NAME_INVALID"


def _seller(db, payee, name="Mama Tee Foods"):
    db.add(QrProfile(user_id=payee.id, business_name=name, personal_epoch=0, business_epoch=0))
    db.commit()


@pytest.mark.asyncio
async def test_resolve_business_code_shows_both_names_and_tags_the_transfer(client, db_session):
    _, payee, headers, pin = await _setup(client, db_session)
    _business_on(db_session)
    _seller(db_session, payee)
    r = await _resolve(client, headers, sc.seal_static("business", payee.id, 0))
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["kind"] == "business"
    assert data["business_name"] == "Mama Tee Foods" and data["name"] == "Ada Chinwe Obi"
    assert (await _pay(client, headers, pin, data["recipient_ref"], "700.00")).status_code == 200
    (tx,) = _sent(db_session)
    db_session.refresh(tx)
    assert tx.meta["source"] == "qr_business"


@pytest.mark.asyncio
async def test_business_code_inactive_when_switched_off_or_name_gone(client, db_session):
    _, payee, headers, _ = await _setup(client, db_session)
    _seller(db_session, payee)
    code = sc.seal_static("business", payee.id, 0)
    r = await _resolve(client, headers, code)  # switch off
    assert r.status_code == 400 and _err(r)["code"] == "QR_CODE_INACTIVE"
    _business_on(db_session)
    assert (await _resolve(client, headers, code)).status_code == 200
    _svc(db_session, client).remove_business(payee)
    r = await _resolve(client, headers, code)
    assert r.status_code == 400 and _err(r)["code"] == "QR_CODE_INACTIVE"


@pytest.mark.asyncio
async def test_business_request_shows_the_business_name(client, db_session):
    _, payee, headers, _ = await _setup(client, db_session)
    _business_on(db_session)
    _seller(db_session, payee)
    payee.kyc_level = KycLevel.tier_2
    db_session.commit()
    req = _svc(db_session, client).create_request(payee, Decimal("900"), business=True)
    assert req["business_name"] == "Mama Tee Foods"
    data = (await _resolve(client, headers, req["code"])).json()["data"]
    assert data["business_name"] == "Mama Tee Foods" and data["kind"] == "request"


# ── resolve errors ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_resolve_own_codes_is_cannot_send_to_self(client, db_session):
    me, _, headers, _ = await _setup(client, db_session)
    own = (await client.get(f"{BASE}/my-code", headers=headers)).json()["data"]["qr_text"]
    req = (
        await client.post(f"{BASE}/request-code", json={"amount": "100"}, headers=headers)
    ).json()["data"]
    for code in (own, req["code"]):
        r = await _resolve(client, headers, code)
        assert r.status_code == 422
        assert _err(r)["code"] == "CANNOT_SEND_TO_SELF"
    assert await _misses(client, me) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["hello", "https://example.com/pay/abc", "x" * 40])
async def test_resolve_invalid_code(client, db_session, bad):
    me, _, headers, _ = await _setup(client, db_session)
    r = await _resolve(client, headers, bad)
    assert r.status_code == 400
    assert _err(r)["code"] == "SCAN_CODE_INVALID"
    assert _err(r)["message"] == "This is not a Timpbills pay code."
    assert await _misses(client, me) == 0


@pytest.mark.asyncio
async def test_resolve_tampered_code(client, db_session):
    _, payee, headers, _ = await _setup(client, db_session)
    code = sc.seal_static("personal", payee.id, 0)
    swapped = code[:20] + ("A" if code[20] != "A" else "B") + code[21:]
    r = await _resolve(client, headers, swapped)
    assert r.status_code == 400 and _err(r)["code"] == "SCAN_CODE_INVALID"


@pytest.mark.asyncio
async def test_unreachable_payees_get_the_lookup_404_but_are_not_misses(client, db_session):
    me, _, headers, _ = await _setup(client, db_session)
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
        r = await _resolve(client, headers, sc.seal_static("personal", t.id, 0))
        assert r.status_code == 404, r.text
        assert r.json()["error"] == lookup_404.json()["error"]
    assert await _misses(client, me) == 1  # only the phone lookup


@pytest.mark.asyncio
async def test_restricted_payee_still_resolves(client, db_session):
    _, _, headers, _ = await _setup(client, db_session)
    payee = _recipient(db_session, dep="dep-scan-restricted")
    payee.access_state = UserAccessState.restricted
    db_session.commit()
    r = await _resolve(client, headers, sc.seal_static("personal", payee.id, 0))
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_resolve_shares_the_lookup_lock(client, db_session):
    me, payee, headers, _ = await _setup(client, db_session)
    await client.fake_redis.set(P2PRecipientService._key("lock", me.id), "1")
    r = await _resolve(client, headers, sc.seal_static("personal", payee.id, 0))
    assert r.status_code == 429 and _err(r)["code"] == "LOOKUP_LIMIT"


@pytest.mark.asyncio
async def test_resolve_fails_closed_when_redis_is_down(client, db_session, monkeypatch):
    _, payee, headers, _ = await _setup(client, db_session)

    async def boom(*a, **k):
        raise RedisError("down")

    monkeypatch.setattr(P2PRecipientService, "check_throttles", boom)
    r = await _resolve(client, headers, sc.seal_static("personal", payee.id, 0))
    assert r.status_code == 503 and _err(r)["code"] == "PAYMENTS_UNAVAILABLE"


@pytest.mark.asyncio
async def test_resolve_needs_the_payer_ready(client, db_session):
    _, _, headers, _ = await _setup(client, db_session, anchor=False)
    payee = _recipient(db_session, dep="dep-scan-other")
    r = await _resolve(client, headers, sc.seal_static("personal", payee.id, 0))
    assert r.status_code == 403 and _err(r)["code"] == "BVN_REQUIRED"


# ── admin clear ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_admin_clears_a_business_name(admin_ctx, login_admin):
    from app.db.models.admin_audit_log import AdminAuditLog

    c, db, _ = admin_ctx
    csrf = await login_admin()
    seller = make_user(db)
    db.add(QrProfile(user_id=seller.id, business_name="Fake Shop Ltd", business_epoch=3))
    db.commit()
    url = f"/api/v1/admin/users/{seller.id}/business-name"
    r = await c.delete(url, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200, r.text
    assert r.json()["data"] == {"cleared": True, "business_name": None}
    profile = db.get(QrProfile, seller.id)
    db.refresh(profile)
    assert profile.business_name is None and profile.business_epoch == 4
    (event,) = db.query(QrBusinessNameEvent).filter_by(user_id=seller.id).all()
    assert (event.old_name, event.new_name, event.actor) == ("Fake Shop Ltd", None, "admin")
    audit = db.query(AdminAuditLog).filter_by(action="user.business_name_clear").one()
    assert audit.target_id == str(seller.id)
    again = await c.delete(url, headers={"X-CSRF-Token": csrf})
    assert again.json()["data"]["cleared"] is False
    missing = await c.delete(
        "/api/v1/admin/users/not-a-uuid/business-name", headers={"X-CSRF-Token": csrf}
    )
    assert missing.status_code == 404

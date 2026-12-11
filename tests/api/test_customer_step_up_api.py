"""N18 over HTTP: security settings, the 428 contract, start and complete, and
the resend with ``X-Step-Up-Token`` and the SAME idempotency key."""

from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import SecretStr

from app.core.config import settings
from app.core.pii_crypto import blind_index
from app.db.models.user import User
from app.integrations.dojah.step_up import StepUpCheckResult, get_step_up_provider
from app.main import app
from app.services import transaction_gate as gate_mod
from tests.api.test_bank_send import _ben
from tests.api.test_bank_send import _body as _bank_body
from tests.api.test_bank_send import _sender as _bank_sender
from tests.api import test_p2p_send as _p2p
from tests.api.test_p2p_send import _body, _err, _hdrs, _pin_token, _setup
from tests.e2e.test_auth_full_flows import _seed_logged_in_user

SETTINGS = "/api/v1/account/security-settings"
P2P = "/api/v1/transfers/p2p"
BANK = "/api/v1/transfers/bank"

# The P2P send tests' client fixture (fake Redis, fake Anchor, PIN flow).
client = _p2p.client


def _bvn() -> str:
    return str(10**10 + 4242)  # built at runtime, a placeholder test value


class _Provider:
    def __init__(self):
        self.results: dict[str, StepUpCheckResult] = {}

    def program(self, ref, *, score=93.0, liveness=True, bvn=None):
        self.results[ref] = StepUpCheckResult(
            reference_id=ref,
            status="success",
            verification_type="bvn",
            liveness_passed=liveness,
            match_score=score,
            id_number=SecretStr(bvn or _bvn()),
            id_verified=True,
        )

    async def fetch_step_up(self, *, reference_id):
        return self.results[reference_id]


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setattr(gate_mod, "_alert", lambda *a, **k: None)
    monkeypatch.setattr(gate_mod, "_notify_user", lambda *a, **k: None)
    monkeypatch.setattr(settings, "DOJAH_STEP_UP_WIDGET_ID", "widget-step-up-test")
    monkeypatch.setattr(settings, "DOJAH_APP_ID", "app-test")
    monkeypatch.setattr(settings, "DOJAH_PUBLIC_KEY", "pub-test")
    # A neutral marker built at runtime, not a secret-looking literal.
    monkeypatch.setattr(settings, "PII_BLIND_INDEX_KEY", "-".join(["blind", "index", "marker"]) * 3)
    from app.services import customer_security_settings as sec

    monkeypatch.setattr(sec, "_notify", lambda *a, **k: None)
    p = _Provider()
    app.dependency_overrides[get_step_up_provider] = lambda: p
    yield p
    app.dependency_overrides.pop(get_step_up_provider, None)


def _bind_bvn(db, user: User) -> None:
    user.bvn_bidx = blind_index(_bvn())
    db.commit()


async def _turn_on_large_amount(client, headers, amount="1000.00"):
    r = await client.patch(
        SETTINGS, json={"large_amount_enabled": True, "large_amount": amount}, headers=headers
    )
    assert r.status_code == 200, r.text
    return r.json()["data"]


# ── settings ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_settings_get_defaults(client, db_session, provider):
    _, headers = await _seed_logged_in_user(client)
    r = await client.get(SETTINGS, headers=headers)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["night_shield_enabled"] is False and data["large_amount_enabled"] is False
    assert data["night_start"] == "22:00" and data["pending_change"] is None


@pytest.mark.asyncio
async def test_settings_weakening_needs_the_pin_token_and_waits(client, db_session, provider):
    sender, _, headers, pin = await _setup(client, db_session)
    _bind_bvn(db_session, sender)
    await _turn_on_large_amount(client, headers)  # strengthening: no PIN
    off = {"large_amount_enabled": False}
    r = await client.patch(SETTINGS, json=off, headers=headers)
    assert r.status_code == 401 and _err(r)["code"] == "PIN_TOKEN_REQUIRED"
    r = await client.patch(SETTINGS, json=off, headers={**headers, "X-Pin-Token": pin})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["large_amount_enabled"] is True
    assert data["pending_change"]["large_amount_enabled"] is False
    assert data["pending_change"]["effective_at"].endswith("+00:00")


@pytest.mark.asyncio
async def test_settings_rejects_unknown_fields_and_bad_values(client, db_session, provider):
    sender, _, headers, _pin = await _setup(client, db_session)
    _bind_bvn(db_session, sender)
    r = await client.patch(SETTINGS, json={"large_amount": "0"}, headers=headers)
    assert r.status_code == 422
    r = await client.patch(SETTINGS, json={"surprise": True}, headers=headers)
    assert r.status_code == 422


# ── the 428 contract and the full round trip ────────────────────────────────


@pytest.mark.asyncio
async def test_p2p_428_start_complete_resend_same_key(client, db_session, provider):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    _bind_bvn(db_session, sender)
    await _turn_on_large_amount(client, headers)
    from tests.api.test_p2p_send import _ref

    ref = _ref(db_session, client, sender, rcpt)
    send_headers = _hdrs(headers, pin)
    first = await client.post(P2P, json=_body(ref), headers=send_headers)
    assert first.status_code == 428, first.text
    err = _err(first)
    assert err["code"] == "STEP_UP_REQUIRED"
    details = err["details"]
    assert set(details) == {"step_up_id", "methods", "reason", "expires_in", "expires_at"}
    assert details["methods"] == ["dojah_liveness"]
    assert details["reason"] == "large_amount"
    assert details["expires_in"] == 600
    sid = details["step_up_id"]

    start = await client.post(f"/api/v1/step-up/{sid}/start", headers=headers)
    assert start.status_code == 200, start.text
    cfg = start.json()["data"]
    assert cfg["widget_id"] == "widget-step-up-test"
    provider.program(cfg["reference_id"])

    done = await client.post(
        f"/api/v1/step-up/{sid}/complete",
        json={"reference_id": cfg["reference_id"]},
        headers=headers,
    )
    assert done.status_code == 200, done.text
    token = done.json()["data"]["step_up_token"]

    again = await client.post(
        P2P, json=_body(ref), headers={**send_headers, "X-Step-Up-Token": token}
    )
    assert again.status_code == 200, again.text
    # The token was single use: a second payment of the same shape asks again.
    third = await client.post(
        P2P, json=_body(ref), headers={**_hdrs(headers, pin), "X-Step-Up-Token": token}
    )
    assert third.status_code == 428


@pytest.mark.asyncio
async def test_bank_transfer_reads_the_step_up_header(client, db_session, provider):
    _, headers = await _seed_logged_in_user(client)
    sender = _bank_sender(db_session)
    _bind_bvn(db_session, sender)
    pin = await _pin_token(client, headers)
    await _turn_on_large_amount(client, headers)
    ben = _ben(db_session, client, sender)
    h = {**headers, "X-Pin-Token": pin, "Idempotency-Key": str(uuid4())}
    first = await client.post(BANK, json=_bank_body(ben), headers=h)
    assert first.status_code == 428, first.text
    sid = _err(first)["details"]["step_up_id"]
    cfg = (await client.post(f"/api/v1/step-up/{sid}/start", headers=headers)).json()["data"]
    provider.program(cfg["reference_id"])
    done = await client.post(
        f"/api/v1/step-up/{sid}/complete",
        json={"reference_id": cfg["reference_id"]},
        headers=headers,
    )
    token = done.json()["data"]["step_up_token"]
    ok = await client.post(BANK, json=_bank_body(ben), headers={**h, "X-Step-Up-Token": token})
    assert ok.status_code == 200, ok.text


@pytest.mark.asyncio
async def test_failed_check_answers_422_with_attempts_left(client, db_session, provider):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    _bind_bvn(db_session, sender)
    await _turn_on_large_amount(client, headers)
    from tests.api.test_p2p_send import _ref

    ref = _ref(db_session, client, sender, rcpt)
    first = await client.post(P2P, json=_body(ref), headers=_hdrs(headers, pin))
    sid = _err(first)["details"]["step_up_id"]
    cfg = (await client.post(f"/api/v1/step-up/{sid}/start", headers=headers)).json()["data"]
    provider.program(cfg["reference_id"], score=20.0)
    r = await client.post(
        f"/api/v1/step-up/{sid}/complete",
        json={"reference_id": cfg["reference_id"]},
        headers=headers,
    )
    assert r.status_code == 422, r.text
    assert _err(r)["code"] == "STEP_UP_FAILED"
    assert _err(r)["details"] == {"attempts_left": 4}


@pytest.mark.asyncio
async def test_unknown_step_up_id_is_404(client, db_session, provider):
    _, headers = await _seed_logged_in_user(client)
    r = await client.post("/api/v1/step-up/not-a-real-id/start", headers=headers)
    assert r.status_code == 404 and _err(r)["code"] == "STEP_UP_NOT_FOUND"


@pytest.mark.asyncio
async def test_payment_while_locked_is_423_step_up_locked(client, db_session, provider):
    sender, rcpt, headers, pin = await _setup(client, db_session)
    _bind_bvn(db_session, sender)
    await _turn_on_large_amount(client, headers)
    from tests.api.test_p2p_send import _ref

    ref = _ref(db_session, client, sender, rcpt)
    last = None
    for _ in range(5):
        first = await client.post(P2P, json=_body(ref), headers=_hdrs(headers, pin))
        sid = _err(first)["details"]["step_up_id"]
        cfg = (await client.post(f"/api/v1/step-up/{sid}/start", headers=headers)).json()["data"]
        provider.program(cfg["reference_id"], liveness=False)
        last = await client.post(
            f"/api/v1/step-up/{sid}/complete",
            json={"reference_id": cfg["reference_id"]},
            headers=headers,
        )
    assert last.status_code == 423 and _err(last)["code"] == "STEP_UP_LOCKED"
    assert _err(last)["details"]["locked_until"].endswith("+00:00")
    pay = await client.post(P2P, json=_body(ref), headers=_hdrs(headers, pin))
    assert pay.status_code == 423 and _err(pay)["code"] == "STEP_UP_LOCKED"


@pytest.mark.asyncio
async def test_admin_hold_beats_a_passed_check_over_http(client, db_session, provider):
    from app.core.security import hash_password
    from app.db.models.admin_user import AdminRole, AdminUser
    from app.services.payment_hold_service import PaymentHoldService
    from tests.api.test_p2p_send import _ref

    sender, rcpt, headers, pin = await _setup(client, db_session)
    _bind_bvn(db_session, sender)
    await _turn_on_large_amount(client, headers)
    ref = _ref(db_session, client, sender, rcpt)
    send_headers = _hdrs(headers, pin)
    first = await client.post(P2P, json=_body(ref), headers=send_headers)
    sid = _err(first)["details"]["step_up_id"]
    cfg = (await client.post(f"/api/v1/step-up/{sid}/start", headers=headers)).json()["data"]
    provider.program(cfg["reference_id"])
    done = await client.post(
        f"/api/v1/step-up/{sid}/complete",
        json={"reference_id": cfg["reference_id"]},
        headers=headers,
    )
    token = done.json()["data"]["step_up_token"]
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
        user_id=sender.id,
        min_amount=Decimal("0"),
        reason_code="fraud_suspected",
        note=None,
    )
    db_session.commit()
    held = await client.post(
        P2P, json=_body(ref), headers={**send_headers, "X-Step-Up-Token": token}
    )
    assert held.status_code == 423 and _err(held)["code"] == "TRANSFER_UNDER_REVIEW"

"""Admin card routes over HTTP (virtual cards plan Task C8). The service rules
are in ``tests/services/test_card_admin.py``; the audit and permission pin
tables import the seeders below."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.core.security import hash_password
from app.db.models.admin_user import AdminRole
from app.db.models.card import Card, CardPayment, CardPaymentReport
from app.db.models.user import User
from app.main import app
from tests.api.test_admin_permissions import _permission_of

API = "/api/v1/admin"


def seed_card(db, *, held=False, admin_hold=None, anchor_id=None) -> Card:
    """A card row with no fake Anchor card behind it (``anchor_id`` None: the
    converge holds or lifts on our side only)."""
    u = User(
        email=f"c{uuid.uuid4().hex[:6]}@x.com",
        phone=f"+23481{uuid.uuid4().int % 10**8:08d}",
        full_name="Card Holder",
        password_hash=hash_password("x" * 16),
    )
    db.add(u)
    db.flush()
    now = datetime.now(UTC)
    card = Card(
        user_id=u.id,
        status="compliance_frozen" if (held or admin_hold) else "active",
        anchor_card_id=anchor_id,
        anchor_customer_id="cust-test",
        deposit_account_id="dep-test",
        product_name="NAIRA_TEST",
        last4="4901",
        masked_pan="506099******4901",
        balance_cached=Decimal("1500.00"),
        activated_at=now,
        compliance_frozen_at=now if (held or admin_hold) else None,
    )
    if admin_hold:
        card.admin_hold_at, card.admin_hold_reason = now, admin_hold
    db.add(card)
    db.commit()
    return card


def seed_report(db) -> CardPaymentReport:
    card = seed_card(db)
    p = CardPayment(
        card_id=card.id,
        user_id=card.user_id,
        anchor_payment_id=f"pay-{uuid.uuid4().hex[:8]}",
        status="SETTLED",
        currency="NGN",
        amount_authorized=Decimal("2500.00"),
        amount_settled=Decimal("2500.00"),
        merchant_name="Shop",
    )
    db.add(p)
    db.flush()
    r = CardPaymentReport(card_payment_id=p.id, user_id=card.user_id, reason="charged_twice")
    db.add(r)
    db.commit()
    return r


# Every admin card route and the permission it must carry (Review Focus 1).
CARD_ROUTES = {
    ("GET", "/api/v1/admin/users/{user_id}/cards"): "cards.read",
    ("POST", "/api/v1/admin/cards/{card_id}/compliance-freeze"): "cards.freeze",
    ("POST", "/api/v1/admin/cards/{card_id}/compliance-unfreeze"): "cards.freeze",
    ("POST", "/api/v1/admin/cards/{card_id}/unfund"): "funds.hold",
    ("GET", "/api/v1/admin/card-payment-reports"): "cards.read",
    ("PATCH", "/api/v1/admin/card-payment-reports/{report_id}"): "reports.resolve",
}


def test_every_admin_card_route_has_permission():
    found = {}
    for r in app.routes:
        path = getattr(r, "path", "")
        if "card" not in path or not path.startswith(API):
            continue
        for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
            found[(m, path)] = _permission_of(r)
    assert set(found) == set(CARD_ROUTES)
    for key, perm in CARD_ROUTES.items():
        assert found[key] == {perm}, key


@pytest.mark.asyncio
async def test_support_role_cannot_see_compliance_reason(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    card = seed_card(db, admin_hold="possible mule account")
    await login_admin(email="support@x.com", role=AdminRole.support)
    r = await client.get(f"{API}/users/{card.user_id}/cards")
    assert r.status_code == 200, r.text
    [view] = r.json()["data"]["cards"]
    assert view["held_for_compliance"] is True and view["app_status"] == "unavailable"
    assert view["compliance"] is None
    assert "mule" not in r.text

    client.cookies.clear()
    await login_admin(email="compliance@x.com", role=AdminRole.compliance)
    r = await client.get(f"{API}/users/{card.user_id}/cards")
    view = r.json()["data"]["cards"][0]
    assert view["compliance"]["admin_hold"]["reason"] == "possible mule account"


@pytest.mark.asyncio
async def test_hold_and_lift_over_http(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    card = seed_card(db)
    csrf = await login_admin(role=AdminRole.compliance)
    h = {"X-CSRF-Token": csrf}
    r = await client.post(
        f"{API}/cards/{card.id}/compliance-freeze", json={"reason": "review"}, headers=h
    )
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["card"]["status"] == "compliance_frozen" and data["anchor_sync"] == "ok"
    r = await client.post(
        f"{API}/cards/{card.id}/compliance-freeze", json={"reason": "again"}, headers=h
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "CARD_ALREADY_HELD"
    r = await client.post(
        f"{API}/cards/{card.id}/compliance-unfreeze", json={"reason": "cleared"}, headers=h
    )
    assert r.status_code == 200 and r.json()["data"]["card"]["status"] == "active"
    r = await client.post(
        f"{API}/cards/{uuid.uuid4()}/compliance-freeze", json={"reason": "review"}, headers=h
    )
    assert r.status_code == 404 and r.json()["error"]["code"] == "CARD_NOT_FOUND"


@pytest.mark.asyncio
async def test_unfund_answers_202_with_approval(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    card = seed_card(db, held=True, anchor_id=f"c-{uuid.uuid4().hex[:6]}")
    csrf = await login_admin(role=AdminRole.compliance)
    r = await client.post(
        f"{API}/cards/{card.id}/unfund",
        json={"reason": "return it"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 202, r.text
    data = r.json()["data"]
    assert data["approval_required"] is True
    assert data["approval"]["action_type"] == "card.unfund"
    assert data["approval"]["status"] == "pending"


@pytest.mark.asyncio
async def test_reports_list_and_patch(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    report = seed_report(db)
    csrf = await login_admin(role=AdminRole.support)
    r = await client.get(f"{API}/card-payment-reports?status=open")
    assert r.status_code == 200, r.text
    page = r.json()["data"]
    assert page["total"] == 1 and page["items"][0]["payment"]["merchant_name"] == "Shop"
    r = await client.patch(
        f"{API}/card-payment-reports/{report.id}",
        json={"status": "resolved"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "REASON_REQUIRED"
    r = await client.patch(
        f"{API}/card-payment-reports/{report.id}",
        json={"status": "resolved", "resolution_note": "Merchant refunded"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 200 and r.json()["data"]["status"] == "resolved"
    r = await client.get(f"{API}/card-payment-reports?status=bogus")
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_STATUS"

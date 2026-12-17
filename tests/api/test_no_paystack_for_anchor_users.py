"""A user with the new account switched on puts no money in through Paystack,
whether or not their account number has been issued yet."""

from uuid import uuid4

import pytest

from app.api.deps import _fake_paystack_singleton as paystack
from app.core.config import settings
from app.db.models._enums import VirtualAccountStatus
from app.db.models.app_setting import AppSetting
from app.db.models.payment import Payment
from app.db.models.transaction import Transaction
from app.db.models.user import KycLevel
from app.db.models.virtual_account import VirtualAccount
from tests.api.test_gift_cards_anchor import _pin_token, client  # noqa: F401
from tests.api.test_public_switch_effects import _hdrs, _mode, _paystack_wallet
from tests.e2e.test_auth_full_flows import _seed_logged_in_user


def _staff_user_on_paystack(db, monkeypatch):
    """In the staff list, no account number yet, money still on Paystack."""
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    user = _paystack_wallet(db)
    user.kyc_level = KycLevel.tier_1
    db.merge(AppSetting(key="anchor_staff_user_ids", value=str(user.id)))
    _mode(db, "staff")
    return user


@pytest.mark.asyncio
async def test_wallet_says_no_card_top_up(client, db_session, monkeypatch):  # noqa: F811
    _, headers = await _seed_logged_in_user(client)
    _staff_user_on_paystack(db_session, monkeypatch)

    data = (await client.get("/api/v1/wallet", headers=headers)).json()["data"]

    assert data["provider"] == "paystack"
    assert data["card_funding_enabled"] is False
    assert data["frozen_until_bvn"] is False


@pytest.mark.asyncio
async def test_card_top_up_refused_without_calling_paystack(
    client,  # noqa: F811
    db_session,
    monkeypatch,
):
    _, headers = await _seed_logged_in_user(client)
    _staff_user_on_paystack(db_session, monkeypatch)
    pin = await _pin_token(client, headers)
    before = len(paystack.initialized)

    r = await client.post(
        "/api/v1/wallet/fund", json={"amount": "5000.00"}, headers=_hdrs(headers, pin)
    )

    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == "CARD_FUNDING_UNAVAILABLE"
    assert len(paystack.initialized) == before
    assert db_session.query(Transaction).count() == 0
    assert db_session.query(Payment).count() == 0


@pytest.mark.asyncio
async def test_no_paystack_virtual_account_is_created(
    client,  # noqa: F811
    db_session,
    monkeypatch,
):
    _, headers = await _seed_logged_in_user(client)
    _staff_user_on_paystack(db_session, monkeypatch)

    r = await client.post(
        "/api/v1/wallet/virtual-account",
        json={"bvn": "00000000000", "account_number": "0000000000", "bank_code": "058"},
        headers={**headers, "Idempotency-Key": str(uuid4())},
    )

    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == "WALLET_ON_ANCHOR"
    assert db_session.query(VirtualAccount).count() == 0


@pytest.mark.asyncio
async def test_an_existing_paystack_account_is_no_longer_shown(
    client,  # noqa: F811
    db_session,
    monkeypatch,
):
    _, headers = await _seed_logged_in_user(client)
    user = _staff_user_on_paystack(db_session, monkeypatch)
    db_session.add(
        VirtualAccount(
            user_id=user.id,
            paystack_customer_code="CUS_fake",
            paystack_customer_id=1,
            status=VirtualAccountStatus.active,
            currency="NGN",
            account_number="9900000000",
            account_name="TEST USER",
            bank_name="Test Bank",
        )
    )
    db_session.commit()

    r = await client.get("/api/v1/wallet/virtual-account", headers=headers)

    assert r.status_code == 404, r.text
    assert r.json()["error"]["code"] == "NO_VIRTUAL_ACCOUNT"

    # Outside the rollout the same row is still shown.
    _mode(db_session, "off")
    r = await client.get("/api/v1/wallet/virtual-account", headers=headers)
    assert r.status_code == 200, r.text

"""Phase 7 L12 + L13: what the public switch changes for a Paystack wallet.

Public mode (and ANCHOR_ENABLED) freezes spending on a wallet still on
Paystack and retires card top up for everyone. Staff and off modes change
nothing for the public."""

# ruff: noqa: F811, F401
import json
from decimal import Decimal
from uuid import uuid4

import pytest

from app.core.config import settings
from app.db.models._enums import TransactionType, WalletProvider
from app.db.models.app_setting import AppSetting
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.virtual_account import VirtualAccount
from app.db.models._enums import VirtualAccountStatus
from app.db.models.wallet import Wallet
from app.integrations.paystack.fake import dva_charge_event
from app.integrations.sogo.factory import get_fake_sogo
from app.services import anchor_money_errors, anchor_rollout, p2p_errors
from app.services.wallet_service import WalletService
from tests.api.test_gift_cards_anchor import _body as _gc_body
from tests.api.test_gift_cards_anchor import _pin_token, client  # noqa: F401
from tests.e2e.test_auth_full_flows import _seed_logged_in_user

BVN_REQUIRED = "Verify your BVN to use your balance. Your money is safe."
RETIRED = "Card top up is no longer available. Add money by bank transfer."


def _mode(db, mode):
    db.merge(AppSetting(key="anchor_rollout", value=mode))
    db.commit()


def _paystack_wallet(db, balance="20000.00") -> User:
    user = db.query(User).filter(User.email == "e@e.co").one()
    w = db.query(Wallet).filter(Wallet.user_id == user.id).first()
    if w is None:
        w = Wallet(user_id=user.id, balance_cap=Decimal("300000.00"))
        db.add(w)
    w.balance = Decimal(balance)
    w.provider = WalletProvider.paystack
    db.commit()
    return user


def _hdrs(headers, pin):
    return {**headers, "X-Pin-Token": pin, "Idempotency-Key": str(uuid4())}


@pytest.mark.asyncio
async def test_staff_mode_public_user_card_topup_works_as_today(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _paystack_wallet(db_session)
    _mode(db_session, "staff")
    pin = await _pin_token(client, headers)
    r = await client.post(
        "/api/v1/wallet/fund", json={"amount": "5000.00"}, headers=_hdrs(headers, pin)
    )
    assert r.status_code == 200, r.text
    assert "authorization_url" in r.json()["data"]
    data = (await client.get("/api/v1/wallet", headers=headers)).json()["data"]
    assert data["card_funding_enabled"] is True
    assert data["frozen_until_bvn"] is False
    r = await client.post(
        "/api/v1/bills/airtime",
        json={"network": "MTN", "phone": "08012345678", "amount": "500.00"},
        headers=_hdrs(headers, pin),
    )
    assert r.status_code != 403, r.text


@pytest.mark.asyncio
async def test_public_mode_fund_410_copy(client, db_session):
    from app.api.deps import _fake_paystack_singleton as fps

    _, headers = await _seed_logged_in_user(client)
    _paystack_wallet(db_session)
    _mode(db_session, "public")
    pin = await _pin_token(client, headers)
    before = len(fps.initialized)
    r = await client.post(
        "/api/v1/wallet/fund", json={"amount": "5000.00"}, headers=_hdrs(headers, pin)
    )
    assert r.status_code == 410, r.text
    err = r.json()["error"]
    assert err["code"] == "CARD_FUNDING_RETIRED" and err["message"] == RETIRED
    assert len(fps.initialized) == before
    assert db_session.query(Transaction).count() == 0


@pytest.mark.asyncio
async def test_public_mode_paystack_wallet_purchase_403_bvn_required(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _paystack_wallet(db_session)
    _mode(db_session, "public")
    pin = await _pin_token(client, headers)
    r = await client.post(
        "/api/v1/bills/airtime",
        json={"network": "MTN", "phone": "08012345678", "amount": "500.00"},
        headers=_hdrs(headers, pin),
    )
    assert r.status_code == 403, r.text
    err = r.json()["error"]
    assert err["code"] == "BVN_REQUIRED" and err["message"] == BVN_REQUIRED
    assert db_session.query(Transaction).count() == 0
    w = db_session.query(Wallet).one()
    assert w.balance == Decimal("20000.00")


@pytest.mark.asyncio
async def test_public_mode_paystack_wallet_gift_card_403_sogo_never_called(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _paystack_wallet(db_session, "100000.00")
    _mode(db_session, "public")
    pin = await _pin_token(client, headers)
    r = await client.post(
        "/api/v1/bills/gift-cards", json=_gc_body(), headers=_hdrs(headers, pin)
    )
    assert r.status_code == 403, r.text
    assert r.json()["error"]["code"] == "BVN_REQUIRED"
    assert get_fake_sogo().buy_calls == []
    assert db_session.query(Transaction).count() == 0


@pytest.mark.asyncio
async def test_public_mode_paystack_wallet_transfer_403_bvn_required(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _paystack_wallet(db_session)
    _mode(db_session, "public")
    r = await client.post(
        "/api/v1/transfers/p2p/lookup",
        json={"type": "phone", "value": "+2348012345678"},
        headers=headers,
    )
    assert r.status_code == 403, r.text
    assert r.json()["error"]["code"] == "BVN_REQUIRED"


@pytest.mark.asyncio
async def test_public_mode_paystack_wallet_still_receives_dva_and_refunds(client, db_session):
    user = None
    _, headers = await _seed_logged_in_user(client)
    user = _paystack_wallet(db_session, "0.00")
    db_session.add(
        VirtualAccount(
            user_id=user.id,
            paystack_customer_code="CUS_p7_1",
            status=VirtualAccountStatus.active,
            currency="NGN",
            account_number="9988776655",
        )
    )
    db_session.commit()
    _mode(db_session, "public")
    r = await client.post(
        "/api/v1/webhooks/paystack",
        content=json.dumps(
            dva_charge_event(account_number="9988776655", amount_kobo=500000, event_id="p7_dva")
        ).encode(),
        headers={"x-paystack-signature": "FAKE_SIG"},
    )
    assert r.status_code == 200, r.text
    db_session.expire_all()
    assert db_session.query(Wallet).one().balance == Decimal("5000.00")
    # A refund of an old purchase is a plain credit and lands too.
    WalletService(db=db_session).credit(user_id=user.id, amount=Decimal("300.00"))
    db_session.expire_all()
    assert db_session.query(Wallet).one().balance == Decimal("5300.00")


@pytest.mark.asyncio
async def test_wallet_flags_public_mode(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    user = _paystack_wallet(db_session)
    _mode(db_session, "public")
    data = (await client.get("/api/v1/wallet", headers=headers)).json()["data"]
    assert data["frozen_until_bvn"] is True
    assert data["card_funding_enabled"] is False

    w = db_session.query(Wallet).filter(Wallet.user_id == user.id).one()
    w.provider = WalletProvider.anchor
    db_session.commit()
    data = (await client.get("/api/v1/wallet", headers=headers)).json()["data"]
    assert data["frozen_until_bvn"] is False
    assert data["card_funding_enabled"] is False

    _mode(db_session, "off")
    w.provider = WalletProvider.paystack
    db_session.commit()
    data = (await client.get("/api/v1/wallet", headers=headers)).json()["data"]
    assert data["frozen_until_bvn"] is False
    assert data["card_funding_enabled"] is True


@pytest.mark.asyncio
async def test_public_mode_env_flag_off_changes_nothing(client, db_session, monkeypatch):
    _, headers = await _seed_logged_in_user(client)
    _paystack_wallet(db_session)
    _mode(db_session, "public")
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", False)
    data = (await client.get("/api/v1/wallet", headers=headers)).json()["data"]
    assert data["frozen_until_bvn"] is False
    assert data["card_funding_enabled"] is True


def test_no_dashes_in_new_copy():
    for text in (
        anchor_money_errors.BVN_REQUIRED_MESSAGE,
        anchor_money_errors.CARD_FUNDING_RETIRED_MESSAGE,
    ):
        assert "—" not in text and "–" not in text
    assert anchor_money_errors.BVN_REQUIRED_MESSAGE == BVN_REQUIRED
    assert anchor_money_errors.CARD_FUNDING_RETIRED_MESSAGE == RETIRED


# ── a user whose Anchor account is on its way gets "moving", not "verify BVN" ──

MOVING = "We are moving your balance to your new account. This usually takes a few minutes."


def _anchor_row(db, user, status, *, bvn=False):
    from app.db.models.anchor_account import AnchorAccount

    db.add(
        AnchorAccount(
            user_id=user.id,
            status=status,
            deposit_account_id="dep-1" if status.value == "active" else None,
        )
    )
    if bvn:
        user.bvn_bidx = "x" * 64
    db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status_name,bvn,expected_code",
    [
        ("active", False, "BALANCE_MOVING"),
        ("account_pending", True, "BALANCE_MOVING"),
        ("awaiting_bvn", True, "BVN_REQUIRED"),
        ("account_pending", False, "BVN_REQUIRED"),
        ("kyc_rejected", True, "BVN_REQUIRED"),
    ],
)
async def test_paystack_wallet_with_opening_account_gets_balance_moving(
    client, db_session, status_name, bvn, expected_code
):
    from app.db.models.anchor_account import AnchorAccountStatus

    _, headers = await _seed_logged_in_user(client)
    user = _paystack_wallet(db_session)
    _anchor_row(db_session, user, AnchorAccountStatus(status_name), bvn=bvn)
    _mode(db_session, "public")
    pin = await _pin_token(client, headers)
    r = await client.post(
        "/api/v1/bills/airtime",
        json={"network": "MTN", "phone": "08012345678", "amount": "500.00"},
        headers=_hdrs(headers, pin),
    )
    err = r.json()["error"]
    assert err["code"] == expected_code
    assert r.status_code == (409 if expected_code == "BALANCE_MOVING" else 403)
    if expected_code == "BALANCE_MOVING":
        assert err["message"] == MOVING
    assert db_session.query(Transaction).count() == 0
    flags = (await client.get("/api/v1/wallet", headers=headers)).json()["data"]
    assert flags["frozen_until_bvn"] is (expected_code == "BVN_REQUIRED")


@pytest.mark.asyncio
async def test_balance_moving_on_transfer_and_gift_card(client, db_session):
    from app.db.models.anchor_account import AnchorAccountStatus

    _, headers = await _seed_logged_in_user(client)
    user = _paystack_wallet(db_session, "100000.00")
    _anchor_row(db_session, user, AnchorAccountStatus.active)
    _mode(db_session, "public")
    pin = await _pin_token(client, headers)
    r = await client.post(
        "/api/v1/transfers/p2p/lookup",
        json={"type": "phone", "value": "+2348012345678"},
        headers=headers,
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "BALANCE_MOVING"
    r = await client.post(
        "/api/v1/bills/gift-cards", json=_gc_body(), headers=_hdrs(headers, pin)
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "BALANCE_MOVING"
    assert get_fake_sogo().buy_calls == []


def test_balance_moving_copy_has_no_dashes():
    text = anchor_money_errors.BALANCE_MOVING_MESSAGE
    assert text == MOVING and "—" not in text and "–" not in text


@pytest.mark.asyncio
async def test_wallet_exposes_spend_locked_reason(client, db_session):
    from app.db.models._enums import SpendLockReason

    _, headers = await _seed_logged_in_user(client)
    user = _paystack_wallet(db_session)
    data = (await client.get("/api/v1/wallet", headers=headers)).json()["data"]
    assert data["spend_locked"] is False and data["spend_locked_reason"] is None
    w = db_session.query(Wallet).filter(Wallet.user_id == user.id).one()
    w.provider = WalletProvider.anchor
    w.spend_locked = True
    w.spend_locked_reason = SpendLockReason.migrating
    db_session.commit()
    data = (await client.get("/api/v1/wallet", headers=headers)).json()["data"]
    assert data["spend_locked"] is True and data["spend_locked_reason"] == "migrating"

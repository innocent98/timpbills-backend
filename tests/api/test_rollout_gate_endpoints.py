"""Per-user rollout gate (phase 7 L1/L2) at the HTTP boundary.

Staff mode: a user outside ``anchor_staff_user_ids`` sees today's Paystack app;
a listed user sees Anchor. Background settlement is never gated."""

# ruff: noqa: F811, F401
import base64
from datetime import date

import pytest

from app.core.config import settings
from app.db.models._enums import WalletProvider
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.app_setting import AppSetting
from app.db.models.kyc_record import KycRecord
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.services import anchor_rollout
from app.services.p2p_recipient_service import P2PRecipientService
from tests.api.test_bank_resolve import client
from tests.e2e.test_auth_full_flows import _seed_logged_in_user
from tests.services.test_p2p_recipient_service import make_user
from tests.workers.test_anchor_book_sweep import _row, _status, _sweep, env  # noqa: F401

ACCOUNT_URL = "/api/v1/account/bank"
BANKS_URL = "/api/v1/transfers/banks"
BVN = "22222222211"


@pytest.fixture(autouse=True)
def _staff_mode(monkeypatch):
    monkeypatch.setattr(anchor_rollout, "_DEFAULT_MODE", "staff")
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    monkeypatch.setattr(
        settings, "PII_ENCRYPTION_KEYS", "k1:" + base64.b64encode(b"\x01" * 32).decode()
    )
    monkeypatch.setattr(settings, "PII_ACTIVE_KEY_ID", "k1")
    monkeypatch.setattr(settings, "PII_BLIND_INDEX_KEY", "b" * 40)


def _put(db, key, value):
    db.merge(AppSetting(key=key, value=value))
    db.commit()


async def _caller(client, db, *, listed: bool):
    """The logged-in user on an Anchor wallet with an active account, all bank-out
    switches on; optionally on the staff list."""
    _, headers = await _seed_logged_in_user(client)
    user = db.query(User).filter(User.email == "e@e.co").one()
    wallet = db.query(Wallet).filter(Wallet.user_id == user.id).first()
    if wallet is None:
        wallet = Wallet(user_id=user.id)
        db.add(wallet)
    wallet.provider = WalletProvider.anchor
    db.add(
        AnchorAccount(
            user_id=user.id, status=AnchorAccountStatus.active, account_number="8000000001"
        )
    )
    db.commit()
    _put(db, "anchor_bank_out_enabled", "true")
    _put(db, "anchor_rollout", "staff")
    _put(db, "anchor_staff_user_ids", str(user.id) if listed else str(user.id)[::-1])
    return user, headers


@pytest.mark.asyncio
async def test_account_bank_disabled_for_unlisted_enabled_for_listed(client, db_session):
    user, headers = await _caller(client, db_session, listed=False)
    r = await client.get(ACCOUNT_URL, headers=headers)
    assert r.status_code == 200 and r.json()["data"] == {"enabled": False}
    _put(db_session, "anchor_staff_user_ids", str(user.id))
    r = await client.get(ACCOUNT_URL, headers=headers)
    assert r.json()["data"]["enabled"] is True


@pytest.mark.asyncio
async def test_kyc_config_flag_is_per_user(client, db_session):
    user, headers = await _caller(client, db_session, listed=False)
    r = await client.get("/api/v1/kyc/config", headers=headers)
    assert r.json()["data"]["anchor_enabled"] is False
    _put(db_session, "anchor_staff_user_ids", str(user.id))
    r = await client.get("/api/v1/kyc/config", headers=headers)
    assert r.json()["data"]["anchor_enabled"] is True


@pytest.mark.asyncio
async def test_transfers_503_for_unlisted_ok_for_listed(client, db_session):
    user, headers = await _caller(client, db_session, listed=False)
    r = await client.get(BANKS_URL, headers=headers)
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "PAYMENTS_UNAVAILABLE"
    r = await client.post(
        "/api/v1/transfers/p2p/lookup",
        json={"type": "phone", "value": "+2348012345678"},
        headers=headers,
    )
    assert r.status_code == 503
    _put(db_session, "anchor_staff_user_ids", str(user.id))
    r = await client.get(BANKS_URL, headers=headers)
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_wallet_bank_flag_follows_the_gate(client, db_session):
    user, headers = await _caller(client, db_session, listed=False)
    r = await client.get("/api/v1/wallet", headers=headers)
    assert r.json()["data"]["bank_transfers_enabled"] is False
    _put(db_session, "anchor_staff_user_ids", str(user.id))
    r = await client.get("/api/v1/wallet", headers=headers)
    assert r.json()["data"]["bank_transfers_enabled"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("listed", [False, True])
async def test_kyc_start_collects_profile_and_keeps_bvn_only_for_listed(
    client, db_session, listed
):
    user, headers = await _caller(client, db_session, listed=listed)
    user.kyc_level = KycLevel.tier_1
    user.date_of_birth = date(1990, 1, 1)
    db_session.commit()
    r = await client.post(
        "/api/v1/kyc/verify/start",
        json={"verification_type": "bvn", "id_number": BVN},
        headers=headers,
    )
    if listed:
        assert r.status_code == 422
        assert r.json()["error"]["code"] == "PROFILE_INCOMPLETE"
        assert db_session.query(KycRecord).count() == 0
    else:
        assert r.status_code == 200, r.text
        rec = db_session.query(KycRecord).one()
        assert rec.id_ciphertext is None


def test_p2p_blocked_when_recipient_not_listed(db_session):
    sender, listed, other = (make_user(db_session) for _ in range(3))
    _put(db_session, "anchor_rollout", "staff")
    _put(db_session, "anchor_staff_user_ids", f"{sender.id},{listed.id}")
    svc = P2PRecipientService(db_session, redis=None)
    assert svc.resolve_by_id(listed.id, sender.id).id == listed.id
    from app.services.p2p_errors import RecipientNotFound

    with pytest.raises(RecipientNotFound):
        svc.resolve_by_id(other.id, sender.id)
    with pytest.raises(RecipientNotFound):
        svc.resolve_by_phone(other.phone, sender.id)
    with pytest.raises(RecipientNotFound):
        svc.resolve_by_account_number(other.anchor_account.account_number, sender.id)


def test_guard_p2p_needs_both_parties(db_session):
    from app.integrations.anchor.fake import FakeAnchorClient
    from app.services.anchor_money_errors import PaymentsUnavailable
    from app.services.anchor_money_service import AnchorMoneyService

    a, b, c = (make_user(db_session) for _ in range(3))
    _put(db_session, "anchor_rollout", "staff")
    _put(db_session, "anchor_staff_user_ids", f"{a.id},{b.id}")
    money = AnchorMoneyService(db_session, FakeAnchorClient(), None)
    money.guard_p2p_enabled(a, b)
    with pytest.raises(PaymentsUnavailable):
        money.guard_p2p_enabled(a, c)
    with pytest.raises(PaymentsUnavailable):
        money.guard_p2p_enabled(c, a)
    with pytest.raises(PaymentsUnavailable):
        money.guard_enabled(c)
    money.guard_enabled(a)


async def test_webhook_and_sweeps_not_gated_by_rollout(env):
    """A staged credit for a listed user settles while the setting is off."""
    _put(env.db, "anchor_rollout", "off")
    _put(env.db, "anchor_staff_user_ids", str(env.user.id))
    rid = _row(env)
    assert await _sweep(env) == 1
    assert _status(env, rid).value == "completed"

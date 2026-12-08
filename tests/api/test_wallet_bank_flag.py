"""GET /wallet bank_transfers_enabled (L2)."""

# ruff: noqa: F811, F401
import pytest

from app.core.config import settings
from app.db.models._enums import WalletProvider
from app.db.models.app_setting import AppSetting
from app.db.models.user import User
from app.db.models.wallet import Wallet
from tests.api.test_bank_send import _sender, client
from tests.e2e.test_auth_full_flows import _seed_logged_in_user


async def _flag(client, headers) -> bool:
    r = await client.get("/api/v1/wallet", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["data"]["bank_transfers_enabled"]


@pytest.mark.asyncio
async def test_wallet_bank_flag_false_when_setting_absent(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _sender(db_session, switch=None)
    assert await _flag(client, headers) is False


@pytest.mark.asyncio
async def test_wallet_bank_flag_true_when_all_switches_on(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    _sender(db_session)
    assert await _flag(client, headers) is True


@pytest.mark.asyncio
async def test_wallet_bank_flag_false_for_each_switch_off_or_paystack(
    client, db_session, monkeypatch
):
    _, headers = await _seed_logged_in_user(client)
    user = _sender(db_session)
    assert await _flag(client, headers) is True
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", False)
    assert await _flag(client, headers) is False
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    db_session.add(AppSetting(key="anchor_money_out_enabled", value="false"))
    db_session.commit()
    assert await _flag(client, headers) is False
    db_session.query(AppSetting).filter_by(key="anchor_money_out_enabled").delete()
    db_session.query(AppSetting).filter_by(key="anchor_bank_out_enabled").update({"value": "false"})
    db_session.commit()
    assert await _flag(client, headers) is False
    db_session.query(AppSetting).filter_by(key="anchor_bank_out_enabled").update({"value": "true"})
    db_session.query(Wallet).filter_by(user_id=user.id).update({"provider": WalletProvider.paystack})
    db_session.commit()
    assert await _flag(client, headers) is False

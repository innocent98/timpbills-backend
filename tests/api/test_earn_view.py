"""GET /earn and POST /earn/tasks/{task_id}/claim (C4)."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.core.config import settings
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.services.transaction_service import TransactionService
from tests.api.test_earn_move import client  # noqa: F401  (shared app fixture)
from tests.e2e.test_auth_full_flows import _seed_logged_in_user


def _ready(db, *, email="e@e.co") -> User:
    """A verified account older than a day, with a wallet and one transfer this week."""
    user = db.query(User).filter(User.email == email).one()
    user.bvn_bidx = uuid.uuid4().hex
    user.created_at = datetime.now(UTC) - timedelta(days=3)
    if db.query(Wallet).filter(Wallet.user_id == user.id).first() is None:
        db.add(Wallet(user_id=user.id, balance=Decimal("0"), balance_cap=Decimal("50000")))
    svc = TransactionService(db=db)
    t = svc.create(
        user_id=user.id,
        type=TransactionType.bank_transfer,
        amount=Decimal("2000"),
        meta={"account_name": "Chidi Eze"},
    )
    svc.transition(t, to_status=TransactionStatus.processing, reason="t")
    svc.transition(t, to_status=TransactionStatus.success, reason="t")
    db.commit()
    return user


@pytest.mark.asyncio
async def test_get_earn_with_the_flags_off_shows_only_the_pot(client):  # noqa: F811
    _, headers = await _seed_logged_in_user(client)
    r = await client.get("/api/v1/earn", headers=headers)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["totals"]["total"] == "0.00" and data["can_move"] is False
    assert data["cashback_enabled"] is False and data["cashback_lines"] == []
    assert data["tasks_enabled"] is False and data["tasks"] == []
    assert data["referral"]["code"]


@pytest.mark.asyncio
async def test_claim_puts_the_reward_in_the_pot_once(client, db_session, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "TASKS_ENABLED", True)
    _, headers = await _seed_logged_in_user(client)
    _ready(db_session)
    r = await client.get("/api/v1/earn", headers=headers)
    assert r.json()["data"]["tasks"][0]["state"] == "claim"
    r = await client.post("/api/v1/earn/tasks/first_transfer/claim", headers=headers)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert (data["reward"], data["state"], data["totals"]["bonus"]) == ("50.00", "claimed", "50.00")
    again = await client.post("/api/v1/earn/tasks/first_transfer/claim", headers=headers)
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "EARN_TASK_ALREADY_CLAIMED"


@pytest.mark.asyncio
async def test_claim_errors_are_plain(client, monkeypatch):  # noqa: F811
    _, headers = await _seed_logged_in_user(client)
    off = await client.post("/api/v1/earn/tasks/first_transfer/claim", headers=headers)
    assert (off.status_code, off.json()["error"]["code"]) == (409, "EARN_TASKS_OFF")
    monkeypatch.setattr(settings, "TASKS_ENABLED", True)
    r = await client.post("/api/v1/earn/tasks/nope/claim", headers=headers)
    assert (r.status_code, r.json()["error"]["code"]) == (404, "EARN_TASK_NOT_FOUND")

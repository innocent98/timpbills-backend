"""Savings pocket routes and the wallet fields (plan Task P3).

Harness: a signed in user from the auth e2e seed, with an Anchor wallet of
₦100,000 (``_sender`` from the bank send tests) and a PIN token.
"""
# ruff: noqa: F811  (fixtures imported from the bank send module)

from decimal import Decimal
from uuid import uuid4

import pytest

from app.core.config import settings
from app.db.models._enums import UserAccessState, WalletProvider
from app.db.models.app_setting import AppSetting
from app.db.models.savings_pocket import SavingsPocket
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.services import app_version_gate
from tests.api.test_bank_send import _pin_token, _sender, client  # noqa: F401
from tests.e2e.test_auth_full_flows import _seed_logged_in_user

API = "/api/v1/pockets"


@pytest.fixture(autouse=True)
def _pockets_on(monkeypatch):
    monkeypatch.setattr(settings, "POCKETS_ENABLED", True)


async def _setup(client, db, balance="100000.00"):
    _, headers = await _seed_logged_in_user(client)
    user = _sender(db, balance=balance)
    pin = await _pin_token(client, headers)
    return user, headers, pin


def _key(headers, key=None):
    return {**headers, "Idempotency-Key": key or str(uuid4())}


def _pin(headers, pin, key=None):
    return {**_key(headers, key), "X-Pin-Token": pin}


def _err(r):
    return r.json()["error"]


async def _create(client, headers, name="Rent", target="50000", colour="green"):
    r = await client.post(
        API, json={"name": name, "target_amount": target, "colour": colour}, headers=_key(headers)
    )
    assert r.status_code == 201, r.text
    return r.json()["data"]["pocket"]


async def test_create_returns_201_with_the_pocket(client, db_session):
    _u, headers, _pin_t = await _setup(client, db_session)
    p = await _create(client, headers, name="  School  fees ", target=20000, colour="violet")
    assert p["name"] == "School fees"
    assert p["colour"] == "violet" and p["colour_hex"] == "#5B3FE6"
    assert (p["balance"], p["target_amount"], p["left_to_save"]) == ("0.00", "20000.00", "20000.00")
    assert (p["progress_percent"], p["goal_reached"], p["status"]) == (0, False, "open")


async def test_create_replay_same_key_makes_one_pocket(client, db_session):
    user, headers, _p = await _setup(client, db_session)
    hdrs = _key(headers, "same-create")
    body = {"name": "Rent", "target_amount": "5000", "colour": "green"}
    first = await client.post(API, json=body, headers=hdrs)
    again = await client.post(API, json=body, headers=hdrs)
    assert first.status_code == again.status_code == 201
    assert first.json()["data"] == again.json()["data"]
    assert db_session.query(SavingsPocket).filter_by(user_id=user.id).count() == 1
    other = await client.post(API, json={**body, "name": "Other"}, headers=hdrs)
    assert other.status_code == 409 and _err(other)["code"] == "IDEMPOTENCY_CONFLICT"


@pytest.mark.parametrize(
    "body,status,code",
    [
        ({"name": "R", "target_amount": "5000", "colour": "green"}, 400, "POCKET_NAME_INVALID"),
        ({"target_amount": "5000", "colour": "green"}, 400, "POCKET_NAME_INVALID"),
        ({"name": "Rent", "target_amount": "999", "colour": "green"}, 400, "POCKET_TARGET_TOO_LOW"),
        ({"name": "Rent", "target_amount": "abc", "colour": "green"}, 400, "POCKET_TARGET_INVALID"),
        ({"name": "Rent", "target_amount": "5000", "colour": "blue"}, 400, "POCKET_COLOUR_INVALID"),
    ],
)
async def test_create_errors(client, db_session, body, status, code):
    _u, headers, _p = await _setup(client, db_session)
    r = await client.post(API, json=body, headers=_key(headers))
    assert r.status_code == status and _err(r)["code"] == code
    assert "-" not in _err(r)["message"]


async def test_create_needs_idempotency_key(client, db_session):
    _u, headers, _p = await _setup(client, db_session)
    r = await client.post(
        API, json={"name": "Rent", "target_amount": "5000", "colour": "green"}, headers=headers
    )
    assert r.status_code == 400 and _err(r)["code"] == "IDEMPOTENCY_KEY_REQUIRED"


async def test_limit_reached_409(client, db_session):
    _u, headers, _p = await _setup(client, db_session)
    db_session.add(AppSetting(key="pockets_max_open", value="1"))
    db_session.commit()
    await _create(client, headers)
    r = await client.post(
        API, json={"name": "Two", "target_amount": "5000", "colour": "ink"}, headers=_key(headers)
    )
    assert r.status_code == 409 and _err(r)["code"] == "POCKET_LIMIT_REACHED"
    listing = (await client.get(API, headers=headers)).json()["data"]
    assert listing["can_create"] is False and listing["max_pockets"] == 1


async def test_list_feeds_the_screen(client, db_session):
    _u, headers, pin = await _setup(client, db_session)
    empty = (await client.get(API, headers=headers)).json()["data"]
    assert empty == {
        "enabled": True,
        "total_saved": "0.00",
        "available_balance": "100000.00",
        "pocket_count": 0,
        "max_pockets": 10,
        "can_create": True,
        "min_deposit": "100.00",
        "min_target": "1000.00",
        "lock_rules": {
            "min_days": 7,
            "max_months": 24,
            "cooling_hours": 48,
            "break_cooldown_hours": 24,
        },
        "target_date_rules": {"min_days": 1, "max_years": 10},
        "pockets": [],
    }
    a = await _create(client, headers, name="Rent", target="10000")
    await _create(client, headers, name="Phone", target="5000", colour="pink")
    r = await client.post(
        f"{API}/{a['id']}/deposits", json={"amount": "2500"}, headers=_pin(headers, pin)
    )
    assert r.status_code == 201
    data = (await client.get(API, headers=headers)).json()["data"]
    assert (data["total_saved"], data["available_balance"], data["pocket_count"]) == (
        "2500.00",
        "97500.00",
        2,
    )
    assert [p["name"] for p in data["pockets"]] == ["Rent", "Phone"]
    assert data["pockets"][0]["progress_percent"] == 25


async def test_deposit_201_shape_and_pin_required_for_deposit_not_withdrawal(client, db_session):
    _u, headers, pin = await _setup(client, db_session)
    p = await _create(client, headers, target="1000")
    no_pin = await client.post(
        f"{API}/{p['id']}/deposits", json={"amount": "1000"}, headers=_key(headers)
    )
    assert no_pin.status_code == 401 and _err(no_pin)["code"] == "PIN_TOKEN_REQUIRED"
    r = await client.post(
        f"{API}/{p['id']}/deposits", json={"amount": 1000}, headers=_pin(headers, pin)
    )
    assert r.status_code == 201, r.text
    data = r.json()["data"]
    assert data["moved"] == "1000.00" and data["available_balance"] == "99000.00"
    assert data["pocket"]["goal_reached"] is True and data["pocket"]["progress_percent"] == 100
    assert data["pocket"]["left_to_save"] == "0.00"
    assert data["transaction"]["type"] == "pocket_deposit"
    assert data["transaction"]["status"] == "success"
    out = await client.post(
        f"{API}/{p['id']}/withdrawals", json={"amount": "400"}, headers=_key(headers)
    )
    assert out.status_code == 201, out.text
    assert out.json()["data"]["transaction"]["type"] == "pocket_withdrawal"
    assert out.json()["data"]["pocket"]["balance"] == "600.00"


async def test_deposit_replay_same_key_moves_once(client, db_session):
    user, headers, pin = await _setup(client, db_session)
    p = await _create(client, headers)
    hdrs = _pin(headers, pin, "dep-same")
    first = await client.post(f"{API}/{p['id']}/deposits", json={"amount": "700"}, headers=hdrs)
    again = await client.post(f"{API}/{p['id']}/deposits", json={"amount": "700"}, headers=hdrs)
    assert first.status_code == again.status_code == 201
    a, b = first.json()["data"], again.json()["data"]
    assert a["transaction"]["reference"] == b["transaction"]["reference"]
    db_session.expire_all()
    assert db_session.query(Wallet).filter_by(user_id=user.id).one().pockets_total == Decimal("700")
    diff = await client.post(f"{API}/{p['id']}/deposits", json={"amount": "800"}, headers=hdrs)
    assert diff.status_code == 409 and _err(diff)["code"] == "POCKET_KEY_REUSED"


@pytest.mark.parametrize(
    "amount,status,code",
    [
        ("99", 400, "POCKET_AMOUNT_TOO_LOW"),
        ("0", 400, "POCKET_AMOUNT_INVALID"),
        ("12.345", 400, "POCKET_AMOUNT_INVALID"),
        ("100000.01", 402, "INSUFFICIENT_BALANCE"),
    ],
)
async def test_deposit_errors(client, db_session, amount, status, code):
    _u, headers, pin = await _setup(client, db_session)
    p = await _create(client, headers)
    r = await client.post(
        f"{API}/{p['id']}/deposits", json={"amount": amount}, headers=_pin(headers, pin)
    )
    assert r.status_code == status and _err(r)["code"] == code


async def test_withdraw_all_without_body_and_errors(client, db_session):
    _u, headers, pin = await _setup(client, db_session)
    p = await _create(client, headers)
    await client.post(
        f"{API}/{p['id']}/deposits", json={"amount": "300"}, headers=_pin(headers, pin)
    )
    over = await client.post(
        f"{API}/{p['id']}/withdrawals", json={"amount": "300.01"}, headers=_key(headers)
    )
    assert over.status_code == 422 and _err(over)["code"] == "POCKET_AMOUNT_ABOVE_BALANCE"
    r = await client.post(f"{API}/{p['id']}/withdrawals", headers=_key(headers))
    assert r.status_code == 201 and r.json()["data"]["moved"] == "300.00"
    empty = await client.post(f"{API}/{p['id']}/withdrawals", json={}, headers=_key(headers))
    assert empty.status_code == 422 and _err(empty)["code"] == "POCKET_EMPTY"


async def test_get_one_with_entries(client, db_session):
    _u, headers, pin = await _setup(client, db_session)
    p = await _create(client, headers)
    await client.post(
        f"{API}/{p['id']}/deposits", json={"amount": "500"}, headers=_pin(headers, pin)
    )
    await client.post(f"{API}/{p['id']}/withdrawals", json={"amount": "200"}, headers=_key(headers))
    data = (await client.get(f"{API}/{p['id']}", headers=headers)).json()["data"]
    assert data["pocket"]["balance"] == "300.00"
    assert [(e["kind"], e["amount"], e["pocket_balance_after"]) for e in data["entries"]] == [
        ("withdrawal", "200.00", "300.00"),
        ("deposit", "500.00", "500.00"),
    ]
    assert all(e["reference"] for e in data["entries"])


async def test_patch_updates_fields(client, db_session):
    _u, headers, _p = await _setup(client, db_session)
    p = await _create(client, headers)
    r = await client.patch(
        f"{API}/{p['id']}", json={"name": "New rent", "colour": "amber"}, headers=headers
    )
    assert r.status_code == 200
    assert (r.json()["data"]["pocket"]["name"], r.json()["data"]["pocket"]["colour"]) == (
        "New rent",
        "amber",
    )
    bad = await client.patch(f"{API}/{p['id']}", json={"target_amount": "10"}, headers=headers)
    assert bad.status_code == 400 and _err(bad)["code"] == "POCKET_TARGET_TOO_LOW"


async def test_delete_moves_money_back(client, db_session):
    user, headers, pin = await _setup(client, db_session)
    p = await _create(client, headers)
    await client.post(
        f"{API}/{p['id']}/deposits", json={"amount": "1500"}, headers=_pin(headers, pin)
    )
    r = await client.delete(f"{API}/{p['id']}", headers=headers)
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["moved_to_balance"] == "1500.00" and data["available_balance"] == "100000.00"
    assert data["pocket"]["status"] == "closed"
    gone = await client.get(f"{API}/{p['id']}", headers=headers)
    assert gone.status_code == 409 and _err(gone)["code"] == "POCKET_CLOSED"
    again = await client.delete(f"{API}/{p['id']}", headers=headers)
    assert again.status_code == 409


async def test_delete_empty_pocket_has_no_transaction(client, db_session):
    _user, headers, _pin_tok = await _setup(client, db_session)
    p = await _create(client, headers)
    r = await client.delete(f"{API}/{p['id']}", headers=headers)
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["moved_to_balance"] == "0.00" and data["transaction"] is None
    assert data["pocket"]["status"] == "closed"


async def test_other_users_pocket_is_404(client, db_session):
    _u, headers, pin = await _setup(client, db_session)
    stranger = SavingsPocket(
        user_id=(await _other_user(db_session)).id,
        name="Theirs",
        target_amount=Decimal("5000"),
        colour="ink",
    )
    db_session.add(stranger)
    db_session.commit()
    for method, url, kw in (
        ("get", f"{API}/{stranger.id}", {}),
        ("patch", f"{API}/{stranger.id}", {"json": {"name": "Mine"}}),
        ("post", f"{API}/{stranger.id}/deposits", {"json": {"amount": "100"}}),
        ("post", f"{API}/{stranger.id}/withdrawals", {"json": {}}),
        ("delete", f"{API}/{stranger.id}", {}),
    ):
        r = await getattr(client, method)(url, headers=_pin(headers, pin), **kw)
        assert r.status_code == 404 and _err(r)["code"] == "POCKET_NOT_FOUND", (method, url)
    missing = await client.get(f"{API}/{uuid4()}", headers=headers)
    assert missing.status_code == 404


async def _other_user(db):
    u = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Other",
        password_hash="x",
    )
    db.add(u)
    db.commit()
    return u


async def test_feature_flag_off_returns_403(client, db_session, monkeypatch):
    _u, headers, pin = await _setup(client, db_session)
    p = await _create(client, headers)
    await client.post(
        f"{API}/{p['id']}/deposits", json={"amount": "500"}, headers=_pin(headers, pin)
    )
    monkeypatch.setattr(settings, "POCKETS_ENABLED", False)
    r = await client.post(
        API, json={"name": "Two", "target_amount": "5000", "colour": "ink"}, headers=_key(headers)
    )
    assert r.status_code == 403 and _err(r)["code"] == "FEATURE_DISABLED"
    dep = await client.post(
        f"{API}/{p['id']}/deposits", json={"amount": "500"}, headers=_pin(headers, pin)
    )
    assert dep.status_code == 403 and _err(dep)["code"] == "FEATURE_DISABLED"
    patch = await client.patch(f"{API}/{p['id']}", json={"name": "X y"}, headers=headers)
    assert patch.status_code == 403
    listing = (await client.get(API, headers=headers)).json()["data"]
    assert listing["enabled"] is False and listing["can_create"] is False
    assert listing["total_saved"] == "500.00"
    out = await client.post(f"{API}/{p['id']}/withdrawals", headers=_key(headers))
    assert out.status_code == 201
    wallet = (await client.get("/api/v1/wallet", headers=headers)).json()["data"]
    assert wallet["pockets_enabled"] is False


async def test_old_build_gets_426(client, db_session):
    _u, headers, pin = await _setup(client, db_session)
    p = await _create(client, headers)
    db_session.merge(AppSetting(key="min_app_build_android", value="50"))
    db_session.merge(AppSetting(key="min_app_build_ios", value="50"))
    db_session.commit()
    app_version_gate.clear_cache()
    try:
        old = {**_pin(headers, pin), "X-App-Version": "1.0.0+12", "X-App-Platform": "android"}
        r = await client.post(f"{API}/{p['id']}/deposits", json={"amount": "500"}, headers=old)
        assert r.status_code == 426 and _err(r)["code"] == "APP_UPDATE_REQUIRED"
        listing = await client.get(API, headers=old)
        assert listing.status_code == 200  # reads are not gated (N10)
    finally:
        app_version_gate.clear_cache()


async def test_paystack_wallet_gets_pockets_not_available(client, db_session):
    user, headers, _p = await _setup(client, db_session)
    db_session.query(Wallet).filter_by(user_id=user.id).update(
        {"provider": WalletProvider.paystack}
    )
    db_session.commit()
    r = await client.post(
        API,
        json={"name": "Rent", "target_amount": "5000", "colour": "green"},
        headers=_key(headers),
    )
    assert r.status_code == 403 and _err(r)["code"] == "POCKETS_NOT_AVAILABLE"
    listing = (await client.get(API, headers=headers)).json()["data"]
    assert listing["enabled"] is False


async def test_restricted_user_moves_both_ways(client, db_session):
    user, headers, pin = await _setup(client, db_session)
    p = await _create(client, headers)
    db_session.query(User).filter_by(id=user.id).update(
        {"access_state": UserAccessState.restricted}
    )
    db_session.commit()
    dep = await client.post(
        f"{API}/{p['id']}/deposits", json={"amount": "500"}, headers=_pin(headers, pin)
    )
    assert dep.status_code == 201, dep.text
    out = await client.post(f"{API}/{p['id']}/withdrawals", headers=_key(headers))
    assert out.status_code == 201


async def test_wallet_balance_still_whole_account(client, db_session):
    _u, headers, pin = await _setup(client, db_session)
    p = await _create(client, headers)
    await client.post(
        f"{API}/{p['id']}/deposits", json={"amount": "4000"}, headers=_pin(headers, pin)
    )
    data = (await client.get("/api/v1/wallet", headers=headers)).json()["data"]
    assert data["balance"] == "100000.00"


async def test_wallet_returns_available_and_pockets_total(client, db_session):
    _u, headers, pin = await _setup(client, db_session)
    p = await _create(client, headers)
    await client.post(
        f"{API}/{p['id']}/deposits", json={"amount": "4000"}, headers=_pin(headers, pin)
    )
    data = (await client.get("/api/v1/wallet", headers=headers)).json()["data"]
    assert data["available_balance"] == "96000.00"
    assert data["pockets_total"] == "4000.00"
    assert data["amount_on_hold"] == "0.00"
    assert data["pockets_enabled"] is True


async def test_silent_hold_not_inferable_from_pocket_screens(client, db_session):
    """A hold placed with notify off never shows in any ``available_balance``
    the customer sees, and a deposit (free and reversible) cannot measure it:
    it is capped by the shown figure. Spending is still stopped."""
    from app.core.security import hash_password
    from app.db.models.admin_user import AdminRole, AdminUser
    from app.services.wallet_hold_service import WalletHoldService

    user, headers, pin = await _setup(client, db_session)
    p = await _create(client, headers)
    comp = AdminUser(
        email="c@x.co", password_hash=hash_password("pw"), full_name="C", role=AdminRole.compliance
    )
    db_session.add(comp)
    db_session.commit()
    WalletHoldService.place(
        db_session,
        actor=comp,
        user_id=user.id,
        amount="99000.00",
        reason_code="transfer_recall",
        note="x",
        notify=False,
        notify_off_reason="recipient under police order",
    )
    db_session.commit()
    listing = (await client.get(API, headers=headers)).json()["data"]
    assert listing["available_balance"] == "100000.00"
    r = await client.post(
        f"{API}/{p['id']}/deposits", json={"amount": "2000"}, headers=_pin(headers, pin)
    )
    assert r.status_code == 201
    assert r.json()["data"]["available_balance"] == "98000.00"
    wallet = (await client.get("/api/v1/wallet", headers=headers)).json()["data"]
    assert wallet["available_balance"] == "98000.00" and wallet["amount_on_hold"] == "0.00"
    # The true spendable figure is zero: the hold still stops every spend.
    from app.services.wallet_service import WalletService

    db_session.expire_all()
    assert WalletService(db=db_session).available_balance(user_id=user.id) == 0


async def test_history_labels_saved_to_and_moved_from(client, db_session):
    """Decision P15: History lists pocket moves with a backend label; the
    detail carries it too, and ops flags never reach the customer."""
    _user, headers, pin = await _setup(client, db_session)
    p = await _create(client, headers)
    dep = await client.post(
        f"{API}/{p['id']}/deposits", json={"amount": "1500"}, headers=_pin(headers, pin)
    )
    await client.patch(f"{API}/{p['id']}", json={"name": "House rent"}, headers=headers)
    wd = await client.post(
        f"{API}/{p['id']}/withdrawals",
        json={"amount": "500"},
        headers={**headers, "Idempotency-Key": "wd-label"},
    )
    r = await client.get("/api/v1/transactions", headers=headers)
    assert r.status_code == 200
    labels = {i["reference"]: i["label"] for i in r.json()["data"]["items"]}
    dep_ref = dep.json()["data"]["transaction"]["reference"]
    wd_ref = wd.json()["data"]["transaction"]["reference"]
    # Each row keeps the name the pocket had when the money moved.
    assert labels[dep_ref] == f"Saved to {p['name']}"
    assert labels[wd_ref] == "Moved from House rent"
    assert all(v is None for k, v in labels.items() if k not in (dep_ref, wd_ref))
    detail = (await client.get(f"/api/v1/transactions/{wd_ref}", headers=headers)).json()["data"]
    assert detail["label"] == "Moved from House rent" and detail["type"] == "pocket_withdrawal"
    assert "ops_alerts" not in detail["meta"] and "needs_ops_review" not in detail["meta"]

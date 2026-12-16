"""Admin Anchor balance drift list, acknowledge, and the user-detail fields."""

from datetime import UTC, datetime

import pytest

from app.db.models._enums import WalletProvider
from app.db.models.admin_user import AdminUser
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_balance_drift import AnchorBalanceDrift, DriftStatus
from app.db.models.user import User
from app.db.models.wallet import Wallet

LIST = "/api/v1/admin/anchor/drifts"
NOW = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)


def _user(db, n=1):
    u = User(email=f"d{n}@x.com", phone=f"+234803000010{n}", full_name="Ada", password_hash="x")
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _drift(db, user, status=DriftStatus.open, *, anchor=150_000, mirror=100_000, passes=3):
    acct = db.query(AnchorAccount).filter_by(user_id=user.id).first()
    if acct is None:
        acct = AnchorAccount(user_id=user.id, status=AnchorAccountStatus.active)
        db.add(acct)
        db.commit()
    d = AnchorBalanceDrift(
        user_id=user.id,
        anchor_account_id=acct.id,
        status=status,
        anchor_available_kobo=anchor,
        mirror_kobo=mirror,
        diff_kobo=anchor - mirror,
        first_seen_at=NOW,
        last_seen_at=NOW,
        passes=passes,
    )
    db.add(d)
    db.commit()
    db.refresh(d)
    return d


@pytest.mark.asyncio
async def test_list_defaults_to_open_and_filters(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin()
    u1, u2, u3 = _user(db, 1), _user(db, 2), _user(db, 3)
    _drift(db, u1, DriftStatus.open)
    _drift(db, u2, DriftStatus.suspect, passes=1)
    _drift(db, u3, DriftStatus.cleared)

    r = await client.get(LIST)
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["total"] == 1
    item = data["items"][0]
    assert item["user_email"] == "d1@x.com"
    assert item["status"] == "open"
    assert item["anchor_available"] == "1500.00"
    assert item["mirror"] == "1000.00"
    assert item["diff"] == "500.00"
    assert item["passes"] == 3
    assert item["note"] is None
    assert {"id", "user_id", "first_seen_at", "last_seen_at"} <= set(item)

    r = await client.get(LIST, params={"status": "suspect"})
    assert [i["user_email"] for i in r.json()["data"]["items"]] == ["d2@x.com"]
    r = await client.get(LIST, params={"status": "cleared"})
    assert r.json()["data"]["total"] == 1


@pytest.mark.asyncio
async def test_list_bad_status_400(admin_ctx, login_admin):
    client, _, _ = admin_ctx
    await login_admin()
    r = await client.get(LIST, params={"status": "bogus"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "INVALID_FILTER"


@pytest.mark.asyncio
async def test_list_requires_admin(admin_ctx):
    client, _, _ = admin_ctx
    r = await client.get(LIST)
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_acknowledge_happy_path_records_admin(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin()
    d = _drift(db, _user(db))
    r = await client.post(
        f"{LIST}/{d.id}/acknowledge",
        json={"note": "Anchor confirmed timing delta"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "acknowledged"
    db.expire_all()
    row = db.get(AnchorBalanceDrift, d.id)
    assert row.status is DriftStatus.acknowledged
    admin = db.query(AdminUser).first()
    assert row.acknowledged_by == admin.id
    assert row.acknowledged_at is not None
    assert row.note == "Anchor confirmed timing delta"

    # Leaves the open list, and a fresh live row is allowed afterwards.
    assert (await client.get(LIST)).json()["data"]["total"] == 0
    _drift(db, db.get(User, d.user_id), DriftStatus.suspect, passes=1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status", [DriftStatus.suspect, DriftStatus.acknowledged, DriftStatus.cleared]
)
async def test_acknowledge_non_open_409(admin_ctx, login_admin, status):
    client, db, _ = admin_ctx
    csrf = await login_admin()
    d = _drift(db, _user(db), status)
    r = await client.post(
        f"{LIST}/{d.id}/acknowledge", json={"note": "checking"}, headers={"X-CSRF-Token": csrf}
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "DRIFT_NOT_OPEN"


@pytest.mark.asyncio
async def test_acknowledge_unknown_404_and_note_validation(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin()
    h = {"X-CSRF-Token": csrf}
    r = await client.post(f"{LIST}/not-a-uuid/acknowledge", json={"note": "checking"}, headers=h)
    assert r.status_code == 404
    d = _drift(db, _user(db))
    for bad in ("ab", "x" * 501):
        r = await client.post(f"{LIST}/{d.id}/acknowledge", json={"note": bad}, headers=h)
        assert r.status_code == 422


@pytest.mark.asyncio
async def test_acknowledge_requires_admin_and_csrf(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    d = _drift(db, _user(db))
    r = await client.post(f"{LIST}/{d.id}/acknowledge", json={"note": "checking"})
    assert r.status_code == 401
    await login_admin()
    r = await client.post(f"{LIST}/{d.id}/acknowledge", json={"note": "checking"})
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_user_detail_anchor_block_has_provider_and_open_drift(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin()
    u = _user(db)
    db.add(Wallet(user_id=u.id, provider=WalletProvider.anchor))
    db.commit()
    suspect = _drift(db, u, DriftStatus.suspect, passes=1)
    block = (await client.get(f"/api/v1/admin/users/{u.id}")).json()["data"]["anchor"]
    assert block["wallet_provider"] == "anchor"
    assert block["open_drift"] is None
    suspect.status = DriftStatus.open
    db.commit()
    block = (await client.get(f"/api/v1/admin/users/{u.id}")).json()["data"]["anchor"]
    assert block["open_drift"] == "500.00"

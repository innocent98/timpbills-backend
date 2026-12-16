"""Admin migration list (L20) and the user-detail ``migration`` block."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.db.models._enums import MigrationStatus
from app.db.models.anchor_wallet_migration import AnchorWalletMigration
from app.db.models.user import User
from app.db.models.wallet import Wallet

LIST = "/api/v1/admin/anchor/migrations"


def _user(db, n):
    u = User(
        email=f"mig{n}@secret.example",
        phone=f"+23480300003{n:02d}",
        full_name=f"Private Person{n}",
        password_hash="x",
    )
    db.add(u)
    db.commit()
    db.add(Wallet(user_id=u.id, balance=Decimal("0")))
    db.commit()
    db.refresh(u)
    return u


def _mig(db, user, status, *, kobo=150_000, attempts=0, age_s=0, completed=False):
    created = datetime.now(UTC) - timedelta(seconds=age_s)
    row = AnchorWalletMigration(
        user_id=user.id,
        amount_kobo=kobo,
        status=status,
        attempts=attempts,
        created_at=created,
        completed_at=created if completed else None,
    )
    db.add(row)
    db.commit()
    return row


@pytest.mark.asyncio
async def test_admin_list_no_pii(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin()
    u1, u2 = _user(db, 1), _user(db, 2)
    _mig(db, u1, MigrationStatus.needs_ops, attempts=12, age_s=3600)
    _mig(db, u2, MigrationStatus.completed, kobo=0, age_s=60, completed=True)
    r = await client.get(LIST)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["total"] == 2 and data["limit"] == 20 and data["offset"] == 0
    first = data["items"][0]  # newest first
    assert first["status"] == "completed" and first["amount_kobo"] == 0
    assert first["completed_at"] is not None and 50 <= first["age_seconds"] <= 120
    second = data["items"][1]
    assert second["status"] == "needs_ops" and second["attempts"] == 12
    assert second["amount_kobo"] == 150_000 and second["completed_at"] is None
    assert second["user_id"] == str(u1.id)
    assert {"id", "user_id", "amount_kobo", "status", "attempts", "age_seconds"} <= set(first)
    # ids and kobo only: nothing that identifies a person.
    for needle in ("secret.example", "Private Person", "+2348030000", "email", "phone", "name"):
        assert needle not in r.text


@pytest.mark.asyncio
async def test_status_filter_and_paging(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin()
    for i, st in enumerate(
        [MigrationStatus.staged, MigrationStatus.retrying, MigrationStatus.retrying,
         MigrationStatus.needs_ops]
    ):
        _mig(db, _user(db, i), st, age_s=10 * (i + 1))
    for st, n in (("retrying", 2), ("staged", 1), ("needs_ops", 1), ("completed", 0)):
        r = await client.get(LIST, params={"status": st})
        assert r.status_code == 200 and r.json()["data"]["total"] == n, st
    r = await client.get(LIST, params={"limit": 2, "offset": 2})
    data = r.json()["data"]
    assert data["total"] == 4 and len(data["items"]) == 2 and data["offset"] == 2


@pytest.mark.asyncio
async def test_bad_status_400_and_requires_admin(admin_ctx, login_admin):
    client, _, _ = admin_ctx
    assert (await client.get(LIST)).status_code == 401
    await login_admin()
    r = await client.get(LIST, params={"status": "bogus"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_FILTER"


@pytest.mark.asyncio
async def test_user_detail_carries_migration_block(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin()
    moved, plain = _user(db, 1), _user(db, 2)
    _mig(db, moved, MigrationStatus.completed, kobo=250_000, attempts=3, completed=True)
    r = await client.get(f"/api/v1/admin/users/{moved.id}")
    assert r.status_code == 200, r.text
    m = r.json()["data"]["migration"]
    assert set(m) == {"status", "amount_kobo", "attempts", "completed_at"}
    assert m["status"] == "completed" and m["amount_kobo"] == 250_000 and m["attempts"] == 3
    assert m["completed_at"] is not None
    r = await client.get(f"/api/v1/admin/users/{plain.id}")
    assert r.json()["data"]["migration"] is None

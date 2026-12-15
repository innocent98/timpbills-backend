"""Admin read of a user's savings pockets (plan Task P5)."""

import uuid
from decimal import Decimal

import pytest

from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_user import AdminRole
from app.db.models.savings_pocket import SavingsPocket
from app.db.models.savings_pocket_entry import SavingsPocketEntry
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet

API = "/api/v1/admin"


def _user(db, *, balance="5000.00", pockets_total="700.00"):
    u = User(
        email=f"c{uuid.uuid4().hex[:6]}@x.com",
        phone=f"+23480{uuid.uuid4().int % 10**8:08d}",
        full_name="Customer Person",
        password_hash="x",
        kyc_level=KycLevel.tier_2,
    )
    db.add(u)
    db.commit()
    db.add(
        Wallet(
            user_id=u.id,
            balance=Decimal(balance),
            balance_cap=Decimal("500000.00"),
            pockets_total=Decimal(pockets_total),
        )
    )
    db.commit()
    return u


def _pocket(db, u, name, balance, entries, status="open"):
    p = SavingsPocket(
        user_id=u.id,
        name=name,
        target_amount=Decimal("5000.00"),
        colour="green",
        balance=Decimal(balance),
        status=status,
    )
    db.add(p)
    db.flush()
    after = Decimal("0")
    for kind, amount in entries:
        after += Decimal(amount) if kind == "deposit" else -Decimal(amount)
        db.add(
            SavingsPocketEntry(
                pocket_id=p.id,
                user_id=u.id,
                kind=kind,
                amount=Decimal(amount),
                pocket_balance_after=after,
            )
        )
    db.commit()
    return p


def _audit(db):
    db.expire_all()
    return db.query(AdminAuditLog).order_by(AdminAuditLog.id).all()


@pytest.mark.asyncio
async def test_admin_pockets_needs_users_view(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin(role=AdminRole.finance)  # the role without users.view
    u = _user(db)
    r = await client.get(f"{API}/users/{u.id}/pockets")
    assert r.status_code == 403 and r.json()["error"]["code"] == "ADMIN_FORBIDDEN"


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [AdminRole.support, AdminRole.compliance])
async def test_admin_pockets_read_audited(admin_ctx, login_admin, role):
    client, db, _ = admin_ctx
    await login_admin(role=role)
    u = _user(db)
    rent = _pocket(db, u, "Rent", "700.00", [("deposit", "1000"), ("withdrawal", "300")])
    _pocket(db, u, "Phone", "0.00", [("deposit", "200"), ("close", "200")], status="closed")
    before = len(_audit(db))
    r = await client.get(f"{API}/users/{u.id}/pockets")
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert (data["balance"], data["pockets_total"], data["open_pockets_total"]) == (
        "5000.00",
        "700.00",
        "700.00",
    )
    assert data["total_matches_pockets"] is True and data["within_balance"] is True
    assert "available_balance" not in data  # never a figure a silent hold shows through
    assert [p["name"] for p in data["pockets"]] == ["Rent", "Phone"]
    first = data["pockets"][0]
    assert first["id"] == str(rent.id) and first["matches_entries"] is True
    assert [e["kind"] for e in first["entries"]] == ["withdrawal", "deposit"]
    assert data["pockets"][1]["status"] == "closed"
    rows = _audit(db)[before:]
    assert [(x.action, x.target_type, x.target_id) for x in rows] == [
        ("user.pockets_view", "user", str(u.id))
    ]


@pytest.mark.asyncio
async def test_admin_pockets_shows_a_drifted_ledger(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin(role=AdminRole.compliance)
    u = _user(db, balance="500.00", pockets_total="900.00")
    _pocket(db, u, "Rent", "800.00", [("deposit", "1000"), ("shortfall", "100")])
    data = (await client.get(f"{API}/users/{u.id}/pockets")).json()["data"]
    assert data["total_matches_pockets"] is False and data["within_balance"] is False
    assert data["pockets"][0]["matches_entries"] is False
    assert data["pockets"][0]["entries_total"] == "900.00"


@pytest.mark.asyncio
async def test_admin_pockets_unknown_user_404_not_audited(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin(role=AdminRole.superadmin)
    before = len(_audit(db))
    for uid in (uuid.uuid4(), "not-a-uuid"):
        r = await client.get(f"{API}/users/{uid}/pockets")
        assert r.status_code == 404 and r.json()["error"]["code"] == "USER_NOT_FOUND"
    assert len(_audit(db)) == before


@pytest.mark.asyncio
async def test_admin_pockets_user_without_pockets(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin(role=AdminRole.support)
    u = _user(db, pockets_total="0.00")
    data = (await client.get(f"{API}/users/{u.id}/pockets")).json()["data"]
    assert data["pockets"] == [] and data["total_matches_pockets"] is True


@pytest.mark.asyncio
async def test_admin_pockets_shows_why_money_cannot_move_back(admin_ctx, login_admin):
    from datetime import UTC, datetime, timedelta

    client, db, _ = admin_ctx
    await login_admin(role=AdminRole.support)
    u = _user(db)
    plain = _pocket(db, u, "Plain", "100.00", [("deposit", "100")])
    locked = _pocket(db, u, "Locked", "300.00", [("deposit", "300")])
    day = (datetime.now(UTC) + timedelta(days=30)).date()
    locked.lock_until = day
    db.commit()
    data = (await client.get(f"{API}/users/{u.id}/pockets")).json()["data"]
    by_id = {p["id"]: p for p in data["pockets"]}
    assert by_id[str(plain.id)]["lock_state"] == "none"
    assert by_id[str(plain.id)]["lock_until"] is None
    assert by_id[str(locked.id)]["lock_state"] == "locked"
    assert by_id[str(locked.id)]["lock_until"] == day.isoformat()
    assert by_id[str(locked.id)]["lock_break_ready_at"] is None

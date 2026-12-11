"""Admin watch list and screening routes (AML plan 4.7, Task 10)."""

import pytest

from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.screening_result import ScreeningResult
from app.db.models.watchlist_entry import WatchlistEntry

API = "/api/v1/admin/aml"


def _h(csrf):
    return {"X-CSRF-Token": csrf}


@pytest.mark.asyncio
async def test_add_is_202_approval_with_masked_value(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="comp@x.com", role=AdminRole.compliance)

    r = await client.post(
        f"{API}/watchlist",
        json={
            "kind": "account",
            "value": "0123456789",
            "list_type": "law_enforcement",
            "note": "police letter",
            "subject": "Case 12",
            "reason": "police letter",
        },
        headers=_h(csrf),
    )

    assert r.status_code == 202, r.text
    body = r.json()["data"]
    assert body["approval_required"] is True
    assert body["approval"]["action_type"] == "watchlist.add"
    assert "0123456789" not in r.text
    assert db.query(WatchlistEntry).count() == 0
    stored = db.query(AdminApproval).one().payload
    assert stored["display"].endswith("6789") and "0123456789" not in str(stored)


@pytest.mark.asyncio
async def test_add_rejects_a_bad_value(admin_ctx, login_admin):
    client, _db, _ = admin_ctx
    csrf = await login_admin(email="comp@x.com", role=AdminRole.compliance)
    r = await client.post(
        f"{API}/watchlist",
        json={
            "kind": "account",
            "value": "12",
            "list_type": "internal",
            "note": "abc",
            "reason": "abc",
        },
        headers=_h(csrf),
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "WATCHLIST_INVALID"


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [AdminRole.support, AdminRole.finance])
async def test_support_and_finance_cannot_see_the_watchlist_or_screening(
    admin_ctx, login_admin, role
):
    client, _db, _ = admin_ctx
    csrf = await login_admin(email="x@x.com", role=role)
    for path in ("/watchlist", "/screening"):
        r = await client.get(f"{API}{path}", headers=_h(csrf))
        assert r.status_code == 403 and r.json()["error"]["code"] == "ADMIN_FORBIDDEN"


@pytest.mark.asyncio
async def test_list_and_resolve(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="comp@x.com", role=AdminRole.compliance)
    comp = db.query(AdminUser).filter_by(email="comp@x.com").one()
    db.add(
        WatchlistEntry(
            kind="phone",
            value_key="phone:abc",
            display="•••••••1234",
            list_type="internal",
            note="n",
            added_by=comp.id,
        )
    )
    row = ScreeningResult(
        subject_type="counterparty",
        subject_id="bank:abc",
        context="payment",
        provider="watchlist",
        outcome="match",
        matches=[],
        resolution="open",
    )
    db.add(row)
    db.commit()

    r = await client.get(f"{API}/watchlist?status=active", headers=_h(csrf))
    assert r.status_code == 200
    item = r.json()["data"]["items"][0]
    assert item["display"] == "•••••••1234" and "value_key" not in item

    r = await client.get(f"{API}/screening?resolution=open", headers=_h(csrf))
    assert r.json()["data"]["open_matches"] == 1

    r = await client.post(
        f"{API}/screening/{row.id}/resolve",
        json={"resolution": "confirmed", "note": "same person"},
        headers=_h(csrf),
    )
    assert r.status_code == 200, r.text
    assert r.json()["data"]["resolution"] == "confirmed"

    r = await client.post(
        f"{API}/screening/{row.id}/resolve",
        json={"resolution": "false_positive", "note": "again"},
        headers=_h(csrf),
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "SCREENING_NOT_OPEN"

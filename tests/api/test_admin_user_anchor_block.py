"""Admin visibility of a user's Anchor account (detail block + review list)."""

import base64

import pytest

from app.core.config import settings
from app.core.pii_crypto import encrypt_pii
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.user import User

FAKE_BVN = "22222222200"
K1 = base64.b64encode(b"\x01" * 32).decode()


@pytest.fixture(autouse=True)
def _pii_keys(monkeypatch):
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", f"k1:{K1}")
    monkeypatch.setattr(settings, "PII_ACTIVE_KEY_ID", "k1")
    monkeypatch.setattr(settings, "PII_BLIND_INDEX_KEY", "test-blind-index-key-not-real-0123456789")


def _user(db, *, email="a@x.com", phone="+2348030000001", bvn=None):
    u = User(email=email, phone=phone, full_name="Ada", password_hash="x")
    if bvn:
        u.bvn_ciphertext = encrypt_pii(bvn)
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _acct(db, user, status, **kw):
    a = AnchorAccount(user_id=user.id, status=status, **kw)
    db.add(a)
    db.commit()
    return a


@pytest.mark.asyncio
async def test_detail_has_masked_anchor_block(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin()
    u = _user(db, bvn=FAKE_BVN)
    _acct(
        db,
        u,
        AnchorAccountStatus.active,
        customer_id="c1",
        deposit_account_id="d1",
        account_number="0123456789",
        bank_name="Anchor MFB",
        attempts=1,
        bvn_phone_ciphertext=encrypt_pii("08011112222"),
    )
    r = await client.get(f"/api/v1/admin/users/{u.id}")
    assert r.status_code == 200
    block = r.json()["data"]["anchor"]
    assert block["status"] == "active"
    assert block["customer_id"] == "c1"
    assert block["deposit_account_id"] == "d1"
    assert block["account_number"] == "0123456789"
    assert block["bank_name"] == "Anchor MFB"
    assert block["attempts"] == 1
    assert block["bvn_masked"] == "*********00"
    assert FAKE_BVN not in r.text
    assert "08011112222" not in r.text
    assert "bvn_phone" not in r.text


@pytest.mark.asyncio
async def test_detail_anchor_null_without_account_and_bvn_masked_null(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin()
    u = _user(db)
    r = await client.get(f"/api/v1/admin/users/{u.id}")
    assert r.json()["data"]["anchor"] is None
    _acct(db, u, AnchorAccountStatus.awaiting_bvn)
    r = await client.get(f"/api/v1/admin/users/{u.id}")
    block = r.json()["data"]["anchor"]
    assert block["status"] == "awaiting_bvn"
    assert block["bvn_masked"] is None


@pytest.mark.asyncio
async def test_review_list_filters_by_status_and_shows_reason(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin()
    u1 = _user(db, email="1@x.com", phone="+2348030000011", bvn=FAKE_BVN)
    u2 = _user(db, email="2@x.com", phone="+2348030000012")
    u3 = _user(db, email="3@x.com", phone="+2348030000013")
    _acct(db, u1, AnchorAccountStatus.kyc_rejected, rejection_reason="phone_update_refused")
    _acct(db, u2, AnchorAccountStatus.kyc_error, last_error="boom")
    _acct(db, u3, AnchorAccountStatus.active)

    r = await client.get("/api/v1/admin/anchor/accounts?status=kyc_rejected")
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["total"] == 1
    item = data["items"][0]
    assert item["user_id"] == str(u1.id)
    assert item["status"] == "kyc_rejected"
    assert item["rejection_reason"] == "phone_update_refused"
    assert "bvn_masked" not in item
    assert FAKE_BVN not in r.text

    r = await client.get("/api/v1/admin/anchor/accounts?status=kyc_error")
    assert [i["user_id"] for i in r.json()["data"]["items"]] == [str(u2.id)]

    r = await client.get("/api/v1/admin/anchor/accounts")
    assert r.json()["data"]["total"] == 2  # default: attention statuses only

    r = await client.get("/api/v1/admin/anchor/accounts?status=active")
    assert r.status_code == 400

    r = await client.get("/api/v1/admin/anchor/accounts?limit=1&offset=1")
    assert len(r.json()["data"]["items"]) == 1


@pytest.mark.asyncio
async def test_review_list_requires_admin(admin_client):
    r = await admin_client.get("/api/v1/admin/anchor/accounts")
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_detail_survives_undecryptable_bvn(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin()
    u = _user(db)
    u.bvn_ciphertext = "zz9:AAAAAAAAAAAAAAAAAAAAAAAA"
    db.commit()
    _acct(db, u, AnchorAccountStatus.active)
    r = await client.get(f"/api/v1/admin/users/{u.id}")
    assert r.status_code == 200
    assert r.json()["data"]["anchor"]["bvn_masked"] is None
    assert r.json()["data"]["email"] == "a@x.com"


@pytest.mark.asyncio
async def test_review_list_rejects_non_admin_token(admin_client):
    r = await admin_client.get(
        "/api/v1/admin/anchor/accounts",
        headers={"Authorization": "Bearer user-token"},
    )
    assert r.status_code in (401, 403)


@pytest.mark.asyncio
async def test_review_list_includes_phone_reverify(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    await login_admin()
    u = _user(db, email="r@x.com", phone="+2348030000021")
    _acct(db, u, AnchorAccountStatus.phone_reverify)
    r = await client.get("/api/v1/admin/anchor/accounts?status=phone_reverify")
    assert [i["user_id"] for i in r.json()["data"]["items"]] == [str(u.id)]

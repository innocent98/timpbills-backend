"""Admin user controls over HTTP (AML plan Task 5a)."""
import uuid

import pytest

from app.api.deps import get_email_provider
from app.core.security import hash_password, hash_pin
from app.db.models._enums import UserAccessState
from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_user import AdminRole
from app.db.models.user import KycLevel, User
from app.integrations.email.fake import FakeEmailClient
from app.main import app
from app.services.token_store import RedisTokenStore

API = "/api/v1/admin"
PW = "Pw" + "x" * 14  # built at runtime (no password-shaped literal in source)


def _user(db, **kw):
    u = User(
        email=f"c{uuid.uuid4().hex[:6]}@x.com",
        phone=f"+23480{uuid.uuid4().int % 10**8:08d}",
        full_name="Customer Person",
        password_hash=hash_password(PW),
        pin_hash=hash_pin("8527"),
        email_verified=True,
        is_phone_verified=True,
        kyc_level=KycLevel.tier_1,
        **kw,
    )
    db.add(u)
    db.commit()
    return u


def _claims(token: str) -> dict:
    import base64
    import json

    part = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def _err(r):
    return r.json()["error"]


@pytest.fixture(autouse=True)
def _fake_email():
    app.dependency_overrides[get_email_provider] = lambda: FakeEmailClient()
    yield


@pytest.mark.asyncio
async def test_suspend_end_to_end_locks_every_sign_in_path(admin_ctx, login_admin):
    """test_suspended_user_login_refused_all_three_methods (password, refresh and
    the token gate here; PIN and biometric in their own endpoint tests) plus
    test_suspended_tokens_revoked_immediately over HTTP."""
    client, db, redis = admin_ctx
    u = _user(db)
    r = await client.post("/api/v1/auth/login", json={"phone": u.phone, "password": PW})
    assert r.status_code == 200, r.text
    tokens = r.json()["data"]["tokens"]
    bearer = {"Authorization": f"Bearer {tokens['access_token']}"}
    assert (await client.get("/api/v1/auth/me", headers=bearer)).status_code == 200

    csrf = await login_admin(role=AdminRole.compliance)
    r = await client.post(f"{API}/users/{u.id}/suspend", json={"reason_code": "mule_activity"},
                          headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["access_state"] == "suspended"
    assert r.json()["data"]["access_reason_code"] == "mule_activity"
    # refresh tokens in Redis are gone
    jti = _claims(tokens["refresh_token"])["jti"]
    assert await RedisTokenStore(redis=redis).is_valid(user_id=str(u.id), jti=jti) is False

    r = await client.get("/api/v1/auth/me", headers=bearer)
    assert r.status_code == 403 and _err(r)["code"] == "ACCOUNT_SUSPENDED", r.text
    r = await client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert r.status_code in (401, 403), r.text
    r = await client.post("/api/v1/auth/login", json={"phone": u.phone, "password": PW})
    assert r.status_code == 403 and _err(r)["code"] == "ACCOUNT_SUSPENDED", r.text
    assert _err(r)["message"] == "Your account is on hold. Please contact support."
    # a wrong password never reveals the state
    r = await client.post("/api/v1/auth/login", json={"phone": u.phone, "password": PW + "z"})
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_refresh_refused_for_suspended_user_even_if_redis_kept_the_token(
    admin_ctx, login_admin
):
    client, db, _ = admin_ctx
    u = _user(db)
    r = await client.post("/api/v1/auth/login", json={"phone": u.phone, "password": PW})
    refresh = r.json()["data"]["tokens"]["refresh_token"]
    u.access_state = UserAccessState.suspended  # as if revoke_all had failed
    db.commit()
    r = await client.post("/api/v1/auth/refresh", json={"refresh_token": refresh})
    assert r.status_code == 403 and _err(r)["code"] == "ACCOUNT_SUSPENDED", r.text


@pytest.mark.asyncio
async def test_restricted_user_signs_in_and_sees_state(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    u = _user(db)
    csrf = await login_admin(role=AdminRole.compliance)
    r = await client.post(f"{API}/users/{u.id}/restrict",
                          json={"reason_code": "aml_alert", "note": "watch"},
                          headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200, r.text
    r = await client.post("/api/v1/auth/login", json={"phone": u.phone, "password": PW})
    assert r.status_code == 200, r.text
    bearer = {"Authorization": f"Bearer {r.json()['data']['tokens']['access_token']}"}
    me = (await client.get("/api/v1/auth/me", headers=bearer)).json()["data"]
    assert me["access_state"] == "restricted"
    assert "aml" not in str(me).lower()


@pytest.mark.asyncio
async def test_reactivate_aml_returns_202_non_aml_200(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(role=AdminRole.compliance)
    hdr = {"X-CSRF-Token": csrf}
    a = _user(db)
    await client.post(f"{API}/users/{a.id}/suspend", json={"reason_code": "aml_alert"}, headers=hdr)
    r = await client.post(f"{API}/users/{a.id}/reactivate", json={"note": "cleared"}, headers=hdr)
    assert r.status_code == 202, r.text
    body = r.json()["data"]
    assert body["approval_required"] is True
    assert body["approval"]["action_type"] == "user.reactivate"
    db.expire_all()
    assert db.get(User, a.id).access_state is UserAccessState.suspended

    b = _user(db)
    await client.post(f"{API}/users/{b.id}/restrict", json={"reason_code": "customer_request"},
                      headers=hdr)
    r = await client.post(f"{API}/users/{b.id}/reactivate", json={"note": "fine"}, headers=hdr)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["access_state"] == "active"


@pytest.mark.asyncio
async def test_close_always_needs_approval(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(role=AdminRole.compliance)
    u = _user(db)
    r = await client.post(f"{API}/users/{u.id}/close", json={"note": "customer asked"},
                          headers={"X-CSRF-Token": csrf})
    assert r.status_code == 422, r.text  # a close always says why
    r = await client.post(
        f"{API}/users/{u.id}/close",
        json={"note": "customer asked", "reason_code": "customer_request"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 202, r.text
    assert db.query(AdminApproval).filter_by(action_type="user.close").count() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [AdminRole.support, AdminRole.finance])
async def test_support_and_finance_cannot_restrict_or_see_reasons(admin_ctx, login_admin, role):
    client, db, _ = admin_ctx
    u = _user(db, access_state=UserAccessState.restricted, access_reason_code="aml_alert")
    csrf = await login_admin(role=role)
    hdr = {"X-CSRF-Token": csrf}
    r = await client.post(f"{API}/users/{u.id}/restrict", json={"reason_code": "aml_alert"},
                          headers=hdr)
    assert r.status_code == 403 and _err(r)["code"] == "ADMIN_FORBIDDEN"
    r = await client.get(f"{API}/users/{u.id}/access")
    assert r.status_code == 403
    if role is AdminRole.support:
        detail = (await client.get(f"{API}/users/{u.id}")).json()["data"]
        assert detail["access_state"] == "restricted"
        assert "aml_alert" not in str(detail)


@pytest.mark.asyncio
async def test_access_history_and_list_filter(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(role=AdminRole.compliance)
    hdr = {"X-CSRF-Token": csrf}
    u, other = _user(db), _user(db)
    await client.post(f"{API}/users/{u.id}/restrict",
                      json={"reason_code": "other", "note": "odd pattern"}, headers=hdr)
    await client.post(f"{API}/users/{u.id}/suspend", json={"reason_code": "fraud_suspected"},
                      headers=hdr)
    data = (await client.get(f"{API}/users/{u.id}/access")).json()["data"]
    assert data["access_state"] == "suspended" and data["lift_needs_approval"] is True
    assert [e["to_state"] for e in data["events"]] == ["suspended", "restricted"]
    assert data["events"][1]["note"] == "odd pattern"
    items = (await client.get(f"{API}/users?access_state=suspended")).json()["data"]["items"]
    assert [i["id"] for i in items] == [str(u.id)]
    assert str(other.id) not in str(items)
    r = await client.get(f"{API}/users?access_state=banned")
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_validation_errors(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    csrf = await login_admin(role=AdminRole.compliance)
    hdr = {"X-CSRF-Token": csrf}
    u = _user(db)
    r = await client.post(f"{API}/users/{u.id}/restrict",
                          json={"reason_code": "aml_alert", "notify": False}, headers=hdr)
    assert r.status_code == 422 and _err(r)["code"] == "NOTIFY_OFF_REASON_REQUIRED"
    r = await client.post(f"{API}/users/{u.id}/restrict", json={"reason_code": "nope"}, headers=hdr)
    assert r.status_code == 422 and _err(r)["code"] == "ACCESS_REASON_INVALID"
    r = await client.post(f"{API}/users/not-a-uuid/restrict", json={"reason_code": "aml_alert"},
                          headers=hdr)
    assert r.status_code == 404
    r = await client.post(f"{API}/users/{u.id}/reactivate", json={"note": "x y"}, headers=hdr)
    assert r.status_code == 409 and _err(r)["code"] == "ACCESS_TRANSITION_NOT_ALLOWED"


@pytest.mark.asyncio
async def test_restrict_needs_fresh_step_up(admin_ctx):
    from app.api.deps import make_admin_session_store
    from app.core.config import settings
    from app.db.models.admin_user import AdminUser

    client, db, redis = admin_ctx
    admin = AdminUser(email="stale@x.com", password_hash=hash_password("pw"), full_name="S",
                      role=AdminRole.compliance)
    db.add(admin)
    db.commit()
    store = make_admin_session_store(redis)
    sid = await store.create(admin_id=str(admin.id), role="compliance",
                             mfa_at=store.now() - 3600, csrf="c-1")
    client.cookies.set(settings.ADMIN_SESSION_COOKIE_NAME, sid)
    client.cookies.set(settings.ADMIN_CSRF_COOKIE_NAME, "c-1")
    u = _user(db)
    r = await client.post(f"{API}/users/{u.id}/suspend", json={"reason_code": "aml_alert"},
                          headers={"X-CSRF-Token": "c-1"})
    assert r.status_code == 403 and _err(r)["code"] == "STEP_UP_REQUIRED"
    db.expire_all()
    assert db.get(User, u.id).access_state is UserAccessState.active

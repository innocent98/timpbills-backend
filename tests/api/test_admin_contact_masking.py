"""Customer contact details are masked centrally in every admin response for roles
without ``users.view`` (app/middleware/admin_contact_mask.py).

Three layers:
1. ``mask_contacts`` on every key variant (nested, in lists, any case).
2. The middleware itself on a tiny app: by role, fail closed, JSON only, admin paths only.
3. A walk over every admin GET route as every role, against seeded data that carries a
   distinctive email and phone: a new field or a new endpoint that leaks them fails here.
"""
import re
from decimal import Decimal

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.admin_user import AdminRole
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.main import app
from app.middleware.admin_contact_mask import AdminContactMaskMiddleware, mask_contacts
from app.services.admin_permissions import PERMISSIONS

API = f"{settings.API_V1_STR}/admin"
CUSTOMER_EMAIL = "mask.target@example.com"
CUSTOMER_PHONE = "+2348039990001"
NO_USERS_VIEW = [r for r in AdminRole if "users.view" not in PERMISSIONS[r]]
WITH_USERS_VIEW = [r for r in AdminRole if "users.view" in PERMISSIONS[r]]


# ----- 1. the masking function ---------------------------------------------------

def test_mask_contacts_every_key_variant():
    data = {
        "email": "a@x.com",
        "phone": "+2340",
        "user_email": "b@x.com",
        "user_phone": "+2341",
        "Customer_Phone_Number": "+2342",
        "recipientEmail": "c@x.com",
        "emails": ["d@x.com"],
        "email_verified": True,
        "phone_verified": False,
        "full_name": "Ada",
        "items": [{"payer": {"contact": {"phone": "+2343", "email": "e@x.com"}}}],
        "count": 2,
    }
    out = mask_contacts(data)
    for key in ("email", "phone", "user_email", "user_phone", "Customer_Phone_Number",
                "recipientEmail", "emails"):
        assert key in out and out[key] is None, key
    assert out["email_verified"] is True and out["phone_verified"] is False
    assert out["full_name"] == "Ada" and out["count"] == 2
    assert out["items"][0]["payer"]["contact"] == {"phone": None, "email": None}


def test_admin_identity_subtrees_are_kept():
    """The signed-in admin, an audit actor and an approval's requester or decider are
    admins, not customers; their emails stay readable."""
    data = {
        "admin": {"email": "me@ops.x"},
        "items": [{"actor": {"email": "a@ops.x"}, "requested_by": {"email": "r@ops.x"},
                   "decided_by": {"email": "d@ops.x"}, "user": {"email": "cust@x.com"}}],
    }
    out = mask_contacts(data)
    assert out["admin"]["email"] == "me@ops.x"
    item = out["items"][0]
    assert item["actor"]["email"] == "a@ops.x"
    assert item["requested_by"]["email"] == "r@ops.x"
    assert item["decided_by"]["email"] == "d@ops.x"
    assert item["user"]["email"] is None


# ----- 2. the middleware ----------------------------------------------------------

def _mini_app() -> FastAPI:
    mini = FastAPI()
    mini.add_middleware(AdminContactMaskMiddleware)
    body = {"success": True, "data": {"user_phone": CUSTOMER_PHONE,
                                      "nested": [{"email": CUSTOMER_EMAIL}]}}

    @mini.get(f"{API}/thing")
    async def thing(request: Request, role: str | None = None):
        if role:
            request.state.admin_role = AdminRole(role)
        return body

    @mini.get(f"{API}/csv")
    async def csv(request: Request):
        request.state.admin_role = AdminRole.finance
        return PlainTextResponse(f"email\n{CUSTOMER_EMAIL}\n")

    @mini.get(f"{settings.API_V1_STR}/users/thing")
    async def customer_route():
        return body

    return mini


async def _get(path: str):
    async with AsyncClient(transport=ASGITransport(app=_mini_app()), base_url="http://t") as c:
        return await c.get(path)


@pytest.mark.asyncio
@pytest.mark.parametrize("role", NO_USERS_VIEW)
async def test_middleware_masks_for_roles_without_users_view(role):
    r = await _get(f"{API}/thing?role={role.value}")
    assert r.status_code == 200
    assert r.json()["data"] == {"user_phone": None, "nested": [{"email": None}]}
    assert int(r.headers["content-length"]) == len(r.content)


@pytest.mark.asyncio
@pytest.mark.parametrize("role", WITH_USERS_VIEW)
async def test_middleware_keeps_contacts_for_users_view(role):
    r = await _get(f"{API}/thing?role={role.value}")
    assert r.json()["data"]["user_phone"] == CUSTOMER_PHONE


@pytest.mark.asyncio
async def test_middleware_fails_closed_without_a_recorded_role():
    r = await _get(f"{API}/thing")
    assert CUSTOMER_PHONE not in r.text and CUSTOMER_EMAIL not in r.text


@pytest.mark.asyncio
async def test_middleware_leaves_non_admin_and_non_json_alone():
    r = await _get(f"{settings.API_V1_STR}/users/thing")
    assert r.json()["data"]["user_phone"] == CUSTOMER_PHONE
    r = await _get(f"{API}/csv")
    assert CUSTOMER_EMAIL in r.text  # CSV is not JSON; exports must mask themselves


# ----- 3. every admin GET route, every role ---------------------------------------

def _seed(db) -> dict[str, str]:
    u = User(email=CUSTOMER_EMAIL, phone=CUSTOMER_PHONE, full_name="Mask Target",
             password_hash="x", referral_code="MASK0001")
    db.add(u)
    db.commit()
    db.refresh(u)
    db.add(Transaction(
        user_id=u.id, reference="TX-MASK-1", type=TransactionType.airtime,
        status=TransactionStatus.success, amount=Decimal("100.00"), fee=Decimal("0.00"),
        meta={"phone": CUSTOMER_PHONE},
    ))
    db.add(AnchorAccount(user_id=u.id, status=AnchorAccountStatus.kyc_rejected))
    db.commit()
    return {"user_id": str(u.id), "reference": "TX-MASK-1"}


def _admin_get_routes() -> list[str]:
    out = []
    for route in app.routes:
        if isinstance(route, APIRoute) and route.path.startswith(API) and "GET" in route.methods:
            out.append(route.path)
    return sorted(out)


def _fill(path: str, ids: dict[str, str]) -> str:
    def sub(m: re.Match) -> str:
        name = m.group(1)
        if name in ids:
            return ids[name]
        if name.endswith("id"):
            return ids["user_id"]
        return ids["reference"]
    return re.sub(r"\{([a-z_]+)\}", sub, path)


def test_the_walk_covers_the_known_contact_endpoints():
    routes = _admin_get_routes()
    for must in (f"{API}/transactions", f"{API}/transactions/{{reference}}",
                 f"{API}/anchor/accounts", f"{API}/anchor/drifts",
                 f"{API}/anchor/book-transfers", f"{API}/users/{{user_id}}"):
        assert must in routes, must


@pytest.mark.asyncio
@pytest.mark.parametrize("role", list(AdminRole))
async def test_no_admin_get_route_leaks_contacts_to_a_role_without_users_view(
    admin_ctx, login_admin, role,
):
    client, db, _ = admin_ctx
    ids = _seed(db)
    await login_admin(email=f"{role.value}@ops.example.com", role=role)
    seen_contacts = False
    for path in _admin_get_routes():
        r = await client.get(_fill(path, ids))
        assert r.status_code < 500, (path, r.text)
        leaked = CUSTOMER_EMAIL in r.text or CUSTOMER_PHONE in r.text
        if "users.view" not in PERMISSIONS[role]:
            assert not leaked, (role, path, r.text)
        seen_contacts = seen_contacts or leaked
    if "users.view" in PERMISSIONS[role]:
        assert seen_contacts, "masking must not hide contacts from users.view roles"


@pytest.mark.asyncio
@pytest.mark.parametrize("role", NO_USERS_VIEW)
async def test_signed_in_admin_still_sees_their_own_email(admin_ctx, login_admin, role):
    client, _, _ = admin_ctx
    email = f"{role.value}.self@ops.example.com"
    await login_admin(email=email, role=role)
    r = await client.get(f"{API}/me")
    assert r.json()["data"]["admin"]["email"] == email

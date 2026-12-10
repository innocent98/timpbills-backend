"""AML Task 6a: transaction search on the facts table, CSV export, and facts on
the transaction detail (plan section 4.2, "Search and query everything")."""

import csv
import io
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_user import AdminRole
from app.db.models.transaction import Transaction
from app.db.models.transaction_fact import TransactionFact
from app.db.models.user import User
from app.services import transaction_facts_service as facts

ACCT = "".join(str(n) for n in (3, 0, 9, 1, 2, 8, 4, 7, 5, 6))
URL = "/api/v1/admin/transactions"


def _user(db, name="Ada Customer", email=None, phone=None):
    u = User(
        email=email or f"a-{uuid.uuid4().hex[:6]}@x.com",
        phone=phone or f"+234{uuid.uuid4().int % 10**10:010d}",
        full_name=name,
        password_hash="x",
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _tx(
    db,
    user,
    *,
    type_=TransactionType.bank_transfer,
    amount="100.00",
    key=None,
    name=None,
    mask=None,
    direction="out",
    device=None,
    ip=None,
    minutes_ago=5,
):
    at = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    tx = Transaction(
        user_id=user.id,
        reference=f"TMP{uuid.uuid4().hex[:12]}",
        type=type_,
        status=TransactionStatus.success,
        amount=Decimal(amount),
        fee=Decimal("0.00"),
        meta={},
        created_at=at,
    )
    db.add(tx)
    db.flush()
    db.add(
        TransactionFact(
            transaction_id=tx.id,
            user_id=user.id,
            created_at=at,
            direction=direction,
            counterparty_key=key,
            counterparty_name=name,
            counterparty_mask=mask,
            device_id=device,
            ip_address=ip,
            source="live",
        )
    )
    db.commit()
    return tx


def _refs(r):
    assert r.status_code == 200, r.text
    return {i["reference"] for i in r.json()["data"]["items"]}


@pytest.fixture
def seeded(admin_ctx):
    _c, db, _r = admin_ctx
    u = _user(db)
    bank = _tx(
        db,
        u,
        amount="250000.00",
        key=facts.bank_key(ACCT),
        name="CHI EZE",
        mask="******" + ACCT[-4:],
        device="dev-aaaa1111",
        ip="203.0.113.9",
    )
    other = _user(db, "Bola Ade")
    p2p = _tx(
        db,
        u,
        type_=TransactionType.p2p_sent,
        amount="500.00",
        key=f"user:{other.id}",
        name="Bola Ade",
        device="dev-bbbb2222",
        ip="198.51.100.7",
    )
    inbound = _tx(
        db,
        u,
        type_=TransactionType.wallet_funding,
        amount="1000.00",
        direction="in",
        name="Dayo K",
        mask="****" + ACCT[-4:],
    )
    return {"user": u, "other": other, "bank": bank, "p2p": p2p, "inbound": inbound}


@pytest.mark.asyncio
async def test_list_items_carry_direction_and_counterparty(admin_ctx, login_admin, seeded):
    client, _db, _r = admin_ctx
    await login_admin()
    r = await client.get(URL, params={"limit": 50})
    items = {i["reference"]: i for i in r.json()["data"]["items"]}
    b = items[seeded["bank"].reference]
    assert b["direction"] == "out"
    assert b["counterparty_name"] == "CHI EZE"
    assert b["counterparty_mask"] == "******" + ACCT[-4:]
    assert ACCT not in r.text


@pytest.mark.asyncio
async def test_filter_amount_range(admin_ctx, login_admin, seeded):
    client, _db, _r = admin_ctx
    await login_admin()
    assert _refs(await client.get(URL, params={"amount_min": "600", "amount_max": "300000"})) == {
        seeded["bank"].reference,
        seeded["inbound"].reference,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-1", "abc", "1e999"])
async def test_bad_amount_is_400(admin_ctx, login_admin, bad):
    client, _db, _r = admin_ctx
    await login_admin()
    r = await client.get(URL, params={"amount_min": bad})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "INVALID_FILTER"


@pytest.mark.asyncio
async def test_filter_direction(admin_ctx, login_admin, seeded):
    client, _db, _r = admin_ctx
    await login_admin()
    assert _refs(await client.get(URL, params={"direction": "in"})) == {seeded["inbound"].reference}
    r = await client.get(URL, params={"direction": "sideways"})
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_filter_counterparty_by_typed_account_number(admin_ctx, login_admin, seeded):
    client, _db, _r = admin_ctx
    await login_admin()
    assert _refs(await client.get(URL, params={"counterparty": ACCT})) == {seeded["bank"].reference}


@pytest.mark.asyncio
async def test_filter_counterparty_by_user_id_and_by_key(admin_ctx, login_admin, seeded):
    client, _db, _r = admin_ctx
    await login_admin()
    oid = str(seeded["other"].id)
    assert _refs(await client.get(URL, params={"counterparty": oid})) == {seeded["p2p"].reference}
    key = facts.bank_key(ACCT)
    assert _refs(await client.get(URL, params={"counterparty": key})) == {seeded["bank"].reference}
    r = await client.get(URL, params={"counterparty": "nonsense"})
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_filter_device_and_ip(admin_ctx, login_admin, seeded):
    client, _db, _r = admin_ctx
    await login_admin()
    assert _refs(await client.get(URL, params={"device_id": "dev-bbbb2222"})) == {
        seeded["p2p"].reference
    }
    assert _refs(await client.get(URL, params={"ip": "203.0.113.9"})) == {seeded["bank"].reference}
    assert (await client.get(URL, params={"ip": "not-an-ip"})).status_code == 400


@pytest.mark.asyncio
async def test_filter_reference_list(admin_ctx, login_admin, seeded):
    client, _db, _r = admin_ctx
    await login_admin()
    refs = f"{seeded['bank'].reference}, {seeded['inbound'].reference}"
    assert _refs(await client.get(URL, params={"references": refs})) == {
        seeded["bank"].reference,
        seeded["inbound"].reference,
    }
    too_many = ",".join(f"R{i}" for i in range(51))
    assert (await client.get(URL, params={"references": too_many})).status_code == 400


@pytest.mark.asyncio
async def test_detail_includes_facts(admin_ctx, login_admin, seeded):
    client, _db, _r = admin_ctx
    await login_admin()
    r = await client.get(f"{URL}/{seeded['bank'].reference}")
    assert r.status_code == 200
    f = r.json()["data"]["facts"]
    assert f["direction"] == "out"
    assert f["counterparty_key"] == facts.bank_key(ACCT)
    assert f["counterparty_mask"] == "******" + ACCT[-4:]
    assert f["device_id"] == "dev-aaaa1111" and f["ip_address"] == "203.0.113.9"
    assert ACCT not in r.text


@pytest.mark.asyncio
async def test_detail_without_facts_is_null(admin_ctx, login_admin):
    client, db, _r = admin_ctx
    await login_admin()
    u = _user(db)
    tx = Transaction(
        user_id=u.id,
        reference=f"TMP{uuid.uuid4().hex[:12]}",
        type=TransactionType.airtime,
        status=TransactionStatus.success,
        amount=Decimal("1.00"),
        meta={},
    )
    db.add(tx)
    db.commit()
    r = await client.get(f"{URL}/{tx.reference}")
    assert r.json()["data"]["facts"] is None


# ── CSV export ───────────────────────────────────────────────────────────────


def _rows(r):
    return list(csv.DictReader(io.StringIO(r.text)))


@pytest.mark.asyncio
async def test_export_csv_uses_the_same_filters_and_is_audited(admin_ctx, login_admin, seeded):
    client, db, _r = admin_ctx
    await login_admin()
    r = await client.get(f"{URL}/export", params={"direction": "out", "counterparty": ACCT})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    rows = _rows(r)
    assert [row["reference"] for row in rows] == [seeded["bank"].reference]
    assert rows[0]["counterparty_mask"] == "******" + ACCT[-4:]
    assert ACCT not in r.text
    db.expire_all()
    audit = db.query(AdminAuditLog).filter_by(action="tx.export").one()
    assert audit.after["row_count"] == 1
    # The typed account number is stored as its key, never as typed.
    assert ACCT not in str(audit.after)


@pytest.mark.asyncio
async def test_export_has_no_contact_columns_and_finance_can_download(admin_ctx, login_admin):
    """Finance has tx.export but not users.view: the export carries no email or
    phone, so the contact-mask middleware lets it through (self-masked)."""
    client, db, _r = admin_ctx
    u = _user(db, email="leak@x.com", phone="+2348031234567")
    _tx(db, u, amount="10.00")
    await login_admin(role=AdminRole.finance)
    r = await client.get(f"{URL}/export")
    assert r.status_code == 200, r.text
    header = r.text.splitlines()[0].lower()
    assert "email" not in header and "phone" not in header
    assert "leak@x.com" not in r.text and "2348031234567" not in r.text


@pytest.mark.asyncio
async def test_export_needs_tx_export(admin_ctx, login_admin):
    client, _db, _r = admin_ctx
    await login_admin(role=AdminRole.support)
    r = await client.get(f"{URL}/export")
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_export_cells_cannot_inject_formulas(admin_ctx, login_admin):
    client, db, _r = admin_ctx
    await login_admin()
    u = _user(db, name='=HYPERLINK("http://x")')
    _tx(db, u, name="+SUM(A1)", amount="10.00")
    rows = _rows(await client.get(f"{URL}/export"))
    assert rows[0]["customer_name"].startswith("'=")
    assert rows[0]["counterparty_name"].startswith("'+")


@pytest.mark.asyncio
async def test_export_too_large_is_refused(admin_ctx, login_admin, seeded, monkeypatch):
    from app.api.v1.endpoints import admin as admin_ep

    client, _db, _r = admin_ctx
    await login_admin()
    monkeypatch.setattr(admin_ep, "EXPORT_MAX_ROWS", 2)
    r = await client.get(f"{URL}/export")
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "EXPORT_TOO_LARGE"


@pytest.mark.asyncio
async def test_device_and_ip_hidden_from_roles_without_users_view(admin_ctx, login_admin, seeded):
    """Finance has tx.view but not users.view: no device id or ip on the detail,
    and the device and ip filters are refused (they would reveal the same)."""
    client, _db, _r = admin_ctx
    await login_admin(role=AdminRole.finance)
    r = await client.get(f"{URL}/{seeded['bank'].reference}")
    f = r.json()["data"]["facts"]
    assert f["device_id"] is None and f["ip_address"] is None
    assert f["counterparty_key"] == facts.bank_key(ACCT)
    for params in ({"device_id": "dev-aaaa1111"}, {"ip": "203.0.113.9"}):
        r = await client.get(URL, params=params)
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "FILTER_NOT_ALLOWED"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["1E-1000000", "1.001"])
async def test_amount_with_more_than_two_decimals_is_400(admin_ctx, login_admin, bad):
    client, _db, _r = admin_ctx
    await login_admin()
    r = await client.get(URL, params={"amount_max": bad})
    assert r.status_code == 400

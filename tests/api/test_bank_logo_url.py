"""logo_url on banks, bank resolve and bank-transfer transactions; the logo file route."""

import hashlib
from decimal import Decimal
from uuid import uuid4

import pytest

import tests.api.test_bank_resolve as resolve_mod
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.integrations.anchor.factory import get_fake_anchor
from app.services import bank_logos
from app.services.bank_logos import BankLogoRegistry
from tests.api.test_bank_resolve import BANKS_URL, NUBAN, RESOLVE_URL, _caller

client = resolve_mod.client
_anchor_on = resolve_mod._anchor_on

PNG = b"\x89PNG\r\n\x1a\nplaceholder-bytes"  # not a real image
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
V = hashlib.sha256(PNG).hexdigest()[:10]


@pytest.fixture(autouse=True)
def logos(tmp_path, monkeypatch):
    (tmp_path / "000023.png").write_bytes(PNG)
    (tmp_path / "000014.svg").write_bytes(SVG)
    reg = BankLogoRegistry(tmp_path)
    monkeypatch.setattr(bank_logos, "default_registry", lambda: reg)
    return reg


async def test_banks_list_has_logo_url_or_null(client, db_session):
    _, headers = await _caller(client, db_session)
    r = await client.get(BANKS_URL, headers=headers)
    assert r.status_code == 200, r.text
    banks = {b["code"]: b for b in r.json()["data"]}
    assert banks["000023"]["logo_url"] == f"http://test/static/bank-logos/000023.png?v={V}"
    assert banks["000014"]["logo_url"].startswith("http://test/static/bank-logos/000014.svg?v=")
    others = [b for c, b in banks.items() if c not in {"000023", "000014"}]
    assert others and all(b["logo_url"] is None for b in others)
    assert all(set(b) == {"code", "name", "logo_url"} for b in banks.values())


async def test_resolve_bank_route_has_logo_url(client, db_session):
    _, headers = await _caller(client, db_session)
    get_fake_anchor().set_account_name("000023", NUBAN, "TEST PERSON")
    r = await client.post(
        RESOLVE_URL, json={"bank_code": "000023", "account_number": NUBAN}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert r.json()["data"]["logo_url"] == f"http://test/static/bank-logos/000023.png?v={V}"


async def test_logo_file_route_serves_registered_files_with_safe_headers(client):
    r = await client.get("/static/bank-logos/000023.png")
    assert r.status_code == 200 and r.content == PNG
    assert r.headers["content-type"] == "image/png"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in r.headers["content-security-policy"]
    assert "max-age" in r.headers["cache-control"]
    svg = await client.get("/static/bank-logos/000014.svg")
    assert svg.status_code == 200 and svg.headers["content-type"].startswith("image/svg+xml")
    assert svg.headers["content-security-policy"].startswith("default-src 'none'")


@pytest.mark.parametrize(
    "name", ["999999.png", "README.md", "..%2f..%2fapp%2fmain.py", "000023.gif"]
)
async def test_logo_file_route_404s_anything_else(client, name):
    r = await client.get(f"/static/bank-logos/{name}")
    assert r.status_code == 404


def _tx(db, user, meta, tx_type=TransactionType.bank_transfer):
    db.add(
        Transaction(
            user_id=user.id,
            reference=f"TX-{uuid4().hex[:12]}",
            type=tx_type,
            status=TransactionStatus.success,
            amount=Decimal("100.00"),
            fee=Decimal("0.00"),
            currency="NGN",
            meta=meta,
        )
    )
    db.commit()


async def test_transactions_add_bank_logo_url_at_read_time(client, db_session):
    user, headers = await _caller(client, db_session)
    _tx(db_session, user, {"bank_code": "000023", "bank_name": "PROVIDUS BANK"})
    _tx(db_session, user, {"bank_code": "999999", "bank_name": "NO LOGO BANK"})
    _tx(db_session, user, {"provider": "mtn"}, tx_type=TransactionType.airtime)
    r = await client.get("/api/v1/transactions", headers=headers)
    assert r.status_code == 200, r.text
    items = r.json()["data"]["items"]
    by_bank = {i["meta"].get("bank_name"): i for i in items}
    assert by_bank["PROVIDUS BANK"]["meta"]["bank_logo_url"] == (
        f"http://test/static/bank-logos/000023.png?v={V}"
    )
    assert by_bank["NO LOGO BANK"]["meta"]["bank_logo_url"] is None
    assert "bank_logo_url" not in by_bank[None]["meta"]
    ref = by_bank["PROVIDUS BANK"]["reference"]
    d = await client.get(f"/api/v1/transactions/{ref}", headers=headers)
    assert d.json()["data"]["meta"]["bank_logo_url"].endswith(f"000023.png?v={V}")
    stored = db_session.query(Transaction).filter_by(reference=ref).one()
    assert "bank_logo_url" not in stored.meta  # never written to the row

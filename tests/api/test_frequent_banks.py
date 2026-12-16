"""GET /transfers/banks/frequent: the caller's own most used banks, from their own sends."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import count
from uuid import uuid4


from app.db.models._enums import TransactionStatus as S
from app.db.models._enums import TransactionType as T
from app.db.models.transaction import Transaction
from app.integrations.anchor.factory import get_fake_anchor
from tests.api import test_bank_resolve as br
from tests.services.test_p2p_recipient_service import make_user

client = br.client
_anchor_on = br._anchor_on
URL = "/api/v1/transfers/banks/frequent"
_n = count(1)
ACCESS, GTB = "000014", "000013"  # codes present in the fake Anchor bank list


def _send(db, user, code, name, *, status=S.success, at=None, type_=T.bank_transfer):
    tx = Transaction(
        user_id=user.id, reference=f"FB{next(_n):08d}{uuid4().hex[:6]}", type=type_, status=status,
        amount=Decimal("1000.00"), meta={"bank_code": code, "bank_name": name, "account_number": "0123456789"},
    )
    if at:
        tx.created_at = at
    db.add(tx)
    db.commit()


async def test_requires_auth(client):
    assert (await client.get(URL)).status_code == 401


async def test_empty_without_history(client, db_session):
    _, headers = await br._caller(client, db_session)
    r = await client.get(URL, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["data"] == {"banks": []}


async def test_most_used_first_with_current_bank_names(client, db_session):
    user, headers = await br._caller(client, db_session)
    for _ in range(3):
        _send(db_session, user, GTB, "stale name")
    _send(db_session, user, ACCESS, "stale name")
    data = (await client.get(URL, headers=headers)).json()["data"]
    codes = [b["code"] for b in data["banks"]]
    assert codes == [GTB, ACCESS]
    names = {b["code"]: b["name"] for b in data["banks"]}
    fake_names = {b.code: b.name for b in await get_fake_anchor().list_banks()}
    assert names == {GTB: fake_names[GTB], ACCESS: fake_names[ACCESS]}  # names come from the live list
    assert all(set(b) == {"code", "name", "logo_url"} for b in data["banks"])  # no counts, no account data


async def test_ties_go_to_the_most_recent(client, db_session):
    user, headers = await br._caller(client, db_session)
    now = datetime.now(UTC)
    _send(db_session, user, GTB, "x", at=now - timedelta(days=2))
    _send(db_session, user, ACCESS, "x", at=now - timedelta(days=1))
    codes = [b["code"] for b in (await client.get(URL, headers=headers)).json()["data"]["banks"]]
    assert codes == [ACCESS, GTB]


async def test_failed_and_other_types_do_not_count(client, db_session):
    user, headers = await br._caller(client, db_session)
    _send(db_session, user, GTB, "x", status=S.failed)
    _send(db_session, user, GTB, "x", status=S.refunded)
    _send(db_session, user, ACCESS, "x", type_=T.p2p_sent)
    assert (await client.get(URL, headers=headers)).json()["data"]["banks"] == []


async def test_in_flight_sends_count(client, db_session):
    user, headers = await br._caller(client, db_session)
    _send(db_session, user, GTB, "x", status=S.processing)
    codes = [b["code"] for b in (await client.get(URL, headers=headers)).json()["data"]["banks"]]
    assert codes == [GTB]


async def test_only_the_callers_sends(client, db_session):
    _, headers = await br._caller(client, db_session)
    other = make_user(db_session)
    _send(db_session, other, GTB, "x")
    assert (await client.get(URL, headers=headers)).json()["data"]["banks"] == []


async def test_codes_no_longer_in_the_bank_list_are_dropped(client, db_session):
    user, headers = await br._caller(client, db_session)
    _send(db_session, user, "999999", "Gone Bank")
    _send(db_session, user, GTB, "x")
    codes = [b["code"] for b in (await client.get(URL, headers=headers)).json()["data"]["banks"]]
    assert codes == [GTB]


async def test_limit_param_and_bounds(client, db_session):
    user, headers = await br._caller(client, db_session)
    _send(db_session, user, GTB, "x")
    _send(db_session, user, ACCESS, "x")
    assert len((await client.get(f"{URL}?limit=1", headers=headers)).json()["data"]["banks"]) == 1
    assert (await client.get(f"{URL}?limit=0", headers=headers)).status_code == 422
    assert (await client.get(f"{URL}?limit=21", headers=headers)).status_code == 422


async def test_gated_like_the_bank_list_when_the_switch_is_off(client, db_session):
    _, headers = await br._caller(client, db_session, switch=None)
    r = await client.get(URL, headers=headers)
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "PAYMENTS_UNAVAILABLE"


async def test_logo_url_from_our_files_or_null(client, db_session, tmp_path, monkeypatch):
    from app.services import bank_logos
    from app.services.bank_logos import BankLogoRegistry

    png = b"\x89PNG\r\n\x1a\nplaceholder-bytes"  # not a real image
    (tmp_path / f"{GTB}.png").write_bytes(png)
    reg = BankLogoRegistry(tmp_path)
    monkeypatch.setattr(bank_logos, "default_registry", lambda: reg)
    user, headers = await br._caller(client, db_session)
    _send(db_session, user, GTB, "x")
    _send(db_session, user, ACCESS, "x")
    banks = {b["code"]: b for b in (await client.get(URL, headers=headers)).json()["data"]["banks"]}
    assert banks[GTB]["logo_url"] == reg.url(GTB, "http://test/")
    assert banks[GTB]["logo_url"].startswith("http://test/static/bank-logos/000013.png?v=")
    assert banks[ACCESS]["logo_url"] is None


"""/favourites: per-user saved Timpbills people and bank accounts."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from app.db.models.favourite import Favourite
from app.services.bank_transfer_lookup_service import BankTransferLookupService
from app.services.p2p_recipient_service import P2PRecipientService
from tests.api import ui_fixtures
from tests.api.ui_fixtures import login_caller
from tests.services.test_p2p_recipient_service import make_user

client = ui_fixtures.client  # the shared async client fixture
URL = "/api/v1/favourites"
ACCT = "3003386977"
BANK = "000014"  # first bank in the fake Anchor list


def _data(r, status=200):
    assert r.status_code == status, r.text
    return r.json()["data"]


def _err(r) -> dict:
    return r.json()["error"]


def _ref(db, client, me, other) -> str:
    return P2PRecipientService(db, client.fake_redis).issue_ref(me.id, other.id)


def _bank_body(**kw) -> dict:
    return {"kind": "bank", "account_number": ACCT, "bank_code": BANK, "name": "KEMI BAKARE", **kw}


@pytest.mark.asyncio
async def test_list_empty(client, db_session):
    _, headers = await login_caller(client, db_session)
    assert _data(await client.get(URL, headers=headers)) == {"favourites": []}


@pytest.mark.asyncio
async def test_requires_auth(client, db_session):
    assert (await client.get(URL)).status_code in (401, 403)
    assert (await client.post(URL, json=_bank_body())).status_code in (401, 403)
    assert (await client.delete(f"{URL}/{uuid4()}")).status_code in (401, 403)


@pytest.mark.asyncio
async def test_add_timpbills_favourite_from_recipient_ref(client, db_session):
    me, headers = await login_caller(client, db_session)
    other = make_user(db_session, first="Tolu", middle="David", last="Adeyemi")
    r = await client.post(
        URL,
        json={"kind": "timpbills", "recipient_ref": _ref(db_session, client, me, other)},
        headers=headers,
    )
    fav = _data(r, 201)
    assert fav["kind"] == "timpbills"
    assert fav["name"] == "Tolu David Adeyemi"
    number = other.anchor_account.account_number
    # masked: a favourite comes from a lookup ref, and a lookup never gives the number
    assert fav["account_number"] == "*" * 6 + number[-4:]
    assert number not in r.text
    assert fav["bank_code"] is None and fav["bank_name"] is None
    assert fav["recipient_ref"]  # fresh, sends without a lookup
    assert P2PRecipientService(db_session, client.fake_redis).read_ref(
        fav["recipient_ref"], me.id
    ) == other.id
    listed = _data(await client.get(URL, headers=headers))["favourites"]
    assert [f["id"] for f in listed] == [fav["id"]]
    # no ids, phone or email of the other person on the wire
    for secret in (str(other.id), other.id.hex, other.phone, other.email):
        assert secret not in r.text


@pytest.mark.asyncio
async def test_timpbills_add_is_idempotent(client, db_session):
    me, headers = await login_caller(client, db_session)
    other = make_user(db_session)
    body = {"kind": "timpbills", "recipient_ref": _ref(db_session, client, me, other)}
    first = _data(await client.post(URL, json=body, headers=headers), 201)
    again = _data(await client.post(URL, json=body, headers=headers), 200)
    assert again["id"] == first["id"]
    assert db_session.query(Favourite).count() == 1


@pytest.mark.asyncio
async def test_timpbills_bad_refs(client, db_session):
    me, headers = await login_caller(client, db_session)
    other = make_user(db_session)
    r = await client.post(URL, json={"kind": "timpbills", "recipient_ref": "junk"}, headers=headers)
    assert r.status_code == 400 and _err(r)["code"] == "RECIPIENT_EXPIRED"
    # a ref minted for another sender is not usable by me
    stranger = make_user(db_session)
    foreign = P2PRecipientService(db_session, client.fake_redis).issue_ref(stranger.id, other.id)
    r = await client.post(URL, json={"kind": "timpbills", "recipient_ref": foreign}, headers=headers)
    assert r.status_code == 400 and _err(r)["code"] == "RECIPIENT_EXPIRED"
    # a recipient who can no longer receive: the neutral not-found
    gone = make_user(db_session, deleted_at=datetime.now(UTC))
    r = await client.post(
        URL,
        json={"kind": "timpbills", "recipient_ref": _ref(db_session, client, me, gone)},
        headers=headers,
    )
    assert r.status_code == 404 and _err(r)["code"] == "RECIPIENT_NOT_FOUND"
    assert db_session.query(Favourite).count() == 0


@pytest.mark.asyncio
async def test_cannot_favourite_myself(client, db_session):
    me, headers = await login_caller(client, db_session)
    r = await client.post(
        URL,
        json={"kind": "timpbills", "recipient_ref": _ref(db_session, client, me, me)},
        headers=headers,
    )
    assert r.status_code == 404 and _err(r)["code"] == "RECIPIENT_NOT_FOUND"


@pytest.mark.asyncio
async def test_add_bank_favourite_from_fields(client, db_session):
    _, headers = await login_caller(client, db_session)
    fav = _data(await client.post(URL, json=_bank_body(), headers=headers), 201)
    assert fav["kind"] == "bank"
    assert fav["name"] == "KEMI BAKARE"
    assert fav["account_number"] == ACCT
    assert fav["bank_code"] == BANK
    assert fav["bank_name"]  # filled in from the bank list, not trusted from the client
    assert fav["recipient_ref"] is None


@pytest.mark.asyncio
async def test_bank_name_from_client_is_ignored(client, db_session):
    _, headers = await login_caller(client, db_session)
    fav = _data(
        await client.post(URL, json=_bank_body(bank_name="Totally Fake Bank"), headers=headers),
        201,
    )
    assert fav["bank_name"] != "Totally Fake Bank"


@pytest.mark.asyncio
async def test_add_bank_favourite_from_beneficiary_ref_uses_resolved_details(client, db_session):
    me, headers = await login_caller(client, db_session)
    svc = BankTransferLookupService(db_session, None, client.fake_redis)
    ref = svc.issue_beneficiary_ref(me.id, BANK, ACCT, "RESOLVED NAME", "Resolved Bank")
    fav = _data(
        await client.post(URL, json={"kind": "bank", "beneficiary_ref": ref}, headers=headers), 201
    )
    assert (fav["name"], fav["bank_name"], fav["bank_code"], fav["account_number"]) == (
        "RESOLVED NAME",
        "Resolved Bank",
        BANK,
        ACCT,
    )
    # a beneficiary_ref minted for someone else is refused
    other = make_user(db_session)
    foreign = svc.issue_beneficiary_ref(other.id, BANK, "1111111111", "X", "Y")
    r = await client.post(URL, json={"kind": "bank", "beneficiary_ref": foreign}, headers=headers)
    assert r.status_code == 400 and _err(r)["code"] == "BENEFICIARY_EXPIRED"


@pytest.mark.asyncio
async def test_bank_add_is_idempotent_per_account_and_bank(client, db_session):
    _, headers = await login_caller(client, db_session)
    first = _data(await client.post(URL, json=_bank_body(), headers=headers), 201)
    again = _data(await client.post(URL, json=_bank_body(name="Renamed"), headers=headers), 200)
    assert again["id"] == first["id"]
    assert again["name"] == "KEMI BAKARE"  # the first save wins; no silent rename
    other_bank = _data(
        await client.post(URL, json=_bank_body(bank_code="000013"), headers=headers), 201
    )
    assert other_bank["id"] != first["id"]
    assert db_session.query(Favourite).count() == 2


@pytest.mark.asyncio
async def test_bank_unknown_bank_code_rejected(client, db_session):
    _, headers = await login_caller(client, db_session)
    r = await client.post(URL, json=_bank_body(bank_code="9X9"), headers=headers)
    assert r.status_code == 422 and _err(r)["code"] == "BANK_NOT_SUPPORTED"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"kind": "wire"},
        {"kind": "bank"},
        {"kind": "bank", "account_number": ACCT, "bank_code": BANK},  # no name, no ref
        {"kind": "bank", "account_number": "123", "bank_code": BANK, "name": "X"},
        {"kind": "bank", "account_number": "12345abcde", "bank_code": BANK, "name": "X"},
        {"kind": "bank", "account_number": ACCT, "bank_code": "", "name": "X"},
        {"kind": "bank", "account_number": ACCT, "bank_code": BANK, "name": "   "},
        {"kind": "bank", "account_number": ACCT, "bank_code": BANK, "name": "x" * 121},
        {"kind": "timpbills"},
        {"kind": "timpbills", "recipient_ref": "r", "beneficiary_ref": "b"},
    ],
)
async def test_validation_errors(client, db_session, body):
    _, headers = await login_caller(client, db_session)
    r = await client.post(URL, json=body, headers=headers)
    assert r.status_code == 422, r.text
    assert db_session.query(Favourite).count() == 0


@pytest.mark.asyncio
async def test_name_is_cleaned(client, db_session):
    _, headers = await login_caller(client, db_session)
    fav = _data(
        await client.post(URL, json=_bank_body(name="  KEMI \n  BAKARE\t "), headers=headers), 201
    )
    assert fav["name"] == "KEMI BAKARE"


@pytest.mark.asyncio
async def test_limit_of_50(client, db_session):
    me, headers = await login_caller(client, db_session)
    for i in range(50):
        db_session.add(
            Favourite(
                user_id=me.id,
                kind="bank",
                name=f"N{i}",
                account_number=f"{i:010d}",
                bank_code=BANK,
                bank_name="B",
            )
        )
    db_session.commit()
    r = await client.post(URL, json=_bank_body(), headers=headers)
    assert r.status_code == 409 and _err(r)["code"] == "FAVOURITES_LIMIT"
    # re-saving one already there still answers, it adds nothing
    r = await client.post(URL, json=_bank_body(account_number=f"{0:010d}"), headers=headers)
    assert r.status_code == 200
    assert db_session.query(Favourite).count() == 50


@pytest.mark.asyncio
async def test_list_newest_first(client, db_session):
    _, headers = await login_caller(client, db_session)
    a = _data(await client.post(URL, json=_bank_body(account_number="1000000001"), headers=headers), 201)
    b = _data(await client.post(URL, json=_bank_body(account_number="1000000002"), headers=headers), 201)
    ids = [f["id"] for f in _data(await client.get(URL, headers=headers))["favourites"]]
    assert ids == [b["id"], a["id"]]


@pytest.mark.asyncio
async def test_delete_own(client, db_session):
    _, headers = await login_caller(client, db_session)
    fav = _data(await client.post(URL, json=_bank_body(), headers=headers), 201)
    r = await client.delete(f"{URL}/{fav['id']}", headers=headers)
    assert _data(r) == {"id": fav["id"], "deleted": True}
    assert _data(await client.get(URL, headers=headers)) == {"favourites": []}
    again = await client.delete(f"{URL}/{fav['id']}", headers=headers)
    assert again.status_code == 404 and _err(again)["code"] == "FAVOURITE_NOT_FOUND"


@pytest.mark.asyncio
async def test_cannot_see_or_delete_someone_elses(client, db_session):
    me, headers = await login_caller(client, db_session)
    stranger = make_user(db_session)
    theirs = Favourite(
        user_id=stranger.id, kind="bank", name="THEIRS", account_number=ACCT,
        bank_code=BANK, bank_name="B",
    )
    db_session.add(theirs)
    db_session.commit()
    assert _data(await client.get(URL, headers=headers)) == {"favourites": []}
    r = await client.delete(f"{URL}/{theirs.id}", headers=headers)
    assert r.status_code == 404 and _err(r)["code"] == "FAVOURITE_NOT_FOUND"
    assert db_session.query(Favourite).count() == 1
    # my own save of the same account is a separate row (unique per user)
    mine = _data(await client.post(URL, json=_bank_body(), headers=headers), 201)
    assert mine["id"] != str(theirs.id)
    assert me.id != stranger.id


@pytest.mark.asyncio
async def test_delete_garbage_id_is_404(client, db_session):
    _, headers = await login_caller(client, db_session)
    r = await client.delete(f"{URL}/not-a-uuid", headers=headers)
    assert r.status_code == 404 and _err(r)["code"] == "FAVOURITE_NOT_FOUND"


@pytest.mark.asyncio
async def test_timpbills_favourite_goes_neutral_when_person_is_unreachable(client, db_session):
    me, headers = await login_caller(client, db_session)
    other = make_user(db_session, first="Tolu", last="Adeyemi")
    fav = _data(
        await client.post(
            URL,
            json={"kind": "timpbills", "recipient_ref": _ref(db_session, client, me, other)},
            headers=headers,
        ),
        201,
    )
    other.deleted_at = datetime.now(UTC)
    db_session.commit()
    r = await client.get(URL, headers=headers)
    row = _data(r)["favourites"][0]
    assert row["id"] == fav["id"]
    assert row["name"] == "Timpbills user"
    assert row["account_number"] is None and row["recipient_ref"] is None
    assert "Tolu" not in r.text and other.anchor_account.account_number not in r.text
    # still removable
    assert (await client.delete(f"{URL}/{fav['id']}", headers=headers)).status_code == 200


@pytest.mark.asyncio
async def test_timpbills_name_follows_the_person_not_a_stale_copy(client, db_session):
    me, headers = await login_caller(client, db_session)
    other = make_user(db_session, first="Tolu", last="Adeyemi")
    _data(
        await client.post(
            URL,
            json={"kind": "timpbills", "recipient_ref": _ref(db_session, client, me, other)},
            headers=headers,
        ),
        201,
    )
    other.anchor_account.last_name = "Bakare"
    db_session.commit()
    row = _data(await client.get(URL, headers=headers))["favourites"][0]
    assert row["name"] == "Tolu Bakare"


@pytest.mark.asyncio
async def test_user_row_survives_and_favourites_cascade_rules(client, db_session):
    """Favourites hold no money and no secrets; deleting one never touches the
    other person's account."""
    me, headers = await login_caller(client, db_session)
    other = make_user(db_session)
    fav = _data(
        await client.post(
            URL,
            json={"kind": "timpbills", "recipient_ref": _ref(db_session, client, me, other)},
            headers=headers,
        ),
        201,
    )
    await client.delete(f"{URL}/{fav['id']}", headers=headers)
    db_session.refresh(other)
    assert other.anchor_account is not None


@pytest.mark.asyncio
async def test_logo_url_on_bank_favourites_null_on_timpbills(client, db_session, tmp_path, monkeypatch):
    from app.services import bank_logos
    from app.services.bank_logos import BankLogoRegistry

    (tmp_path / f"{BANK}.png").write_bytes(b"\x89PNG\r\n\x1a\nplaceholder-bytes")  # not a real image
    reg = BankLogoRegistry(tmp_path)
    monkeypatch.setattr(bank_logos, "default_registry", lambda: reg)
    me, headers = await login_caller(client, db_session)
    added = _data(await client.post(URL, json=_bank_body(), headers=headers), 201)
    assert added["logo_url"] == reg.url(BANK, "http://test/")
    assert added["logo_url"].startswith(f"http://test/static/bank-logos/{BANK}.png?v=")
    other = make_user(db_session, first="Tolu", last="Adeyemi")
    body = {"kind": "timpbills", "recipient_ref": _ref(db_session, client, me, other)}
    person = _data(await client.post(URL, json=body, headers=headers), 201)
    assert person["logo_url"] is None  # a person, not a bank
    listed = {f["kind"]: f for f in _data(await client.get(URL, headers=headers))["favourites"]}
    assert listed["bank"]["logo_url"] == added["logo_url"]
    assert listed["timpbills"]["logo_url"] is None
    stored = db_session.query(Favourite).filter_by(kind="bank").one()
    assert not hasattr(stored, "logo_url")  # computed at read time, never stored


@pytest.mark.asyncio
async def test_bank_favourite_without_a_logo_file_is_null(client, db_session, tmp_path, monkeypatch):
    from app.services import bank_logos
    from app.services.bank_logos import BankLogoRegistry

    monkeypatch.setattr(bank_logos, "default_registry", lambda: BankLogoRegistry(tmp_path))
    _, headers = await login_caller(client, db_session)
    fav = _data(await client.post(URL, json=_bank_body(), headers=headers), 201)
    assert fav["logo_url"] is None

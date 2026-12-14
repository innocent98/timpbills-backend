"""POST /transfers/bank/suggest: the switch, the answers, and the harvesting guards."""

from app.db.models._enums import UserAccessState
from app.db.models.anchor_account import AnchorAccountStatus
from app.db.models.app_setting import AppSetting
from app.integrations.anchor.factory import get_fake_anchor
from app.integrations.anchor.schemas import Bank
from app.services import bank_suggest_service as suggest_module
from tests.api import test_bank_resolve as resolve_tests
from tests.services.test_p2p_recipient_service import make_user

# The same signed in client and Anchor switch as the resolve tests.
client = resolve_tests.client
_anchor_on = resolve_tests._anchor_on
_caller = resolve_tests._caller
URL = "/api/v1/transfers/bank/suggest"
PHONE_NUMBER = "8012345678"
WALLETS = [("100004", "OPAY"), ("100033", "PALMPAY"), ("090405", "ROLEZ MICROFINANCE BANK")]


class _Calls:
    """Counts name enquiries made on the fake client."""

    def __init__(self, monkeypatch):
        fake = get_fake_anchor()
        have = {b.code for b in fake.banks}
        fake.banks.extend(Bank(code=c, name=n) for c, n in WALLETS if c not in have)
        self.codes: list[str] = []
        real = fake.verify_account

        async def counted(code, number):
            self.codes.append(code)
            return await real(code, number)

        monkeypatch.setattr(fake, "verify_account", counted)


def _on(db):
    db.add(AppSetting(key="bank_suggest_enabled", value="true"))
    db.commit()


def _only_opay(number=PHONE_NUMBER):
    fake = get_fake_anchor()
    for bank in fake.banks:
        if bank.code != "100004":
            fake.miss_account(bank.code, number)
    fake.set_account_name("100004", number, "TEST PERSON")


async def _post(client, headers, number=PHONE_NUMBER):
    return await client.post(URL, json={"account_number": number}, headers=headers)


async def test_off_by_default_makes_no_enquiry(client, db_session, monkeypatch):
    _, headers = await _caller(client, db_session)
    calls = _Calls(monkeypatch)
    r = await _post(client, headers)
    assert r.status_code == 200, r.text
    assert r.json()["data"] == {"enabled": False, "suggestions": []}
    assert calls.codes == []
    assert await client.fake_redis.keys("bank:suggest:*") == []


async def test_only_the_banks_that_answer_are_returned(client, db_session, monkeypatch):
    _, headers = await _caller(client, db_session)
    _on(db_session)
    calls = _Calls(monkeypatch)
    _only_opay()
    r = await _post(client, headers)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["enabled"] is True
    [row] = data["suggestions"]
    assert row["route"] == "bank" and row["bank_code"] == "100004"
    assert row["account_name"] == "TEST PERSON" and row["bank_name"] == "OPAY"
    assert row["logo_url"].endswith(".png?v=" + row["logo_url"].rsplit("=", 1)[1])
    assert PHONE_NUMBER not in row["beneficiary_ref"]
    assert "100004" in calls.codes and len(calls.codes) <= suggest_module.MAX_ENQUIRIES


async def test_the_ref_works_for_a_preview(client, db_session, monkeypatch):
    user, headers = await _caller(client, db_session)
    _on(db_session)
    _Calls(monkeypatch)
    _only_opay()
    ref = (await _post(client, headers)).json()["data"]["suggestions"][0]["beneficiary_ref"]
    from app.services.bank_transfer_lookup_service import BankTransferLookupService

    got = BankTransferLookupService(db_session, None, None).read_beneficiary_ref(ref, user.id)
    assert (got.bank_code, got.account_number) == ("100004", PHONE_NUMBER)


async def test_answers_are_cached_encrypted_without_the_number(client, db_session, monkeypatch):
    _, headers = await _caller(client, db_session)
    _on(db_session)
    calls = _Calls(monkeypatch)
    _only_opay()
    first = (await _post(client, headers)).json()["data"]
    made = len(calls.codes)
    second = (await _post(client, headers)).json()["data"]
    assert len(calls.codes) == made
    assert [s["bank_code"] for s in second["suggestions"]] == ["100004"]
    assert first["suggestions"][0]["account_name"] == second["suggestions"][0]["account_name"]
    keys = await client.fake_redis.keys("bank:suggest:enq:*")
    assert keys
    for key in keys:
        value = await client.fake_redis.get(key)
        assert PHONE_NUMBER not in key and PHONE_NUMBER not in value
        assert "TEST PERSON" not in value
        assert 0 < await client.fake_redis.ttl(key) <= suggest_module.CACHE_TTL_SECONDS


async def test_a_timpbills_number_is_the_free_route_with_no_enquiry(
    client, db_session, monkeypatch
):
    _, headers = await _caller(client, db_session)
    _on(db_session)
    calls = _Calls(monkeypatch)
    target = make_user(db_session, first="ada", last="obi")
    r = await _post(client, headers, target.anchor_account.account_number)
    [row] = r.json()["data"]["suggestions"]
    assert row["route"] == "timpbills" and row["name"] == "Ada Obi" and row["recipient_ref"]
    assert "beneficiary_ref" not in row and "account_name" not in row
    assert calls.codes == []


async def test_the_callers_own_number_suggests_nothing(client, db_session, monkeypatch):
    _, headers = await _caller(client, db_session)
    _on(db_session)
    calls = _Calls(monkeypatch)
    r = await _post(client, headers, "8000000001")
    assert r.json()["data"]["suggestions"] == []
    assert calls.codes == []


async def test_per_minute_limit_is_coded(client, db_session, monkeypatch):
    _, headers = await _caller(client, db_session)
    _on(db_session)
    _Calls(monkeypatch)
    for i in range(suggest_module.PER_MINUTE_LIMIT):
        assert (await _post(client, headers, f"801234567{i}")).status_code == 200
    r = await _post(client, headers, "8012345699")
    assert r.status_code == 429, r.text
    assert r.json()["error"]["code"] == "LOOKUP_LIMIT"


async def test_day_limit(client, db_session, monkeypatch):
    user, headers = await _caller(client, db_session)
    _on(db_session)
    calls = _Calls(monkeypatch)
    await client.fake_redis.set(f"bank:suggest:day:{user.id}", suggest_module.PER_DAY_LIMIT)
    assert (await _post(client, headers)).status_code == 429
    assert calls.codes == []


async def test_the_shared_lookup_lock_also_stops_suggestions(client, db_session, monkeypatch):
    user, headers = await _caller(client, db_session)
    _on(db_session)
    calls = _Calls(monkeypatch)
    await client.fake_redis.set(f"p2p:lookup:lock:{user.id}", "1")
    assert (await _post(client, headers)).status_code == 429
    assert calls.codes == []


async def test_repeated_unknown_numbers_lock_suggestions_only(client, db_session, monkeypatch):
    user, headers = await _caller(client, db_session)
    _on(db_session)
    _Calls(monkeypatch)
    await client.fake_redis.set(
        f"bank:suggest:miss:{user.id}", suggest_module.MISS_LIMIT - 1, ex=60
    )
    for bank in get_fake_anchor().banks:
        get_fake_anchor().miss_account(bank.code, PHONE_NUMBER)
    r = await _post(client, headers)
    assert r.status_code == 200 and r.json()["data"]["suggestions"] == []
    assert (await _post(client, headers, "8011111111")).status_code == 429
    assert not await client.fake_redis.exists(f"p2p:lookup:lock:{user.id}")


async def test_an_enquiry_error_is_not_a_miss_and_is_not_cached(client, db_session, monkeypatch):
    user, headers = await _caller(client, db_session)
    _on(db_session)
    _Calls(monkeypatch)
    from app.integrations.anchor.errors import AnchorUnavailable

    async def down(code, number):
        raise AnchorUnavailable(503, "HTTP 503")

    monkeypatch.setattr(get_fake_anchor(), "verify_account", down)
    r = await _post(client, headers)
    assert r.status_code == 200 and r.json()["data"]["suggestions"] == []
    assert await client.fake_redis.keys("bank:suggest:enq:*") == []
    assert not await client.fake_redis.exists(f"bank:suggest:miss:{user.id}")


async def test_global_ceiling_stops_new_enquiries(client, db_session, monkeypatch):
    _, headers = await _caller(client, db_session)
    _on(db_session)
    calls = _Calls(monkeypatch)
    monkeypatch.setattr(suggest_module, "GLOBAL_ENQUIRIES_PER_DAY", 0)
    r = await _post(client, headers)
    assert r.status_code == 200 and r.json()["data"]["suggestions"] == []
    assert calls.codes == []


async def test_bank_out_gate_and_auth(client, db_session):
    assert (await client.post(URL, json={"account_number": PHONE_NUMBER})).status_code in (401, 403)
    _, headers = await _caller(client, db_session, switch=None)
    _on(db_session)
    r = await _post(client, headers)
    assert r.status_code == 503 and r.json()["error"]["code"] == "PAYMENTS_UNAVAILABLE"


async def test_bad_number_is_422_and_not_echoed(client, db_session):
    _, headers = await _caller(client, db_session)
    bad = "12345abcde99"
    r = await client.post(URL, json={"account_number": bad}, headers=headers)
    assert r.status_code == 422 and bad not in r.text


async def test_every_name_returned_counts_against_the_shared_day_budget(
    client, db_session, monkeypatch
):
    user, headers = await _caller(client, db_session)
    _on(db_session)
    _Calls(monkeypatch)  # every candidate bank answers
    r = await _post(client, headers)
    names = len(r.json()["data"]["suggestions"])
    assert names > 1
    assert int(await client.fake_redis.get(f"p2p:lookup:day:{user.id}")) == names


async def test_one_users_cached_answer_is_not_served_to_another(client, db_session, monkeypatch):
    user, headers = await _caller(client, db_session)
    _on(db_session)
    calls = _Calls(monkeypatch)
    _only_opay()
    await _post(client, headers)
    made = len(calls.codes)
    other = make_user(db_session)
    service = suggest_module.BankSuggestService(db_session, get_fake_anchor(), client.fake_redis)
    assert len(await service.suggest(other, PHONE_NUMBER)) == 1
    assert len(calls.codes) == 2 * made


async def test_an_account_that_cannot_be_paid_looks_like_an_unknown_number(
    client, db_session, monkeypatch
):
    user, headers = await _caller(client, db_session)
    _on(db_session)
    calls = _Calls(monkeypatch)
    target = make_user(db_session, status=AnchorAccountStatus.frozen)
    number = target.anchor_account.account_number
    for bank in get_fake_anchor().banks:
        get_fake_anchor().miss_account(bank.code, number)
    r = await _post(client, headers, number)
    assert r.json()["data"]["suggestions"] == []
    assert "000023" not in calls.codes  # our own bank is never name checked for it
    expected = 1 if calls.codes else 0
    assert int(await client.fake_redis.get(f"bank:suggest:miss:{user.id}") or 0) == expected


async def test_a_user_who_cannot_send_gets_nothing(client, db_session, monkeypatch):
    user, headers = await _caller(client, db_session)
    _on(db_session)
    calls = _Calls(monkeypatch)
    user.access_state = UserAccessState.restricted
    db_session.commit()
    r = await _post(client, headers)
    assert r.status_code == 200 and r.json()["data"]["suggestions"] == []
    assert calls.codes == []

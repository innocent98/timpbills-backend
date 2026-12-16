"""The free lock on savings pockets, over HTTP (approved 2026-12-15).

Same harness as ``test_pockets.py``. Days are relative to today in Lagos, so
the file does not rot.
"""
# ruff: noqa: F811  (fixtures imported from the bank send module)

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from app.core.config import settings
from app.db.models.savings_pocket import SavingsPocket
from app.services import pocket_lock, pocket_service
from tests.api.test_bank_send import _pin_token, _sender, client  # noqa: F401
from tests.api.test_pockets import API, _err, _key, _pin, _setup

_TODAY = pocket_lock.today_lagos(datetime.now(UTC))
IN_30 = (_TODAY + timedelta(days=30)).isoformat()
IN_60 = (_TODAY + timedelta(days=60)).isoformat()


@pytest.fixture(autouse=True)
def _pockets_on(monkeypatch):
    monkeypatch.setattr(settings, "POCKETS_ENABLED", True)
    # The push goes to the queue in production; nothing to deliver here.
    monkeypatch.setattr(pocket_service, "_send_break_notice", lambda *a: None)


async def _locked_pocket(client, headers, pin, *, save="3000", lock_until=IN_30, **extra):
    r = await client.post(
        API,
        json={
            "name": "Rent",
            "target_amount": "50000",
            "colour": "green",
            "lock_until": lock_until,
            **extra,
        },
        headers=_key(headers),
    )
    assert r.status_code == 201, r.text
    pocket = r.json()["data"]["pocket"]
    d = await client.post(
        f"{API}/{pocket['id']}/deposits", json={"amount": save}, headers=_pin(headers, pin)
    )
    assert d.status_code == 201, d.text
    return pocket


async def test_create_returns_the_dates_and_an_always_present_lock(client, db_session):
    _u, headers, _pin_t = await _setup(client, db_session)
    plain = (
        await client.post(
            API,
            json={"name": "Plain", "target_amount": "5000", "colour": "ink"},
            headers=_key(headers),
        )
    ).json()["data"]["pocket"]
    assert plain["target_date"] is None
    assert plain["lock"] == {
        "state": "none",
        "until": None,
        "break_requested_at": None,
        "break_ready_at": None,
        "break_available_at": None,
    }

    r = await client.post(
        API,
        json={
            "name": "Rent",
            "target_amount": "50000",
            "colour": "green",
            "target_date": IN_60,
            "lock_until": IN_30,
        },
        headers=_key(headers),
    )
    assert r.status_code == 201, r.text
    p = r.json()["data"]["pocket"]
    assert p["target_date"] == IN_60
    assert p["lock"] == {
        "state": "locked",
        "until": IN_30,
        "break_requested_at": None,
        "break_ready_at": None,
        "break_available_at": None,
    }


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"lock_until": "tomorrow"}, "POCKET_LOCK_DATE_INVALID"),
        ({"lock_until": (_TODAY + timedelta(days=3)).isoformat()}, "POCKET_LOCK_TOO_SOON"),
        ({"lock_until": "2099-01-01"}, "POCKET_LOCK_TOO_FAR"),
        ({"target_date": _TODAY.isoformat()}, "POCKET_TARGET_DATE_INVALID"),
    ],
)
async def test_create_refuses_bad_dates(client, db_session, body, code):
    _u, headers, _p = await _setup(client, db_session)
    r = await client.post(
        API,
        json={"name": "Rent", "target_amount": "5000", "colour": "green", **body},
        headers=_key(headers),
    )
    assert r.status_code == 400 and _err(r)["code"] == code
    assert "-" not in _err(r)["message"]


async def test_create_replay_with_a_different_lock_is_a_key_conflict(client, db_session):
    _u, headers, _p = await _setup(client, db_session)
    hdrs = _key(headers, "same-lock-create")
    body = {"name": "Rent", "target_amount": "5000", "colour": "green", "lock_until": IN_30}
    first = await client.post(API, json=body, headers=hdrs)
    again = await client.post(API, json=body, headers=hdrs)
    assert first.status_code == again.status_code == 201
    other = await client.post(API, json={**body, "lock_until": IN_60}, headers=hdrs)
    assert other.status_code == 409 and _err(other)["code"] == "IDEMPOTENCY_CONFLICT"


async def test_withdraw_and_delete_are_refused_while_locked(client, db_session):
    _u, headers, pin = await _setup(client, db_session)
    p = await _locked_pocket(client, headers, pin)
    r = await client.post(
        f"{API}/{p['id']}/withdrawals", json={"amount": "500"}, headers=_key(headers)
    )
    assert r.status_code == 409 and _err(r)["code"] == "POCKET_LOCKED"
    assert "no charge" in _err(r)["message"] and "-" not in _err(r)["message"]
    r = await client.post(f"{API}/{p['id']}/withdrawals", headers=_key(headers))
    assert r.status_code == 409 and _err(r)["code"] == "POCKET_LOCKED"
    r = await client.delete(f"{API}/{p['id']}", headers=headers)
    assert r.status_code == 409 and _err(r)["code"] == "POCKET_LOCKED"
    detail = (await client.get(f"{API}/{p['id']}", headers=headers)).json()["data"]["pocket"]
    assert detail["balance"] == "3000.00" and detail["status"] == "open"


async def test_more_money_can_be_added_while_locked(client, db_session):
    _u, headers, pin = await _setup(client, db_session)
    p = await _locked_pocket(client, headers, pin)
    r = await client.post(
        f"{API}/{p['id']}/deposits", json={"amount": "700"}, headers=_pin(headers, pin)
    )
    assert r.status_code == 201 and r.json()["data"]["pocket"]["balance"] == "3700.00"


async def test_break_wait_cancel_and_break_again(client, db_session):
    _u, headers, pin = await _setup(client, db_session)
    p = await _locked_pocket(client, headers, pin)
    url = f"{API}/{p['id']}/lock/break"

    r = await client.post(url, headers=headers)
    assert r.status_code == 200, r.text
    lock = r.json()["data"]["pocket"]["lock"]
    assert lock["state"] == "breaking" and lock["until"] == IN_30
    ready = datetime.fromisoformat(lock["break_ready_at"])
    asked = datetime.fromisoformat(lock["break_requested_at"])
    assert ready - asked == timedelta(hours=48)

    again = await client.post(url, headers=headers)  # a repeat changes nothing
    assert again.status_code == 200
    assert again.json()["data"]["pocket"]["lock"] == lock

    r = await client.post(
        f"{API}/{p['id']}/withdrawals", json={"amount": "100"}, headers=_key(headers)
    )
    assert r.status_code == 409 and _err(r)["code"] == "POCKET_LOCK_BREAKING"

    r = await client.delete(url, headers=headers)
    assert r.status_code == 200
    assert r.json()["data"]["pocket"]["lock"]["state"] == "locked"
    r = await client.delete(url, headers=headers)
    assert r.status_code == 409 and _err(r)["code"] == "POCKET_BREAK_NOT_PENDING"


async def test_the_money_moves_once_the_break_has_run(client, db_session):
    """Backdate the break instead of waiting 48 hours: the server compares the
    stored time with its own clock."""
    _u, headers, pin = await _setup(client, db_session)
    p = await _locked_pocket(client, headers, pin)
    assert (await client.post(f"{API}/{p['id']}/lock/break", headers=headers)).status_code == 200
    row = db_session.get(SavingsPocket, UUID(p["id"]))
    row.lock_break_requested_at = datetime.now(UTC) - timedelta(hours=49)
    row.lock_break_effective_at = datetime.now(UTC) - timedelta(hours=1)
    db_session.commit()
    r = await client.post(
        f"{API}/{p['id']}/withdrawals", json={"amount": "1000"}, headers=_key(headers)
    )
    assert r.status_code == 201, r.text
    assert r.json()["data"]["pocket"]["lock"]["state"] == "none"
    assert r.json()["data"]["pocket"]["lock"]["until"] is None


async def test_lock_an_existing_pocket_then_refuse_a_second_date(client, db_session):
    _u, headers, _p = await _setup(client, db_session)
    p = (
        await client.post(
            API,
            json={"name": "Rent", "target_amount": "5000", "colour": "green"},
            headers=_key(headers),
        )
    ).json()["data"]["pocket"]
    url = f"{API}/{p['id']}/lock"
    r = await client.post(url, json={"until": IN_30}, headers=headers)
    assert r.status_code == 200 and r.json()["data"]["pocket"]["lock"]["state"] == "locked"
    same = await client.post(url, json={"until": IN_30}, headers=headers)
    assert same.status_code == 200
    other = await client.post(url, json={"until": IN_60}, headers=headers)
    assert other.status_code == 409 and _err(other)["code"] == "POCKET_ALREADY_LOCKED"
    bad = await client.post(url, json={"until": "soon"}, headers=headers)
    assert bad.status_code in (400, 409)
    nobody = await client.post(url, json={}, headers=headers)
    assert nobody.status_code in (400, 409)


async def test_lock_errors_and_unknown_pocket(client, db_session):
    _u, headers, _p = await _setup(client, db_session)
    p = (
        await client.post(
            API,
            json={"name": "Rent", "target_amount": "5000", "colour": "green"},
            headers=_key(headers),
        )
    ).json()["data"]["pocket"]
    r = await client.post(f"{API}/{p['id']}/lock", json={"until": "soon"}, headers=headers)
    assert r.status_code == 400 and _err(r)["code"] == "POCKET_LOCK_DATE_INVALID"
    r = await client.post(f"{API}/{p['id']}/lock", json={}, headers=headers)
    assert r.status_code == 400 and _err(r)["code"] == "POCKET_LOCK_DATE_INVALID"
    r = await client.post(f"{API}/{p['id']}/lock/break", headers=headers)
    assert r.status_code == 409 and _err(r)["code"] == "POCKET_NOT_LOCKED"
    missing = "00000000-0000-4000-8000-000000000000"
    for call in (
        client.post(f"{API}/{missing}/lock", json={"until": IN_30}, headers=headers),
        client.post(f"{API}/{missing}/lock/break", headers=headers),
        client.delete(f"{API}/{missing}/lock/break", headers=headers),
    ):
        r = await call
        assert r.status_code == 404 and _err(r)["code"] == "POCKET_NOT_FOUND"


async def test_patch_sets_and_clears_the_target_date(client, db_session):
    _u, headers, _p = await _setup(client, db_session)
    p = (
        await client.post(
            API,
            json={"name": "Rent", "target_amount": "5000", "colour": "green"},
            headers=_key(headers),
        )
    ).json()["data"]["pocket"]
    r = await client.patch(f"{API}/{p['id']}", json={"target_date": IN_60}, headers=headers)
    assert r.status_code == 200 and r.json()["data"]["pocket"]["target_date"] == IN_60
    r = await client.patch(f"{API}/{p['id']}", json={"name": "Rent 2"}, headers=headers)
    assert r.json()["data"]["pocket"]["target_date"] == IN_60
    r = await client.patch(f"{API}/{p['id']}", json={"target_date": None}, headers=headers)
    assert r.status_code == 200 and r.json()["data"]["pocket"]["target_date"] is None
    r = await client.patch(f"{API}/{p['id']}", json={"target_date": "2020-01-01"}, headers=headers)
    assert r.status_code == 400 and _err(r)["code"] == "POCKET_TARGET_DATE_INVALID"


async def test_list_carries_the_lock_rules_and_each_pockets_lock(client, db_session):
    _u, headers, pin = await _setup(client, db_session)
    await _locked_pocket(client, headers, pin)
    data = (await client.get(API, headers=headers)).json()["data"]
    assert data["lock_rules"] == {
        "min_days": 7,
        "max_months": 24,
        "cooling_hours": 48,
        "break_cooldown_hours": 24,
    }
    assert data["target_date_rules"] == {"min_days": 1, "max_years": 10}
    assert data["pockets"][0]["lock"]["state"] == "locked"
    assert data["pockets"][0]["lock"]["until"] == IN_30


async def test_flag_off_does_not_strand_locked_money(client, db_session, monkeypatch):
    _u, headers, pin = await _setup(client, db_session)
    p = await _locked_pocket(client, headers, pin)
    monkeypatch.setattr(settings, "POCKETS_ENABLED", False)
    r = await client.post(
        f"{API}/{p['id']}/withdrawals", json={"amount": "1000"}, headers=_key(headers)
    )
    assert r.status_code == 201, r.text
    r = await client.post(f"{API}/{p['id']}/lock", json={"until": IN_60}, headers=headers)
    assert r.status_code == 403 and _err(r)["code"] == "FEATURE_DISABLED"


async def test_break_cancel_break_is_held_back_and_the_pocket_says_until_when(client, db_session):
    """Pocket gaps (2026-12-15): one break request per pocket per 24 hours,
    counted from the request that was cancelled."""
    _u, headers, pin = await _setup(client, db_session)
    p = await _locked_pocket(client, headers, pin)
    url = f"{API}/{p['id']}/lock/break"
    assert (await client.post(url, headers=headers)).status_code == 200
    assert (await client.delete(url, headers=headers)).status_code == 200

    shown = (await client.get(f"{API}/{p['id']}", headers=headers)).json()["data"]["pocket"]
    available = datetime.fromisoformat(shown["lock"]["break_available_at"])
    assert shown["lock"]["state"] == "locked"
    assert timedelta(hours=23) < available - datetime.now(UTC) <= timedelta(hours=24)

    r = await client.post(url, headers=headers)
    assert r.status_code == 409, r.text
    err = _err(r)
    assert err["code"] == "POCKET_BREAK_COOLDOWN"
    assert err["message"].startswith("You cancelled a break on this pocket a short while ago.")
    assert "-" not in err["message"]

    # Once the hold has passed the request goes through and the field clears.
    row = db_session.get(SavingsPocket, UUID(p["id"]))
    row.lock_break_next_at = datetime.now(UTC) - timedelta(minutes=1)
    db_session.commit()
    ok = await client.post(url, headers=headers)
    assert ok.status_code == 200
    lock = ok.json()["data"]["pocket"]["lock"]
    assert lock["state"] == "breaking" and lock["break_available_at"] is None

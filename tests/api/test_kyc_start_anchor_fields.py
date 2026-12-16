"""POST /kyc/verify/start profile fields and GET /kyc/config anchor flag."""

import base64
from datetime import date

import pytest

from app.core.config import settings
from app.db.models.kyc_record import KycRecord
from app.db.models.user import KycLevel, User

from tests.api.test_kyc_endpoints import client as _client_fixture

client = _client_fixture  # re-export the fixture under its name
from tests.e2e.test_auth_full_flows import _seed_logged_in_user


@pytest.fixture(autouse=True)
def _pii(monkeypatch):
    monkeypatch.setattr(
        settings, "PII_ENCRYPTION_KEYS", "k1:" + base64.b64encode(b"\x01" * 32).decode()
    )
    monkeypatch.setattr(settings, "PII_ACTIVE_KEY_ID", "k1")
    monkeypatch.setattr(settings, "PII_BLIND_INDEX_KEY", "b" * 40)


def _tier1(db, *, dob=date(1990, 1, 1), gender=None):
    u = db.query(User).filter(User.email == "e@e.co").one()
    u.kyc_level = KycLevel.tier_1
    u.date_of_birth = dob
    u.gender = gender
    db.commit()


ADDR = {"line1": "12 Marina Road", "city": "Ikeja", "state": "lagos"}


@pytest.mark.asyncio
async def test_config_exposes_anchor_enabled(client, monkeypatch):
    _, headers = await _seed_logged_in_user(client)
    for flag in (True, False):
        monkeypatch.setattr(settings, "ANCHOR_ENABLED", flag)
        r = await client.get("/api/v1/kyc/config", headers=headers)
        assert r.json()["data"]["anchor_enabled"] is flag


@pytest.mark.asyncio
async def test_start_requires_profile_fields_when_flag_on(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    _, headers = await _seed_logged_in_user(client)
    _tier1(db_session)
    r = await client.post(
        "/api/v1/kyc/verify/start",
        json={"verification_type": "bvn", "id_number": "22222222211"},
        headers=headers,
    )
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "PROFILE_INCOMPLETE"
    assert err["details"]["fields"] == ["gender", "address"]
    assert db_session.query(KycRecord).count() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("profile_gender", ["other", "prefer_not_to_say"])
async def test_non_binary_profile_gender_is_still_asked(
    client, db_session, monkeypatch, profile_gender
):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    _, headers = await _seed_logged_in_user(client)
    _tier1(db_session, gender=profile_gender)
    r = await client.post(
        "/api/v1/kyc/verify/start",
        json={"verification_type": "bvn", "id_number": "22222222211", "address": ADDR},
        headers=headers,
    )
    assert r.status_code == 422
    assert r.json()["error"]["details"]["fields"] == ["gender"]


@pytest.mark.asyncio
async def test_start_with_profile_fields_ok_and_never_echoes_bvn(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    _, headers = await _seed_logged_in_user(client)
    _tier1(db_session)
    r = await client.post(
        "/api/v1/kyc/verify/start",
        json={
            "verification_type": "bvn",
            "id_number": "22222222211",
            "gender": "female",
            "address": ADDR,
        },
        headers=headers,
    )
    assert r.status_code == 200
    assert "22222222211" not in r.text
    assert r.json()["data"]["reference_id"].startswith("KYC-BVN-")


@pytest.mark.asyncio
async def test_malformed_bvn_422_does_not_echo_input(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    _, headers = await _seed_logged_in_user(client)
    _tier1(db_session)
    r = await client.post(
        "/api/v1/kyc/verify/start",
        json={
            "verification_type": "bvn",
            "id_number": "2222222221X",
            "gender": "female",
            "address": ADDR,
        },
        headers=headers,
    )
    assert r.status_code == 422
    assert "2222222221X" not in r.text


@pytest.mark.asyncio
async def test_start_ignores_profile_fields_when_flag_off(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", False)
    _, headers = await _seed_logged_in_user(client)
    _tier1(db_session)
    r = await client.post(
        "/api/v1/kyc/verify/start",
        json={"verification_type": "bvn"},
        headers=headers,
    )
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_missing_field_422_does_not_echo_raw_body(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    _, headers = await _seed_logged_in_user(client)
    r = await client.post(
        "/api/v1/kyc/verify/start",
        content='{"id_number": "22222222211"',  # truncated JSON
        headers={**headers, "content-type": "application/json"},
    )
    assert r.status_code == 422
    assert "22222222211" not in r.text


@pytest.mark.asyncio
async def test_bare_json_string_body_422_does_not_echo(client, monkeypatch):
    _, headers = await _seed_logged_in_user(client)
    r = await client.post(
        "/api/v1/kyc/verify/start",
        content='"22222222211"',
        headers={**headers, "content-type": "application/json"},
    )
    assert r.status_code == 422
    assert "22222222211" not in r.text

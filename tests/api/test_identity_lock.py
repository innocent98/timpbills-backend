"""Gap 19: once BVN-verified (tier 2+), the name and the BVN gender are locked;
/auth/me says which fields are locked and the BVN legal name."""

from datetime import date

import pytest

from app.db.models.anchor_account import AnchorAccount
from app.db.models.user import KycLevel
from tests.api import statement_fixtures
from tests.api.statement_fixtures import login_caller

client = statement_fixtures.client  # the shared async client fixture
ME = "/api/v1/auth/me"


def _bvn(db, user, *, first="ADA", middle="CHINWE", last="OBI", gender="Female"):
    row = db.query(AnchorAccount).filter_by(user_id=user.id).one()
    row.first_name, row.middle_name, row.last_name, row.gender = first, middle, last, gender
    db.commit()


async def _me(client, headers) -> dict:
    r = await client.get(ME, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["data"]


async def _patch(client, headers, body):
    return await client.patch(ME, json=body, headers=headers)


@pytest.mark.asyncio
async def test_unverified_user_has_nothing_locked(client, db_session):
    _, headers = await login_caller(client, db_session, kyc=KycLevel.tier_1)
    ident = (await _me(client, headers))["identity"]
    assert ident == {"verified": False, "source": None, "legal_name": None, "locked_fields": []}


@pytest.mark.asyncio
async def test_dob_lock_before_bvn_is_reported(client, db_session):
    # Existing rule, unchanged: DOB is fixed from tier 1 once set (betting 18+).
    me, headers = await login_caller(client, db_session, kyc=KycLevel.tier_1)
    me.date_of_birth = date(1990, 1, 1)
    db_session.commit()
    ident = (await _me(client, headers))["identity"]
    assert ident["verified"] is False and ident["locked_fields"] == ["date_of_birth"]


@pytest.mark.asyncio
async def test_verified_user_identity_block(client, db_session):
    me, headers = await login_caller(client, db_session, kyc=KycLevel.tier_2)
    me.date_of_birth = date(1990, 1, 1)
    db_session.commit()
    _bvn(db_session, me)
    ident = (await _me(client, headers))["identity"]
    assert ident == {
        "verified": True,
        "source": "bvn",
        "legal_name": "Ada Chinwe Obi",
        "locked_fields": ["full_name", "date_of_birth", "gender"],
    }


@pytest.mark.asyncio
async def test_verified_without_a_stored_bvn_name(client, db_session):
    # BVN passed outside the rollout gate: tier 2, nothing stored. Name still locked.
    _, headers = await login_caller(client, db_session, kyc=KycLevel.tier_2)
    ident = (await _me(client, headers))["identity"]
    assert ident["verified"] is True and ident["legal_name"] is None
    assert ident["locked_fields"] == ["full_name"]


@pytest.mark.asyncio
async def test_name_change_refused_after_bvn(client, db_session):
    me, headers = await login_caller(client, db_session, kyc=KycLevel.tier_2)
    before = me.full_name
    r = await _patch(client, headers, {"full_name": "Someone Else"})
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "FULL_NAME_LOCKED"
    assert "BVN" in err["message"]
    db_session.refresh(me)
    assert me.full_name == before
    same = await _patch(client, headers, {"full_name": before})  # unchanged value: fine
    assert same.status_code == 200, same.text


@pytest.mark.asyncio
async def test_gender_locked_only_when_the_bvn_gave_one(client, db_session):
    me, headers = await login_caller(client, db_session, kyc=KycLevel.tier_2)
    ok = await _patch(client, headers, {"gender": "male"})  # no BVN gender on file
    assert ok.status_code == 200, ok.text
    _bvn(db_session, me, gender="Female")
    me.gender = "female"
    db_session.commit()
    r = await _patch(client, headers, {"gender": "male"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "GENDER_LOCKED"


@pytest.mark.asyncio
async def test_address_stays_editable_and_nothing_applies_on_a_refusal(client, db_session):
    me, headers = await login_caller(client, db_session, kyc=KycLevel.tier_2)
    ok = await _patch(client, headers, {"address": "12 Placeholder Street, Lagos"})
    assert ok.status_code == 200, ok.text
    r = await _patch(
        client, headers, {"address": "99 Other Placeholder Road", "full_name": "New Name"}
    )
    assert r.status_code == 409
    db_session.refresh(me)
    assert me.address == "12 Placeholder Street, Lagos"  # whole request refused


@pytest.mark.asyncio
async def test_name_editable_before_bvn(client, db_session):
    me, headers = await login_caller(client, db_session, kyc=KycLevel.tier_1)
    r = await _patch(client, headers, {"full_name": "Typed Name"})
    assert r.status_code == 200, r.text
    db_session.refresh(me)
    assert me.full_name == "Typed Name"


@pytest.mark.asyncio
async def test_patch_response_carries_identity(client, db_session):
    _, headers = await login_caller(client, db_session, kyc=KycLevel.tier_2)
    r = await _patch(client, headers, {"address": "12 Placeholder Street, Lagos"})
    assert r.json()["data"]["identity"]["locked_fields"] == ["full_name"]

"""Minimum app version gate (phase 7 L4, N10).

Route-level ``dependencies`` resolve before the endpoint's own (auth) dependencies,
so an unauthenticated request is enough to see whether the gate fires: a 426 means
the gate refused it; anything else means it let the request through to auth."""

# ruff: noqa: F811, F401
import pytest

from app.db.models.app_setting import AppSetting
from app.services import app_version_gate
from tests.api.test_bank_resolve import client

MONEY_ROUTES = [
    ("post", "/api/v1/wallet/fund"),
    ("post", "/api/v1/bills/airtime"),
    ("post", "/api/v1/bills/airtime/international"),
    ("post", "/api/v1/bills/data"),
    ("post", "/api/v1/bills/electricity"),
    ("post", "/api/v1/bills/cable"),
    ("post", "/api/v1/bills/showmax"),
    ("post", "/api/v1/bills/education"),
    ("post", "/api/v1/bills/gift-cards"),
    ("post", "/api/v1/transfers/p2p"),
    ("get", "/api/v1/transfers/banks"),
    ("get", "/api/v1/account/bank"),
    ("post", "/api/v1/kyc/verify/start"),
    ("post", "/api/v1/pockets"),
    ("post", "/api/v1/pockets/00000000-0000-0000-0000-000000000001/deposits"),
    ("post", "/api/v1/pockets/00000000-0000-0000-0000-000000000001/withdrawals"),
]

NON_MONEY_ROUTES = [
    ("post", "/api/v1/auth/login"),
    ("get", "/api/v1/users/me/notification-preferences"),
    ("get", "/api/v1/bills/services"),
    ("get", "/api/v1/bills/airtime/networks"),
    ("get", "/api/v1/transactions"),
    ("post", "/api/v1/webhooks/paystack"),
    ("get", "/api/v1/admin/users"),
    ("post", "/api/v1/bills/electricity/validate-meter"),
    ("get", "/api/v1/health"),
]


@pytest.fixture(autouse=True)
def _fresh_cache():
    app_version_gate.clear_cache()
    yield
    app_version_gate.clear_cache()


def _set_min(db, ios=None, android=None):
    if ios is not None:
        db.merge(AppSetting(key="min_app_build_ios", value=str(ios)))
    if android is not None:
        db.merge(AppSetting(key="min_app_build_android", value=str(android)))
    db.commit()
    app_version_gate.clear_cache()


async def _call(client, method, url, headers=None):
    kwargs = {"headers": headers or {}}
    if method == "post":
        kwargs["json"] = {}
    return await getattr(client, method)(url, **kwargs)


@pytest.mark.parametrize("method,url", MONEY_ROUTES)
async def test_minimum_zero_lets_everything_through(client, db_session, method, url):
    _set_min(db_session, ios=0, android=0)
    assert (await _call(client, method, url)).status_code != 426


@pytest.mark.parametrize("method,url", MONEY_ROUTES)
async def test_missing_header_426_when_minimum_set(client, db_session, method, url):
    _set_min(db_session, ios=11, android=11)
    assert (await _call(client, method, url)).status_code == 426


async def test_absent_rows_mean_off(client):
    assert (await _call(client, "post", "/api/v1/transfers/p2p")).status_code != 426


async def test_old_build_426_new_build_ok_per_platform(client, db_session):
    _set_min(db_session, ios=12, android=11)
    url = "/api/v1/bills/airtime"
    ios_old = {"X-App-Version": "1.2.8+11", "X-App-Platform": "ios"}
    ios_new = {"X-App-Version": "1.2.9+12", "X-App-Platform": "ios"}
    android_ok = {"X-App-Version": "1.2.8+11", "X-App-Platform": "android"}
    android_old = {"X-App-Version": "1.2.7+10", "X-App-Platform": "android"}
    assert (await _call(client, "post", url, ios_old)).status_code == 426
    assert (await _call(client, "post", url, ios_new)).status_code != 426
    assert (await _call(client, "post", url, android_ok)).status_code != 426
    assert (await _call(client, "post", url, android_old)).status_code == 426


async def test_unknown_platform_uses_higher_minimum(client, db_session):
    _set_min(db_session, ios=12, android=11)
    headers = {"X-App-Version": "1.2.8+11"}
    assert (await _call(client, "post", "/api/v1/bills/airtime", headers)).status_code == 426
    headers = {"X-App-Version": "1.2.9+12", "X-App-Platform": "web"}
    assert (await _call(client, "post", "/api/v1/bills/airtime", headers)).status_code != 426


@pytest.mark.parametrize("value", ["", "1.2.8", "1.2.8+", "1.2.8+abc", "garbage", "+-3"])
async def test_unparseable_header_treated_as_missing(client, db_session, value):
    _set_min(db_session, ios=11, android=11)
    headers = {"X-App-Version": value, "X-App-Platform": "ios"}
    assert (await _call(client, "post", "/api/v1/bills/airtime", headers)).status_code == 426


@pytest.mark.parametrize("value", ["", "abc", "-5"])
async def test_bad_setting_value_means_off(client, db_session, value):
    _set_min(db_session, ios=value, android=value)
    assert (await _call(client, "post", "/api/v1/bills/airtime")).status_code != 426


@pytest.mark.parametrize("method,url", NON_MONEY_ROUTES)
async def test_non_money_routes_never_426(client, db_session, method, url):
    _set_min(db_session, ios=999, android=999)
    assert (await _call(client, method, url)).status_code != 426


async def test_426_envelope_shape_and_copy_no_dashes(client, db_session):
    _set_min(db_session, ios=11, android=11)
    resp = await _call(client, "post", "/api/v1/transfers/p2p")
    assert resp.status_code == 426
    body = resp.json()
    assert body["success"] is False
    assert body["data"] is None
    assert body["error"]["code"] == "APP_UPDATE_REQUIRED"
    assert body["error"]["message"] == "Please update Timpbills to continue."
    assert "—" not in body["error"]["message"]
    assert "–" not in body["error"]["message"]


def test_parse_build():
    assert app_version_gate.parse_build("1.2.8+11") == 11
    assert app_version_gate.parse_build(" 1.2.8+11 ") == 11
    assert app_version_gate.parse_build(None) is None
    assert app_version_gate.parse_build("1.2.8") is None
    assert app_version_gate.parse_build("1.0+\u00b2") is None
    assert app_version_gate.parse_build("1.0+\u0663") is None

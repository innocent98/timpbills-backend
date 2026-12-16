"""GET /transactions/summary: Money in / out, per day, per category, for a date range."""

from datetime import UTC, datetime, timedelta

import pytest

from app.db.models._enums import TransactionStatus as S
from app.db.models._enums import TransactionType as T
from tests.api import summary_fixtures
from tests.api.summary_fixtures import login_caller, seed_tx
from tests.services.test_p2p_recipient_service import make_user

client = summary_fixtures.client
URL = "/api/v1/transactions/summary"
NOON = datetime(2026, 12, 3, 11, 0, tzinfo=UTC)  # 12:00 in Lagos (UTC+1)


def _get(client, headers, frm="2026-12-01", to="2026-12-31", **extra):
    q = f"?from={frm}&to={to}" + "".join(f"&{k}={v}" for k, v in extra.items())
    return client.get(URL + q, headers=headers)


async def _ok(client, headers, **kw) -> dict:
    r = await _get(client, headers, **kw)
    assert r.status_code == 200, r.text
    return r.json()["data"]


@pytest.mark.asyncio
async def test_requires_auth(client, db_session):
    assert (await client.get(URL + "?from=2026-12-01&to=2026-12-07")).status_code in (401, 403)


@pytest.mark.asyncio
async def test_empty_range_is_zeros_with_every_day_listed(client, db_session):
    _, headers = await login_caller(client, db_session)
    d = await _ok(client, headers, frm="2026-12-01", to="2026-12-07")
    assert d["money_in"] == "0.00" and d["money_out"] == "0.00"
    assert d["currency"] == "NGN"
    assert d["from"] == "2026-12-01" and d["to"] == "2026-12-07"
    assert [x["date"] for x in d["days"]] == [f"2026-12-0{i}" for i in range(1, 8)]
    assert all(x["in"] == "0.00" and x["out"] == "0.00" for x in d["days"])
    assert d["by_category"] == []


@pytest.mark.asyncio
async def test_in_and_out_totals_by_type_and_status(client, db_session):
    me, headers = await login_caller(client, db_session)
    # money in: funding, received, reward (success only)
    seed_tx(db_session, me, T.wallet_funding, "10000.00", at=NOON)
    seed_tx(db_session, me, T.p2p_received, "2500.00", at=NOON)
    seed_tx(db_session, me, T.reward, "100.00", at=NOON)
    seed_tx(db_session, me, T.wallet_funding, "9999.00", status=S.pending, at=NOON)
    # money out: transfers, bills, fees, clawback (pending and processing count: money is held)
    seed_tx(db_session, me, T.p2p_sent, "3000.00", at=NOON)
    seed_tx(db_session, me, T.bank_transfer, "4000.00", status=S.processing, at=NOON)
    seed_tx(db_session, me, T.airtime, "500.00", at=NOON)
    seed_tx(db_session, me, T.electricity, "1500.00", status=S.pending, at=NOON)
    seed_tx(db_session, me, T.transfer_fee, "10.00", at=NOON)
    seed_tx(db_session, me, T.levy, "50.00", at=NOON)
    seed_tx(db_session, me, T.reward_clawback, "20.00", at=NOON)
    # never counted: failed, refunded, refund rows both ways, internal migration
    seed_tx(db_session, me, T.airtime, "700.00", status=S.failed, at=NOON)
    seed_tx(db_session, me, T.data, "800.00", status=S.refunded, at=NOON)
    seed_tx(db_session, me, T.bank_transfer, "900.00", status=S.refund_pending, at=NOON)
    seed_tx(db_session, me, T.refund, "700.00", at=NOON)
    seed_tx(db_session, me, T.migration, "55555.00", at=NOON)
    d = await _ok(client, headers)
    assert d["money_in"] == "12600.00"
    assert d["money_out"] == "9080.00"
    day = next(x for x in d["days"] if x["date"] == "2026-12-03")
    assert (day["in"], day["out"]) == ("12600.00", "9080.00")


@pytest.mark.asyncio
async def test_refund_failed_still_counts_as_out_money_stayed_gone(client, db_session):
    me, headers = await login_caller(client, db_session)
    seed_tx(db_session, me, T.airtime, "600.00", status=S.refund_failed, at=NOON)
    assert (await _ok(client, headers))["money_out"] == "600.00"


@pytest.mark.asyncio
async def test_days_use_lagos_midnight_and_range_bounds_are_local_dates(client, db_session):
    me, headers = await login_caller(client, db_session)
    # 23:30 UTC on Dec 1 is 00:30 on Dec 2 in Lagos
    late = datetime(2026, 12, 1, 23, 30, tzinfo=UTC)
    seed_tx(db_session, me, T.p2p_sent, "1000.00", at=late)
    d = await _ok(client, headers, frm="2026-12-01", to="2026-12-02")
    by = {x["date"]: x for x in d["days"]}
    assert by["2026-12-01"]["out"] == "0.00"
    assert by["2026-12-02"]["out"] == "1000.00"
    only_first = await _ok(client, headers, frm="2026-12-01", to="2026-12-01")
    assert only_first["money_out"] == "0.00"
    # the last second of the end date is inside, the first second after is not
    edge_in = datetime(2026, 12, 7, 22, 59, 59, tzinfo=UTC)  # 23:59:59 Lagos on Dec 7
    edge_out = datetime(2026, 12, 7, 23, 0, 0, tzinfo=UTC)  # 00:00:00 Dec 8
    seed_tx(db_session, me, T.airtime, "10.00", at=edge_in)
    seed_tx(db_session, me, T.airtime, "20.00", at=edge_out)
    week = await _ok(client, headers, frm="2026-12-01", to="2026-12-07")
    assert week["money_out"] == "1010.00"


@pytest.mark.asyncio
async def test_only_my_own_transactions(client, db_session):
    me, headers = await login_caller(client, db_session)
    other = make_user(db_session)
    seed_tx(db_session, other, T.wallet_funding, "50000.00", at=NOON)
    seed_tx(db_session, other, T.p2p_sent, "40000.00", at=NOON)
    d = await _ok(client, headers)
    assert d["money_in"] == "0.00" and d["money_out"] == "0.00"
    assert d["by_category"] == []


@pytest.mark.asyncio
async def test_heavy_user_whole_range_counted_not_one_page(client, db_session):
    """The list endpoint pages at 20 to 100 rows; the summary must cover them all."""
    me, headers = await login_caller(client, db_session)
    for i in range(130):
        seed_tx(db_session, me, T.p2p_sent, "100.00", at=NOON + timedelta(minutes=i))
        seed_tx(db_session, me, T.wallet_funding, "250.00", at=NOON + timedelta(minutes=i))
    d = await _ok(client, headers)
    assert d["money_out"] == "13000.00"
    assert d["money_in"] == "32500.00"


@pytest.mark.asyncio
async def test_by_category_bills_stored_category_unknown_and_fees(client, db_session):
    me, headers = await login_caller(client, db_session)
    seed_tx(db_session, me, T.p2p_sent, "3000.00", category="food", at=NOON)
    seed_tx(db_session, me, T.bank_transfer, "2000.00", category="food", at=NOON)
    seed_tx(db_session, me, T.p2p_sent, "700.00", category="rent", at=NOON)
    seed_tx(db_session, me, T.p2p_sent, "400.00", at=NOON)  # no category: other
    seed_tx(db_session, me, T.airtime, "1000.00", at=NOON)
    seed_tx(db_session, me, T.cable, "1500.00", at=NOON)
    seed_tx(db_session, me, T.epin, "300.00", at=NOON)
    seed_tx(db_session, me, T.gift_card, "5000.00", at=NOON)
    seed_tx(db_session, me, T.transfer_fee, "10.00", at=NOON)
    seed_tx(db_session, me, T.levy, "50.00", at=NOON)
    seed_tx(db_session, me, T.p2p_received, "9000.00", category="food", at=NOON)  # in, never in by_category
    d = await _ok(client, headers)
    # biggest first, ties by name
    assert d["by_category"] == [
        {"category": "food", "out": "5000.00"},
        {"category": "shopping", "out": "5000.00"},
        {"category": "bills", "out": "2800.00"},
        {"category": "rent", "out": "700.00"},
        {"category": "other", "out": "400.00"},
        {"category": "fees", "out": "60.00"},
    ]
    assert sum(float(c["out"]) for c in d["by_category"]) == float(d["money_out"])


@pytest.mark.asyncio
async def test_group_none_omits_days(client, db_session):
    me, headers = await login_caller(client, db_session)
    seed_tx(db_session, me, T.p2p_sent, "100.00", at=NOON)
    d = await _ok(client, headers, group="none")
    assert d["days"] is None
    assert d["money_out"] == "100.00"
    assert (await _get(client, headers, group="week")).status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "q",
    [
        "",
        "?from=2026-12-01",
        "?to=2026-12-01",
        "?from=2026-12-08&to=2026-12-01",
        "?from=2026-12-01&to=2027-03-10",  # 100 days
        "?from=nope&to=2026-12-01",
        "?from=2026-02-30&to=2026-03-01",
    ],
)
async def test_bad_ranges_are_422(client, db_session, q):
    _, headers = await login_caller(client, db_session)
    r = await client.get(URL + q, headers=headers)
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_longest_allowed_range_is_93_days(client, db_session):
    _, headers = await login_caller(client, db_session)
    d = await _ok(client, headers, frm="2026-10-01", to="2026-12-31")  # 92 days
    assert len(d["days"]) == 92
    r = await _get(client, headers, frm="2026-09-30", to="2026-12-31")  # 93 days
    assert r.status_code == 200 and len(r.json()["data"]["days"]) == 93
    assert (await _get(client, headers, frm="2026-09-29", to="2026-12-31")).status_code == 422


@pytest.mark.asyncio
async def test_does_not_shadow_transaction_reference_route(client, db_session):
    _, headers = await login_caller(client, db_session)
    r = await client.get("/api/v1/transactions/NOT-A-REF", headers=headers)
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "TRANSACTION_NOT_FOUND"


@pytest.mark.asyncio
async def test_list_rows_carry_category_bills_by_type_credits_null(client, db_session):
    me, headers = await login_caller(client, db_session)
    seed_tx(db_session, me, T.airtime, "100.00", at=NOON)
    seed_tx(db_session, me, T.gift_card, "100.00", at=NOON)
    seed_tx(db_session, me, T.wallet_funding, "100.00", at=NOON)
    seed_tx(db_session, me, T.p2p_sent, "100.00", category="not-a-real-one", at=NOON)
    rows = (await client.get("/api/v1/transactions?limit=100", headers=headers)).json()["data"]["items"]
    got = {r["type"]: r["category"] for r in rows}
    assert got == {"airtime": "bills", "gift_card": "shopping", "wallet_funding": None, "p2p_sent": None}


@pytest.mark.asyncio
async def test_betting_flight_and_clawback_buckets(client, db_session):
    me, headers = await login_caller(client, db_session)
    seed_tx(db_session, me, T.betting_funding, "1000.00", at=NOON)
    seed_tx(db_session, me, T.flight, "20000.00", at=NOON)
    seed_tx(db_session, me, T.reward_clawback, "50.00", at=NOON)
    d = await _ok(client, headers)
    assert d["money_out"] == "21050.00"
    assert d["by_category"] == [
        {"category": "bills", "out": "20000.00"},
        {"category": "other", "out": "1050.00"},
    ]

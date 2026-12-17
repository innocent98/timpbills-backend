"""GET /account/limits: tier, caps, today's usage, what unlocks the next tier."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.db.models._enums import TransactionStatus as S
from app.db.models._enums import TransactionType as T
from app.db.models.user import KycLevel
from app.services.account_limits_service import AccountLimitsService
from app.services.outbound_limit_service import TIER_LIMITS, OutboundLimitService
from app.services.wallet_service import balance_cap_for
from tests.api import limits_fixtures
from tests.api.limits_fixtures import login_caller, seed_tx

client = limits_fixtures.client
URL = "/api/v1/account/limits"


@pytest.mark.asyncio
async def test_requires_auth(client):
    assert (await client.get(URL)).status_code == 401


@pytest.mark.asyncio
async def test_tier_2_numbers_match_the_enforced_tables(client, db_session):
    user, headers = await login_caller(client, db_session, kyc=KycLevel.tier_2)
    r = await client.get(URL, headers=headers)
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    per_tx, daily = TIER_LIMITS[KycLevel.tier_2]
    assert d["tier"] == 2 and d["tier_name"] == "Tier 2" and d["currency"] == "NGN"
    assert Decimal(d["single_transaction"]) == per_tx
    assert Decimal(d["daily"]) == daily
    assert Decimal(d["wallet_balance_max"]) == balance_cap_for(KycLevel.tier_2)
    assert d["daily_used"] == "0.00" and Decimal(d["daily_remaining"]) == daily
    assert d["min_transaction"] == "100.00"
    assert d["next_tier"]["tier"] == 3
    assert d["next_tier"]["requirements"] == ["NIN", "Selfie"]


@pytest.mark.asyncio
async def test_daily_used_matches_what_the_send_check_counts(client, db_session):
    user, headers = await login_caller(client, db_session, kyc=KycLevel.tier_1)
    seed_tx(db_session, user, T.p2p_sent, "12500.00")
    seed_tx(db_session, user, T.bank_transfer, "2500.00", status=S.processing)
    seed_tx(db_session, user, T.bank_transfer, "9999.00", status=S.failed)  # not counted
    seed_tx(db_session, user, T.airtime, "700.00")  # bills never count
    seed_tx(db_session, user, T.wallet_funding, "50000.00")  # money in never counts
    d = (await client.get(URL, headers=headers)).json()["data"]
    assert d["daily_used"] == "15000.00"
    assert d["daily_used"] == str(OutboundLimitService(db_session).spent_today(user.id).quantize(Decimal("0.01")))
    assert d["daily_remaining"] == "35000.00"  # tier 1: 50k a day since 2026-12-09


@pytest.mark.asyncio
async def test_remaining_never_goes_negative(client, db_session):
    user, headers = await login_caller(client, db_session, kyc=KycLevel.tier_1)
    seed_tx(db_session, user, T.p2p_sent, "250000.00")  # over the cap (e.g. after a downgrade)
    d = (await client.get(URL, headers=headers)).json()["data"]
    assert d["daily_remaining"] == "0.00"


@pytest.mark.asyncio
async def test_yesterday_in_lagos_does_not_count(client, db_session):
    user, headers = await login_caller(client, db_session, kyc=KycLevel.tier_1)
    start = OutboundLimitService(db_session).day_start()
    seed_tx(db_session, user, T.p2p_sent, "40000.00", at=start - timedelta(minutes=1))
    seed_tx(db_session, user, T.p2p_sent, "1000.00", at=start + timedelta(minutes=1))
    d = (await client.get(URL, headers=headers)).json()["data"]
    assert d["daily_used"] == "1000.00"


@pytest.mark.asyncio
async def test_only_the_callers_transactions_count(client, db_session):
    from tests.services.test_p2p_recipient_service import make_user

    user, headers = await login_caller(client, db_session)
    other = make_user(db_session)
    seed_tx(db_session, other, T.p2p_sent, "90000.00")
    d = (await client.get(URL, headers=headers)).json()["data"]
    assert d["daily_used"] == "0.00"


@pytest.mark.asyncio
async def test_tier_3_is_unlimited_balance_and_has_no_next_tier(client, db_session):
    _, headers = await login_caller(client, db_session, kyc=KycLevel.tier_3)
    d = (await client.get(URL, headers=headers)).json()["data"]
    assert d["tier"] == 3
    assert d["wallet_balance_max"] is None  # key present, null
    assert "next_tier" in d and d["next_tier"] is None
    assert Decimal(d["single_transaction"]) == TIER_LIMITS[KycLevel.tier_3][0]


@pytest.mark.asyncio
async def test_tier_0_next_is_phone(client, db_session):
    _, headers = await login_caller(client, db_session, kyc=KycLevel.tier_0)
    d = (await client.get(URL, headers=headers)).json()["data"]
    assert d["tier"] == 0
    assert d["next_tier"]["tier"] == 1 and d["next_tier"]["requirements"] == ["Phone number"]


@pytest.mark.asyncio
async def test_tiers_table_lists_all_four_and_marks_the_current(client, db_session):
    _, headers = await login_caller(client, db_session, kyc=KycLevel.tier_1)
    tiers = (await client.get(URL, headers=headers)).json()["data"]["tiers"]
    assert [t["tier"] for t in tiers] == [0, 1, 2, 3]
    assert [t["current"] for t in tiers] == [False, True, False, False]
    assert tiers[3]["wallet_balance_max"] is None


@pytest.mark.asyncio
async def test_balance_max_is_live_from_the_tier_not_the_stored_wallet_column(client, db_session):
    from app.db.models.wallet import Wallet

    user, headers = await login_caller(client, db_session, kyc=KycLevel.tier_2)
    w = db_session.query(Wallet).filter(Wallet.user_id == user.id).one()
    w.balance_cap = Decimal("50000.00")  # stale: refreshed only when a credit lands
    db_session.commit()
    d = (await client.get(URL, headers=headers)).json()["data"]
    assert Decimal(d["wallet_balance_max"]) == balance_cap_for(KycLevel.tier_2)


def test_resets_at_is_the_next_lagos_midnight_in_utc(db_session):
    svc = AccountLimitsService(db_session, now=datetime(2026, 12, 9, 22, 30, tzinfo=UTC))
    # 22:30 UTC is 23:30 Lagos on the 9th: the day ends in 30 minutes, at 23:00 UTC.
    assert svc._resets_at() == datetime(2026, 12, 9, 23, 0, tzinfo=UTC)
    svc = AccountLimitsService(db_session, now=datetime(2026, 12, 9, 23, 30, tzinfo=UTC))
    assert svc._resets_at() == datetime(2026, 12, 10, 23, 0, tzinfo=UTC)

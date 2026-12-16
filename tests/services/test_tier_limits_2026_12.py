"""Tier limits, Adebayo 2026-12-09: "max daily trans for tier 0/1 should be 50k,
and max account balance 200k. tier 2 should be 200k/500k, and tier 3 should be
5m/unlimited"."""

from decimal import Decimal
from uuid import uuid4

from app.db.models.app_setting import AppSetting
from app.db.models.user import KycLevel, User
from app.db.models.wallet import SpendLockReason, Wallet
from app.services.account_limits_service import AccountLimitsService
from app.services.outbound_limit_service import TIER_LIMITS, OutboundLimitService
from app.services.wallet_service import OverCapPolicy, WalletService, balance_cap_for

D = Decimal
TABLE = {
    # tier: (per transfer, daily outbound, max balance or None)
    KycLevel.tier_0: (D("50000.00"), D("50000.00"), D("200000.00")),
    KycLevel.tier_1: (D("50000.00"), D("50000.00"), D("200000.00")),
    KycLevel.tier_2: (D("100000.00"), D("200000.00"), D("500000.00")),
    KycLevel.tier_3: (D("5000000.00"), D("5000000.00"), None),
}


def _user(db, tier, balance=None, stored_cap=None):
    u = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23481{uuid4().int % 10**8:08d}",
        full_name="Ada Obi",
        password_hash="x",
        kyc_level=tier,
    )
    db.add(u)
    db.flush()
    if balance is not None:
        db.add(Wallet(user_id=u.id, balance=D(balance), balance_cap=D(stored_cap or "1")))
    db.commit()
    return u


def test_the_decided_table_is_what_is_enforced(db_session):
    for tier, (per_tx, daily, cap) in TABLE.items():
        assert TIER_LIMITS[tier] == (per_tx, daily), tier
        assert OutboundLimitService(db_session).limits_for(_user(db_session, tier)) == (
            per_tx,
            daily,
        )
        assert balance_cap_for(tier) == cap, tier


def test_account_limits_shows_the_table(db_session):
    d = AccountLimitsService(db_session).describe(_user(db_session, KycLevel.tier_1))
    assert (d["single_transaction"], d["daily"], d["wallet_balance_max"]) == (
        "50000.00",
        "50000.00",
        "200000.00",
    )
    rows = {r["tier"]: r for r in d["tiers"]}
    assert (rows[2]["single_transaction"], rows[2]["daily"], rows[2]["wallet_balance_max"]) == (
        "100000.00",
        "200000.00",
        "500000.00",
    )
    assert (rows[3]["daily"], rows[3]["wallet_balance_max"]) == ("5000000.00", None)
    assert d["next_tier"]["daily"] == "200000.00"


def test_account_limits_follows_an_approved_setting(db_session):
    """The limits screen must show what the money path enforces, settings included
    (it used to read the constants, so an approved change never reached the app)."""
    db_session.add(AppSetting(key="outbound_limit_per_day_tier0_1", value="80000.00"))
    db_session.add(AppSetting(key="outbound_limit_per_day_tier2", value="300000.00"))
    db_session.commit()
    d = AccountLimitsService(db_session).describe(_user(db_session, KycLevel.tier_0))
    assert d["daily"] == "80000.00" and d["daily_remaining"] == "80000.00"
    rows = {r["tier"]: r for r in d["tiers"]}
    assert rows[1]["daily"] == "80000.00" and rows[2]["daily"] == "300000.00"
    assert d["next_tier"]["daily"] == "80000.00"  # tier 1 shares the tier 0/1 keys


def test_bank_credit_over_the_new_tier_1_cap_lands_and_locks_spending(db_session):
    """Existing behaviour, kept: money from a bank is never refused. A tier 1 user
    at 190k who receives 20k ends at 210k with spending locked until an upgrade."""
    u = _user(db_session, KycLevel.tier_1, balance="190000.00", stored_cap="300000.00")
    new = WalletService(db=db_session).credit(
        user_id=u.id, amount=D("20000.00"), over_cap=OverCapPolicy.LOCK
    )
    w = db_session.query(Wallet).filter_by(user_id=u.id).one()
    assert new == D("210000.00") and w.balance == D("210000.00")
    assert w.spend_locked and w.spend_locked_reason == SpendLockReason.over_cap
    assert w.balance_cap == D("200000.00")  # the stored column is refreshed by the credit


def test_upgrade_to_tier_2_clears_the_lock(db_session):
    u = _user(db_session, KycLevel.tier_1, balance="190000.00")
    svc = WalletService(db=db_session)
    svc.credit(user_id=u.id, amount=D("20000.00"), over_cap=OverCapPolicy.LOCK)
    u.kyc_level = KycLevel.tier_2
    db_session.commit()
    assert svc.clear_spend_lock_if_within_cap(user_id=u.id) is True


def test_wallet_created_for_a_tier_0_user_gets_the_new_cap(db_session):
    u = _user(db_session, KycLevel.tier_0)
    w = WalletService(db=db_session).get_or_create(user_id=u.id)
    assert w.balance_cap == D("200000.00")


def test_stored_cap_is_not_trusted(db_session):
    """Wallet rows keep the cap they had at their last credit (t0 50k, t1 300k);
    readers use the tier's live cap so no row update is needed."""
    from app.services.wallet_service import live_cap_value

    u = _user(db_session, KycLevel.tier_1, balance="0.00", stored_cap="300000.00")
    assert live_cap_value(u.kyc_level) == D("200000.00")
    assert live_cap_value(KycLevel.tier_3) > D("100000000000")  # the unlimited sentinel

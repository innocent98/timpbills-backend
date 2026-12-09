"""Outbound limits and the refund threshold read from settings (AML plan Task 4)."""
from decimal import Decimal
from uuid import uuid4

import pytest

from app.core.security import hash_password
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.app_setting import AppSetting
from app.db.models.user import KycLevel, User
from app.services import app_setting_service
from app.services.admin_approval_service import AdminApprovalError, AdminApprovalService
from app.services.admin_manual_refund_service import refund_threshold
from app.services.anchor_money_errors import LimitExceeded
from app.services.app_setting_admin_service import EDITABLE_SETTINGS
from app.services.outbound_limit_service import TIER_LIMITS, OutboundLimitService


def _user(db, tier):
    u = User(email=f"{uuid4().hex[:8]}@t.co", phone=f"+23480{uuid4().int % 10**8:08d}",
             full_name="Ada Obi", password_hash="x", kyc_level=tier)
    db.add(u)
    db.commit()
    return u


def _admin(db, email, role):
    a = AdminUser(email=email, password_hash=hash_password("pw"), full_name="A", role=role)
    db.add(a)
    db.commit()
    return a


def _change(db, key, value, maker, checker):
    a = AdminApprovalService.request(
        db, actor=maker, action_type="setting.change", payload={"key": key, "value": value},
        reason="change requested",
    )
    return AdminApprovalService.approve(db, approver=checker, approval_id=a.id)


def test_defaults_are_the_constants_that_were_hard_coded(db_session):
    """With no rows in app_settings nothing changes for anyone."""
    for tier, (per_tx, per_day) in TIER_LIMITS.items():
        assert OutboundLimitService(db_session).limits_for(_user(db_session, tier)) == (per_tx, per_day)
    # Adebayo, 2026-12-09: tiers 0 and 1 send 50k a day; tier 2 unchanged.
    assert TIER_LIMITS[KycLevel.tier_0] == (Decimal("50000.00"), Decimal("50000.00"))
    assert TIER_LIMITS[KycLevel.tier_1] == (Decimal("50000.00"), Decimal("50000.00"))
    assert TIER_LIMITS[KycLevel.tier_2] == (Decimal("100000.00"), Decimal("200000.00"))
    assert TIER_LIMITS[KycLevel.tier_3] == (Decimal("5000000.00"), Decimal("5000000.00"))
    assert refund_threshold(db_session) == Decimal("50000.00")
    # the registry's defaults say the same thing, so the screen shows what is enforced
    assert EDITABLE_SETTINGS["outbound_limit_per_tx_tier0_1"].default == "50000.00"
    assert EDITABLE_SETTINGS["outbound_limit_per_day_tier0_1"].default == "50000.00"
    assert EDITABLE_SETTINGS["outbound_limit_per_tx_tier2"].default == "100000.00"
    assert EDITABLE_SETTINGS["outbound_limit_per_day_tier2"].default == "200000.00"
    assert not any(k.endswith("_tier0_2") for k in EDITABLE_SETTINGS)
    assert EDITABLE_SETTINGS["outbound_limit_per_day_tier3"].default == "5000000.00"
    assert EDITABLE_SETTINGS["refund_approval_threshold"].default == "50000.00"


def test_limit_change_takes_effect_after_approval_within_cache_ttl(db_session, monkeypatch):
    fin = _admin(db_session, "fin@example.com", AdminRole.finance)
    boss = _admin(db_session, "boss@example.com", AdminRole.superadmin)
    u = _user(db_session, KycLevel.tier_2)
    clock = [1000.0]
    monkeypatch.setattr(app_setting_service.time, "monotonic", lambda: clock[0])

    with pytest.raises(LimitExceeded):
        OutboundLimitService(db_session).check(u, Decimal("150000.00"))
    # a request alone changes nothing
    a = AdminApprovalService.request(
        db_session, actor=fin, action_type="setting.change",
        payload={"key": "outbound_limit_per_tx_tier2", "value": "150000.00"}, reason="raise it",
    )
    assert OutboundLimitService(db_session).limits_for(u)[0] == Decimal("100000.00")
    AdminApprovalService.approve(db_session, approver=boss, approval_id=a.id)
    # a fresh service (every request gets one) sees the new value at once
    fresh = OutboundLimitService(db_session)
    assert fresh.limits_for(u) == (Decimal("150000.00"), Decimal("200000.00"))
    fresh.check(u, Decimal("150000.00"))

    # Once a row exists a long-lived service (a worker) caches it for 60 s: a second
    # change shows up after at most the TTL.
    long_lived = OutboundLimitService(db_session)
    assert long_lived.limits_for(u)[0] == Decimal("150000.00")
    _change(db_session, "outbound_limit_per_tx_tier2", "160000.00", fin, boss)
    assert OutboundLimitService(db_session).limits_for(u)[0] == Decimal("160000.00")
    clock[0] += 59
    assert long_lived.limits_for(u)[0] == Decimal("150000.00")
    clock[0] += 2
    assert long_lived.limits_for(u)[0] == Decimal("160000.00")
    # tiers 0/1 and tier 3 use their own keys and are untouched
    low = _user(db_session, KycLevel.tier_1)
    assert OutboundLimitService(db_session).limits_for(low) == (Decimal("50000.00"), Decimal("50000.00"))
    assert OutboundLimitService(db_session).limits_for(_user(db_session, KycLevel.tier_3))[0] == Decimal("5000000.00")


def test_tier3_and_daily_keys_are_separate(db_session):
    fin = _admin(db_session, "fin@example.com", AdminRole.finance)
    boss = _admin(db_session, "boss@example.com", AdminRole.superadmin)
    _change(db_session, "outbound_limit_per_day_tier2", "300000.00", fin, boss)
    low, high = _user(db_session, KycLevel.tier_2), _user(db_session, KycLevel.tier_3)
    s = OutboundLimitService(db_session)
    assert s.limits_for(low) == (Decimal("100000.00"), Decimal("300000.00"))
    assert s.limits_for(_user(db_session, KycLevel.tier_0)) == (Decimal("50000.00"), Decimal("50000.00"))
    assert s.limits_for(high) == (Decimal("5000000.00"), Decimal("5000000.00"))


def test_per_transfer_cannot_exceed_daily_at_write(db_session):
    fin = _admin(db_session, "fin@example.com", AdminRole.finance)
    with pytest.raises(AdminApprovalError) as ei:
        AdminApprovalService.request(
            db_session, actor=fin, action_type="setting.change",
            payload={"key": "outbound_limit_per_tx_tier2", "value": "250000.00"}, reason="too big",
        )
    assert ei.value.code == "SETTING_INVALID" and "outbound_limit_per_day_tier2" in ei.value.message
    with pytest.raises(AdminApprovalError) as ei:
        AdminApprovalService.request(
            db_session, actor=fin, action_type="setting.change",
            payload={"key": "outbound_limit_per_day_tier2", "value": "50000.00"}, reason="too small",
        )
    assert ei.value.code == "SETTING_INVALID"


def test_refund_threshold_follows_the_setting(db_session):
    fin = _admin(db_session, "fin@example.com", AdminRole.finance)
    boss = _admin(db_session, "boss@example.com", AdminRole.superadmin)
    _change(db_session, "refund_approval_threshold", "20000.00", fin, boss)
    assert refund_threshold(db_session) == Decimal("20000.00")


@pytest.mark.parametrize("garbage", ["not-a-number", "0", "-5", "999999999999", "NaN"])
def test_a_bad_stored_value_falls_back_to_the_default(db_session, garbage):
    """A row edited behind the admin API (script, migration) must not 500 every
    transfer or switch a limit off: the reader re-checks and uses the default."""
    for key in ("outbound_limit_per_tx_tier0_1", "refund_approval_threshold"):
        db_session.add(AppSetting(key=key, value=garbage))
    db_session.commit()
    user = _user(db_session, KycLevel.tier_1)
    assert OutboundLimitService(db_session).limits_for(user)[0] == Decimal("50000.00")
    assert refund_threshold(db_session) == Decimal("50000.00")


def test_tier_0_1_change_moves_tiers_0_and_1_only(db_session):
    fin = _admin(db_session, "fin@example.com", AdminRole.finance)
    boss = _admin(db_session, "boss@example.com", AdminRole.superadmin)
    _change(db_session, "outbound_limit_per_day_tier0_1", "80000.00", fin, boss)
    s = OutboundLimitService(db_session)
    for tier in (KycLevel.tier_0, KycLevel.tier_1):
        assert s.limits_for(_user(db_session, tier)) == (Decimal("50000.00"), Decimal("80000.00"))
    assert s.limits_for(_user(db_session, KycLevel.tier_2)) == (Decimal("100000.00"), Decimal("200000.00"))

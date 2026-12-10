"""Night Shield and Large amount check settings (N18): defaults, the 12 h
cool-off on weakening, instant strengthening, and the step-up policy."""

from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from app.db.models.customer_security import SecurityEvent, UserSecuritySettings
from app.db.models.user import KycLevel, User
from app.services import customer_security_settings as mod
from app.services.customer_security_settings import (
    CustomerStepUpPolicy,
    InvalidSecuritySettings,
    SecuritySettingsService,
    WeakeningNeedsPin,
)

# 21:00 UTC is 22:00 in Lagos (UTC+1, no daylight saving).
T0 = datetime(2026, 12, 10, 21, 0, tzinfo=UTC)
NOON = datetime(2026, 12, 10, 11, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(mod, "_notify", lambda db, uid, ev: sent.append(ev))
    return sent


@pytest.fixture
def user(db_session):
    u = User(
        email=f"{uuid4().hex[:6]}@example.com",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Shield User",
        password_hash="x",
        kyc_level=KycLevel.tier_2,
        bvn_bidx="b" * 64,
    )
    db_session.add(u)
    db_session.commit()
    return u


def _svc(db, now=T0):
    return SecuritySettingsService(db, now=now)


def _need(db, user, amount, now=T0):
    return CustomerStepUpPolicy().required(db, user.id, "p2p", Decimal(amount), now)


def test_defaults_are_off_and_nothing_is_stored(db_session, user):
    view = _svc(db_session).view(user.id)
    assert view["night_shield_enabled"] is False
    assert view["large_amount_enabled"] is False
    assert (view["night_start"], view["night_end"]) == ("22:00", "06:00")
    assert (view["night_amount"], view["large_amount"]) == ("50000.00", "100000.00")
    assert view["timezone"] == "Africa/Lagos"
    assert view["pending_change"] is None
    assert db_session.query(UserSecuritySettings).count() == 0
    assert _need(db_session, user, "9000000") == []


def test_turning_on_takes_effect_at_once_without_a_pin(db_session, user):
    view = _svc(db_session).update(
        user.id, {"large_amount_enabled": True, "large_amount": Decimal("80000")}, pin_ok=False
    )
    assert view["large_amount_enabled"] is True and view["large_amount"] == "80000.00"
    assert view["pending_change"] is None
    need = _need(db_session, user, "80000")
    assert need.methods == ["dojah_liveness"] and need.reason == "large_amount"
    assert _need(db_session, user, "79999.99") == []


def test_turning_off_needs_a_pin(db_session, user):
    _svc(db_session).update(user.id, {"large_amount_enabled": True}, pin_ok=False)
    with pytest.raises(WeakeningNeedsPin):
        _svc(db_session).update(user.id, {"large_amount_enabled": False}, pin_ok=False)


def test_turning_off_waits_12_hours(db_session, user, _quiet):
    _svc(db_session).update(user.id, {"large_amount_enabled": True}, pin_ok=False)
    view = _svc(db_session).update(user.id, {"large_amount_enabled": False}, pin_ok=True)
    assert view["large_amount_enabled"] is True  # still on
    pending = view["pending_change"]
    assert pending["large_amount_enabled"] is False
    assert pending["effective_at"] == (T0 + timedelta(hours=12)).isoformat()
    assert pending["effective_at"].endswith("+00:00")
    assert _quiet == ["protection_weakening_scheduled"]
    # still protected 11 h 59 m later, off at 12 h
    assert _need(db_session, user, "200000", now=T0 + timedelta(hours=11, minutes=59))
    assert _need(db_session, user, "200000", now=T0 + timedelta(hours=12)) == []
    later = _svc(db_session, now=T0 + timedelta(hours=12)).view(user.id)
    assert later["large_amount_enabled"] is False and later["pending_change"] is None


def test_raising_an_amount_waits_lowering_is_instant(db_session, user):
    _svc(db_session).update(
        user.id, {"large_amount_enabled": True, "large_amount": Decimal("100000")}, pin_ok=False
    )
    up = _svc(db_session).update(user.id, {"large_amount": Decimal("500000")}, pin_ok=True)
    assert up["large_amount"] == "100000.00"
    assert up["pending_change"]["large_amount"] == "500000.00"
    down = _svc(db_session).update(user.id, {"large_amount": Decimal("60000")}, pin_ok=False)
    assert down["large_amount"] == "60000.00"
    assert down["pending_change"] is None  # lowering cancels the pending raise


def test_strengthening_while_a_weakening_is_pending_cancels_it(db_session, user):
    _svc(db_session).update(user.id, {"night_shield_enabled": True}, pin_ok=False)
    _svc(db_session).update(user.id, {"night_shield_enabled": False}, pin_ok=True)
    view = _svc(db_session).update(user.id, {"night_shield_enabled": True}, pin_ok=False)
    assert view["night_shield_enabled"] is True and view["pending_change"] is None


def test_mixed_change_applies_the_strong_part_now(db_session, user):
    _svc(db_session).update(
        user.id,
        {"night_shield_enabled": True, "large_amount_enabled": True},
        pin_ok=False,
    )
    view = _svc(db_session).update(
        user.id,
        {"night_shield_enabled": False, "large_amount": Decimal("20000")},
        pin_ok=True,
    )
    assert view["large_amount"] == "20000.00"
    assert view["night_shield_enabled"] is True
    assert set(view["pending_change"]) == {"night_shield_enabled", "effective_at"}


def test_narrowing_the_night_window_waits_widening_is_instant(db_session, user):
    _svc(db_session).update(user.id, {"night_shield_enabled": True}, pin_ok=False)
    wide = _svc(db_session).update(
        user.id, {"night_start": time(21, 0), "night_end": time(7, 0)}, pin_ok=False
    )
    assert (wide["night_start"], wide["night_end"]) == ("21:00", "07:00")
    with pytest.raises(WeakeningNeedsPin):
        _svc(db_session).update(user.id, {"night_start": time(23, 0)}, pin_ok=False)
    narrow = _svc(db_session).update(user.id, {"night_start": time(23, 0)}, pin_ok=True)
    assert narrow["night_start"] == "21:00"
    assert narrow["pending_change"]["night_start"] == "23:00"


def test_changes_to_a_protection_that_is_off_are_instant(db_session, user):
    view = _svc(db_session).update(user.id, {"night_amount": Decimal("900000")}, pin_ok=False)
    assert view["night_amount"] == "900000.00" and view["pending_change"] is None


def test_every_change_writes_a_security_event(db_session, user):
    _svc(db_session).update(user.id, {"large_amount_enabled": True}, pin_ok=False)
    _svc(db_session).update(user.id, {"large_amount_enabled": False}, pin_ok=True)
    events = db_session.query(SecurityEvent).order_by(SecurityEvent.created_at).all()
    assert [e.kind for e in events] == ["protection_changed", "protection_changed"]
    assert events[1].detail["pending"] == {"large_amount_enabled": False}


@pytest.mark.parametrize(
    "changes",
    [
        {"large_amount": Decimal("0")},
        {"night_amount": Decimal("-5")},
        {"large_amount": Decimal("1000000000")},
        {"night_start": time(22, 0), "night_end": time(22, 0)},
        {},
    ],
)
def test_invalid_changes_are_refused(db_session, user, changes):
    with pytest.raises(InvalidSecuritySettings):
        _svc(db_session).update(user.id, changes, pin_ok=True)


def test_turning_on_without_a_bvn_is_refused(db_session, user):
    user.bvn_bidx = None
    db_session.commit()
    with pytest.raises(mod.ProtectionNeedsBvn):
        _svc(db_session).update(user.id, {"night_shield_enabled": True}, pin_ok=False)


# ── the policy: Lagos night window, "at or above" ───────────────────────────


def test_night_shield_fires_inside_the_lagos_window_at_or_above_the_amount(db_session, user):
    _svc(db_session).update(
        user.id, {"night_shield_enabled": True, "night_amount": Decimal("50000")}, pin_ok=False
    )
    need = _need(db_session, user, "50000", now=T0)  # 22:00 Lagos
    assert need.reason == "night_shield" and need.methods == ["dojah_liveness"]
    assert _need(db_session, user, "49999.99", now=T0) == []
    assert _need(db_session, user, "50000", now=NOON) == []  # 12:00 Lagos
    # 05:59 Lagos is inside, 06:00 is outside (the window is [start, end)).
    assert _need(db_session, user, "50000", now=datetime(2026, 12, 11, 4, 59, tzinfo=UTC))
    assert _need(db_session, user, "50000", now=datetime(2026, 12, 11, 5, 0, tzinfo=UTC)) == []


def test_both_protections_fire_as_night_shield(db_session, user):
    _svc(db_session).update(
        user.id, {"night_shield_enabled": True, "large_amount_enabled": True}, pin_ok=False
    )
    assert _need(db_session, user, "200000", now=T0).reason == "night_shield"
    assert _need(db_session, user, "200000", now=NOON).reason == "large_amount"


def test_weakening_notice_copy_and_templates_exist_without_dashes():
    from pathlib import Path

    from app.services.notification_service import (
        EVENT_CATEGORY,
        ACCESS_COPY,
        NotificationCategory,
        NotificationEvent,
    )

    ev = NotificationEvent("protection_weakening_scheduled")
    title, body = ACCESS_COPY[ev]
    assert "12 hours" in body
    assert EVENT_CATEGORY[ev] is NotificationCategory.security
    files = Path("app/integrations/email/templates/files")
    for text in (title, body, *(p.read_text() for p in files.glob(f"{ev.value}.*"))):
        assert "–" not in text and "—" not in text
    assert {p.suffix for p in files.glob(f"{ev.value}.*")} == {".txt", ".html"}


def test_a_pending_window_can_never_end_up_empty(db_session, user):
    """Review L4: 22-06, narrow to 21-22 (pending), then move the start back
    to 22:00 (instant on its own): the merged pending window would be
    22:00-22:00, which is no window at all. Refused."""
    _svc(db_session).update(user.id, {"night_shield_enabled": True}, pin_ok=False)
    _svc(db_session).update(
        user.id, {"night_start": time(21, 0), "night_end": time(22, 0)}, pin_ok=True
    )
    with pytest.raises(InvalidSecuritySettings):
        _svc(db_session).update(user.id, {"night_start": time(22, 0)}, pin_ok=True)

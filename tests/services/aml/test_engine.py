"""The engine: modes, cursor, dedupe, threshold edits and the gate's hold rules."""

import importlib.util
import pathlib
from datetime import timedelta
from decimal import Decimal

import pytest

from app.db.models._enums import TransactionType
from app.db.models.aml_rule import AmlRule
from app.db.models.transaction_hold import TransactionHold
from app.services import transaction_gate as gate_mod
from app.services.aml import rule_service
from app.services.aml.engine import Engine, read_cursor
from app.services.aml.rules import REGISTRY
from app.services.aml.rules import velocity
from app.services.transaction_gate import TransactionGate
from tests.services.aml._data import (
    NOW,
    ago,
    alerts,
    bank,
    make_user,
    person,
    run,
    set_setting,
    tx,
)


def _velocity(db, user, n=10):
    for i in range(n):
        tx(db, user, 100, ago(minutes=1 + i), cp=person(1))


def test_off_mode_does_nothing(aml_db):
    _velocity(aml_db, make_user(aml_db))
    report = run(aml_db, mode="off")
    assert report.raised == [] and alerts(aml_db) == [] and read_cursor(aml_db) is None


def test_default_mode_is_off(aml_db):
    _velocity(aml_db, make_user(aml_db))
    assert Engine.run(aml_db, now=NOW).mode == "off"
    assert alerts(aml_db) == []


def test_shadow_mode_creates_shadow_alerts_and_no_holds(aml_db, monkeypatch):
    u = make_user(aml_db)
    _velocity(aml_db, u)
    run(aml_db, mode="shadow")
    assert [a.shadow for a in alerts(aml_db)] == [True]
    decision = TransactionGate(aml_db, now=NOW).check(
        user_id=u.id, rail="bank", amount=Decimal("3000000"), counterparty_key=bank(1)
    )
    assert decision.outcome == "allow"
    assert aml_db.query(TransactionHold).count() == 0


def test_dedupe_one_alert_per_window(aml_db):
    u = make_user(aml_db)
    _velocity(aml_db, u)
    run(aml_db)
    tx(aml_db, u, 100, NOW + timedelta(minutes=2), cp=person(1))
    run(aml_db, now=NOW + timedelta(minutes=5))
    assert len(alerts(aml_db, "R01")) == 1


def test_engine_idempotent_on_rerun(aml_db):
    _velocity(aml_db, make_user(aml_db))
    first = run(aml_db)
    set_setting(aml_db, "aml_engine_cursor", ago(hours=2).isoformat())
    second = run(aml_db)
    assert len([a for a in first.raised if a.rule_code == "R01"]) == 1
    assert [a.rule_code for a in second.raised] in ([], ["R14"])
    assert len(alerts(aml_db, "R01")) == 1


def test_shadow_alert_does_not_suppress_the_live_one(aml_db):
    _velocity(aml_db, make_user(aml_db))
    run(aml_db, mode="shadow")
    set_setting(aml_db, "aml_engine_cursor", ago(hours=2).isoformat())
    run(aml_db, mode="live")
    assert sorted(a.shadow for a in alerts(aml_db, "R01")) == [False, True]


def test_cursor_stays_when_a_rule_fails_and_others_still_run(aml_db, monkeypatch):
    _velocity(aml_db, make_user(aml_db))

    def boom(self, db, window):
        raise RuntimeError("x")

    monkeypatch.setattr(velocity.VelocityValue, "evaluate", boom)
    report = run(aml_db)
    assert report.failed_rules == ["R02"] and read_cursor(aml_db) is None
    assert len(alerts(aml_db, "R01")) == 1
    assert ("aml_rules_failed", "rules=R02") in aml_db.ops_sent


def test_disabled_rule_is_not_run(aml_db):
    aml_db.get(AmlRule, "R01").enabled = False
    aml_db.commit()
    _velocity(aml_db, make_user(aml_db))
    run(aml_db)
    assert alerts(aml_db, "R01") == []


def test_threshold_edit_changes_next_run(aml_db):
    u = make_user(aml_db)
    _velocity(aml_db, u, n=4)
    run(aml_db)
    assert alerts(aml_db, "R01") == []
    aml_db.get(AmlRule, "R01").params = {"per_hour": 4, "per_day": 30}
    aml_db.commit()
    set_setting(aml_db, "aml_engine_cursor", ago(hours=2).isoformat())
    run(aml_db)
    assert len(alerts(aml_db, "R01")) == 1


def test_overdue_alerts_are_mailed_once_a_day(aml_db):
    _velocity(aml_db, make_user(aml_db))
    run(aml_db)
    later = NOW + timedelta(days=6)
    run(aml_db, now=later)
    run(aml_db, now=later + timedelta(minutes=5))
    assert [k for k, _ in aml_db.ops_sent].count("aml_alerts_overdue") == 1


@pytest.mark.parametrize(
    "code,params",
    [
        ("R01", {"per_hour": 0}),
        ("R01", {"surprise": 1}),
        ("R03", {"low_percent": 95, "high_percent": 90}),
        ("R04", {"high_times": 1}),
        ("R07", {"high_amount": "5000"}),
        ("R09", {"ip_severity": "urgent"}),
    ],
)
def test_invalid_params_rejected(aml_db, code, params):
    with pytest.raises(rule_service.RuleError) as exc:
        rule_service.build_change(aml_db, code, {"params": params})
    assert exc.value.code == "RULE_INVALID"


def test_only_hold_capable_rules_may_hold(aml_db):
    with pytest.raises(rule_service.RuleError) as exc:
        rule_service.build_change(aml_db, "R01", {"action": "hold"})
    assert exc.value.code == "RULE_ACTION_NOT_SUPPORTED"
    assert {c for c, r in REGISTRY.items() if r.can_hold} == {"R04", "R07"}


_SEED_MIGRATIONS = ("202612250007_aml_monitoring", "202612290001_business_aml")


def _seeded_rows(name):
    path = pathlib.Path(f"alembic/versions/{name}.py")
    spec = importlib.util.spec_from_file_location(name, path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration.SEED


def test_migration_seeds_exactly_the_rules_and_defaults_in_code():
    seed = [row for name in _SEED_MIGRATIONS for row in _seeded_rows(name)]
    codes = [row[0] for row in seed]
    assert len(codes) == len(set(codes))
    assert set(codes) == set(REGISTRY)
    for code, name, description, severity, action, params in seed:
        rule = REGISTRY[code]
        assert (name, description) == (rule.name, rule.description), code
        assert (severity, action) == (rule.default_severity, rule.default_action), code
        assert params == rule.defaults(), code


# ── the gate ──────────────────────────────────────────────────────────────


@pytest.fixture
def quiet_gate(monkeypatch):
    sent: list = []
    monkeypatch.setattr(gate_mod, "_alert", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(gate_mod, "_notify_user", lambda *a, **k: None)
    return sent


def _check(db, user, amount="3000000", key=None):
    return TransactionGate(db, now=NOW).check(
        user_id=user.id, rail="bank", amount=Decimal(amount), counterparty_key=key or bank(1)
    )


def test_live_gate_holds_a_large_first_time_payment_and_alerts(aml_db, quiet_gate):
    u = make_user(aml_db)
    set_setting(aml_db, "aml_engine_mode", "live")
    assert _check(aml_db, u).outcome == "hold"
    assert _check(aml_db, u).outcome == "hold"  # a resend: same hold, same alert
    [hold] = aml_db.query(TransactionHold).all()
    assert hold.source == "rule" and hold.rule_code == "R07"
    [alert] = alerts(aml_db, "R07")
    assert alert.severity == "high" and alert.shadow is False
    assert alert.context["held_before_send"] is True


@pytest.mark.parametrize("change", ["disabled", "alert_only", "off"])
def test_gate_does_not_hold_when_switched_off(aml_db, quiet_gate, change):
    u = make_user(aml_db)
    set_setting(aml_db, "aml_engine_mode", "off" if change == "off" else "live")
    row = aml_db.get(AmlRule, "R07")
    if change == "disabled":
        row.enabled = False
    if change == "alert_only":
        row.action = "alert"
    aml_db.commit()
    assert _check(aml_db, u).outcome == "allow"


def test_gate_allows_the_payment_when_a_rule_breaks(aml_db, quiet_gate):
    u = make_user(aml_db)
    set_setting(aml_db, "aml_engine_mode", "live")
    aml_db.get(AmlRule, "R07").params = {"nonsense": 1}
    aml_db.commit()
    assert _check(aml_db, u).outcome == "allow"
    assert any(a[0] == "transaction_gate_error" for a in quiet_gate)


def test_live_gate_holds_the_pass_through_payment(aml_db, quiet_gate):
    u = make_user(aml_db)
    for d in (4, 2):
        start = NOW - timedelta(days=d, hours=2)
        tx(aml_db, u, 500000, start, TransactionType.wallet_funding, cp=bank(3))
        tx(
            aml_db,
            u,
            450000,
            start + timedelta(minutes=5),
            TransactionType.bank_transfer,
            cp=bank(4),
        )
    tx(aml_db, u, 500000, ago(minutes=10), TransactionType.wallet_funding, cp=bank(3))
    set_setting(aml_db, "aml_engine_mode", "live")
    assert _check(aml_db, u, amount="450000", key=bank(4)).outcome == "hold"
    assert aml_db.query(TransactionHold).one().rule_code == "R04"


def test_a_rule_that_keeps_failing_stops_holding_the_cursor_after_48_hours(aml_db, monkeypatch):
    def boom(self, db, window):
        raise RuntimeError("x")

    monkeypatch.setattr(velocity.VelocityValue, "evaluate", boom)
    run(aml_db)
    run(aml_db, now=NOW + timedelta(minutes=5))
    run(aml_db, now=NOW + timedelta(hours=47))
    assert read_cursor(aml_db) is None
    later = NOW + timedelta(hours=49)
    run(aml_db, now=later)
    assert read_cursor(aml_db) == later


def test_a_failing_rule_is_mailed_once_a_day(aml_db, monkeypatch):
    def boom(self, db, window):
        raise RuntimeError("x")

    monkeypatch.setattr(velocity.VelocityValue, "evaluate", boom)
    for minutes in (0, 5, 10):
        run(aml_db, now=NOW + timedelta(minutes=minutes))
    run(aml_db, now=NOW + timedelta(days=1))
    assert [k for k, _ in aml_db.ops_sent].count("aml_rules_failed") == 2


def test_a_rule_row_the_code_no_longer_accepts_can_still_be_repaired(aml_db):
    aml_db.get(AmlRule, "R01").params = {"per_hour": 0, "gone": 1, "per_day": 30}
    aml_db.commit()
    payload = rule_service.build_change(aml_db, "R01", {"params": {"per_hour": 5}})
    assert payload["params"] == {"per_hour": 5, "per_day": 30}


def _two_episodes_and_a_fresh_credit(db, user):
    for d in (4, 2):
        start = NOW - timedelta(days=d, hours=2)
        tx(db, user, 500000, start, TransactionType.wallet_funding, cp=bank(3))
        tx(db, user, 450000, start + timedelta(minutes=5), TransactionType.bank_transfer, cp=bank(4))
    tx(db, user, 500000, ago(minutes=20), TransactionType.wallet_funding, cp=bank(3))


def test_an_episode_completed_without_a_review_still_holds_the_rest(aml_db, quiet_gate):
    u = make_user(aml_db)
    _two_episodes_and_a_fresh_credit(aml_db, u)
    # Completed where the gate is never asked (card spend, say).
    tx(aml_db, u, 450000, ago(minutes=10), TransactionType.bank_transfer, cp=bank(4))
    set_setting(aml_db, "aml_engine_mode", "live")
    assert _check(aml_db, u, amount="1000", key=bank(5)).outcome == "hold"


def test_no_second_hold_once_a_released_payment_went_through(aml_db, quiet_gate):
    u = make_user(aml_db)
    _two_episodes_and_a_fresh_credit(aml_db, u)
    set_setting(aml_db, "aml_engine_mode", "live")
    assert _check(aml_db, u, amount="450000", key=bank(4)).outcome == "hold"
    hold = aml_db.query(TransactionHold).one()
    hold.status = "released"
    hold.decided_at = NOW
    hold.release_expires_at = NOW + timedelta(hours=24)
    aml_db.commit()
    # Released but not yet sent: another recipient is still paused.
    assert _check(aml_db, u, amount="440000", key=bank(5)).outcome == "hold"
    assert _check(aml_db, u, amount="450000", key=bank(4)).outcome == "allow"
    tx(aml_db, u, 450000, NOW, TransactionType.bank_transfer, cp=bank(4))
    assert _check(aml_db, u, amount="1000", key=bank(6)).outcome == "allow"


def test_a_release_elsewhere_does_not_clear_an_unreviewed_episode(aml_db, quiet_gate):
    u = make_user(aml_db)
    _two_episodes_and_a_fresh_credit(aml_db, u)
    tx(aml_db, u, 450000, ago(minutes=10), TransactionType.bank_transfer, cp=bank(4))
    # A released payment that is not part of this episode (another amount, or it failed).
    aml_db.add(
        TransactionHold(
            reference="H-OTHER",
            user_id=u.id,
            rail="bank",
            amount=Decimal("123000"),
            fingerprint="f" * 64,
            source="rule",
            rule_code="R04",
            status="released",
            release_used_at=ago(minutes=5),
        )
    )
    aml_db.commit()
    set_setting(aml_db, "aml_engine_mode", "live")
    assert _check(aml_db, u, amount="1000", key=bank(5)).outcome == "hold"

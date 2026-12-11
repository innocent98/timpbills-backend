"""Task B1: business switches default off and read fail closed (plan 4.8)."""

from decimal import Decimal

import pytest

from app.core.config import settings
from app.db.models.app_setting import AppSetting
from app.services import business_settings as bs
from app.services.app_setting_admin_service import EDITABLE_SETTINGS


def _set(db, key, value):
    db.merge(AppSetting(key=key, value=value))
    db.commit()


def test_everything_off_by_default(db_session):
    assert bs.business_enabled(db_session) is False
    assert bs.business_qr_enabled(db_session) is False
    assert bs.anchor_mode(db_session) == "fake"
    assert bs.identity_checker(db_session) == "noop"
    assert bs.allowed_registration_types(db_session) == ("Business_Name", "Private_Incorporated")
    assert bs.owner_threshold_percent(db_session) == 5
    assert bs.daily_receive_limit(db_session) == Decimal("10000000.00")
    assert bs.balance_limit(db_session) == Decimal("20000000.00")


def test_registered_defaults_match_the_readers():
    assert EDITABLE_SETTINGS["business_enabled"].default == "false"
    assert EDITABLE_SETTINGS["business_qr_enabled"].default == "false"
    assert EDITABLE_SETTINGS["business_anchor_mode"].default == "fake"
    assert EDITABLE_SETTINGS["business_identity_checker"].default == "noop"
    assert EDITABLE_SETTINGS["business_owner_threshold_percent"].default == "5"
    assert EDITABLE_SETTINGS["business_daily_receive_limit"].default == "10000000.00"
    assert EDITABLE_SETTINGS["business_balance_limit"].default == "20000000.00"
    # Compliance owns the switches; every one needs a second person.
    for key in ("business_enabled", "business_qr_enabled", "business_anchor_mode"):
        assert EDITABLE_SETTINGS[key].needs_approval is True
        assert EDITABLE_SETTINGS[key].approve_permission == "aml.rules.approve"


def test_qr_needs_the_master_switch(db_session):
    _set(db_session, "business_qr_enabled", "true")
    assert bs.business_qr_enabled(db_session) is False
    _set(db_session, "business_enabled", "true")
    assert bs.business_qr_enabled(db_session) is True


def test_production_stays_off_without_the_env_stop(db_session, monkeypatch):
    _set(db_session, "business_enabled", "true")
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "BUSINESS_PRODUCTION_ALLOWED", False)
    assert bs.business_enabled(db_session) is False
    monkeypatch.setattr(settings, "BUSINESS_PRODUCTION_ALLOWED", True)
    assert bs.business_enabled(db_session) is True


@pytest.mark.parametrize("env", ["prod", "live", "Production ", "uat"])
def test_unknown_environment_counts_as_production(db_session, monkeypatch, env):
    _set(db_session, "business_enabled", "true")
    monkeypatch.setattr(settings, "ENVIRONMENT", env)
    monkeypatch.setattr(settings, "BUSINESS_PRODUCTION_ALLOWED", False)
    assert bs.business_enabled(db_session) is False


@pytest.mark.parametrize("env", ["staging", "development", "test"])
def test_sandbox_environments_follow_the_switch(db_session, monkeypatch, env):
    _set(db_session, "business_enabled", "true")
    monkeypatch.setattr(settings, "ENVIRONMENT", env)
    assert bs.business_enabled(db_session) is True


@pytest.mark.parametrize("stored", ["sandbox", "live"])
def test_anchor_mode_fake_unless_env_allows(db_session, monkeypatch, stored):
    _set(db_session, "business_anchor_mode", stored)
    monkeypatch.setattr(settings, "BUSINESS_ANCHOR_MODES_ALLOWED", "fake")
    assert bs.anchor_mode(db_session) == "fake"
    monkeypatch.setattr(settings, "BUSINESS_ANCHOR_MODES_ALLOWED", f"fake,{stored}")
    assert bs.anchor_mode(db_session) == stored


def test_garbage_values_fail_closed(db_session):
    _set(db_session, "business_enabled", "yes")
    _set(db_session, "business_anchor_mode", "turbo")
    _set(db_session, "business_identity_checker", "dojah")
    _set(db_session, "business_allowed_registration_types", "Gov")
    _set(db_session, "business_owner_threshold_percent", "abc")
    _set(db_session, "business_daily_receive_limit", "-5")
    assert bs.business_enabled(db_session) is False
    assert bs.anchor_mode(db_session) == "fake"
    assert bs.identity_checker(db_session) == "noop"
    # A stored row cannot widen the registration types (B2 is fixed in code).
    assert bs.allowed_registration_types(db_session) == ("Business_Name", "Private_Incorporated")
    assert bs.owner_threshold_percent(db_session) == 5
    assert bs.daily_receive_limit(db_session) == Decimal("10000000.00")

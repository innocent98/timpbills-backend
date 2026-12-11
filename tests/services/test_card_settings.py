"""Card settings and flag (virtual cards plan Task C2)."""

from decimal import Decimal

import pytest

from app.core.config import settings
from app.db.models.app_setting import AppSetting
from app.db.models.user import KycLevel
from app.services import card_settings
from app.services.app_setting_admin_service import AppSettingAdminService, SettingError


def _set(db, key, value):
    row = db.query(AppSetting).filter_by(key=key).first()
    if row is None:
        db.add(AppSetting(key=key, value=value))
    else:
        row.value = value
    db.commit()


def test_defaults(db, monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_CARD_PRODUCT_NAME", None)
    s = card_settings.load(db)
    assert s.enabled is False
    assert s.creation_fee == Decimal("1000.00")
    assert s.monthly_funding_limit == Decimal("200000.00")
    assert s.min_funding == Decimal("100.00")
    assert s.min_tier is KycLevel.tier_2
    assert s.product_name is None


def test_flag_only_on_for_exact_true(db):
    assert card_settings.cards_enabled(db) is False
    _set(db, "cards_enabled", "yes")
    assert card_settings.cards_enabled(db) is False
    _set(db, "cards_enabled", "true")
    assert card_settings.cards_enabled(db) is True


def test_flag_fails_closed_on_db_error(db, monkeypatch):
    from sqlalchemy.exc import OperationalError

    def boom(*a, **k):
        raise OperationalError("select", {}, Exception("db down"))

    monkeypatch.setattr(card_settings.AppSettingService, "get_bool", boom)
    assert card_settings.cards_enabled(db) is False


def test_out_of_range_values_fall_back(db):
    _set(db, "card_creation_fee", "-5")
    _set(db, "card_monthly_funding_limit", "not a number")
    _set(db, "card_min_tier", "tier_0")
    s = card_settings.load(db)
    assert s.creation_fee == Decimal("1000.00")
    assert s.monthly_funding_limit == Decimal("200000.00")
    assert s.min_tier is KycLevel.tier_2


def test_min_funding_above_monthly_limit_falls_back(db):
    _set(db, "card_monthly_funding_limit", "5000")
    _set(db, "card_min_funding", "9000")
    s = card_settings.load(db)
    assert s.min_funding == Decimal("100.00")


def test_product_name_from_env(db, monkeypatch):
    monkeypatch.setattr(settings, "ANCHOR_CARD_PRODUCT_NAME", "  NAIRA_VIRTUAL  ")
    assert card_settings.load(db).product_name == "NAIRA_VIRTUAL"


@pytest.mark.parametrize(
    ("level", "allowed"),
    [
        (None, False),
        (KycLevel.tier_0, False),
        (KycLevel.tier_1, False),
        (KycLevel.tier_2, True),
        (KycLevel.tier_3, True),
    ],
)
def test_tier_allows_tier2_and_above(db, level, allowed):
    assert card_settings.load(db).tier_allows(level) is allowed


def test_tier3_minimum(db):
    _set(db, "card_min_tier", "tier_3")
    s = card_settings.load(db)
    assert s.tier_allows(KycLevel.tier_2) is False
    assert s.tier_allows(KycLevel.tier_3) is True


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("card_creation_fee", "20000"),
        ("card_monthly_funding_limit", "500"),
        ("card_min_funding", "50"),
        ("card_min_tier", "tier_1"),
        ("cards_enabled", "maybe"),
    ],
)
def test_admin_writes_are_bounded(db, key, value):
    with pytest.raises(SettingError):
        AppSettingAdminService.validate(db, key, value)

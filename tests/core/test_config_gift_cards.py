"""Gift card settings: defaults and allow-list parsing."""

from decimal import Decimal

from app.core.config import settings


def test_allow_list_parsing(monkeypatch):
    monkeypatch.setattr(settings, "GIFT_CARD_ALLOWED_COUNTRIES", " us, gb ,")
    monkeypatch.setattr(settings, "GIFT_CARD_ALLOWED_PRODUCT_IDS", "18270, 5")
    assert settings.gift_card_allowed_countries() == {"US", "GB"}
    assert settings.gift_card_allowed_product_ids() == {18270, 5}
    monkeypatch.setattr(settings, "GIFT_CARD_ALLOWED_COUNTRIES", "")
    monkeypatch.setattr(settings, "GIFT_CARD_ALLOWED_PRODUCT_IDS", "")
    assert settings.gift_card_allowed_countries() == set()
    assert settings.gift_card_allowed_product_ids() == set()


def test_defaults():
    from app.core.config import Settings

    f = Settings.model_fields
    assert f["SOGO_BASE_URL"].default == "https://sandbox.sogo.africa/v1"
    assert f["SOGO_SECRET_KEY"].default is None
    assert f["SOGO_WEBHOOK_SECRET"].default is None
    assert f["GIFT_CARD_MARKUP_PERCENT"].default == Decimal("0")
    assert f["GIFT_CARD_MAX_PER_TX_NGN"].default == Decimal("200000")
    assert f["GIFT_CARD_DAILY_LIMIT_NGN"].default == Decimal("300000")
    assert f["GIFT_CARD_DAILY_MAX_COUNT"].default == 5
    assert f["GIFT_CARD_MIN_ACCOUNT_AGE_HOURS"].default == 24
    assert f["GIFT_CARD_MAX_QUANTITY"].default == 5
    assert f["BILL_GIFT_CARDS_ENABLED"].default is False


import pytest
from pydantic import ValidationError


@pytest.mark.parametrize("bad", ["-1", "-0.01", "100.01", "250"])
def test_markup_percent_out_of_range_rejected(bad):
    from app.core.config import Settings

    with pytest.raises(ValidationError):
        Settings(GIFT_CARD_MARKUP_PERCENT=bad)


@pytest.mark.parametrize("ok", ["0", "2.5", "100"])
def test_markup_percent_in_range_accepted(ok):
    from app.core.config import Settings

    assert Settings(GIFT_CARD_MARKUP_PERCENT=ok).GIFT_CARD_MARKUP_PERCENT == Decimal(ok)

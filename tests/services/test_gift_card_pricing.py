from decimal import Decimal

from app.services.gift_card_service import price_gift_card


def test_price_zero_markup():
    p = price_gift_card(Decimal("163400"), 1, Decimal("0"))
    assert p.fee == Decimal("0.00")
    assert p.total == Decimal("163400.00")
    assert p.cost_ngn == Decimal("163400.00")
    assert p.unit_price_ngn == Decimal("163400.00")


def test_price_markup_rounds_up():
    p = price_gift_card(Decimal("1000.01"), 3, Decimal("2.5"))
    assert p.cost_ngn == Decimal("3000.03")
    assert p.fee == Decimal("75.01")
    assert p.total == Decimal("3075.04")

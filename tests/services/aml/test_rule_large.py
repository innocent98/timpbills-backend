"""R07 one large amount."""

from decimal import Decimal

import pytest

from app.db.models._enums import TransactionType
from app.services.aml.rules import REGISTRY
from tests.services.aml._data import NOW, ago, alerts, bank, make_user, run, tx


@pytest.mark.parametrize(
    "amount,severity",
    [(999999, None), (1000000, "medium"), (2999999, "medium"), (3000000, "high")],
)
def test_r07_levels(aml_db, amount, severity):
    tx(aml_db, make_user(aml_db), amount, ago(hours=1), TransactionType.wallet_funding, cp=bank(1))
    run(aml_db)
    assert [a.severity for a in alerts(aml_db, "R07")] == ([severity] if severity else [])


def test_r07_would_hold_only_outgoing_to_a_first_time_recipient(aml_db):
    u = make_user(aml_db)
    tx(aml_db, u, 100, ago(days=30), TransactionType.bank_transfer, cp=bank(2))
    tx(aml_db, u, 3000000, ago(hours=2), TransactionType.bank_transfer, cp=bank(1))
    tx(aml_db, u, 3000000, ago(hours=1), TransactionType.bank_transfer, cp=bank(2))
    run(aml_db)
    held = {a.context["references"][0]: a.context["would_hold"] for a in alerts(aml_db, "R07")}
    assert sorted(held.values()) == [False, True]


def _hold(db, user, amount, key):
    rule = REGISTRY["R07"]
    return rule.hold_finding(
        db,
        rule.params_model(),
        user_id=user.id,
        rail="bank",
        amount=Decimal(amount),
        counterparty_key=key,
        now=NOW,
    )


def test_r07_hold_check(aml_db):
    u = make_user(aml_db)
    tx(aml_db, u, 100, ago(days=30), TransactionType.bank_transfer, cp=bank(2))
    assert _hold(aml_db, u, 3000000, bank(1))["first_time_recipient"] is True
    assert _hold(aml_db, u, 2999999, bank(1)) is None
    assert _hold(aml_db, u, 3000000, bank(2)) is None  # paid before
    assert _hold(aml_db, u, 3000000, "card:00000000-0000-0000-0000-000000000001") is None
    assert _hold(aml_db, u, 3000000, None) is None

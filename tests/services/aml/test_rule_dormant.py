"""R06 quiet then active, R12 new account with big money."""

from datetime import timedelta

import pytest

from tests.services.aml._data import NOW, ago, alerts, make_user, person, run, tx


@pytest.mark.parametrize(
    "quiet_days,amount,fires",
    [(91, 100000, True), (89, 100000, False), (91, 99999, False)],
)
def test_r06_quiet_for_90_days_then_100k(aml_db, quiet_days, amount, fires):
    u = make_user(aml_db)
    tx(aml_db, u, 50, ago(days=quiet_days, hours=1), cp=person(1))
    tx(aml_db, u, amount, ago(hours=1), cp=person(1))
    run(aml_db)
    assert bool(alerts(aml_db, "R06")) is fires


def test_r06_first_ever_transaction_is_not_dormant(aml_db):
    tx(aml_db, make_user(aml_db), 150000, ago(hours=1), cp=person(1))
    run(aml_db)
    assert alerts(aml_db, "R06") == []


@pytest.mark.parametrize(
    "age_days,amount,fires", [(6, 50000, True), (8, 50000, False), (6, 49999, False)]
)
def test_r12_new_account_sending_50k(aml_db, age_days, amount, fires):
    u = make_user(aml_db, created=NOW - timedelta(days=age_days))
    tx(aml_db, u, amount, ago(hours=1), cp=person(1))
    run(aml_db)
    found = alerts(aml_db, "R12")
    assert bool(found) is fires
    if fires:
        assert found[0].severity == "low"

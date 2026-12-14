"""R03 several transfers just under the per transfer limit (tier 2: 100,000)."""

import pytest

from tests.services.aml._data import ago, alerts, make_user, person, run, tx


@pytest.mark.parametrize(
    "amounts,fires",
    [
        ((90000, 95000, 100000), True),
        ((90000, 95000), False),
        ((89999, 89999, 89999), False),
        ((100001, 100001, 100001), False),
    ],
)
def test_r03_fires_at_three_transfers_in_90_to_100_percent_band(aml_db, amounts, fires):
    u = make_user(aml_db)
    for i, amount in enumerate(amounts):
        tx(aml_db, u, amount, ago(hours=i + 1), cp=person(1))
    run(aml_db)
    assert bool(alerts(aml_db, "R03")) is fires


def test_r03_ignores_transfers_more_than_a_day_apart(aml_db):
    u = make_user(aml_db)
    for hours in (1, 13, 26):
        tx(aml_db, u, 95000, ago(hours=hours), cp=person(1))
    run(aml_db)
    assert alerts(aml_db, "R03") == []

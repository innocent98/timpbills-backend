"""R10 transfers to unrelated names."""

import pytest

from app.db.models._enums import TransactionType
from tests.services.aml._data import ago, alerts, bank, make_user, run, tx

OTHERS = ["Chidi Eze", "Musa Bello", "Femi Ade"]


def _send(db, user, names, amount):
    for i, name in enumerate(names):
        tx(
            db,
            user,
            amount,
            ago(hours=1, minutes=i),
            TransactionType.bank_transfer,
            cp=bank(i),
            name=name,
        )


@pytest.mark.parametrize(
    "names,amount,bvn,fires",
    [
        (OTHERS, 70000, True, True),
        (OTHERS, 60000, True, False),  # 180,000
        (OTHERS[:2] + ["Ngozi Obi"], 70000, True, False),  # shares a family name
        (OTHERS, 70000, False, False),  # no verified name
    ],
)
def test_r10(aml_db, names, amount, bvn, fires):
    _send(aml_db, make_user(aml_db, bvn=bvn), names, amount)
    run(aml_db)
    assert bool(alerts(aml_db, "R10")) is fires

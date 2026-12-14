"""R05 many new recipients, R11 many senders in."""

from app.db.models._enums import TransactionType
from tests.services.aml._data import ago, alerts, bank, make_user, person, run, tx


def _pay(db, user, keys):
    for i, key in enumerate(keys):
        tx(db, user, 100, ago(hours=1, minutes=i), cp=key)


def test_r05_fires_at_five_first_time_recipients(aml_db):
    u = make_user(aml_db)
    _pay(aml_db, u, [person(i) for i in range(5)])
    run(aml_db)
    [a] = alerts(aml_db, "R05")
    assert a.context["new_recipients"] == 5


def test_r05_silent_at_four_or_when_one_was_paid_before(aml_db):
    _pay(aml_db, make_user(aml_db), [person(i) for i in range(4)])
    u = make_user(aml_db)
    tx(aml_db, u, 100, ago(days=30), cp=person(0))
    _pay(aml_db, u, [person(i) for i in range(5)])
    run(aml_db)
    assert alerts(aml_db, "R05") == []


def _receive(db, user, n):
    for i in range(n):
        tx(db, user, 100, ago(hours=1, minutes=i), TransactionType.wallet_funding, cp=bank(i))


def test_r11_fires_at_ten_senders(aml_db):
    _receive(aml_db, make_user(aml_db), 10)
    run(aml_db)
    [a] = alerts(aml_db, "R11")
    assert a.context["senders"] == 10


def test_r11_silent_at_nine(aml_db):
    _receive(aml_db, make_user(aml_db), 9)
    run(aml_db)
    assert alerts(aml_db, "R11") == []

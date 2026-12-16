"""R01 velocity by count, R02 velocity by value."""

from datetime import timedelta

from tests.services.aml._data import NOW, ago, alerts, make_user, person, run, tx


def _burst(db, user, count, *, minutes_apart, amount=100):
    for i in range(count):
        tx(db, user, amount, ago(minutes=1 + i * minutes_apart), cp=person(1))


def test_r01_fires_at_ten_in_an_hour(aml_db):
    u = make_user(aml_db)
    _burst(aml_db, u, 10, minutes_apart=5)
    run(aml_db)
    [a] = alerts(aml_db, "R01")
    assert a.user_id == u.id and a.severity == "medium" and a.context["last_hour"] == 10


def test_r01_silent_at_nine_in_an_hour(aml_db):
    _burst(aml_db, make_user(aml_db), 9, minutes_apart=5)
    run(aml_db)
    assert alerts(aml_db, "R01") == []


def test_r01_fires_at_thirty_in_a_day(aml_db):
    _burst(aml_db, make_user(aml_db), 30, minutes_apart=40)
    run(aml_db)
    assert len(alerts(aml_db, "R01")) == 1


def test_r01_silent_at_twenty_nine_in_a_day(aml_db):
    _burst(aml_db, make_user(aml_db), 29, minutes_apart=40)
    run(aml_db)
    assert alerts(aml_db, "R01") == []


def test_r02_fires_on_three_days_at_ninety_percent_of_the_daily_limit(aml_db):
    u = make_user(aml_db)  # tier 2: daily 200,000
    for d in (0, 1, 2):
        tx(aml_db, u, 180000, NOW - timedelta(days=d, hours=1), cp=person(1))
    run(aml_db)
    [a] = alerts(aml_db, "R02")
    assert a.context["daily_limit"] == "200000.00" and len(a.context["days"]) == 3


def test_r02_silent_just_under_ninety_percent_or_on_two_days(aml_db):
    u = make_user(aml_db)
    for d in (0, 1, 2):
        tx(aml_db, u, 179999, NOW - timedelta(days=d, hours=1), cp=person(1))
    v = make_user(aml_db)
    for d in (0, 1):
        tx(aml_db, v, 200000, NOW - timedelta(days=d, hours=1), cp=person(1))
    run(aml_db)
    assert alerts(aml_db, "R02") == []

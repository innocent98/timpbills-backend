"""R04 money in and straight out again."""

from datetime import timedelta
from decimal import Decimal

from app.db.models._enums import TransactionStatus, TransactionType
from app.services.aml.rules import REGISTRY
from tests.services.aml._data import NOW, ago, alerts, bank, make_user, run, tx

IN = TransactionType.wallet_funding
OUT = TransactionType.bank_transfer


def _episode(db, user, *, days_ago, credit, sent, after_minutes=30):
    start = NOW - timedelta(days=days_ago, hours=2)
    tx(db, user, credit, start, IN, cp=bank(1))
    tx(db, user, sent, start + timedelta(minutes=after_minutes), OUT, cp=bank(2))


def test_r04_medium_at_two_episodes(aml_db):
    u = make_user(aml_db)
    _episode(aml_db, u, days_ago=2, credit=200000, sent=160000)
    _episode(aml_db, u, days_ago=0, credit=200000, sent=160000)
    run(aml_db)
    [a] = alerts(aml_db, "R04")
    assert a.severity == "medium" and a.context["times"] == 2
    assert a.context["would_hold"] is False


def test_r04_silent_just_under_amount_share_or_time(aml_db):
    for credit, sent, minutes in ((199999, 199999, 30), (200000, 159999, 30), (200000, 200000, 61)):
        u = make_user(aml_db)
        _episode(aml_db, u, days_ago=2, credit=credit, sent=sent, after_minutes=minutes)
        _episode(aml_db, u, days_ago=0, credit=credit, sent=sent, after_minutes=minutes)
    run(aml_db)
    assert alerts(aml_db, "R04") == []


def test_r04_high_when_three_repeats_and_500k(aml_db):
    u = make_user(aml_db)
    for d in (4, 2, 0):
        _episode(aml_db, u, days_ago=d, credit=500000, sent=450000)
    run(aml_db)
    [a] = alerts(aml_db, "R04")
    assert a.severity == "high" and a.context["times"] == 3 and a.context["would_hold"] is True


def test_r04_three_repeats_under_500k_stay_medium(aml_db):
    u = make_user(aml_db)
    for d in (4, 2, 0):
        _episode(aml_db, u, days_ago=d, credit=499999, sent=450000)
    run(aml_db)
    [a] = alerts(aml_db, "R04")
    assert a.severity == "medium"


def test_r04_one_spend_cannot_answer_for_two_credits(aml_db):
    u = make_user(aml_db)
    tx(aml_db, u, 200000, ago(minutes=50), IN, cp=bank(1))
    tx(aml_db, u, 200000, ago(minutes=40), IN, cp=bank(1))
    tx(aml_db, u, 200000, ago(minutes=30), OUT, cp=bank(2))
    run(aml_db)
    assert alerts(aml_db, "R04") == []


def test_r04_failed_payments_do_not_count(aml_db):
    u = make_user(aml_db)
    for d in (2, 0):
        start = NOW - timedelta(days=d, hours=2)
        tx(aml_db, u, 300000, start, IN, cp=bank(1))
        tx(
            aml_db,
            u,
            300000,
            start + timedelta(minutes=5),
            OUT,
            cp=bank(2),
            status=TransactionStatus.failed,
        )
    run(aml_db)
    assert alerts(aml_db, "R04") == []


def _hold(db, user, amount):
    rule = REGISTRY["R04"]
    return rule.hold_finding(
        db,
        rule.params_model(),
        user_id=user.id,
        rail="bank",
        amount=Decimal(amount),
        counterparty_key=bank(9),
        now=NOW,
    )


def test_r04_holds_the_payment_that_completes_the_third_episode(aml_db):
    u = make_user(aml_db)
    for d in (4, 2):
        _episode(aml_db, u, days_ago=d, credit=500000, sent=450000)
    tx(aml_db, u, 500000, ago(minutes=10), IN, cp=bank(1))
    assert _hold(aml_db, u, 399999) is None  # still under 80%
    assert _hold(aml_db, u, 400000)["times"] == 3


def test_r04_does_not_hold_without_a_fresh_credit(aml_db):
    u = make_user(aml_db)
    for d in (5, 3, 1):
        _episode(aml_db, u, days_ago=d, credit=500000, sent=450000)
    assert _hold(aml_db, u, 450000) is None

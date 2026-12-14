"""R08 lockouts and failed face checks, R15 protection off then a large amount."""

from datetime import timedelta

import pytest

from app.db.models.customer_security import SecurityEvent
from tests.services.aml._data import ago, alerts, make_user, person, run, set_setting, tx


def _events(db, user, kind, count, detail=None, **when):
    for i in range(count):
        db.add(
            SecurityEvent(
                user_id=user.id,
                kind=kind,
                detail=detail,
                created_at=ago(**when) - timedelta(minutes=i),
            )
        )
    db.commit()


@pytest.mark.parametrize(
    "kind,count,fires",
    [
        ("pin_locked", 3, True),
        ("pin_locked", 2, False),
        ("step_up_failed", 5, True),
        ("step_up_failed", 4, False),
    ],
)
def test_r08_counts_failed_face_checks(aml_db, kind, count, fires):
    u = make_user(aml_db)
    _events(aml_db, u, kind, count, hours=1)
    run(aml_db)
    found = alerts(aml_db, "R08")
    assert bool(found) is fires
    if fires:
        assert found[0].user_id == u.id and found[0].severity == "high"


@pytest.mark.parametrize(
    "kind,detail",
    [
        ("protection_changed", {"applied": {}, "pending": {"night_shield_enabled": False}}),
        ("protection_changed", {"applied": {"face_login": False}}),
        ("new_device", {"platform": "android"}),
    ],
)
def test_r15_fires_when_protection_off_then_100k_within_24h(aml_db, kind, detail):
    u = make_user(aml_db)
    _events(aml_db, u, kind, 1, detail=detail, hours=3)
    tx(aml_db, u, 60000, ago(hours=2), cp=person(1))
    tx(aml_db, u, 40000, ago(hours=1), cp=person(1))
    run(aml_db)
    [a] = alerts(aml_db, "R15")
    assert a.context["money_out"] == "100000.00"


def test_r15_silent_under_100k_without_a_signal_or_when_it_was_turned_on(aml_db):
    u = make_user(aml_db)
    _events(aml_db, u, "new_device", 1, hours=3)
    tx(aml_db, u, 99999, ago(hours=1), cp=person(1))
    v = make_user(aml_db)
    tx(aml_db, v, 100000, ago(hours=1), cp=person(1))
    w = make_user(aml_db)
    _events(
        aml_db,
        w,
        "protection_changed",
        1,
        hours=3,
        detail={"applied": {"night_shield_enabled": True}, "pending": {}},
    )
    tx(aml_db, w, 100000, ago(hours=1), cp=person(1))
    run(aml_db)
    assert alerts(aml_db, "R15") == []


def test_r08_alerts_again_when_it_gets_much_worse(aml_db):
    u = make_user(aml_db)
    for added, expected in ((3, 1), (2, 1), (1, 2)):
        _events(aml_db, u, "pin_locked", added, hours=1)
        set_setting(aml_db, "aml_engine_cursor", ago(hours=2).isoformat())
        run(aml_db)
        assert len(alerts(aml_db, "R08")) == expected

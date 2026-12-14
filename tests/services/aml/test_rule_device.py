"""R09 one device or address shared by accounts."""

import hashlib

from app.db.models.user_device import UserDevice
from app.services.transaction_facts_service import keyed_tag
from tests.services.aml._data import ago, alerts, make_user, person, run, set_setting, tx


def _on_device(db, n, device="device-abc"):
    users = [make_user(db) for _ in range(n)]
    for i, u in enumerate(users):
        db.add(
            UserDevice(
                user_id=u.id,
                device_id=device,
                first_seen_at=ago(days=2),
                last_seen_at=ago(hours=1, minutes=i),
            )
        )
    db.commit()
    return users


def test_r09_fires_at_three_accounts_on_one_device(aml_db):
    users = _on_device(aml_db, 3)
    run(aml_db)
    [a] = alerts(aml_db, "R09")
    assert a.severity == "high" and a.context["accounts"] == 3 and a.context["shared"] == "device"
    assert a.user_id == users[0].id
    assert "device-abc" not in f"{a.context}{a.dedupe_key}"


def test_r09_silent_at_two(aml_db):
    _on_device(aml_db, 2)
    run(aml_db)
    assert alerts(aml_db, "R09") == []


def test_r09_shared_address_is_low(aml_db):
    for i in range(5):
        tx(aml_db, make_user(aml_db), 100, ago(hours=1), cp=person(i), ip="102.0.0.7")
    run(aml_db)
    [a] = alerts(aml_db, "R09")
    assert a.severity == "low" and a.context["shared"] == "ip"
    assert "102.0.0.7" not in f"{a.context}{a.dedupe_key}"


def test_r09_a_busy_address_alerts_again_only_when_the_count_doubles(aml_db):
    def join(n):
        for i in range(n):
            tx(aml_db, make_user(aml_db), 100, ago(minutes=2), cp=person(i), ip="102.0.0.7")

    def rerun():
        set_setting(aml_db, "aml_engine_cursor", ago(hours=2).isoformat())
        run(aml_db)

    join(5)
    rerun()
    for _ in range(4):
        join(1)
        rerun()
    assert len(alerts(aml_db, "R09")) == 1
    join(1)  # ten accounts
    rerun()
    assert sorted(a.context["accounts"] for a in alerts(aml_db, "R09")) == [5, 10]


def test_r09_the_address_tag_is_keyed_not_a_plain_hash():
    assert keyed_tag("102.0.0.7") != hashlib.sha256(b"102.0.0.7").hexdigest()[:16]


def test_r09_every_further_account_on_one_phone_alerts(aml_db):
    def add():
        aml_db.add(
            UserDevice(
                user_id=make_user(aml_db).id,
                device_id="device-abc",
                first_seen_at=ago(days=2),
                last_seen_at=ago(minutes=5),
            )
        )
        aml_db.commit()

    for _ in range(3):
        add()
    run(aml_db)
    add()
    set_setting(aml_db, "aml_engine_cursor", ago(hours=2).isoformat())
    run(aml_db)
    assert sorted(a.context["accounts"] for a in alerts(aml_db, "R09")) == [3, 4]

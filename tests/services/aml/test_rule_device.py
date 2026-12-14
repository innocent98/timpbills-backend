"""R09 one device or address shared by accounts."""

from app.db.models.user_device import UserDevice
from tests.services.aml._data import ago, alerts, make_user, person, run, tx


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

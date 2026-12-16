"""AML Task 7 on real Postgres: the engine's grouped queries, the run lock and
two runs at once. The rule behaviour itself is covered on SQLite."""

from datetime import timedelta

import pytest
from sqlalchemy import text

from app.db.models._enums import TransactionType
from app.db.models.aml_alert import AmlAlert
from app.db.models.user_device import UserDevice
from app.services.aml import engine as engine_mod
from app.services.aml.engine import Engine
from tests.services.aml._data import (
    NOW,
    ago,
    bank,
    make_user,
    person,
    seed_rules,
    set_setting,
    tx,
)

pytestmark = pytest.mark.pg


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr(engine_mod, "_ops_alert", lambda *a: None)


def _scenario(db):
    seed_rules(db)
    set_setting(db, "aml_engine_mode", "live")
    users = [make_user(db) for _ in range(5)]
    for i, u in enumerate(users):
        tx(db, u, 100, ago(hours=1), cp=person(i), ip="102.0.0.7")
    for u in users[:3]:
        db.add(
            UserDevice(
                user_id=u.id,
                device_id="shared-device",
                first_seen_at=ago(days=1),
                last_seen_at=ago(hours=1),
            )
        )
    busy = users[0]
    for i in range(10):
        tx(db, busy, 100, ago(minutes=1 + i), cp=person(99))
    for d in (0, 1, 2):
        tx(db, users[1], 180000, NOW - timedelta(days=d, hours=1), cp=person(1))
    for d in (4, 2, 0):
        start = NOW - timedelta(days=d, hours=3)
        tx(db, users[2], 500000, start, TransactionType.wallet_funding, cp=bank(1))
        tx(
            db,
            users[2],
            450000,
            start + timedelta(minutes=5),
            TransactionType.bank_transfer,
            cp=bank(2),
            name="Chidi Eze",
        )
    db.commit()


def test_every_rule_runs_on_postgres(pg):
    db = pg.factory()
    _scenario(db)
    report = Engine.run(db, now=NOW)
    assert report.failed_rules == [] and not report.skipped
    raised = {(a.rule_code, a.context.get("shared")) for a in db.query(AmlAlert).all()}
    assert {("R01", None), ("R02", None), ("R04", None), ("R09", "ip"), ("R09", "device")} <= raised
    set_setting(db, "aml_engine_cursor", ago(hours=2).isoformat())
    before = db.query(AmlAlert).count()
    again = Engine.run(db, now=NOW)
    assert [a.rule_code for a in again.raised] == ["R14"]  # the old cursor: a gap
    assert db.query(AmlAlert).count() == before + 1


def test_a_second_run_at_the_same_time_skips(pg):
    db = pg.factory()
    _scenario(db)
    holder = pg.factory()
    holder.execute(text("SELECT pg_advisory_xact_lock(hashtext('aml.run_rules'))"))
    report = Engine.run(db, now=NOW)
    assert report.skipped and db.query(AmlAlert).count() == 0
    holder.rollback()
    assert not Engine.run(db, now=NOW).skipped
    assert db.query(AmlAlert).count() > 0

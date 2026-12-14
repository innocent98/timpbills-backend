"""R14 monitoring health."""

import uuid
from decimal import Decimal

from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from tests.services.aml._data import NOW, ago, alerts, make_user, run, set_setting


def test_r14_missing_facts(aml_db):
    u = make_user(aml_db)
    aml_db.add(
        Transaction(
            user_id=u.id,
            reference="T" + uuid.uuid4().hex,
            type=TransactionType.airtime,
            status=TransactionStatus.success,
            amount=Decimal("100"),
            created_at=ago(hours=1),
        )
    )
    aml_db.commit()
    run(aml_db, mode="shadow")
    [a] = alerts(aml_db, "R14")
    assert a.user_id is None and a.context == {"check": "missing_facts", "count": 1}
    assert ("aml_health", "checks=missing_facts") in aml_db.ops_sent


def test_r14_engine_gap_only_past_15_minutes(aml_db):
    set_setting(aml_db, "aml_engine_cursor", ago(minutes=15).isoformat())
    run(aml_db)
    assert alerts(aml_db, "R14") == []
    set_setting(aml_db, "aml_engine_cursor", ago(minutes=16).isoformat())
    run(aml_db, now=NOW)
    [a] = alerts(aml_db, "R14")
    assert a.context["check"] == "engine_gap"

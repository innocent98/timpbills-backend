"""AML Task 6a: the daily check for transactions without a facts row."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.workers.tasks import aml_tasks


def _gap(db, n):
    u = User(
        id=uuid.uuid4(),
        email=f"g-{uuid.uuid4().hex[:6]}@t.co",
        phone=f"+234{uuid.uuid4().int % 10**10:010d}",
        full_name="Gap",
        password_hash="x",
    )
    db.add(u)
    db.commit()
    for i in range(n):
        db.add(
            Transaction(
                user_id=u.id,
                reference=f"TMP-G{i}-{uuid.uuid4().hex[:6]}",
                type=TransactionType.airtime,
                status=TransactionStatus.success,
                amount=Decimal("1.00"),
                created_at=datetime.now(UTC) - timedelta(hours=2),
            )
        )
    db.commit()


def test_gap_raises_one_ops_alert_with_counts_only(db_session, monkeypatch):
    alerts = []
    monkeypatch.setattr(aml_tasks, "ops_alert", lambda kind, detail: alerts.append((kind, detail)))
    _gap(db_session, 3)
    assert aml_tasks.check_missing_facts(db_session) == 3
    assert alerts == [("transaction_facts_missing", "count=3 window_hours=48")]


def test_no_gap_no_alert(db_session, monkeypatch):
    alerts = []
    monkeypatch.setattr(aml_tasks, "ops_alert", lambda kind, detail: alerts.append((kind, detail)))
    assert aml_tasks.check_missing_facts(db_session) == 0
    assert alerts == []


def test_task_is_on_the_daily_beat():
    from app.workers.celery_app import celery_app

    entry = celery_app.conf.beat_schedule["check-transaction-facts-daily"]
    assert entry["task"] == "app.workers.tasks.aml_tasks.check_transaction_facts"

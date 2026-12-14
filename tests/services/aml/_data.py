"""Small builders for the monitoring tests: rows with a chosen time."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.aml_alert import AmlAlert
from app.db.models.aml_rule import AmlRule
from app.db.models.app_setting import AppSetting
from app.db.models.transaction import Transaction
from app.db.models.transaction_fact import TransactionFact
from app.db.models.user import KycLevel, User
from app.services.aml.engine import Engine
from app.services.aml.rules import REGISTRY
from app.services.transaction_facts_service import DIRECTION_BY_TYPE

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


def ago(**kw) -> datetime:
    return NOW - timedelta(**kw)


def make_user(db, *, tier=KycLevel.tier_2, created=None, full_name="Ada Obi", bvn=True) -> User:
    u = User(
        email=f"{uuid.uuid4().hex[:10]}@x.com",
        phone=f"+23480{uuid.uuid4().int % 10**8:08d}",
        full_name=full_name,
        password_hash="x",
        kyc_level=tier,
        bvn_bidx=uuid.uuid4().hex if bvn else None,
        created_at=created or ago(days=400),
    )
    db.add(u)
    db.commit()
    return u


def tx(
    db,
    user,
    amount,
    at,
    type=TransactionType.p2p_sent,
    *,
    cp=None,
    name=None,
    status=TransactionStatus.success,
    ip=None,
) -> Transaction:
    row = Transaction(
        user_id=user.id,
        reference="T" + uuid.uuid4().hex[:16],
        type=type,
        status=status,
        amount=Decimal(str(amount)),
        created_at=at,
    )
    db.add(row)
    db.flush()
    db.add(
        TransactionFact(
            transaction_id=row.id,
            user_id=user.id,
            created_at=at,
            direction=DIRECTION_BY_TYPE[type],
            counterparty_key=cp,
            counterparty_name=name,
            ip_address=ip,
        )
    )
    db.commit()
    return row


def person(n: int) -> str:
    return f"user:00000000-0000-0000-0000-{n:012d}"


def bank(n: int) -> str:
    return f"bank:{n:032x}"


def seed_rules(db) -> None:
    """The starting rows the migration inserts (SQLite tests build no schema from it)."""
    for code, rule in REGISTRY.items():
        db.add(
            AmlRule(
                code=code,
                name=rule.name,
                description=rule.description,
                severity=rule.default_severity,
                action=rule.default_action,
                params=rule.defaults(),
            )
        )
    db.commit()


def set_setting(db, key: str, value: str) -> None:
    row = db.get(AppSetting, key)
    if row is None:
        db.add(AppSetting(key=key, value=value))
    else:
        row.value = value
    db.commit()


def run(db, *, now=NOW, mode="live"):
    """One engine run that looks at everything new in the last 24 hours."""
    set_setting(db, "aml_engine_mode", mode)
    return Engine.run(db, now=now)


def alerts(db, code: str | None = None) -> list[AmlAlert]:
    q = db.query(AmlAlert)
    if code:
        q = q.filter(AmlAlert.rule_code == code)
    return q.order_by(AmlAlert.created_at, AmlAlert.dedupe_key).all()

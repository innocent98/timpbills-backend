"""Postgres only: the business history tables are append only (Task B1).

Verification events, risk rating events and ledger entries refuse UPDATE,
DELETE and TRUNCATE for every role, like ``admin_audit_log``. The one open
profile per owner index is a partial unique index, checked here on Postgres too.
"""

from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.db.models.business import Business
from app.db.models.business_account import BusinessAccount
from app.db.models.business_ledger_entry import BusinessLedgerEntry
from app.db.models.business_risk_rating_event import BusinessRiskRatingEvent
from app.db.models.business_verification_event import BusinessVerificationEvent
from tests.business._factories import business_fields, make_business, make_user


@pytest.fixture
def seeded(pg):
    s = pg.factory()
    biz = make_business(s, make_user(s))
    acct = BusinessAccount(
        business_id=biz.id, anchor_deposit_account_id="dep-pg", account_number_masked="******0001"
    )
    s.add(acct)
    s.flush()
    s.add_all(
        [
            BusinessVerificationEvent(
                business_id=biz.id, from_status=None, to_status="draft", actor_type="user"
            ),
            BusinessRiskRatingEvent(
                business_id=biz.id, from_rating=None, to_rating="medium", actor_type="system"
            ),
            BusinessLedgerEntry(
                business_account_id=acct.id, amount=Decimal("100.00"), source="merchant_qr"
            ),
        ]
    )
    s.commit()
    return s, biz


@pytest.mark.parametrize(
    "table",
    ["business_verification_events", "business_risk_rating_events", "business_ledger_entries"],
)
def test_events_append_only(seeded, table):
    s, _biz = seeded
    first_col = "note" if table != "business_ledger_entries" else "source"
    for sql in (
        f"UPDATE {table} SET {first_col} = 'x'",
        f"DELETE FROM {table}",
        f"TRUNCATE {table} CASCADE",
    ):
        with pytest.raises(DBAPIError, match="append-only"):
            s.execute(text(sql))
        s.rollback()
    assert s.execute(text(f"SELECT count(*) FROM {table}")).scalar() == 1


def test_one_open_business_per_owner_on_postgres(seeded):
    s, biz = seeded
    owner_id = biz.owner_user_id
    s.add(Business(**business_fields(_Owner(owner_id))))
    with pytest.raises(IntegrityError):
        s.commit()
    s.rollback()
    biz.status = "rejected"
    s.commit()
    s.add(Business(**business_fields(_Owner(owner_id))))
    s.commit()


class _Owner:
    def __init__(self, id_):
        self.id = id_

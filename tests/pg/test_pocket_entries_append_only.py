"""Postgres only: pocket entries are append only (savings pockets plan Task P1).

The nightly check proves each pocket equals the sum of its entries; that proof
is only worth something if no role, the application's included, can rewrite
or remove an entry.
"""

from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.db.models.savings_pocket import SavingsPocket
from app.db.models.savings_pocket_entry import SavingsPocketEntry
from app.db.models.user import User


def _seed(s):
    tag = uuid4().hex[:8]
    u = User(email=f"pk{tag}@x.com", phone=f"+234809{tag[:7]}", full_name="P", password_hash="x")
    s.add(u)
    s.flush()
    p = SavingsPocket(user_id=u.id, name="Rent", target_amount=Decimal("1000"), colour="green")
    s.add(p)
    s.flush()
    e = SavingsPocketEntry(
        pocket_id=p.id,
        user_id=u.id,
        kind="deposit",
        amount=Decimal("100"),
        pocket_balance_after=Decimal("100"),
    )
    s.add(e)
    s.commit()
    return e.id


def test_entries_append_only(pg):
    s = pg.factory()
    entry_id = _seed(s)
    for sql in (
        f"UPDATE savings_pocket_entries SET amount = 1 WHERE id = '{entry_id}'",
        f"DELETE FROM savings_pocket_entries WHERE id = '{entry_id}'",
    ):
        with pytest.raises(DBAPIError, match="append-only"):
            s.execute(text(sql))
        s.rollback()
    # a fresh connection (the app role, no special session state) is refused too
    s2 = pg.factory()
    with pytest.raises(DBAPIError, match="append-only"):
        s2.execute(text("DELETE FROM savings_pocket_entries"))
    s2.rollback()
    assert s2.query(SavingsPocketEntry).filter(SavingsPocketEntry.id == entry_id).count() == 1

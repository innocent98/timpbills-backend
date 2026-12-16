"""Postgres: the nightly pockets ledger check's SQL (plan Task P5) on the real
engine, where the signed sum and the outer joins actually run."""

from decimal import Decimal
from uuid import uuid4

from app.db.models.savings_pocket import SavingsPocket
from app.db.models.savings_pocket_entry import SavingsPocketEntry
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.services.pocket_ledger_check import find_mismatches


def _user(s, *, balance, pockets_total):
    tag = uuid4().hex[:8]
    u = User(email=f"pl{tag}@x.com", phone=f"+234808{tag[:7]}", full_name="P", password_hash="x")
    s.add(u)
    s.flush()
    s.add(Wallet(user_id=u.id, balance=Decimal(balance), pockets_total=Decimal(pockets_total)))
    s.flush()
    return u


def _pocket(s, u, *, balance, entries, status="open"):
    p = SavingsPocket(
        user_id=u.id,
        name="Rent",
        target_amount=Decimal("5000"),
        colour="green",
        balance=Decimal(balance),
        status=status,
    )
    s.add(p)
    s.flush()
    after = Decimal("0")
    for kind, amount in entries:
        after += Decimal(amount) if kind == "deposit" else -Decimal(amount)
        s.add(
            SavingsPocketEntry(
                pocket_id=p.id,
                user_id=u.id,
                kind=kind,
                amount=Decimal(amount),
                pocket_balance_after=after,
            )
        )
    s.flush()
    return p


def test_ledger_check_sql_on_postgres(pg):
    s = pg.factory()
    good = _user(s, balance="5000", pockets_total="700")
    _pocket(s, good, balance="700", entries=[("deposit", "1000"), ("withdrawal", "300")])
    _pocket(s, good, balance="0", entries=[("deposit", "200"), ("close", "200")], status="closed")
    bad = _user(s, balance="100", pockets_total="400")
    drift = _pocket(s, bad, balance="300", entries=[("deposit", "500"), ("shortfall", "100")])
    _user(s, balance="900", pockets_total="0")  # no pockets: never read
    s.commit()

    found = {(m.kind, m.user_id, m.pocket_id) for m in find_mismatches(s)}
    assert found == {
        ("total", bad.id, None),  # 400 vs open pockets 300
        ("above_balance", bad.id, None),  # 400 above 100
        ("entries", bad.id, drift.id),  # 300 vs 500 - 100
    }

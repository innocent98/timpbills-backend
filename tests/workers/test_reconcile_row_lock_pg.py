"""reconcile_pending_bills must not hold a row lock across the next
provider await (a webhook blocked on it would stall the event loop).

Needs real Postgres: SQLite ignores FOR UPDATE (see
test_real_postgres_row_lock.py). Skipped when Postgres is unreachable."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.integrations.vtpass.base import ProviderPermanentFailure
from tests.workers.test_real_postgres_row_lock import _postgres_url_or_none
from tests.workers.test_reconcile_bills import _FakeRequeryProvider


@pytest.mark.skipif(_postgres_url_or_none() is None, reason="Postgres not reachable")
def test_first_row_is_unlocked_while_second_row_requeries():
    from app.workers.tasks import reconcile_tasks as rt

    engine = create_engine(_postgres_url_or_none(), pool_pre_ping=True)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)

    setup = Session()
    user_id = uuid.uuid4()
    user = User(
        id=user_id,
        email=f"rl-{uuid.uuid4().hex[:6]}@t.co",
        phone=f"+234{uuid.uuid4().int % 10**10:010d}",
        full_name="Row Lock Recon",
        password_hash="x",
        is_active=True,
    )
    setup.add(user)
    setup.flush()
    ids = []
    for age in (300, 200):
        tx = Transaction(
            id=uuid.uuid4(),
            user_id=user_id,
            reference=f"TMP-RL-{uuid.uuid4().hex[:8]}",
            type=TransactionType.airtime,
            status=TransactionStatus.processing,
            amount=Decimal("500.00"),
            fee=Decimal("0.00"),
            currency="NGN",
            meta={"service_id": "mtn"},
            created_at=datetime.now(UTC) - timedelta(seconds=age),
        )
        setup.add(tx)
        ids.append((tx.id, tx.reference))
    setup.commit()
    setup.close()

    calls: list = []
    probe: dict = {}

    class _Provider(_FakeRequeryProvider):
        async def requery(self, *, request_id):
            # The shared DB may hold other stale bills: only track ours.
            if request_id in {r for _, r in ids}:
                calls.append(request_id)
            if len(calls) == 2 and request_id == calls[1] and "locked" not in probe:
                earlier = next(i for i, r in ids if r == calls[0])
                with Session() as other:
                    try:
                        other.execute(
                            text("SELECT 1 FROM transactions WHERE id = :i FOR UPDATE NOWAIT"),
                            {"i": earlier},
                        )
                        probe["locked"] = False
                    except OperationalError as exc:
                        probe["locked"] = "could not obtain lock" in str(exc)
                        probe["err"] = str(exc)[:80]
            raise ProviderPermanentFailure("vtpass 400")

    try:
        # Only our two rows may be swept by this run.
        with (
            patch.object(rt, "SessionLocal", Session),
            patch.object(rt, "select_vtpass_client", lambda: _Provider()),
        ):
            rt.reconcile_pending_bills()
        assert len(calls) >= 2
        assert probe == {"locked": False}, probe
    finally:
        cleanup = Session()
        cleanup.execute(
            text("DELETE FROM transaction_events WHERE transaction_id = ANY(:ids)"),
            {"ids": [i for i, _ in ids]},
        )
        cleanup.execute(text("DELETE FROM transactions WHERE user_id = :u"), {"u": user_id})
        cleanup.execute(text("DELETE FROM users WHERE id = :u"), {"u": user_id})
        cleanup.commit()
        cleanup.close()

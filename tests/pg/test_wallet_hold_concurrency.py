"""AML Task 6b on real Postgres: holds, spends and the gate under races.

Two sessions, two threads, a barrier right before the critical section. Each
test asserts the DATABASE outcome, not which racer won.
"""

from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.core.security import hash_password
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.transaction_hold import TransactionHold
from app.db.models.wallet import Wallet
from app.db.models.wallet_hold import WalletHold
from app.services import transaction_gate as gate_mod
from app.services.payment_hold_service import PaymentHoldService
from app.services.transaction_gate import TransactionGate
from app.services.wallet_hold_service import WalletHoldError, WalletHoldService
from app.services.wallet_service import InsufficientBalance, WalletService
from tests.pg.test_concurrency_money import check, mk_user

pytestmark = pytest.mark.pg

CP = "user:00000000-0000-0000-0000-0000000000bb"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr(gate_mod, "_alert", lambda *a, **k: None)
    monkeypatch.setattr(gate_mod, "_notify_user", lambda *a, **k: None)


def _user(s):
    n = uuid4().int
    return mk_user(s, f"dep-{n % 10**12}", f"55{n % 10**8:08d}", "1000.00")


def _admin(s) -> AdminUser:
    a = AdminUser(email=f"{uuid4().hex[:6]}@example.com", password_hash=hash_password("pw"),
                  full_name="Comp", role=AdminRole.compliance)
    s.add(a)
    s.commit()
    return a


def _gate(s, uid, amount="1000.00"):
    return TransactionGate(s).check(user_id=uid, rail="p2p", amount=Decimal(amount),
                                    counterparty_key=CP)


def test_concurrent_spend_and_hold_never_overdraws(pg, race):
    """A customer-started debit and a hold placement both take the wallet row
    lock: whichever goes second sees the first, so balance minus active holds
    never goes below zero."""
    for _ in range(3):
        s = pg.factory()
        uid = _user(s)
        admin_id = _admin(s).id

        async def spend(r, uid=uid):
            r.sync()
            WalletService(db=r.session).debit(user_id=uid, amount=Decimal("800.00"),
                                              respect_holds=True)
            return "spent"

        async def hold(r, uid=uid, admin_id=admin_id):
            actor = r.session.get(AdminUser, admin_id)
            r.sync()
            WalletHoldService.place(r.session, actor=actor, user_id=uid, amount="500.00",
                                    reason_code="transfer_recall", note="disputed")
            r.session.commit()
            return "held"

        a, b = race(spend, hold)
        ok = [o.value for o in (a, b) if o.error is None]
        errors = [o.error for o in (a, b) if o.error is not None]
        assert len(ok) == 1, (a, b)
        assert isinstance(errors[0], (InsufficientBalance, WalletHoldError))
        c = check(pg)
        balance = c.execute(select(Wallet.balance).where(Wallet.user_id == uid)).scalar_one()
        held = sum(
            (h.amount for h in c.query(WalletHold).filter(WalletHold.user_id == uid)),
            Decimal("0"),
        )
        assert balance - held >= 0
        c.close()


def test_concurrent_resends_open_one_hold(pg, race):
    """backend-gaps 20.1 under a race: the partial unique index lets one
    pending hold per fingerprint exist; both resends get its reference."""
    s = pg.factory()
    uid = _user(s)
    PaymentHoldService.place_review(s, actor=_admin(s), user_id=uid, min_amount=None,
                                    reason_code="fraud_suspected", note=None)
    s.commit()

    async def resend(r):
        r.sync()
        return _gate(r.session, uid)

    a, b = race(resend, resend)
    assert a.error is None and b.error is None, (a.error, b.error)
    assert a.value.outcome == b.value.outcome == "hold"
    assert a.value.hold_reference == b.value.hold_reference
    c = check(pg)
    assert c.query(TransactionHold).filter_by(user_id=uid).count() == 1
    c.close()


def test_release_used_once_under_race(pg, race):
    s = pg.factory()
    uid = _user(s)
    admin = _admin(s)
    PaymentHoldService.place_review(s, actor=admin, user_id=uid, min_amount=None,
                                    reason_code="fraud_suspected", note=None)
    s.commit()
    ref = _gate(s, uid).hold_reference
    PaymentHoldService.release(s, actor=admin, ref=ref, reason="customer confirmed")
    s.commit()

    async def pay(r):
        r.sync()
        d = _gate(r.session, uid)
        r.session.commit()  # the money write
        return d.outcome

    a, b = race(pay, pay)
    assert sorted([a.value, b.value]) == ["allow", "hold"], (a, b)


def test_release_comes_back_when_the_payment_fails_before_commit(pg):
    """The consumption rides the money write's transaction: a payment that
    fails before it commits (rollback) leaves the release usable."""
    s = pg.factory()
    uid = _user(s)
    admin = _admin(s)
    PaymentHoldService.place_review(s, actor=admin, user_id=uid, min_amount=None,
                                    reason_code="fraud_suspected", note=None)
    s.commit()
    ref = _gate(s, uid).hold_reference
    PaymentHoldService.release(s, actor=admin, ref=ref, reason="customer confirmed")
    s.commit()
    assert _gate(s, uid).outcome == "allow"
    s.rollback()
    assert _gate(s, uid).outcome == "allow"
    s.commit()
    hold = check(pg).query(TransactionHold).filter_by(reference=ref).one()
    assert hold.release_used_at is not None
    assert hold.release_used_at <= datetime.now(UTC)
